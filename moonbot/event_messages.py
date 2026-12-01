"""Discord embeds (plain dicts for discord.Embed.from_dict) for the Christmas event."""
from __future__ import annotations

from datetime import datetime

from .event import RAFFLE_TOP, Category, Standing, Window

TOP_SHOWN = 15
GOLD, RED, GREEN = 0xE6B450, 0xC0392B, 0x2E8B57
MEDAL_ICON = {1: "🥇", 2: "🥈", 3: "🥉"}


def fmt_points(v: float) -> str:
    whole = int(v)
    half = abs(v - whole) >= 0.5
    if whole == 0 and half:
        return "½"
    return f"{whole}{'½' if half else ''}"


def fmt_tiebreak(v: float) -> str:
    return f"{v:g}"


def _ts(dt: datetime, style: str = "f") -> str:
    return f"<t:{int(dt.timestamp())}:{style}>"


def build_header(window: Window, players: int, updated: datetime | None, frozen: bool) -> dict:
    lines = [f"**{_ts(window.start)} → {_ts(window.end)}**",
             f"**{players}** players taking part · all alts count as one",
             f"Top 3 per category get a medal, top {RAFFLE_TOP} enter the Christmas Eve raffle."]
    if frozen:
        lines.append("❄️ **Standings frozen.** Good luck in the raffle!")
    out = {"title": "🎄 OPTM Christmas Event 2026", "description": "\n".join(lines), "color": GOLD}
    if updated:
        out["footer"] = {"text": "Updated daily after downtime"}
        out["timestamp"] = updated.isoformat()
    return out


def build_category(cat: Category, rows: list[Standing], updated: datetime | None, stale: bool,
                   note: str | None = None) -> dict:
    lines: list[str] = []
    shown = rows[:TOP_SHOWN]
    for i, s in enumerate(shown):
        head = f"{MEDAL_ICON[s.rank]} {s.name}" if s.rank in MEDAL_ICON else f"{s.rank}. {s.name}"
        if s.newbro:
            head += " 🌱"
        lines.append(f"{head} — {fmt_points(s.points)} {cat.unit} ({fmt_tiebreak(s.tiebreak)})")
        nxt = shown[i + 1] if i + 1 < len(shown) else None
        if s.rank <= RAFFLE_TOP and nxt is not None and nxt.rank > RAFFLE_TOP:
            lines.append("──── raffle cut-off ────")
    out = {"title": f"{cat.emoji} {cat.title}",
           "description": "\n".join(lines) if lines else (note or "No activity yet"),
           "color": RED if stale else GREEN}
    footer = "⚠️ SeAT query failed, showing last update" if stale else f"{len(rows)} players with points"
    out["footer"] = {"text": footer}
    if updated:
        out["timestamp"] = updated.isoformat()
    return out


def build_results(medals: dict[str, list[tuple[str, Standing]]], titles: dict[str, str],
                  tickets_text: str) -> dict:
    icon = {"Gold": "🥇", "Silver": "🥈", "Bronze": "🥉"}
    fields = [{"name": titles.get(cat, cat),
               "value": "\n".join(f"{icon[m]} {s.name}" for m, s in winners) or "—",
               "inline": True} for cat, winners in medals.items()]
    desc = "Final standings are frozen. Medals to award in game:"
    if tickets_text:
        desc += f"\n\n**Raffle tickets**\n```\n{tickets_text[:3500]}\n```"
    return {"title": "🏅 Christmas Event results", "description": desc, "fields": fields, "color": GOLD}


def build_draw(seed: str, results: list[tuple[str, str | None]]) -> dict:
    lines = [f"🎁 **{prize}** → {winner}" if winner else f"🎁 **{prize}** → not drawn (no tickets left)"
             for prize, winner in results]
    lines.append(f"\nSeed: `{seed}`")
    return {"title": "🎰 Christmas Eve Raffle", "description": "\n".join(lines), "color": GOLD}
