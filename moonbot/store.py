"""SQLite storage: settings, seen moon events, status message ids, name cache."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from .event import Standing
from .logic import MoonEvent

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (
    event_key TEXT PRIMARY KEY,
    structure_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    ts TEXT NOT NULL,
    data TEXT NOT NULL,
    announced INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_events_structure ON events(structure_id);
CREATE TABLE IF NOT EXISTS status_messages (
    structure_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS names (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS moon_ores (moon_id INTEGER PRIMARY KEY, type_ids TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watched (
    structure_id INTEGER PRIMARY KEY,
    corp_id INTEGER,
    name TEXT NOT NULL,
    added_by TEXT,
    added_at TEXT
);
CREATE TABLE IF NOT EXISTS event_messages (
    key TEXT PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_standings (
    category TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    points REAL NOT NULL,
    tiebreak REAL NOT NULL,
    rank INTEGER NOT NULL,
    newbro INTEGER NOT NULL,
    frozen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (category, player_id)
);
CREATE TABLE IF NOT EXISTS event_killmails (
    killmail_id INTEGER PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS event_approved (
    order_id INTEGER PRIMARY KEY,
    price REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS event_doctrine (
    type_id INTEGER PRIMARY KEY,
    name TEXT,
    source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS event_draws (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    drawn_at TEXT NOT NULL,
    seed TEXT NOT NULL,
    tickets TEXT NOT NULL,
    results TEXT NOT NULL
);
"""


def _event_to_json(ev: MoonEvent) -> str:
    def dt(v):
        return v.isoformat() if v else None
    return json.dumps({
        "type": ev.type, "timestamp": dt(ev.timestamp), "structure_id": ev.structure_id,
        "moon_id": ev.moon_id, "solar_system_id": ev.solar_system_id,
        "structure_name": ev.structure_name, "ready_time": dt(ev.ready_time),
        "auto_time": dt(ev.auto_time), "volumes": ev.volumes, "ore_types": ev.ore_types,
        "actor_id": ev.actor_id,
    })


def _event_from_json(raw: str) -> MoonEvent:
    d = json.loads(raw)

    def dt(v):
        return datetime.fromisoformat(v) if v else None
    return MoonEvent(
        type=d["type"], timestamp=dt(d["timestamp"]), structure_id=d["structure_id"],
        moon_id=d["moon_id"], solar_system_id=d["solar_system_id"],
        structure_name=d["structure_name"], ready_time=dt(d["ready_time"]),
        auto_time=dt(d["auto_time"]), volumes=d.get("volumes") or [],
        ore_types=d.get("ore_types") or [],
        actor_id=d["actor_id"],
    )


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        self.db.commit()

    # settings
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))
        self.db.commit()

    # events
    def add_event(self, ev: MoonEvent, announced: bool) -> str:
        """Insert an event. Returns "new", "updated" (stored copy gained ore type ids,
        e.g. after switching from the SeAT API to the SeAT DB) or "same"."""
        row = self.db.execute("SELECT data FROM events WHERE event_key=?", (ev.key,)).fetchone()
        if row is None:
            self.db.execute(
                "INSERT INTO events(event_key, structure_id, type, ts, data, announced) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ev.key, ev.structure_id, ev.type, ev.timestamp.isoformat(), _event_to_json(ev), int(announced)))
            self.db.commit()
            return "new"
        if ev.ore_types and not _event_from_json(row[0]).ore_types:
            self.db.execute("UPDATE events SET data=? WHERE event_key=?", (_event_to_json(ev), ev.key))
            self.db.commit()
            return "updated"
        return "same"

    def mark_announced(self, key: str) -> None:
        self.db.execute("UPDATE events SET announced=1 WHERE event_key=?", (key,))
        self.db.commit()

    def events_for(self, structure_id: int) -> list[MoonEvent]:
        rows = self.db.execute("SELECT data FROM events WHERE structure_id=? ORDER BY ts",
                               (structure_id,)).fetchall()
        return [_event_from_json(r[0]) for r in rows]

    def event_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # status messages
    def status_messages(self) -> dict[int, tuple[int, int]]:
        rows = self.db.execute("SELECT structure_id, channel_id, message_id FROM status_messages")
        return {sid: (cid, mid) for sid, cid, mid in rows}

    def set_status_message(self, structure_id: int, channel_id: int, message_id: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO status_messages VALUES (?, ?, ?)",
                        (structure_id, channel_id, message_id))
        self.db.commit()

    def drop_status_message(self, structure_id: int) -> None:
        self.db.execute("DELETE FROM status_messages WHERE structure_id=?", (structure_id,))
        self.db.commit()

    def structures_seen(self) -> dict[int, MoonEvent]:
        """Latest stored event per structure (name, system, moon of every Athanor
        that ever showed up in the notifications)."""
        latest: dict[int, MoonEvent] = {}
        for (raw,) in self.db.execute("SELECT data FROM events ORDER BY ts"):
            ev = _event_from_json(raw)
            latest[ev.structure_id] = ev
        return latest

    # watch list (rented moons of other corps)
    def watched(self) -> dict[int, tuple[int | None, str]]:
        rows = self.db.execute("SELECT structure_id, corp_id, name FROM watched")
        return {sid: (corp, name) for sid, corp, name in rows}

    def add_watched(self, structure_id: int, corp_id: int | None, name: str, added_by: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO watched VALUES (?, ?, ?, ?, ?)",
                        (structure_id, corp_id, name, added_by, datetime.now(timezone.utc).isoformat()))
        self.db.commit()

    def remove_watched(self, structure_id: int) -> bool:
        cur = self.db.execute("DELETE FROM watched WHERE structure_id=?", (structure_id,))
        self.db.commit()
        return cur.rowcount == 1

    # ore type config per moon (needed because SeAT drops the type ids)
    def moon_ores(self, moon_id: int | None) -> list[int] | None:
        if not moon_id:
            return None
        row = self.db.execute("SELECT type_ids FROM moon_ores WHERE moon_id=?", (moon_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_moon_ores(self, moon_id: int, type_ids: list[int]) -> None:
        self.db.execute("INSERT OR REPLACE INTO moon_ores VALUES (?, ?)", (moon_id, json.dumps(sorted(type_ids))))
        self.db.commit()

    # names
    def names(self, ids) -> dict[int, str]:
        ids = list(ids)
        if not ids:
            return {}
        q = ",".join("?" * len(ids))
        return dict(self.db.execute(f"SELECT id, name FROM names WHERE id IN ({q})", ids).fetchall())

    def save_names(self, names: dict[int, str]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO names VALUES (?, ?)", names.items())
        self.db.commit()

    # Christmas event
    def save_standings(self, category: str, rows: list[Standing], frozen: bool = False) -> None:
        """Replace a category's standings; frozen standings are never overwritten."""
        if self.db.execute("SELECT 1 FROM event_standings WHERE category=? AND frozen=1",
                           (category,)).fetchone():
            return
        self.db.execute("DELETE FROM event_standings WHERE category=?", (category,))
        self.db.executemany(
            "INSERT INTO event_standings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(category, r.player_id, r.name, r.points, r.tiebreak, r.rank, int(r.newbro), int(frozen))
             for r in rows])
        self.db.commit()

    def standings(self, category: str) -> list[Standing]:
        rows = self.db.execute(
            "SELECT player_id, name, points, tiebreak, rank, newbro FROM event_standings "
            "WHERE category=? ORDER BY rank, name", (category,))
        return [Standing(pid, name, pts, tb, rk, bool(nb)) for pid, name, pts, tb, rk, nb in rows]

    def clear_standings(self) -> None:
        """Start over: drop all standings, frozen ones included, and unfreeze."""
        self.db.execute("DELETE FROM event_standings")
        self.db.commit()
        self.set("event_frozen", None)

    def set_frozen(self) -> None:
        self.set("event_frozen", "1")

    def standings_frozen(self) -> bool:
        return self.get("event_frozen") == "1" or self.db.execute(
            "SELECT 1 FROM event_standings WHERE frozen=1").fetchone() is not None

    def event_messages(self) -> dict[str, tuple[int, int]]:
        rows = self.db.execute("SELECT key, channel_id, message_id FROM event_messages")
        return {k: (c, m) for k, c, m in rows}

    def set_event_message(self, key: str, channel_id: int, message_id: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO event_messages VALUES (?, ?, ?)",
                        (key, channel_id, message_id))
        self.db.commit()

    def add_draw(self, seed: str, tickets: str, results_json: str) -> None:
        self.db.execute("INSERT INTO event_draws(drawn_at, seed, tickets, results) VALUES (?, ?, ?, ?)",
                        (datetime.now(timezone.utc).isoformat(), seed, tickets, results_json))
        self.db.commit()

    def last_draw(self) -> dict | None:
        row = self.db.execute("SELECT drawn_at, seed, tickets, results FROM event_draws "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        return dict(zip(("drawn_at", "seed", "tickets", "results"), row)) if row else None

    # doctrine list (market category)
    def set_doctrine(self, source: str, rows: list[tuple[int, str]]) -> None:
        """Replace the list of one source ("module" or "ship")."""
        self.db.execute("DELETE FROM event_doctrine WHERE source=?", (source,))
        self.db.executemany("INSERT OR REPLACE INTO event_doctrine VALUES (?, ?, ?)",
                            [(tid, name, source) for tid, name in rows])
        self.db.commit()

    def doctrine_ids(self) -> set[int]:
        return {r[0] for r in self.db.execute("SELECT type_id FROM event_doctrine")}

    def doctrine_counts(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT source, COUNT(*) FROM event_doctrine GROUP BY source"))

    # market orders that passed the price cap at their current price
    def approve_orders(self, prices: dict[int, float]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO event_approved VALUES (?, ?)", prices.items())
        self.db.commit()

    def approved_prices(self) -> dict[int, float]:
        return dict(self.db.execute("SELECT order_id, price FROM event_approved"))

    # killmails fetched from ESI for zKillboard kills (each fetched once)
    def save_killmail(self, killmail_id: int, data: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO event_killmails VALUES (?, ?)",
                        (killmail_id, json.dumps(data)))
        self.db.commit()

    def cached_killmails(self) -> dict[int, dict]:
        return {kid: json.loads(raw) for kid, raw in
                self.db.execute("SELECT killmail_id, data FROM event_killmails")}
