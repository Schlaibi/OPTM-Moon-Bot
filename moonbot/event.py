"""Christmas event: scoring of SeAT rows into per-category standings. No I/O here."""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Callable
from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    def contains(self, dt: datetime) -> bool:
        return self.start <= dt < self.end

    def contains_date(self, d: date) -> bool:
        return self.start.date() <= d <= self.end.date()


DEFAULT_WINDOW = Window(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 24, 11, tzinfo=UTC))


@dataclass
class Score:
    player_id: int
    points: float
    tiebreak: float


@dataclass
class Standing:
    player_id: int
    name: str
    points: float
    tiebreak: float
    rank: int
    newbro: bool


def rank(scores: list[Score], names: dict[int, str], newbros: set[int]) -> list[Standing]:
    """Sort by points, then tiebreak (both descending), then name. Equal points and
    tiebreak share a rank (1, 2, 2, 4). Players without points are left out."""
    name = lambda pid: names.get(pid) or f"Player {pid}"  # noqa: E731
    ordered = sorted((s for s in scores if s.points > 0),
                     key=lambda s: (-s.points, -s.tiebreak, name(s.player_id).lower()))
    out: list[Standing] = []
    for i, s in enumerate(ordered):
        prev = out[-1] if out else None
        r = prev.rank if prev and (prev.points, prev.tiebreak) == (s.points, s.tiebreak) else i + 1
        out.append(Standing(s.player_id, name(s.player_id), s.points, s.tiebreak, r,
                            s.player_id in newbros))
    return out


def should_refresh(last: datetime | None, now: datetime) -> bool:
    """Refresh once a day just after downtime (11:30 EVE), and on the first run."""
    if last is None:
        return True
    today_1130 = now.replace(hour=11, minute=30, second=0, microsecond=0)
    return last < today_1130 <= now


NEWBRO_SP = 20_000_000


@dataclass
class Players:
    char_to_player: dict[int, int]  # character id -> SeAT user id
    names: dict[int, str]           # SeAT user id -> main's name
    registered_ids: set[int]        # every character registered in SeAT (any corp)
    newbros: set[int]               # players whose characters are all under 20M SP


def build_players(rows: list[dict], corp_id: int) -> Players:
    """Rows: user_id, character_id, main_character_id, main_corporation_id, main_name,
    total_sp (one row per character with a live SeAT token; main_* describe the account's
    main, even if the main's own token is gone). A player counts only if its main is in
    `corp_id`."""
    registered = {int(r["character_id"]) for r in rows}
    by_user: dict[int, list[dict]] = {}
    for r in rows:
        by_user.setdefault(int(r["user_id"]), []).append(r)
    c2p: dict[int, int] = {}
    names: dict[int, str] = {}
    newbros: set[int] = set()
    for uid, chars in by_user.items():
        main = chars[0]
        if main["main_character_id"] is None or main["main_corporation_id"] is None                 or int(main["main_corporation_id"]) != corp_id:
            continue
        for c in chars:
            c2p[int(c["character_id"])] = uid
        if main["main_name"]:
            names[uid] = main["main_name"]
        if all(c["total_sp"] is not None and int(c["total_sp"]) < NEWBRO_SP for c in chars):
            newbros.add(uid)
    return Players(c2p, names, registered, newbros)


# ---------------------------------------------------------------- category scoring

MOON_ORE_GROUPS = {1884, 1920, 1921, 1922, 1923}
ICE_GROUPS = {465}
GAS_GROUPS = {711}
ASTEROID_CATEGORY = 25
PVE_REF_TYPES = ("bounty_prizes", "ess_escrow_transfer", "agent_mission_reward")


def mining_kind(group_id: int, category_id: int) -> str | None:
    if group_id in MOON_ORE_GROUPS:
        return "moon"
    if group_id in ICE_GROUPS:
        return "ice"
    if group_id in GAS_GROUPS:
        return "gas"
    if category_id == ASTEROID_CATEGORY:
        return "ore"
    return None


def score_mining(data: list[dict], players: Players, window: Window, corp_id: int) -> list[Score]:
    """1 point per day mined + 1 per extra kind (ore, moon ore, ice, gas) that day.
    Tiebreak: days mined."""
    kinds: dict[int, dict[date, set[str]]] = {}
    for r in data:
        pid = players.char_to_player.get(int(r["character_id"]))
        d = r["date"].date() if isinstance(r["date"], datetime) else r["date"]
        kind = mining_kind(int(r["group_id"] or 0), int(r["category_id"] or 0))
        if pid is None or kind is None or not window.contains_date(d):
            continue
        kinds.setdefault(pid, {}).setdefault(d, set()).add(kind)
    return [Score(pid, sum(len(k) for k in days.values()), len(days)) for pid, days in kinds.items()]


def rats_in_reason(reason: str | None) -> int:
    """Rats in a bounty journal reason ("typeID: count,typeID: count"); 1 if unreadable."""
    total = 0
    for part in (reason or "").split(","):
        _, sep, count = part.partition(":")
        try:
            total += int(count.strip()) if sep else 0
        except ValueError:
            return 1
    return total or 1


def score_pve(data: list[dict], players: Players, window: Window, corp_id: int) -> list[Score]:
    """1 point per day with a bounty / ESS / mission payout. Tiebreak: rats per active day."""
    days: dict[int, set[date]] = {}
    rats: dict[int, int] = {}
    for r in data:
        pid = players.char_to_player.get(int(r["character_id"]))
        if pid is None or r["ref_type"] not in PVE_REF_TYPES or not window.contains(r["date"]):
            continue
        days.setdefault(pid, set()).add(r["date"].date())
        if r["ref_type"] == "bounty_prizes":
            rats[pid] = rats.get(pid, 0) + rats_in_reason(r["reason"])
    return [Score(pid, len(d), round(rats.get(pid, 0) / len(d), 1)) for pid, d in days.items()]


def score_pvp(data: dict, players: Players, window: Window, corp_id: int) -> list[Score]:
    """1 point per killmail a player is on, +1 for the final blow; once per player.
    Kills on OPTM or on any SeAT-registered character don't count. Tiebreak: final blows."""
    excluded = set()
    for v in data.get("victims") or []:
        if (v["corporation_id"] is not None and int(v["corporation_id"]) == corp_id) or \
                (v["character_id"] is not None and int(v["character_id"]) in players.registered_ids):
            excluded.add(int(v["killmail_id"]))
    on_kill: dict[tuple[int, int], bool] = {}  # (player, killmail) -> final blow
    for a in data.get("attackers") or []:
        pid = players.char_to_player.get(int(a["character_id"] or 0))
        km = int(a["killmail_id"])
        if pid is None or km in excluded or not window.contains(a["killmail_time"]):
            continue
        on_kill[(pid, km)] = on_kill.get((pid, km), False) or bool(a["final_blow"])
    points: dict[int, list[int]] = {}
    for (pid, _), fb in on_kill.items():
        p = points.setdefault(pid, [0, 0])
        p[0] += 1 + int(fb)
        p[1] += int(fb)
    return [Score(pid, p[0], p[1]) for pid, p in points.items()]


# ESI keeps finished jobs "active" until delivered; SeatDb only returns active jobs whose
# end_date has passed.
INDUSTRY_DONE = ("active", "ready", "delivered")


def score_industry(data: list[dict], players: Players, window: Window, corp_id: int) -> list[Score]:
    """1 point per completed job (½ if shorter than 1 hour), credited to the installer.
    Jobs from the character and the corp table are deduplicated. Tiebreak: job count."""
    seen: set[int] = set()
    points: dict[int, list[float]] = {}
    for r in data:
        job = int(r["job_id"])
        pid = players.char_to_player.get(int(r["installer_id"]))
        if job in seen or pid is None or r["status"] not in INDUSTRY_DONE \
                or r["end_date"] is None or not window.contains(r["end_date"]):
            continue
        seen.add(job)
        p = points.setdefault(pid, [0.0, 0])
        p[0] += 0.5 if int(r["duration"] or 0) < 3600 else 1
        p[1] += 1
    return [Score(pid, p[0], p[1]) for pid, p in points.items()]


# ---------------------------------------------------------------- categories, medals, raffle

@dataclass(frozen=True)
class Category:
    key: str
    title: str
    emoji: str
    unit: str
    fetch: str  # SeatDb method name
    score: Callable[..., list[Score]]


CATEGORIES: list[Category] = [
    Category("mining", "Mining", "⛏️", "pts", "event_mining", score_mining),
    Category("pve", "PvE", "👾", "days", "event_pve", score_pve),
    Category("pvp", "PvP", "⚔️", "pts", "event_pvp", score_pvp),
    Category("industry", "Industry", "🏭", "jobs", "event_industry", score_industry),
]

MEDALS = {1: "Gold", 2: "Silver", 3: "Bronze"}
RAFFLE_TOP = 10
NEWBRO_EXTRA = 3


@dataclass(frozen=True)
class Ticket:
    player_id: int
    category: str


def medal_winners(standings: dict[str, list[Standing]]) -> dict[str, list[tuple[str, Standing]]]:
    return {cat: [(MEDALS[s.rank], s) for s in rows if s.rank in MEDALS]
            for cat, rows in standings.items()}


def raffle_tickets(standings: dict[str, list[Standing]], newbro_tickets: bool) -> list[Ticket]:
    """One ticket per category placement: rank <= 10 (ties at 10th all get in), plus
    optionally the best 3 newbros outside the top 10."""
    out: list[Ticket] = []
    for cat, rows in standings.items():
        out += [Ticket(s.player_id, cat) for s in rows if s.rank <= RAFFLE_TOP]
        if newbro_tickets:
            extra = [s for s in rows if s.rank > RAFFLE_TOP and s.newbro][:NEWBRO_EXTRA]
            out += [Ticket(s.player_id, cat) for s in extra]
    return out


def ticket_text(tickets: list[Ticket], names: dict[int, str]) -> str:
    return "\n".join(sorted(f"{t.category} · {names.get(t.player_id, f'Player {t.player_id}')}"
                            for t in tickets))


def draw(tickets: list[Ticket], prizes: list[str], seed: str,
         names: dict[int, str]) -> list[tuple[str, int | None]]:
    """Draw prizes in order, one prize per player. Reproducible from the posted seed and
    ticket list: the RNG is seeded with sha256(seed + ticket list)."""
    rng = random.Random(hashlib.sha256((seed + "\n" + ticket_text(tickets, names)).encode()).hexdigest())
    pool = sorted(tickets, key=lambda t: (t.category, names.get(t.player_id, ""), t.player_id))
    result: list[tuple[str, int | None]] = []
    for prize in prizes:
        if not pool:
            result.append((prize, None))
            continue
        winner = rng.choice(pool).player_id
        result.append((prize, winner))
        pool = [t for t in pool if t.player_id != winner]
    return result


# ---------------------------------------------------------------- market (phase 3)

SMALL_HULL_GROUPS = {25, 324, 420, 541, 830, 831, 834, 893, 1022, 1283, 1305, 1527, 1534}
T1_CRUISER_GROUPS = {26, 419, 1201}
SPECIAL_META_GROUPS = {2, 3, 4}  # Tech II, Storyline, Faction
CAT_SHIP, CAT_MODULE, CAT_CHARGE, CAT_DRONE = 6, 7, 8, 18


def item_weight(category_id: int, group_id: int, meta_group_id: int | None) -> float:
    """Points per unit sold/listed: module 1, drone 0.5, ammo 1 per 1,000, hulls 3/5/8."""
    if category_id == CAT_SHIP:
        if group_id in SMALL_HULL_GROUPS:
            return 3
        if group_id in T1_CRUISER_GROUPS and meta_group_id not in SPECIAL_META_GROUPS:
            return 5
        return 8
    return {CAT_DRONE: 0.5, CAT_CHARGE: 0.001}.get(category_id, 1)


def price_cap(jita: float) -> float:
    """Highest price that still counts: Jita sell + 50%, or + 250k ISK for cheap items."""
    return max(jita * 1.5, jita + 250_000)


def order_units(o: dict, now: datetime) -> tuple[int, int]:
    """(units that count, units sold) for one order. Still up or sold out: everything
    listed; cancelled or expired with a rest: only the sold part. An order SeAT still
    shows as active but whose duration has run out counts as expired."""
    total, remain = int(o["volume_total"]), int(o["volume_remain"])
    sold = total - remain
    still_up = o["state"] == "active" and \
        o["issued"] + timedelta(days=int(o.get("duration") or 90)) > now
    if still_up or remain == 0:
        return total, sold
    return sold, sold


def _sell_at(o: dict, station: int) -> bool:
    return not o["is_buy_order"] and int(o["location_id"]) == station


def newly_approved(orders: list[dict], jita: dict[int, float], doctrine: set[int],
                   station: int) -> dict[int, float]:
    """Orders whose current price is within today's cap: order id -> price. Stored, so a
    later Jita drop can't take the points away while the price stays the same."""
    return {int(o["order_id"]): float(o["price"]) for o in orders
            if _sell_at(o, station) and int(o["type_id"]) in doctrine
            and int(o["type_id"]) in jita and float(o["price"]) <= price_cap(jita[int(o["type_id"])])}


def score_market(data: dict, players: Players, window: Window, corp_id: int) -> list[Score]:
    """Doctrine sell orders at the staging station, placed in the event, priced at most
    price_cap(Jita). Sales to the player's own alts are deducted. Tiebreak: units sold."""
    doctrine, station, jita = data["doctrine"], data["station"], data["jita"]
    approved = data.get("approved") or {}
    now = data.get("now") or window.end
    per: dict[tuple[int, int], list[int]] = {}  # (player, type) -> [units, sold]
    corp_types: set[tuple[int, int]] = set()    # (player, type) with a counted corp order
    for o in data["orders"]:
        pid = players.char_to_player.get(int(o["character_id"]))
        tid = int(o["type_id"])
        if (pid is None or not _sell_at(o, station) or tid not in doctrine
                or not window.contains(o["issued"])):
            continue
        price = float(o["price"])
        if tid in jita and price > price_cap(jita[tid]) \
                and approved.get(int(o["order_id"])) != price:
            continue
        units, sold = order_units(o, now)
        acc = per.setdefault((pid, tid), [0, 0])
        acc[0] += units
        acc[1] += sold
        if o.get("is_corporation"):
            corp_types.add((pid, tid))
    # Own-alt buys, seen from the buyer: character_id = buyer, client_id = seller (a
    # character, or the corp for corp orders).
    for s in data["self_sales"]:
        buyer = players.char_to_player.get(int(s["character_id"]))
        client = int(s["client_id"] or 0)
        key = (buyer, int(s["type_id"]))
        if buyer is None or key not in per:
            continue
        own = players.char_to_player.get(client) == buyer if client != corp_id else key in corp_types
        if own:
            per[key] = [max(0, v - int(s["quantity"])) for v in per[key]]
    totals: dict[int, list[float]] = {}
    for (pid, tid), (units, sold) in per.items():
        t = totals.setdefault(pid, [0.0, 0])
        t[0] += units * item_weight(*data["types"].get(tid, (CAT_MODULE, 0, None)))
        t[1] += sold
    return [Score(pid, round(p, 3), s) for pid, (p, s) in totals.items()]


def merge_prices(jita: dict[int, float], esi: dict[int, float], type_ids) -> dict[int, float]:
    """Jita sell price per type, ESI average price where Jita has none."""
    out = {}
    for t in type_ids:
        price = jita.get(t) or esi.get(t)
        if price:
            out[t] = price
    return out


CATEGORIES.append(Category("market", "Market", "💰", "pts", "event_market", score_market))


# ---------------------------------------------------------------- PvP from zKillboard

def zkill_rows(killmails: list[dict]) -> dict:
    """ESI killmails -> the same attacker/victim rows SeAT gives (NPC attackers dropped)."""
    attackers, victims = [], []
    for km in killmails:
        kid = int(km["killmail_id"])
        when = datetime.fromisoformat(km["killmail_time"].replace("Z", "+00:00"))
        v = km.get("victim") or {}
        victims.append(dict(killmail_id=kid, character_id=v.get("character_id"),
                            corporation_id=v.get("corporation_id")))
        for a in km.get("attackers") or []:
            if a.get("character_id"):
                attackers.append(dict(killmail_id=kid, character_id=a["character_id"],
                                      final_blow=bool(a.get("final_blow")), killmail_time=when))
    return {"attackers": attackers, "victims": victims}


def merge_pvp(seat: dict, extra: dict) -> dict:
    """SeAT rows plus rows of killmails SeAT doesn't have (SeAT only gets a killmail when
    one of our pilots landed the final blow; zKillboard has every kill with OPTM on it)."""
    known = {int(r["killmail_id"]) for r in seat["attackers"]} | \
        {int(r["killmail_id"]) for r in seat["victims"]}
    new = lambda rows: [r for r in rows if int(r["killmail_id"]) not in known]  # noqa: E731
    return {"attackers": list(seat["attackers"]) + new(extra["attackers"]),
            "victims": list(seat["victims"]) + new(extra["victims"])}
