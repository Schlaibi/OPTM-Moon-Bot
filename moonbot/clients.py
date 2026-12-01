"""HTTP clients: SeAT API (authenticated) and public ESI (names only)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import aiohttp

from .logic import MOON_EVENT_TYPES, Extraction, parse_ts


def _norm(ts: str) -> str:
    return parse_ts(ts).isoformat()


def _utc(v):
    """PyMySQL returns naive datetimes; SeAT stores UTC."""
    if isinstance(v, datetime) and v.tzinfo is None:
        return v.replace(tzinfo=timezone.utc)
    return v


def parse_fuzzwork(raw: dict) -> dict[int, float]:
    out = {}
    for tid, entry in (raw or {}).items():
        try:
            price = float(((entry or {}).get("sell") or {}).get("percentile") or 0)
        except (TypeError, ValueError):
            continue
        if price > 0:
            out[int(tid)] = price
    return out


def verify_read_only(cur) -> None:
    """Refuse to work on a session that is not read-only (the DB user can write)."""
    row = None
    for var in ("transaction_read_only", "tx_read_only"):
        try:
            cur.execute(f"SELECT @@session.{var}")
            row = cur.fetchone()
            break
        except Exception:
            continue
    value = next(iter(row.values())) if isinstance(row, dict) else (row[0] if row else None)
    if value is None or int(value) != 1:
        raise RuntimeError("SeAT DB session is not read-only; refusing to run queries")


def keepstar_query(query: str) -> tuple[str, list]:
    """SQL for the station picker: all Keepstars, or name matches with Keepstars first."""
    base = ("SELECT structure_id, name, (SELECT COUNT(*) FROM character_orders o "
            "WHERE o.location_id = structure_id) AS orders FROM universe_structures ")
    if not query.strip():
        return base + "WHERE type_id = 35834 ORDER BY name LIMIT 25", []
    return (base + "WHERE name LIKE %s ORDER BY (type_id = 35834) DESC, name LIMIT 25",
            [f"%{query.strip()}%"])


def parse_zkill_refs(data) -> list[tuple[int, str, dict | None]]:
    """zKillboard list -> [(killmail id, hash, full killmail or None)]. Newer zKillboard
    responses already contain the killmail (attackers, victim, time); older ones only id
    and hash, then the killmail has to come from ESI. Malformed entries are skipped."""
    out = []
    for e in data if isinstance(data, list) else []:
        if not (isinstance(e, dict) and e.get("killmail_id") and (e.get("zkb") or {}).get("hash")):
            continue
        full = None
        if e.get("killmail_time") and "attackers" in e and "victim" in e:
            full = {k: v for k, v in e.items() if k != "zkb"}
        out.append((int(e["killmail_id"]), str(e["zkb"]["hash"]), full))
    return out


def _ph(n: int) -> str:
    return ",".join(["%s"] * n)


def _sqlts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

log = logging.getLogger(__name__)

USER_AGENT = "MoonBot/1.0"
ESI_BASE = "https://esi.evetech.net/latest"
FUZZWORK = "https://market.fuzzwork.co.uk/aggregates/"
ZKILL = "https://zkillboard.com/api"
JITA_REGION = 10000002
MAX_PAGES = 100


class SeatClient:
    def __init__(self, session: aiohttp.ClientSession, base_url: str, token: str):
        self.s = session
        self.base = base_url.rstrip("/")
        self.headers = {"X-Token": token, "Accept": "application/json", "User-Agent": USER_AGENT}

    async def _get_all(self, path: str, params: dict | None = None) -> list[dict]:
        """GET a paginated SeAT v2 resource and follow links.next."""
        url: str | None = f"{self.base}{path}"
        out: list[dict] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            async with self.s.get(url, headers=self.headers, params=params) as r:
                if r.status >= 400:
                    body = (await r.text())[:300]
                    raise RuntimeError(f"SeAT {r.status} on {url}: {body}")
                data = await r.json()
            if isinstance(data, list):
                return out + data
            out += data.get("data") or []
            url = (data.get("links") or {}).get("next")
            params = None  # next link already carries the query string
        return out

    async def structures(self, corporation_id: int) -> list[dict]:
        return await self._get_all(f"/api/v2/corporation/structures/{corporation_id}")

    async def _page(self, url: str, page: int) -> dict:
        async with self.s.get(url, headers=self.headers, params={"page": page}) as r:
            if r.status >= 400:
                raise RuntimeError(f"SeAT {r.status} on {url} page {page}: {(await r.text())[:300]}")
            return await r.json()

    async def moon_notifications(self, character_id: int, since: datetime | None = None) -> list[dict]:
        """Moon-mining notifications of one character.

        SeAT ignores $filter and page size here (always 15 per page, oldest pages first),
        so we walk pages from the last one backwards. With `since` we stop once a whole
        page is older than that; without it we read everything (first run).
        """
        url = f"{self.base}/api/v2/character/notifications/{character_id}"
        first = await self._page(url, 1)
        last_page = int((first.get("meta") or {}).get("last_page") or 1)
        rows: list[dict] = list(first.get("data") or [])
        cutoff = since.isoformat() if since else None

        page = last_page
        while page > 1:
            batch = list(range(page, max(1, page - 10), -1))  # 10 pages concurrently
            results = await asyncio.gather(*(self._page(url, p) for p in batch))
            stop = False
            for res in results:
                data = res.get("data") or []
                rows += data
                if cutoff and data and max(_norm(n["timestamp"]) for n in data) < cutoff:
                    stop = True
            if stop:
                break
            page = batch[-1] - 1
        return [n for n in rows if n.get("type") in MOON_EVENT_TYPES]


class SeatDb:
    """Read-only access to SeAT's MariaDB: moon notifications and extractions.

    The SeAT API drops the ore type ids from oreVolumeByType; the raw YAML stored
    in `character_notifications.text` still has them. Extraction times come from
    `corporation_industry_mining_extractions`. Only SELECTs are issued.
    """

    def __init__(self, host: str, port: int, database: str, user: str, password: str):
        self.params = dict(host=host, port=port, database=database, user=user,
                           password=password, charset="utf8mb4", connect_timeout=10,
                           read_timeout=60, autocommit=True,
                           # The DB user is SeAT's own (with write rights): make every
                           # session read-only so MariaDB refuses any write.
                           init_command="SET SESSION TRANSACTION READ ONLY")

    def _query(self, character_ids: list[int], since: datetime | None) -> list[dict]:
        import pymysql  # optional dependency, only needed with SEAT_DB_HOST
        sql = ("SELECT type, timestamp, text FROM character_notifications "
               f"WHERE character_id IN ({','.join(['%s'] * len(character_ids))}) "
               f"AND type IN ({','.join(['%s'] * len(MOON_EVENT_TYPES))})")
        args: list = [*character_ids, *MOON_EVENT_TYPES]
        if since is not None:
            sql += " AND timestamp >= %s"
            args.append(since.strftime("%Y-%m-%d %H:%M:%S"))
        conn = pymysql.connect(**self.params, cursorclass=pymysql.cursors.DictCursor)
        try:
            with conn.cursor() as cur:
                verify_read_only(cur)
                cur.execute(sql, args)
                return list(cur.fetchall())
        finally:
            conn.close()

    async def moon_notifications(self, character_ids: list[int], since: datetime | None = None) -> list[dict]:
        return await asyncio.to_thread(self._query, character_ids, since)

    def _select(self, sql: str, args: list) -> list[dict]:
        import pymysql
        conn = pymysql.connect(**self.params, cursorclass=pymysql.cursors.DictCursor)
        try:
            with conn.cursor() as cur:
                verify_read_only(cur)
                cur.execute(sql, args)
                return list(cur.fetchall())
        finally:
            conn.close()

    async def extractions(self, corp_ids: list[int], since: datetime) -> list[Extraction]:
        """Moon extractions SeAT pulled from ESI (needs a Director of that corp in SeAT).
        Only extractions whose autofracture is after `since`."""
        if not corp_ids:
            return []
        sql = ("SELECT corporation_id, structure_id, moon_id, extraction_start_time, "
               "chunk_arrival_time, natural_decay_time FROM corporation_industry_mining_extractions "
               f"WHERE corporation_id IN ({','.join(['%s'] * len(corp_ids))}) "
               "AND natural_decay_time >= %s")
        rows = await asyncio.to_thread(self._select, sql,
                                       [*corp_ids, since.strftime("%Y-%m-%d %H:%M:%S")])
        utc = lambda d: d.replace(tzinfo=timezone.utc) if d else None  # noqa: E731
        return [Extraction(int(r["corporation_id"]), int(r["structure_id"]),
                           int(r["moon_id"]) if r["moon_id"] else None,
                           utc(r["extraction_start_time"]), utc(r["chunk_arrival_time"]),
                           utc(r["natural_decay_time"])) for r in rows]

    async def refine_yields(self, base_names) -> dict[int, tuple[int, list[tuple[int, int]]]]:
        """Reprocessing yields from SeAT's SDE copy for all ore types whose name ends in
        one of `base_names` (incl. variants): type id -> (portion size, [(material, qty)])."""
        names = list(base_names)
        sql = ("SELECT m.typeID AS tid, m.materialTypeID AS mat, m.quantity AS qty, "
               "t.portionSize AS psize FROM invTypeMaterials m "
               "JOIN invTypes t ON t.typeID = m.typeID WHERE "
               + " OR ".join(["t.typeName LIKE %s"] * len(names)))
        rows = await asyncio.to_thread(self._select, sql, [f"%{n}" for n in names])
        out: dict[int, tuple[int, list[tuple[int, int]]]] = {}
        for r in rows:
            portion, mats = out.setdefault(int(r["tid"]), (int(r["psize"] or 1), []))
            mats.append((int(r["mat"]), int(r["qty"])))
        return out

    async def structure_info(self, structure_ids: list[int]) -> dict[int, dict]:
        """Name / type / system of structures SeAT knows (universe_structures). Best effort."""
        if not structure_ids:
            return {}
        sql = (f"SELECT * FROM universe_structures WHERE structure_id IN "
               f"({','.join(['%s'] * len(structure_ids))})")
        try:
            rows = await asyncio.to_thread(self._select, sql, list(structure_ids))
        except Exception as e:
            log.info("universe_structures not readable (%s)", e)
            return {}
        return {int(r["structure_id"]): r for r in rows}

    # ------------------------------------------------------------ Christmas event

    async def _rows(self, sql: str, args: list) -> list[dict]:
        rows = await asyncio.to_thread(self._select, sql, args)
        return [{k: _utc(v) for k, v in r.items()} for r in rows]

    async def event_players(self) -> list[dict]:
        """One row per SeAT-registered character with its account, main, corp and SP."""
        return await self._rows(
            "SELECT rt.user_id, rt.character_id, u.main_character_id, "
            "ma.corporation_id AS main_corporation_id, mi.name AS main_name, s.total_sp "
            "FROM refresh_tokens rt JOIN users u ON u.id = rt.user_id "
            "LEFT JOIN character_affiliations ma ON ma.character_id = u.main_character_id "
            "LEFT JOIN character_infos mi ON mi.character_id = u.main_character_id "
            "LEFT JOIN character_info_skills s ON s.character_id = rt.character_id "
            "WHERE rt.deleted_at IS NULL", [])

    async def event_mining(self, char_ids, window) -> list[dict]:
        if not char_ids:
            return []
        return await self._rows(
            "SELECT m.character_id, m.date, t.groupID AS group_id, g.categoryID AS category_id "
            "FROM character_minings m JOIN invTypes t ON t.typeID = m.type_id "
            "JOIN invGroups g ON g.groupID = t.groupID "
            f"WHERE m.character_id IN ({_ph(len(char_ids))}) AND m.date BETWEEN %s AND %s",
            [*char_ids, window.start.date().isoformat(), window.end.date().isoformat()])

    async def event_pve(self, char_ids, window) -> list[dict]:
        if not char_ids:
            return []
        from .event import PVE_REF_TYPES
        return await self._rows(
            "SELECT character_id, date, ref_type, reason FROM character_wallet_journals "
            f"WHERE character_id IN ({_ph(len(char_ids))}) AND ref_type IN ({_ph(len(PVE_REF_TYPES))}) "
            "AND date >= %s AND date < %s",
            [*char_ids, *PVE_REF_TYPES, _sqlts(window.start), _sqlts(window.end)])

    async def event_pvp(self, char_ids, window) -> dict:
        if not char_ids:
            return {"attackers": [], "victims": []}
        attackers = await self._rows(
            "SELECT a.killmail_id, a.character_id, a.final_blow, d.killmail_time "
            "FROM killmail_attackers a JOIN killmail_details d ON d.killmail_id = a.killmail_id "
            f"WHERE a.character_id IN ({_ph(len(char_ids))}) "
            "AND d.killmail_time >= %s AND d.killmail_time < %s",
            [*char_ids, _sqlts(window.start), _sqlts(window.end)])
        kms = sorted({int(a["killmail_id"]) for a in attackers})
        victims = await self._rows(
            "SELECT killmail_id, character_id, corporation_id FROM killmail_victims "
            f"WHERE killmail_id IN ({_ph(len(kms))})", kms) if kms else []
        return {"attackers": attackers, "victims": victims}

    async def event_industry(self, char_ids, window) -> list[dict]:
        if not char_ids:
            return []
        part = ("SELECT job_id, installer_id, status, end_date, duration FROM {t} "
                f"WHERE installer_id IN ({_ph(len(char_ids))}) AND (status IN ('ready', 'delivered') "
                "OR (status = 'active' AND end_date <= UTC_TIMESTAMP())) "
                "AND end_date >= %s AND end_date < %s")
        args = [*char_ids, _sqlts(window.start), _sqlts(window.end)]
        return await self._rows(part.format(t="character_industry_jobs") + " UNION ALL "
                                + part.format(t="corporation_industry_jobs"), args + args)

    async def event_orders(self, char_ids, station: int) -> list[dict]:
        """Sell orders of these characters at the station (window/type filters are applied
        by the scoring)."""
        if not char_ids:
            return []
        return await self._rows(
            "SELECT character_id, order_id, type_id, location_id, is_buy_order, price, "
            "volume_total, volume_remain, issued, state, duration, is_corporation "
            "FROM character_orders "
            f"WHERE character_id IN ({_ph(len(char_ids))}) AND location_id = %s "
            "AND (is_buy_order = 0 OR is_buy_order IS NULL)", [*char_ids, station])

    async def event_self_sales(self, char_ids, station: int, window, corp_id: int) -> list[dict]:
        """Purchases at the station by registered characters from a registered character
        or from the corp (corp orders), seen from the buyer: character_id = buyer,
        client_id = seller."""
        if not char_ids:
            return []
        ph = _ph(len(char_ids))
        return await self._rows(
            "SELECT character_id, client_id, type_id, quantity FROM character_wallet_transactions "
            f"WHERE character_id IN ({ph}) AND (client_id IN ({ph}) OR client_id = %s) "
            "AND is_buy = 1 AND location_id = %s AND date >= %s AND date < %s",
            [*char_ids, *char_ids, corp_id, station, _sqlts(window.start), _sqlts(window.end)])

    async def type_info(self, type_ids) -> dict[int, tuple[int, int, int | None]]:
        """type id -> (category id, group id, meta group id or None) from SeAT's SDE copy."""
        ids = sorted(set(type_ids))
        if not ids:
            return {}
        base = ("SELECT t.typeID AS tid, g.categoryID AS cat, t.groupID AS grp{meta} "
                "FROM invTypes t JOIN invGroups g ON g.groupID = t.groupID{join} "
                f"WHERE t.typeID IN ({_ph(len(ids))})")
        try:
            rows = await self._rows(base.format(
                meta=", m.metaGroupID AS meta",
                join=" LEFT JOIN invMetaTypes m ON m.typeID = t.typeID"), ids)
        except Exception as e:
            log.info("invMetaTypes not readable, all cruisers count as T1 (%s)", e)
            rows = await self._rows(base.format(meta="", join=""), ids)
        return {int(r["tid"]): (int(r["cat"]), int(r["grp"]),
                                int(r["meta"]) if r.get("meta") is not None else None)
                for r in rows}

    async def keepstars(self, query: str) -> list[tuple[int, str]]:
        """Structures SeAT knows for the station picker: Keepstars, or names matching."""
        rows = await self._rows(*keepstar_query(query))
        return [(int(r["structure_id"]),
                 f"{r['name'] or 'unnamed'} · {r['orders']} orders · {r['structure_id']}")
                for r in rows]


class EsiClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session

    async def killmail(self, killmail_id: int, killmail_hash: str) -> dict:
        async with self.s.get(f"{ESI_BASE}/killmails/{killmail_id}/{killmail_hash}/",
                              headers={"User-Agent": USER_AGENT}) as r:
            r.raise_for_status()
            return await r.json()

    async def jita_prices(self, type_ids) -> dict[int, float]:
        """Jita sell prices (5th percentile) from Fuzzwork's public market aggregates."""
        ids = sorted(set(type_ids))
        out: dict[int, float] = {}
        for i in range(0, len(ids), 200):
            chunk = ",".join(str(t) for t in ids[i:i + 200])
            async with self.s.get(FUZZWORK, params={"region": JITA_REGION, "types": chunk},
                                  headers={"User-Agent": USER_AGENT}) as r:
                r.raise_for_status()
                out.update(parse_fuzzwork(await r.json(content_type=None)))
        return out

    async def type_ids(self, names: list[str]) -> dict[str, int]:
        """Resolve item names (e.g. 'Sylvite') to type ids. Keys are lower-cased names."""
        async with self.s.post(f"{ESI_BASE}/universe/ids/", json=names,
                               headers={"User-Agent": USER_AGENT}) as r:
            r.raise_for_status()
            data = await r.json()
        return {row["name"].lower(): int(row["id"]) for row in data.get("inventory_types") or []}

    async def prices(self) -> dict[int, float]:
        """Public ESI market prices: type id -> average price (adjusted as fallback)."""
        async with self.s.get(f"{ESI_BASE}/markets/prices/", headers={"User-Agent": USER_AGENT}) as r:
            r.raise_for_status()
            data = await r.json()
        return {int(p["type_id"]): float(p.get("average_price") or p.get("adjusted_price") or 0)
                for p in data if p.get("average_price") or p.get("adjusted_price")}

    async def _moon_name(self, moon_id: int) -> dict[int, str]:
        async with self.s.get(f"{ESI_BASE}/universe/moons/{moon_id}/",
                              headers={"User-Agent": USER_AGENT}) as r:
            if r.status != 200:
                return {}
            return {moon_id: (await r.json())["name"]}

    async def names(self, ids: list[int]) -> dict[int, str]:
        """Resolve moon / type / system ids via the public /universe/names/ endpoint."""
        result: dict[int, str] = {}
        ids = sorted(set(i for i in ids if i))
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            async with self.s.post(f"{ESI_BASE}/universe/names/", json=chunk,
                                   headers={"User-Agent": USER_AGENT}) as r:
                if r.status == 404:  # moons (or one bad id) fail the whole batch -> one by one
                    if len(chunk) > 1:
                        for one in chunk:
                            result.update(await self.names([one]))
                    else:
                        result.update(await self._moon_name(chunk[0]))
                    continue
                r.raise_for_status()
                for row in await r.json():
                    result[int(row["id"])] = row["name"]
        return result


class ZkillClient:
    """zKillboard's public API: ids and hashes of a corp's kills. Requests are spaced
    about a second apart, as zKillboard asks."""

    def __init__(self, session: aiohttp.ClientSession):
        self.s = session

    async def kill_refs(self, corp_id: int, window) -> list[tuple[int, str, dict | None]]:
        out: list[tuple[int, str, dict | None]] = []
        y, m = window.start.year, window.start.month
        while (y, m) <= (window.end.year, window.end.month):
            for page in range(1, 21):
                url = f"{ZKILL}/kills/corporationID/{corp_id}/year/{y}/month/{m}/page/{page}/"
                async with self.s.get(url, headers={"User-Agent": USER_AGENT + " (corp Discord bot)",
                                                    "Accept-Encoding": "gzip"}) as r:
                    r.raise_for_status()
                    refs = parse_zkill_refs(await r.json(content_type=None))
                await asyncio.sleep(1.1)
                out += refs
                if not refs:
                    break
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out
