"""Discord bot: standing moon status posts + pop announcements."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from . import logic as L
from .clients import EsiClient, SeatClient, SeatDb, ZkillClient
from .event_bot import EventManager, build_event_commands
from .messages import build_pop
from .store import Store

log = logging.getLogger("moonbot")


def env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"Missing environment variable {name}")
    return v or ""


DISCORD_TOKEN = env("DISCORD_TOKEN", required=True)
SEAT_URL = env("SEAT_URL", required=True)
SEAT_TOKEN = env("SEAT_TOKEN", required=True)
CORP_ID = int(env("CORP_ID", required=True))
NOTIFY_CHAR_IDS = [int(x) for x in env("NOTIFY_CHAR_IDS", required=True).split(",") if x.strip()]
TAX_COLLECTOR = env("TAX_COLLECTOR", "The tax collector")
# Corps we rent moons from. Their Athanors are only shown once added with /moons add.
RENTED_CORP_IDS = [int(x) for x in env("RENTED_CORP_IDS", "").split(",") if x.strip()]
GUILD_ID = int(env("GUILD_ID", "0") or 0)
DB_PATH = env("DB_PATH", "/data/moonbot.db")
STATUS_INTERVAL_MIN = int(env("STATUS_INTERVAL_MIN", "60"))
NOTIF_INTERVAL_MIN = int(env("NOTIF_INTERVAL_MIN", "10"))
PING_MAX_AGE_H = int(env("PING_MAX_AGE_H", "6"))  # never ping for pops older than this

# Optional: read notifications straight from SeAT's MariaDB (keeps the ore type ids)
SEAT_DB_HOST = env("SEAT_DB_HOST", "")
SEAT_DB_PORT = int(env("SEAT_DB_PORT", "3306"))
SEAT_DB_NAME = env("SEAT_DB_NAME", "seat")
SEAT_DB_USER = env("SEAT_DB_USER", "seat")
SEAT_DB_PASSWORD = env("SEAT_DB_PASSWORD", "")

K_STATUS_CH, K_PING_CH, K_PING_ROLE, K_FUEL_WARN = "status_channel", "ping_channel", "ping_role", "fuel_warn_days"
K_ALERT_CH = "alert_channel"  # optional; fuel / idle-drill alerts, falls back to the ping channel


def pop_total(pairs, prices) -> str:
    total = L.fmt_volume(sum(v for _, v in pairs))
    value = L.total_value(pairs, prices)
    return f"{total} · ~{L.fmt_isk(value)}" if value else total


class MoonBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.store = Store(DB_PATH)
        self.lock = asyncio.Lock()
        self.http_session: aiohttp.ClientSession | None = None
        self.seat: SeatClient | None = None
        self.esi: EsiClient | None = None
        self.known_moons: dict[int, tuple[str, L.MoonState]] = {}  # shown moons, for autocomplete
        self.tracked_ids: set[int] | None = None  # own + watched Athanors; only these get pinged
        self.candidates: dict[int, tuple[int | None, str]] = {}  # rentable, not yet watched
        self.extractions: dict[int, list[L.Extraction]] = {}  # from SeAT DB, per structure
        self.prices: dict[int, float] = {}  # ESI average prices, refreshed every few hours
        self.prices_at: datetime | None = None
        self.last_structures: list[L.StructureInfo] = []  # for alert checks between refreshes
        self.tree.add_command(build_commands(self))
        self.event = EventManager(self, None, self.store, CORP_ID)
        self.tree.add_command(build_event_commands(self.event))

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        self.seat = SeatClient(self.http_session, SEAT_URL, SEAT_TOKEN)
        self.esi = EsiClient(self.http_session)
        self.zkill = ZkillClient(self.http_session)
        self.seatdb = SeatDb(SEAT_DB_HOST, SEAT_DB_PORT, SEAT_DB_NAME, SEAT_DB_USER,
                             SEAT_DB_PASSWORD) if SEAT_DB_HOST else None
        log.info("Notification source: %s", f"SeAT DB @ {SEAT_DB_HOST}" if self.seatdb else "SeAT API")
        self.event.seatdb = self.seatdb
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        self.notif_loop.change_interval(minutes=NOTIF_INTERVAL_MIN)
        self.status_loop.change_interval(minutes=STATUS_INTERVAL_MIN)
        self.notif_loop.start()
        self.status_loop.start()
        self.event_loop.start()

    async def close(self):
        if self.http_session:
            await self.http_session.close()
        await super().close()

    # ------------------------------------------------------------------ helpers

    def warn_days(self) -> int:
        return int(self.store.get(K_FUEL_WARN, "7"))

    def channel(self, key: str) -> discord.abc.Messageable | None:
        cid = self.store.get(key)
        return self.get_channel(int(cid)) if cid else None

    async def resolve_names(self, ids) -> dict[int, str]:
        ids = {int(i) for i in ids if i}
        known = self.store.names(ids)
        missing = [i for i in ids if i not in known]
        if missing:
            try:
                fresh = await self.esi.names(missing)
                self.store.save_names(fresh)
                known.update(fresh)
            except Exception:
                log.exception("ESI name lookup failed")
        return known

    async def get_prices(self) -> dict[int, float]:
        now = datetime.now(timezone.utc)
        if self.prices_at is None or now - self.prices_at > timedelta(hours=6):
            try:
                market = await self.esi.prices()
                yields = {}
                if self.seatdb:
                    try:
                        yields = await self.seatdb.refine_yields(L.MOON_ORE_CLASS)
                    except Exception as e:
                        log.info("No refine yields from SeAT DB, using raw ore prices (%s)", e)
                self.prices = L.ore_unit_prices(market, yields)
                log.info("Prices loaded: %d market types, %d ore types valued by refine yield",
                         len(market), len(yields))
            except Exception:
                log.exception("ESI price lookup failed")
            self.prices_at = now  # also after a failure: retry in 6h, not every loop
        return self.prices

    def events(self, structure_id: int) -> list[L.MoonEvent]:
        """Stored notification events plus extraction-table entries without a notification."""
        return L.merge_extractions(self.store.events_for(structure_id),
                                   self.extractions.get(structure_id, []))

    # ------------------------------------------------------------------ notifications

    async def poll_notifications(self) -> int:
        """Fetch moon notifications, store new events, announce fresh pops. Returns #new events."""
        first_run = self.store.event_count() == 0
        # The character list is part of the key: adding a character (e.g. a renter)
        # triggers one full import, so its older ExtractionStarted events arrive too.
        chars = ",".join(sorted(str(c) for c in NOTIFY_CHAR_IDS))
        source = f"{'db' if self.seatdb else 'api'}:{chars}"
        # Read the whole history on first run, after switching source (to pick up
        # ore type ids for stored events) or characters; afterwards only the last few days.
        full = first_run or self.store.get("events_source") != source
        since = None if full else datetime.now(timezone.utc) - timedelta(days=3)

        rows: list[dict] = []
        if self.seatdb:
            rows = await self.seatdb.moon_notifications(NOTIFY_CHAR_IDS, since)
        else:
            for cid in NOTIFY_CHAR_IDS:
                try:
                    rows += await self.seat.moon_notifications(cid, since)
                except Exception:
                    log.exception("Fetching notifications for %s failed", cid)
        events: dict[str, L.MoonEvent] = {}
        for n in rows:
            ev = L.parse_notification(n)
            if ev:
                events[ev.key] = ev

        if self.tracked_ids is None:
            await self.load_structures()
        now = datetime.now(timezone.utc)
        changed = 0
        for ev in sorted(events.values(), key=lambda e: e.timestamp):
            # Events of every structure are stored (so a moon added later has history),
            # but only our own and watched (rented) Athanors get pinged.
            is_pop = ev.type in L.POP_EVENT_TYPES and ev.structure_id in self.tracked_ids
            fresh = now - ev.timestamp < timedelta(hours=PING_MAX_AGE_H)
            should_announce = is_pop and fresh and not first_run
            result = self.store.add_event(ev, announced=not should_announce)
            if result != "same":
                changed += 1
            if result == "new" and should_announce and await self.announce_pop(ev):
                self.store.mark_announced(ev.key)
        self.store.set("events_source", source)
        if full:
            log.info("Full import (%s, %d chars): %d moon events",
                     source.split(":")[0], len(NOTIFY_CHAR_IDS), len(events))
        return changed

    async def announce_current_pop(self, structure_id: int) -> str | None:
        """Manually (re-)announce the open belt of one Athanor. Returns an error text or None."""
        events = self.events(structure_id)
        st = L.compute_state(events, datetime.now(timezone.utc))
        if st.phase != L.PHASE_FRACTURED or not events:
            return "This moon has no open belt right now."
        named = [e for e in events if e.structure_name]
        last = max(named, key=lambda e: e.timestamp) if named else events[-1]
        name = last.structure_name or self.known_moons.get(structure_id, (None,))[0]
        ev = L.MoonEvent(L.EV_AUTO_FRACTURE, st.fractured, structure_id, moon_id=st.moon_id,
                         solar_system_id=last.solar_system_id, structure_name=name,
                         volumes=st.volumes, ore_types=st.ore_types)
        if not await self.announce_pop(ev):
            return "No ping channel configured, run /moons setup first."
        return None

    async def announce_pop(self, ev: L.MoonEvent) -> bool:
        ch = self.channel(K_PING_CH)
        if ch is None:
            log.warning("Pop for %s but no ping channel configured", ev.structure_id)
            return False
        pairs = L.ore_breakdown(ev.volumes, ev.ore_types, self.store.moon_ores(ev.moon_id))
        names = await self.resolve_names([ev.moon_id, ev.solar_system_id, *(t for t, _ in pairs)])
        _, embed = build_pop(
            moon=names.get(ev.moon_id, "A moon"),
            structure=ev.structure_name or str(ev.structure_id),
            system=names.get(ev.solar_system_id, "?"),
            ore_names=[L.ore_label(t, i + 1, names) for i, (t, _) in enumerate(pairs)],
            total=pop_total(pairs, await self.get_prices()) if ev.volumes else None,
            collector=TAX_COLLECTOR,
        )
        role = self.store.get(K_PING_ROLE)
        content = f"<@&{role}>" if role else "@here"
        await ch.send(content=content, embed=discord.Embed.from_dict(embed),
                            allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))
        return True

    # ------------------------------------------------------------------ status posts

    async def load_structures(self) -> list[L.StructureInfo]:
        """Own Athanors plus watched (rented) ones. Also refreshes tracked_ids and the
        /moons add candidates."""
        own = [s for s in (L.parse_structure(r) for r in await self.seat.structures(CORP_ID)) if s]
        own_ids = {s.structure_id for s in own}

        # Rented corps: SeAT only has their structures if one of our chars there has roles.
        landlord: dict[int, tuple[int, L.StructureInfo]] = {}
        for corp in RENTED_CORP_IDS:
            try:
                for s in (L.parse_structure(r) for r in await self.seat.structures(corp)):
                    if s:
                        landlord[s.structure_id] = (corp, s)
            except Exception as e:
                log.info("No structure data for rented corp %s in SeAT (%s)", corp, e)

        # Extraction times straight from SeAT's DB (own corp and landlords, if SeAT has them)
        by_sid: dict[int, list[L.Extraction]] = {}
        if self.seatdb:
            try:
                since = datetime.now(timezone.utc) - timedelta(days=14)
                for x in await self.seatdb.extractions([CORP_ID, *RENTED_CORP_IDS], since):
                    by_sid.setdefault(x.structure_id, []).append(x)
            except Exception:
                log.exception("Reading extractions from SeAT DB failed")
        self.extractions = by_sid

        watched = self.store.watched()
        seen = self.store.structures_seen()
        # Landlord structures only known from the extraction table: name, type and system
        unknown = [sid for sid, xs in by_sid.items() if xs[0].corp_id != CORP_ID
                   and sid not in landlord and sid not in own_ids]
        info = await self.seatdb.structure_info(unknown) if self.seatdb and unknown else {}
        corp_names = await self.resolve_names({c for c, _ in watched.values() if c} | set(RENTED_CORP_IDS))
        sys_names = await self.resolve_names({e.solar_system_id for e in seen.values()}
                                             | {r.get("solar_system_id") for r in info.values()})
        moon_names = await self.resolve_names({by_sid[sid][0].moon_id for sid in unknown})

        rented: list[L.StructureInfo] = []
        for sid, (corp, name) in watched.items():
            if sid in own_ids:
                continue
            if sid in landlord:
                s = landlord[sid][1]
            else:  # SeAT can't see the structure: build it from notifications / DB
                ev, row = seen.get(sid), info.get(sid, {})
                sys_id = (ev.solar_system_id if ev else None) or row.get("solar_system_id")
                s = L.StructureInfo(sid, (ev.structure_name if ev else None) or row.get("name") or name,
                                    sys_names.get(sys_id, "?"), None, fuel_known=False)
            s.rented_from = corp_names.get(corp, "a landlord") if corp else "a landlord"
            rented.append(s)

        cands: dict[int, tuple[int | None, str]] = {}
        for sid, (corp, s) in landlord.items():
            cands[sid] = (corp, s.name)
        for sid, ev in seen.items():
            if sid not in cands and ev.structure_name:
                corp = by_sid[sid][0].corp_id if sid in by_sid else None
                cands[sid] = (corp or (RENTED_CORP_IDS[0] if len(RENTED_CORP_IDS) == 1 else None),
                              ev.structure_name)
        for sid in unknown:
            row = info.get(sid, {})
            if sid in cands or (row.get("type_id") and int(row["type_id"]) != L.ATHANOR_TYPE_ID):
                continue  # already listed, or a Tatara / Metenox
            x = by_sid[sid][0]
            cands[sid] = (x.corp_id, row.get("name") or moon_names.get(x.moon_id) or str(sid))
        self.candidates = {sid: c for sid, c in cands.items() if sid not in own_ids and sid not in watched}
        self.tracked_ids = own_ids | set(watched)
        return own + rented

    async def refresh_status(self) -> int:
        ch = self.channel(K_STATUS_CH)
        structures = await self.load_structures()
        now = datetime.now(timezone.utc)

        states = {s.structure_id: L.compute_state(self.events(s.structure_id), now)
                  for s in structures}
        configured = {sid: self.store.moon_ores(st.moon_id) for sid, st in states.items()}
        ids = set()
        for sid, st in states.items():
            ids.add(st.moon_id)
            ids.update(st.ore_types)
            ids.update(configured[sid] or [])
        names = await self.resolve_names(ids)
        prices = await self.get_prices()
        self.known_moons = {s.structure_id: (s.name, states[s.structure_id]) for s in structures}
        self.last_structures = list(structures)
        await self.check_alerts(structures, states, names, configured, now)
        if ch is None:  # not set up yet: only refresh the cache for /moons ores
            return len(structures)

        def sort_key(s):
            st = states[s.structure_id]
            return names.get(st.moon_id, s.system) if st.moon_id else s.system
        structures.sort(key=sort_key)

        existing = self.store.status_messages()
        for s in structures:
            embed = discord.Embed.from_dict(
                L.render_status(s, states[s.structure_id], names, now, self.warn_days(),
                                configured[s.structure_id], prices))
            await self.upsert_message(ch, s.structure_id, existing.get(s.structure_id), embed)

        gone = set(existing) - {s.structure_id for s in structures}
        for sid in gone:
            await self.delete_message(*existing[sid])
            self.store.drop_status_message(sid)
        return len(structures)

    # ------------------------------------------------------------------ alerts

    async def check_alerts(self, structures, states, names, configured, now) -> None:
        """Ping once per occurrence: low fuel (all moons) and an idle drill (R32/R64)."""
        for s in structures:
            st = states[s.structure_id]
            conf = configured.get(s.structure_id)
            pairs = (L.ore_breakdown(st.volumes, st.ore_types, conf) if st.volumes
                     else [(t, 0.0) for t in conf or []])
            mclass = L.moon_class(pairs, names)
            moon = names.get(st.moon_id) or s.name
            where = f"**{moon}** ({s.name})"
            landlord = f" Rented from {s.rented_from}, ask them." if s.rented_from else ""

            fuel = L.fuel_alert(s, now)
            if fuel is not None and self.alert(f"fuel:{s.structure_id}", fuel):
                when = (f"runs dry {L.dts(s.fuel_expires, 'R')} ({L.eve_time(s.fuel_expires)})"
                        if s.fuel_expires else "is **out of fuel** (low power)")
                await self.send_alert("⛽ Fuel low!", f"{where} {when}. Someone please refuel!{landlord}")

            idle = L.drill_idle_alert(st, mclass, now)
            if idle is not None and self.alert(f"idle:{s.structure_id}", idle):
                await self.send_alert(
                    f"⚠️ {L.class_tag(mclass)} moon drill is off!",
                    f"{where}: no extraction running since {L.dts(st.idle_since, 'R')} "
                    f"({L.eve_time(st.idle_since)}). Please start the next drill!{landlord}")

    def alert(self, key: str, active: bool) -> bool:
        """Flag handling: True exactly when an alert should go out now."""
        k = f"alert:{key}"
        was = self.store.get(k) == "1"
        if active and not was:
            self.store.set(k, "1")
            return True
        if not active and was:
            self.store.set(k, None)
        return False

    async def send_alert(self, title: str, text: str) -> None:
        ch = self.channel(K_ALERT_CH) or self.channel(K_PING_CH)
        if ch is None:
            log.warning("Alert '%s' but no ping/alert channel configured", title)
            return
        role = self.store.get(K_PING_ROLE)
        await ch.send(content=f"<@&{role}>" if role else "@here",
                      embed=discord.Embed(title=title, description=text, color=0xEF4444),
                      allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))

    async def check_alerts_cached(self) -> None:
        """Alert check between hourly refreshes, without asking SeAT for structures."""
        if not self.last_structures:
            return
        now = datetime.now(timezone.utc)
        states = {s.structure_id: L.compute_state(self.events(s.structure_id), now)
                  for s in self.last_structures}
        configured = {sid: self.store.moon_ores(st.moon_id) for sid, st in states.items()}
        ids = {i for st in states.values() for i in (st.moon_id, *st.ore_types) if i}
        ids |= {t for c in configured.values() for t in c or []}
        await self.check_alerts(self.last_structures, states, self.store.names(ids), configured, now)

    async def upsert_message(self, ch, sid: int, existing: tuple[int, int] | None, embed: discord.Embed):
        if existing:
            cid, mid = existing
            if cid == ch.id:
                try:
                    await ch.get_partial_message(mid).edit(embed=embed)
                    return
                except discord.NotFound:
                    pass
            else:
                await self.delete_message(cid, mid)
        msg = await ch.send(embed=embed)
        self.store.set_status_message(sid, ch.id, msg.id)

    async def delete_message(self, channel_id: int, message_id: int):
        ch = self.get_channel(channel_id)
        if ch is None:
            return
        try:
            await ch.get_partial_message(message_id).delete()
        except discord.HTTPException:
            pass

    async def run_all(self) -> tuple[int, int]:
        async with self.lock:
            new = await self.poll_notifications()
            count = await self.refresh_status()
            return new, count

    # ------------------------------------------------------------------ loops

    @tasks.loop(minutes=10)
    async def notif_loop(self):
        try:
            async with self.lock:
                new = await self.poll_notifications()
                if new:  # a moon changed state -> update its post right away
                    await self.refresh_status()
                else:
                    await self.check_alerts_cached()
        except Exception:
            log.exception("Notification loop failed")

    @tasks.loop(minutes=60)
    async def status_loop(self):
        try:
            async with self.lock:
                await self.refresh_status()
        except Exception:
            log.exception("Status loop failed")

    @tasks.loop(minutes=60)
    async def event_loop(self):
        try:
            async with self.lock:
                await self.event.tick(datetime.now(timezone.utc))
        except Exception:
            log.exception("Event loop failed")

    @notif_loop.before_loop
    @status_loop.before_loop
    @event_loop.before_loop
    async def _wait_ready(self):
        await self.wait_until_ready()


def build_commands(bot: MoonBot) -> app_commands.Group:
    group = app_commands.Group(name="moons", description="Moon tracker",
                               default_permissions=discord.Permissions(manage_guild=True),
                               guild_only=True)

    @group.command(name="setup", description="Choose the status channel and the pop-ping channel")
    @app_commands.describe(status_channel="Channel with one live post per moon",
                           ping_channel="Channel for 'moon popped' announcements",
                           ping_role="Role to ping (leave empty for @here)",
                           alert_channel="Channel for fuel / drill-off alerts (default: ping channel)")
    async def setup(inter: discord.Interaction, status_channel: discord.TextChannel,
                    ping_channel: discord.TextChannel, ping_role: discord.Role | None = None,
                    alert_channel: discord.TextChannel | None = None):
        bot.store.set(K_STATUS_CH, str(status_channel.id))
        bot.store.set(K_PING_CH, str(ping_channel.id))
        bot.store.set(K_PING_ROLE, str(ping_role.id) if ping_role else None)
        bot.store.set(K_ALERT_CH, str(alert_channel.id) if alert_channel else None)
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            new, count = await bot.run_all()
            msg = f"✅ Status → {status_channel.mention}, pings → {ping_channel.mention} " \
                  f"({ping_role.mention if ping_role else '@here'}). {count} Athanors posted."
        except Exception as e:
            log.exception("Setup refresh failed")
            msg = f"⚠️ Saved, but refresh failed: `{e}`"
        await inter.followup.send(msg, ephemeral=True)

    @group.command(name="refresh", description="Pull fresh data from SeAT and update all posts now")
    async def refresh(inter: discord.Interaction):
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            new, count = await bot.run_all()
            await inter.followup.send(f"✅ {count} Athanors updated, {new} new moon events.", ephemeral=True)
        except Exception as e:
            log.exception("Manual refresh failed")
            await inter.followup.send(f"⚠️ Refresh failed: `{e}`", ephemeral=True)

    @group.command(name="fuelwarn", description="Days of fuel below which a moon turns red")
    async def fuelwarn(inter: discord.Interaction, days: app_commands.Range[int, 1, 90]):
        bot.store.set(K_FUEL_WARN, str(days))
        await inter.response.send_message(f"✅ Fuel warning at {days} days (yellow below {days * 2}).",
                                          ephemeral=True)

    @group.command(name="config", description="Show the current configuration")
    async def config(inter: discord.Interaction):
        s, p, r = (bot.store.get(k) for k in (K_STATUS_CH, K_PING_CH, K_PING_ROLE))
        await inter.response.send_message(
            f"**Status channel:** {f'<#{s}>' if s else '—'}\n"
            f"**Ping channel:** {f'<#{p}>' if p else '—'}\n"
            f"**Alert channel:** {f'<#{a}>' if (a := bot.store.get(K_ALERT_CH)) else 'same as ping channel'}"
            " (fuel < 2 days, R32/R64 drill off > 4h)\n"
            f"**Ping:** {f'<@&{r}>' if r else '@here'}\n"
            f"**Fuel warning:** {bot.warn_days()} days\n"
            f"**Corp:** {CORP_ID} · **Notification chars:** {', '.join(map(str, NOTIFY_CHAR_IDS))}\n"
            f"**Intervals:** status {STATUS_INTERVAL_MIN} min, notifications {NOTIF_INTERVAL_MIN} min\n"
            f"**Stored moon events:** {bot.store.event_count()}\n"
            f"**Rented moons (watch list):** "
            + (", ".join(n for _, n in bot.store.watched().values()) or "—"),
            ephemeral=True)

    @group.command(name="add", description="Add a rented Athanor of another corp to the watch list")
    @app_commands.describe(athanor="Athanor seen in SeAT or in the notifications")
    async def add(inter: discord.Interaction, athanor: str):
        await inter.response.defer(ephemeral=True, thinking=True)
        async with bot.lock:
            await bot.load_structures()
            if not athanor.isdigit() or int(athanor) not in bot.candidates:
                await inter.followup.send(
                    "⚠️ Unknown Athanor. It shows up here once SeAT has its structure or one of its "
                    "moon notifications (add the renter char to NOTIFY_CHAR_IDS).", ephemeral=True)
                return
            corp, name = bot.candidates[int(athanor)]
            bot.store.add_watched(int(athanor), corp, name, str(inter.user))
            await bot.refresh_status()
        await inter.followup.send(f"✅ **{name}** is now on the watch list.", ephemeral=True)

    @add.autocomplete("athanor")
    async def add_autocomplete(inter: discord.Interaction, current: str):
        if not bot.candidates:
            try:
                await bot.load_structures()
            except Exception:
                log.exception("Loading candidates failed")
        return [app_commands.Choice(name=n[:100], value=str(sid))
                for sid, (_, n) in sorted(bot.candidates.items(), key=lambda kv: kv[1][1])
                if current.lower() in n.lower()][:25]

    @group.command(name="remove", description="Remove a rented Athanor from the watch list")
    async def remove(inter: discord.Interaction, athanor: str):
        await inter.response.defer(ephemeral=True, thinking=True)
        watched = bot.store.watched()
        if not athanor.isdigit() or int(athanor) not in watched:
            await inter.followup.send("⚠️ That Athanor is not on the watch list.", ephemeral=True)
            return
        bot.store.remove_watched(int(athanor))
        async with bot.lock:
            await bot.refresh_status()  # deletes its status post
        await inter.followup.send(f"✅ **{watched[int(athanor)][1]}** removed from the watch list.",
                                  ephemeral=True)

    @remove.autocomplete("athanor")
    async def remove_autocomplete(inter: discord.Interaction, current: str):
        return [app_commands.Choice(name=n[:100], value=str(sid))
                for sid, (_, n) in sorted(bot.store.watched().items(), key=lambda kv: kv[1][1])
                if current.lower() in n.lower()][:25]

    @group.command(name="ores", description="Tell the bot which ores a moon has (SeAT drops the ore names)")
    @app_commands.describe(athanor="The Athanor / moon",
                           ores="Ore names, comma separated, any order, e.g. Sylvite, Scheelite, Sperrylite, Chromite")
    async def ores(inter: discord.Interaction, athanor: str, ores: str):
        await inter.response.defer(ephemeral=True, thinking=True)
        if not bot.known_moons:
            async with bot.lock:
                await bot.refresh_status()
        entry = bot.known_moons.get(int(athanor)) if athanor.isdigit() else None
        if not entry or not entry[1].moon_id:
            await inter.followup.send("⚠️ Unknown Athanor, or no extraction seen for it yet.", ephemeral=True)
            return
        name, st = entry
        wanted = [o.strip() for o in ores.split(",") if o.strip()]
        try:
            found = await bot.esi.type_ids(wanted)
        except Exception as e:
            await inter.followup.send(f"⚠️ ESI lookup failed: `{e}`", ephemeral=True)
            return
        missing = [o for o in wanted if o.lower() not in found]
        if missing:
            await inter.followup.send(f"⚠️ Unknown ore name(s): {', '.join(missing)}", ephemeral=True)
            return
        if st.volumes and len(wanted) != len(st.volumes):
            await inter.followup.send(
                f"⚠️ The last extraction of **{name}** has {len(st.volumes)} ores, you gave {len(wanted)}.",
                ephemeral=True)
            return
        type_ids = [found[o.lower()] for o in wanted]
        bot.store.set_moon_ores(st.moon_id, type_ids)
        bot.store.save_names({found[o.lower()]: o for o in wanted})
        async with bot.lock:
            await bot.refresh_status()
        await inter.followup.send(f"✅ **{name}**: {', '.join(wanted)}", ephemeral=True)

    @ores.autocomplete("athanor")
    async def ores_autocomplete(inter: discord.Interaction, current: str):
        return [app_commands.Choice(name=n[:100], value=str(sid))
                for sid, (n, _) in sorted(bot.known_moons.items(), key=lambda kv: kv[1][0])
                if current.lower() in n.lower()][:25]

    @group.command(name="ping", description="Post the pop announcement (with ping) for a moon whose belt is open")
    @app_commands.describe(athanor="The Athanor / moon (💥 = belt open)")
    async def ping(inter: discord.Interaction, athanor: str):
        await inter.response.defer(ephemeral=True, thinking=True)
        if not bot.known_moons:
            async with bot.lock:
                await bot.refresh_status()
        if not athanor.isdigit() or int(athanor) not in bot.known_moons:
            await inter.followup.send("⚠️ Unknown Athanor.", ephemeral=True)
            return
        try:
            error = await bot.announce_current_pop(int(athanor))
        except Exception as e:
            log.exception("Manual ping failed")
            error = f"Ping failed: `{e}`"
        name = bot.known_moons[int(athanor)][0]
        await inter.followup.send(f"⚠️ {error}" if error else f"✅ Pinged the pop of **{name}**.",
                                  ephemeral=True)

    @ping.autocomplete("athanor")
    async def ping_autocomplete(inter: discord.Interaction, current: str):
        items = sorted(bot.known_moons.items(),
                       key=lambda kv: (kv[1][1].phase != L.PHASE_FRACTURED, kv[1][0]))
        return [app_commands.Choice(
                    name=(("💥 " if st.phase == L.PHASE_FRACTURED else "") + n)[:100], value=str(sid))
                for sid, (n, st) in items if current.lower() in n.lower()][:25]

    @group.command(name="testpop", description="Preview a pop announcement (only you see it, no ping)")
    async def testpop(inter: discord.Interaction):
        _, embed = build_pop("Example VII - Moon 3", "Example - Moon Refinery", "Example",
                             ["Sylvite", "Chromite", "Sperrylite", "Scheelite"], "6.94M m³",
                             collector=TAX_COLLECTOR)
        await inter.response.send_message(embed=discord.Embed.from_dict(embed), ephemeral=True)

    return group


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    MoonBot().run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
