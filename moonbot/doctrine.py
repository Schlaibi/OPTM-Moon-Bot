"""Doctrine lists from the seeding tool's CSV exports (modules and ships)."""
from __future__ import annotations

import csv
import io
import re

_TYPE_IN_URL = re.compile(r"/types/(\d+)/")


def _rows(text: str, needed: str) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    if needed not in (reader.fieldnames or []):
        raise ValueError(f"no {needed} column")
    return list(reader)


def _dedupe(pairs: list[tuple[int, str]]) -> list[tuple[int, str]]:
    seen: set[int] = set()
    out = []
    for tid, name in pairs:
        if tid not in seen:
            seen.add(tid)
            out.append((tid, name))
    return out


def parse_modules_csv(text: str) -> list[tuple[int, str]]:
    """Module export: type id from the `type_id` column."""
    out = []
    for r in _rows(text, "type_id"):
        raw = (r.get("type_id") or "").strip()
        if raw.isdigit():
            out.append((int(raw), (r.get("type_name") or "").strip()))
    return _dedupe(out)


def parse_ships_csv(text: str) -> list[tuple[int, str]]:
    """Ship export: one row per fit; the hull's type id is in `image_url`."""
    rows = _rows(text, "image_url")
    if rows and "type_id" in rows[0]:
        raise ValueError("this is the module export, not the ship export")
    out = []
    for r in rows:
        m = _TYPE_IN_URL.search(r.get("image_url") or "")
        if m:
            out.append((int(m.group(1)), (r.get("type_name") or "").strip()))
    return _dedupe(out)
