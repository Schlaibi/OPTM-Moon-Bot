"""Christmas event: Discord side. Recomputes standings from SeAT, keeps the live posts
up to date, freezes the standings and runs the raffle draw."""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import secrets
from datetime import datetime, timezone

import discord
from discord import app_commands

from . import event as E
from .doctrine import parse_modules_csv, parse_ships_csv
from .event_messages import build_category, build_draw, build_header, build_results
from .store import Store

log = logging.getLogger("moonbot.event")

K_CHANNEL, K_START, K_END = "event_channel", "event_start", "event_end"
K_NEWBROS, K_LAST, K_PLAYERS = "newbro_tickets", "event_last_refresh", "event_players"
K_STATION = "event_market_station"
MARKET_NOTE = "Not set up yet (/event market, /event doctrine)"
NO_DB = "The event needs SEAT_DB_HOST (read access to SeAT's database)."


def _now() -> datetime:
    return datetime.now(timezone.utc)


class EventManager:
    def __init__(self, bot, seatdb, store: Store, corp_id: int):
        self.bot = bot
        self.seatdb = seatdb
        self.store = store
        self.corp_id = corp_id
        self.stale: set[str] = set()
        self.draw_lock = asyncio.Lock()

    # ------------------------------------------------------------ settings

    def window(self) -> E.Window:
        start, end = self.store.get(K_START), self.store.get(K_END)
        return E.Window(datetime.fromisoformat(start) if start else E.DEFAULT_WINDOW.start,
                        datetime.fromisoformat(end) if end else E.DEFAULT_WINDOW.end)

    def newbro_tickets(self) -> bool:
        return self.store.get(K_NEWBROS) == "1"

    def set_newbros(self, enabled: bool) -> bool:
        """Refused once frozen: the posted ticket list must stay the drawn one."""
        if self.store.standings_frozen():
            return False
        self.store.set(K_NEWBROS, "1" if enabled else "0")
        return True

    def set_window(self, start: datetime, end: datetime) -> bool:
        """A new window is a new run: all standings (frozen ones too) are dropped.
        Refused once a raffle has been drawn."""
        if self.store.last_draw() is not None:
            return False
        self.store.set(K_START, start.isoformat())
        self.store.set(K_END, end.isoformat())
        self.store.clear_standings()
        self.store.set(K_LAST, None)
        return True

    def load_doctrine(self, source: str, text: str) -> int:
        """Parse one seeding-tool export ("module" or "ship") and replace that list.
        Raises ValueError for a file in the wrong format; the stored list stays."""
        try:
            rows = (parse_modules_csv if source == "module" else parse_ships_csv)(text)
        except csv.Error as e:
            raise ValueError(f"unreadable CSV: {e}") from e
        if not rows:
            raise ValueError("no type ids found")
        self.store.set_doctrine(source, rows)
        return len(rows)

    def market_configured(self) -> bool:
        return bool(self.store.get(K_STATION)) and bool(self.store.doctrine_ids())

    async def event_pvp(self, char_ids, window: E.Window) -> dict:
        """SeAT killmails plus every OPTM kill from zKillboard (full killmails from ESI,
        cached in SQLite so each one is fetched once). zKillboard down -> cache only."""
        seat = await self.seatdb.event_pvp(char_ids, window)
        cache = self.store.cached_killmails()
        zkill = getattr(self.bot, "zkill", None) if self.bot else None
        if zkill is not None:
            try:
                refs = await zkill.kill_refs(self.corp_id, window)
                for kid, _, full in refs:
                    if full is not None and kid not in cache:
                        self.store.save_killmail(kid, full)
                        cache[kid] = full
                missing = {k: h for k, h, _ in refs if k not in cache}.items()
                sem = asyncio.Semaphore(10)

                async def fetch(kid, khash):
                    async with sem:
                        try:
                            km = await self.bot.esi.killmail(kid, khash)
                        except Exception as e:
                            log.warning("Killmail %s not loaded from ESI (%s)", kid, e)
                            return
                    self.store.save_killmail(kid, km)
                    cache[kid] = km

                await asyncio.gather(*(fetch(k, h) for k, h in missing))
                log.info("zKillboard: %d kills, %d new killmails loaded", len(refs), len(missing))
            except Exception as e:
                log.warning("zKillboard not reachable, PvP uses cached killmails (%s)", e)
        return E.merge_pvp(seat, E.zkill_rows(list(cache.values())))

    async def event_market(self, char_ids, window: E.Window) -> dict:
        """Everything score_market needs: orders, own-alt sales, item types, prices."""
        station = int(self.store.get(K_STATION))
        doctrine = self.store.doctrine_ids()
        jita: dict[int, float] = {}
        try:
            jita = await self.bot.esi.jita_prices(doctrine)
        except Exception as e:
            log.warning("Fuzzwork Jita prices failed, using ESI averages (%s)", e)
        esi = await self.bot.get_prices() if self.bot else {}
        prices = E.merge_prices(jita, esi, doctrine)
        orders = await self.seatdb.event_orders(char_ids, station)
        self.store.approve_orders(E.newly_approved(orders, prices, doctrine, station))
        return {"orders": orders,
                "self_sales": await self.seatdb.event_self_sales(char_ids, station, window,
                                                                 self.corp_id),
                "types": await self.seatdb.type_info(doctrine),
                "jita": prices, "approved": self.store.approved_prices(), "now": _now(),
                "station": station, "doctrine": doctrine}

    def last_refresh(self) -> datetime | None:
        v = self.store.get(K_LAST)
        return datetime.fromisoformat(v) if v else None

    def all_standings(self) -> dict[str, list[E.Standing]]:
        return {c.key: self.store.standings(c.key) for c in E.CATEGORIES}

    # ------------------------------------------------------------ compute

    async def compute(self) -> tuple[dict[str, list[E.Standing]], set[str], E.Players]:
        """Score every category over the whole window. A category whose query fails is
        left out of the result and reported as stale."""
        window = self.window()
        players = E.build_players(await self.seatdb.event_players(), self.corp_id)
        char_ids = sorted(players.char_to_player)
        standings: dict[str, list[E.Standing]] = {}
        stale: set[str] = set()
        for cat in E.CATEGORIES:
            if cat.key == "market" and not self.market_configured():
                continue
            try:
                source = self if hasattr(self, cat.fetch) else self.seatdb
                data = await getattr(source, cat.fetch)(char_ids, window)
                scores = cat.score(data, players, window, self.corp_id)
                standings[cat.key] = E.rank(scores, players.names, players.newbros)
            except Exception:
                log.exception("Event category %s failed", cat.key)
                stale.add(cat.key)
        return standings, stale, players

    async def refresh(self, now: datetime, allow_freeze: bool = True) -> None:
        """Recompute and post. After the window has ended this freezes instead, unless
        `allow_freeze` is False (manual refreshes, e.g. a dry run on a past window)."""
        if self.store.standings_frozen():
            return
        if allow_freeze and now >= self.window().end:
            await self.freeze()
            return
        standings, self.stale, players = await self.compute()
        for key, rows in standings.items():
            self.store.save_standings(key, rows)
        self.store.set(K_PLAYERS, str(len(set(players.char_to_player.values()))))
        self.store.set(K_LAST, now.isoformat())
        await self.post()

    async def freeze(self) -> bool:
        """Final recompute and freeze. Returns False if it was frozen already."""
        if self.store.standings_frozen():
            return False
        standings, self.stale, players = await self.compute()
        for cat in E.CATEGORIES:  # a failed category freezes with its last stored rows
            rows = standings.get(cat.key, self.store.standings(cat.key))
            self.store.save_standings(cat.key, rows, frozen=True)
        self.store.set_frozen()
        self.store.set(K_PLAYERS, str(len(set(players.char_to_player.values()))))
        self.store.set(K_LAST, _now().isoformat())
        await self.post()
        ch = self.channel()
        if ch is not None:
            final = self.all_standings()
            names = {s.player_id: s.name for rows in final.values() for s in rows}
            tickets = E.raffle_tickets(final, self.newbro_tickets())
            await ch.send(embed=discord.Embed.from_dict(build_results(
                E.medal_winners(final), {c.key: f"{c.emoji} {c.title}" for c in E.CATEGORIES},
                E.ticket_text(tickets, names))))
        return True

    async def tick(self, now: datetime) -> None:
        """Hourly: refresh once a day after downtime, freeze once the window has ended."""
        if self.seatdb is None or self.channel() is None or self.store.standings_frozen():
            return
        if now >= self.window().end or E.should_refresh(self.last_refresh(), now):
            await self.refresh(now)

    # ------------------------------------------------------------ posts

    def channel(self):
        cid = self.store.get(K_CHANNEL)
        return self.bot.get_channel(int(cid)) if cid and self.bot else None

    async def post(self) -> None:
        ch = self.channel()
        if ch is None:
            return
        updated = self.last_refresh()
        frozen = self.store.standings_frozen()
        embeds = {"header": build_header(self.window(), int(self.store.get(K_PLAYERS, "0")),
                                         updated, frozen)}
        for cat in E.CATEGORIES:
            note = MARKET_NOTE if cat.key == "market" and not self.market_configured() else None
            embeds[cat.key] = build_category(cat, self.store.standings(cat.key), updated,
                                             cat.key in self.stale, note)
        existing = self.store.event_messages()
        for key, embed in embeds.items():
            await self._upsert(ch, key, existing.get(key), discord.Embed.from_dict(embed))

    async def _upsert(self, ch, key: str, existing: tuple[int, int] | None, embed: discord.Embed):
        if existing:
            cid, mid = existing
            if cid == ch.id:
                try:
                    await ch.get_partial_message(mid).edit(embed=embed)
                    return
                except discord.NotFound:
                    pass
            else:
                await self.bot.delete_message(cid, mid)
        msg = await ch.send(embed=embed)
        self.store.set_event_message(key, ch.id, msg.id)

    # ------------------------------------------------------------ raffle

    async def run_draw(self, ch, prizes: list[str], seed: str, pause: float = 3) -> None:
        """Draw, record the result, then announce it. Recording first means an error or
        restart during the announcements can't silently allow a fresh draw."""
        final = self.all_standings()
        names = {s.player_id: s.name for rows in final.values() for s in rows}
        tickets = E.raffle_tickets(final, self.newbro_tickets())
        text = E.ticket_text(tickets, names)
        results = E.draw(tickets, prizes, seed, names)
        named = [(prize, names.get(pid, f"Player {pid}") if pid is not None else None)
                 for prize, pid in results]
        self.store.add_draw(seed, text, json.dumps(named))
        await ch.send(embed=discord.Embed(
            title="🎰 Christmas Eve Raffle starts!",
            description=f"**{len(tickets)} tickets**, {len(prizes)} prizes, one prize per player.\n"
                        f"Seed: `{seed}`\n```\n{text[:3500]}\n```",
            color=0xE6B450))
        for prize, winner in named:
            await asyncio.sleep(pause)
            await ch.send(f"🎁 **{prize}** goes to **{winner}**! 🎉" if winner
                          else f"🎁 **{prize}**: no tickets left, not drawn.")
        await ch.send(embed=discord.Embed.from_dict(build_draw(seed, named)))


def _parse_utc(text: str) -> datetime:
    return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


def build_event_commands(m: EventManager) -> app_commands.Group:
    group = app_commands.Group(name="event", description="Christmas event leaderboards",
                               default_permissions=discord.Permissions(manage_guild=True),
                               guild_only=True)

    async def no_db(inter: discord.Interaction) -> bool:
        if m.seatdb is None:
            await inter.response.send_message(NO_DB, ephemeral=True)
            return True
        return False

    async def run_refresh(inter: discord.Interaction, done: str):
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            async with m.bot.lock:
                if m.store.standings_frozen():
                    await m.post()
                    done = ("Standings are frozen (the event window has ended), so nothing was "
                            "recomputed. To start over, set a new window with /event window.")
                else:
                    await m.refresh(_now(), allow_freeze=False)
        except Exception as e:
            log.exception("Event refresh failed")
            await inter.followup.send(f"Refresh failed: {e}", ephemeral=True)
            return
        stale = f" ⚠️ Failed: {', '.join(sorted(m.stale))}" if m.stale else ""
        await inter.followup.send(done + stale, ephemeral=True)

    @group.command(name="setup", description="Choose the event channel and post the leaderboards")
    async def setup(inter: discord.Interaction, channel: discord.TextChannel):
        if await no_db(inter):
            return
        m.store.set(K_CHANNEL, str(channel.id))
        await run_refresh(inter, f"Event posts are in {channel.mention}.")

    @group.command(name="refresh", description="Recompute the standings from SeAT now")
    async def refresh(inter: discord.Interaction):
        if await no_db(inter):
            return
        await run_refresh(inter, "Standings updated.")

    @group.command(name="newbros", description="Also give the top 3 newbros (<20M SP) per category a raffle ticket")
    async def newbros(inter: discord.Interaction, enabled: bool):
        if not m.set_newbros(enabled):
            await inter.response.send_message(
                "The standings are frozen; the raffle tickets can't change any more.", ephemeral=True)
            return
        await inter.response.send_message(
            f"Newbro raffle tickets {'on' if enabled else 'off'}.", ephemeral=True)

    @group.command(name="window", description="Change the event window (EVE time, YYYY-MM-DD HH:MM)")
    @app_commands.describe(start="e.g. 2026-12-01 00:00", end="e.g. 2026-12-24 11:00")
    async def window(inter: discord.Interaction, start: str, end: str):
        if await no_db(inter):
            return
        try:
            s, e = _parse_utc(start), _parse_utc(end)
        except ValueError:
            await inter.response.send_message("Use the format YYYY-MM-DD HH:MM.", ephemeral=True)
            return
        if s >= e:
            await inter.response.send_message("The start must be before the end.", ephemeral=True)
            return
        async with m.bot.lock:
            ok = m.set_window(s, e)
        if not ok:
            await inter.response.send_message(
                "The raffle has been drawn already; the window can't change any more.", ephemeral=True)
            return
        await run_refresh(inter, f"Window set to {start} → {end} (EVE).")

    @group.command(name="freeze", description="Final recompute, freeze the standings, post medals and tickets")
    async def freeze(inter: discord.Interaction):
        if await no_db(inter):
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            async with m.bot.lock:
                done = await m.freeze()
        except Exception as e:
            log.exception("Event freeze failed")
            await inter.followup.send(f"Freeze failed, nothing was frozen: {e}", ephemeral=True)
            return
        await inter.followup.send("Standings frozen. Medal winners and tickets are posted." if done
                                  else "Already frozen.", ephemeral=True)

    @group.command(name="draw", description="Run the Christmas Eve raffle live in this channel")
    @app_commands.describe(prizes="Prizes separated by ; (biggest first)",
                           seed="Optional seed text, e.g. a word said in comms",
                           confirm="Needed to draw again after an earlier draw")
    async def draw(inter: discord.Interaction, prizes: str, seed: str | None = None,
                   confirm: bool = False):
        if not m.store.standings_frozen():
            await inter.response.send_message("Freeze the standings first (/event freeze).", ephemeral=True)
            return
        if m.store.last_draw() and not confirm:
            await inter.response.send_message(
                "There was a draw already. Use confirm:True to draw again.", ephemeral=True)
            return
        prize_list = [p.strip() for p in prizes.split(";") if p.strip()]
        if not prize_list:
            await inter.response.send_message("Name at least one prize.", ephemeral=True)
            return
        if m.draw_lock.locked():
            await inter.response.send_message("A draw is running right now.", ephemeral=True)
            return
        async with m.draw_lock:
            redraw = m.store.last_draw() is not None
            await inter.response.send_message("Drawing… 🎲", ephemeral=True)
            try:
                if redraw:
                    await inter.channel.send("⚠️ **This is a re-draw.** The earlier draw is replaced.")
                await m.run_draw(inter.channel, prize_list, seed or secrets.token_hex(8))
            except Exception as e:
                log.exception("Raffle draw failed")
                await inter.followup.send(
                    f"Posting the draw failed ({e}). The result is saved; check before drawing again.",
                    ephemeral=True)

    @group.command(name="market", description="Choose the staging Keepstar for the market category")
    @app_commands.describe(station="Start typing the name; empty shows all Keepstars")
    async def market(inter: discord.Interaction, station: str):
        if await no_db(inter):
            return
        if not station.isdigit():
            await inter.response.send_message("Pick the structure from the list.", ephemeral=True)
            return
        m.store.set(K_STATION, station)
        await inter.response.send_message(
            f"Market station set. Doctrine list: {m.store.doctrine_counts() or 'not loaded yet'}.",
            ephemeral=True)

    @market.autocomplete("station")
    async def market_autocomplete(inter: discord.Interaction, current: str):
        if m.seatdb is None:
            return []
        try:
            rows = await m.seatdb.keepstars(current)
        except Exception:
            log.exception("Keepstar lookup failed")
            return []
        return [app_commands.Choice(name=name[:100], value=str(sid)) for sid, name in rows]

    @group.command(name="doctrine", description="Load the doctrine lists (seeding tool CSV exports)")
    @app_commands.describe(modules="Module export (type_id column)",
                           ships="Ship export (one row per fit)")
    async def doctrine(inter: discord.Interaction, modules: discord.Attachment | None = None,
                       ships: discord.Attachment | None = None):
        if modules is None and ships is None:
            await inter.response.send_message("Attach at least one CSV file.", ephemeral=True)
            return
        lines = []
        for source, att in (("module", modules), ("ship", ships)):
            if att is None:
                continue
            try:
                count = m.load_doctrine(source, (await att.read()).decode("utf-8-sig"))
                lines.append(f"{att.filename}: {count} {source} types loaded")
            except (ValueError, UnicodeDecodeError) as e:
                lines.append(f"{att.filename}: not loaded ({e}), old list kept")
        lines.append(f"Doctrine list now: {m.store.doctrine_counts()}")
        await inter.response.send_message("\n".join(lines), ephemeral=True)

    return group
