"""Christmas event: Discord side. Recomputes standings from SeAT, keeps the live posts
up to date, freezes the standings and runs the raffle draw."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime, timezone

import discord
from discord import app_commands

from . import event as E
from .event_messages import build_category, build_draw, build_header, build_results
from .store import Store

log = logging.getLogger("moonbot.event")

K_CHANNEL, K_START, K_END = "event_channel", "event_start", "event_end"
K_NEWBROS, K_LAST, K_PLAYERS = "newbro_tickets", "event_last_refresh", "event_players"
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

    # ------------------------------------------------------------ settings

    def window(self) -> E.Window:
        start, end = self.store.get(K_START), self.store.get(K_END)
        return E.Window(datetime.fromisoformat(start) if start else E.DEFAULT_WINDOW.start,
                        datetime.fromisoformat(end) if end else E.DEFAULT_WINDOW.end)

    def newbro_tickets(self) -> bool:
        return self.store.get(K_NEWBROS) == "1"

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
            try:
                data = await getattr(self.seatdb, cat.fetch)(char_ids, window)
                scores = cat.score(data, players, window, self.corp_id)
                standings[cat.key] = E.rank(scores, players.names, players.newbros)
            except Exception:
                log.exception("Event category %s failed", cat.key)
                stale.add(cat.key)
        return standings, stale, players

    async def refresh(self, now: datetime) -> None:
        if self.store.standings_frozen():
            return
        if now >= self.window().end:
            await self.freeze()
            return
        standings, self.stale, players = await self.compute()
        for key, rows in standings.items():
            self.store.save_standings(key, rows)
        self.store.set(K_PLAYERS, str(len(set(players.char_to_player.values()))))
        self.store.set(K_LAST, now.isoformat())
        await self.post()

    async def freeze(self) -> None:
        standings, self.stale, players = await self.compute()
        for cat in E.CATEGORIES:  # a failed category freezes with its last stored rows
            rows = standings.get(cat.key, self.store.standings(cat.key))
            self.store.save_standings(cat.key, rows, frozen=True)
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
            embeds[cat.key] = build_category(cat, self.store.standings(cat.key), updated,
                                             cat.key in self.stale)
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

    async def run_draw(self, ch, prizes: list[str], seed: str) -> None:
        final = self.all_standings()
        names = {s.player_id: s.name for rows in final.values() for s in rows}
        tickets = E.raffle_tickets(final, self.newbro_tickets())
        text = E.ticket_text(tickets, names)
        results = E.draw(tickets, prizes, seed, names)
        await ch.send(embed=discord.Embed(
            title="🎰 Christmas Eve Raffle starts!",
            description=f"**{len(tickets)} tickets**, {len(prizes)} prizes, one prize per player.\n"
                        f"Seed: `{seed}`\n```\n{text[:3500]}\n```",
            color=0xE6B450))
        shown: list[tuple[str, str | None]] = []
        for prize, pid in results:
            await asyncio.sleep(3)
            winner = names.get(pid, f"Player {pid}") if pid is not None else None
            shown.append((prize, winner))
            await ch.send(f"🎁 **{prize}** goes to **{winner}**! 🎉" if winner
                          else f"🎁 **{prize}**: no tickets left, not drawn.")
        await ch.send(embed=discord.Embed.from_dict(build_draw(seed, shown)))
        self.store.add_draw(seed, text, json.dumps(shown))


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
                else:
                    await m.refresh(_now())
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
        m.store.set(K_NEWBROS, "1" if enabled else "0")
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
        if m.store.standings_frozen():
            await inter.response.send_message("The standings are frozen already.", ephemeral=True)
            return
        m.store.set(K_START, s.isoformat())
        m.store.set(K_END, e.isoformat())
        m.store.clear_standings()
        await run_refresh(inter, f"Window set to {start} → {end} (EVE).")

    @group.command(name="freeze", description="Final recompute, freeze the standings, post medals and tickets")
    async def freeze(inter: discord.Interaction):
        if await no_db(inter):
            return
        if m.store.standings_frozen():
            await inter.response.send_message("Already frozen.", ephemeral=True)
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        async with m.bot.lock:
            await m.freeze()
        await inter.followup.send("Standings frozen. Medal winners and tickets are posted.", ephemeral=True)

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
        redraw = m.store.last_draw() is not None
        await inter.response.send_message("Drawing… 🎲", ephemeral=True)
        if redraw:
            await inter.channel.send("⚠️ **This is a re-draw.** The earlier draw is replaced.")
        await m.run_draw(inter.channel, prize_list, seed or secrets.token_hex(8))

    return group
