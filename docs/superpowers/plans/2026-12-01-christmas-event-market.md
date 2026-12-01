# Christmas Event Market Category Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the 💰 Market category (doctrine sell orders at the Keepstar, price-capped, weighted) and force every SeAT DB session to read-only.

**Architecture:** Pure scoring (`item_weight`, `price_cap`, `score_market`) in `moonbot/event.py`; CSV parsing in a new `moonbot/doctrine.py`; read-only SELECTs in `SeatDb`, Jita prices via `EsiClient.jita_prices` (Fuzzwork). `EventManager.event_market` assembles one data dict per refresh. The category plugs into the existing `CATEGORIES` registry.

**Tech Stack:** Python 3, discord.py 2.7, PyMySQL, aiohttp, sqlite3, pytest.

**Spec:** `docs/superpowers/specs/2026-12-01-christmas-event-market-design.md` (phase 1: `docs/superpowers/specs/2026-11-30-christmas-event-trackers-design.md`)

## Global Constraints

- SeAT DB: SELECT only; every connection runs `SET SESSION TRANSACTION READ ONLY` via PyMySQL `init_command`.
- Counting order: not buy, `location_id == station`, type on doctrine list, `issued` in window, `price <= price_cap(jita)`.
- `price_cap(jita) = max(jita * 1.5, jita + 250_000)`; no Jita price → no cap.
- Units: `active` → `volume_total`; `expired` with `volume_remain == 0` → `volume_total`; otherwise `volume_total - volume_remain`.
- Weights: category 7 → 1, 18 → 0.5, 8 → 0.001, 6 → hull weight, other → 1.
- Hull 3: groups {25, 324, 420, 541, 830, 831, 834, 893, 1022, 1283, 1305, 1527, 1534}. Hull 5: groups {26, 419, 1201} with meta group not in {2, 3, 4}. Every other ship: 8.
- Tiebreak = sold units (`volume_total - volume_remain`) after own-alt deduction.
- Fuzzwork: `https://market.fuzzwork.co.uk/aggregates/?region=10000002&types=<comma ids>`, chunks of 200, use `sell.percentile`; fallback ESI average price.
- Setting key `event_market_station`; table `event_doctrine(type_id INTEGER PRIMARY KEY, name TEXT, source TEXT)`.
- Not configured (no station or empty doctrine list): category skipped, post says `Not set up yet (/event market, /event doctrine)`.

## Review Focus

- Doctrine CSV with a UTF-8 BOM and names containing commas/quotes (`'Arbalest' Heavy Missile Launcher`): parses all rows (pinned in Task 4).
- An order whose price is above the cap but was partly sold: scores 0 points, also 0 tiebreak (pinned in Task 3).
- Own-alt deduction larger than the counted units of a type: floors at 0, never negative (pinned in Task 3).
- Fuzzwork returns prices as strings and omits unknown types: parsed to float, missing types fall back to ESI (pinned in Task 5).
- Market not set up on 1 Dec: refresh still updates the other four categories and does not mark Market stale (pinned in Task 5).

---

### Task 1: Read-only SeAT sessions

**Files:**
- Modify: `moonbot/clients.py` (`SeatDb.__init__`)
- Test: `tests/test_event.py`

**Interfaces:**
- Produces: `SeatDb.params["init_command"] == "SET SESSION TRANSACTION READ ONLY"`.

- [ ] **Step 1: Write the failing test**

```python
def test_seatdb_sessions_are_read_only():
    from moonbot.clients import SeatDb
    db = SeatDb("h", 3306, "seat", "u", "p")
    assert db.params["init_command"] == "SET SESSION TRANSACTION READ ONLY"
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k read_only -q` — expected: FAIL (`KeyError`).
- [ ] **Step 3: Add `init_command` to `self.params`.** Both `_query` and `_select` already build connections from `self.params`.
- [ ] **Step 4: Run** `python -m pytest -q` — expected: all pass.
- [ ] **Step 5: Commit** `"SeAT DB: force read-only sessions"`.

---

### Task 2: Weights and price cap

**Files:**
- Modify: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Produces: `item_weight(category_id: int, group_id: int, meta_group_id: int | None) -> float`, `price_cap(jita: float) -> float`, constants `SMALL_HULL_GROUPS`, `T1_CRUISER_GROUPS`, `SPECIAL_META_GROUPS = {2, 3, 4}`.

- [ ] **Step 1: Write failing tests**

```python
def test_item_weight_by_category_and_hull():
    assert item_weight(6, 25, None) == 3          # Kestrel
    assert item_weight(6, 324, 2) == 3            # Jaguar (T2 frigate)
    assert item_weight(6, 26, 1) == 5             # Osprey
    assert item_weight(6, 26, None) == 5          # no meta data
    assert item_weight(6, 26, 4) == 8             # Osprey Navy Issue
    assert item_weight(6, 358, 2) == 8            # Muninn
    assert item_weight(6, 27, 1) == 8             # Raven
    assert item_weight(7, 60, None) == 1 and item_weight(18, 100, None) == 0.5
    assert item_weight(8, 85, None) == 0.001 and item_weight(32, 1, None) == 1

def test_price_cap():
    assert price_cap(1_000) == 251_000 and price_cap(10_000_000) == 15_000_000
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k "weight or cap" -q` — expected: FAIL (`ImportError`).
- [ ] **Step 3: Implement both functions and the constants.**
- [ ] **Step 4: Run** `python -m pytest -q` — expected: all pass.
- [ ] **Step 5: Commit** `"event: market weights and price cap"`.

---

### Task 3: Market scoring

**Files:**
- Modify: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: `item_weight`, `price_cap`, `Players`, `Window`, `Score`.
- Produces: `score_market(data: dict, players: Players, window: Window, corp_id: int) -> list[Score]` where `data` has keys:
  - `orders`: rows `character_id, order_id, type_id, location_id, is_buy_order, price, volume_total, volume_remain, issued, state`
  - `self_sales`: rows `character_id, client_id, type_id, quantity` (already filtered to station, window, sells)
  - `types`: `dict[int, tuple[int, int, int | None]]` type_id → (category, group, meta group)
  - `jita`: `dict[int, float]`
  - `station`: `int`
  - `doctrine`: `set[int]`

Algorithm: per (player, type) sum `units` and `sold` over counting orders; deduct own-alt sales (rows whose `client_id` maps to the same player as `character_id`) from both, floored at 0; points = Σ units × `item_weight(*types.get(type_id, (7, 0, None)))`; tiebreak = Σ sold. Players with 0 points are still returned (`rank` drops them).

- [ ] **Step 1: Write failing tests**

```python
def _order(oid, type_id=2961, price=100.0, total=10, remain=10, state="active",
           char=10, loc=1, buy=0, day=3):
    return dict(character_id=char, order_id=oid, type_id=type_id, location_id=loc,
                is_buy_order=buy, price=price, volume_total=total, volume_remain=remain,
                issued=datetime(2026, 12, day, tzinfo=UTC), state=state)

def _market(orders, self_sales=(), jita=None):
    return {"orders": orders, "self_sales": list(self_sales), "station": 1,
            "doctrine": {2961, 582, 2488},
            "types": {2961: (7, 55, 2), 582: (6, 25, 1), 2488: (8, 85, 1)},
            "jita": jita or {2961: 100.0, 582: 100.0, 2488: 1.0}}

def test_market_filters_and_unit_rules():
    p = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "M")], CORP)
    orders = [_order(1),                                          # active: 10
              _order(2, total=4, remain=0, state="expired"),      # sold out: 4
              _order(3, total=10, remain=7, state="cancelled"),   # sold part: 3
              _order(4, total=10, remain=6, state="expired"),     # expired rest: 4
              _order(5, buy=1), _order(6, loc=2), _order(7, type_id=999),
              _order(8, day=1, total=1, remain=1, char=11),       # alt, 1 Dec: 1
              _order(9, type_id=582, total=2, remain=1, char=11),  # hull weight 3 -> 6
              _order(10, type_id=2488, total=5000, remain=5000)]  # ammo -> 5
    old = _order(11); old["issued"] = datetime(2026, 11, 20, tzinfo=UTC)
    s = score_market(_market(orders + [old]), p, DEFAULT_WINDOW, CORP)
    assert s == [Score(1, 10 + 4 + 3 + 4 + 1 + 6 + 5, 4 + 3 + 4 + 1)]

def test_market_price_cap_scores_zero_even_if_sold():
    p = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    s = score_market(_market([_order(1, price=251_001, total=10, remain=2, state="cancelled")]),
                     p, DEFAULT_WINDOW, CORP)
    assert s in ([], [Score(1, 0, 0)])

def test_market_own_alt_sales_deducted_and_floored():
    p = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "M"),
                       prow(2, 20, 20, CORP, "X")], CORP)
    sales = [dict(character_id=10, client_id=11, type_id=2961, quantity=50),   # own alt
             dict(character_id=10, client_id=20, type_id=2961, quantity=3)]    # other player
    s = score_market(_market([_order(1, total=10, remain=4, state="cancelled")], sales),
                     p, DEFAULT_WINDOW, CORP)
    assert s in ([], [Score(1, 0, 0)])
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k market -q` — expected: FAIL (`ImportError`).
- [ ] **Step 3: Implement `score_market`.**
- [ ] **Step 4: Run** `python -m pytest -q` — expected: all pass.
- [ ] **Step 5: Commit** `"event: market scoring"`.

---

### Task 4: Doctrine CSVs and storage

**Files:**
- Create: `moonbot/doctrine.py`
- Modify: `moonbot/store.py` (`SCHEMA` + methods)
- Test: `tests/test_event.py`, `tests/test_store.py`

**Interfaces:**
- Produces:
  - `parse_modules_csv(text: str) -> list[tuple[int, str]]` — columns `type_id`, `type_name`; raises `ValueError("no type_id column")`.
  - `parse_ships_csv(text: str) -> list[tuple[int, str]]` — type id from `image_url` via regex `/types/(\d+)/`, name from `type_name`; duplicate hulls collapsed; raises `ValueError("no image_url column")`.
  - Both strip a leading BOM and skip rows without a usable id.
  - `Store.set_doctrine(source: str, rows: list[tuple[int, str]]) -> None` (replaces rows of that source), `Store.doctrine_ids() -> set[int]`, `Store.doctrine_counts() -> dict[str, int]`.

- [ ] **Step 1: Write failing tests**

```python
MODULES_CSV = ('﻿type_id,image_url,type_name,target_pct\n'
               '8105,https://images.evetech.net/types/8105/icon?size=32,\'Arbalest\' Heavy Missile Launcher,100\n'
               '12068,https://images.evetech.net/types/12068/icon?size=32,"100MN Afterburner II, test",100\n'
               ',,broken,1\n')
SHIPS_CSV = ('﻿fit_id,image_url,type_name,target_pct\n'
             '36,https://images.evetech.net/types/11174/icon?size=32,Keres,100\n'
             '37,https://images.evetech.net/types/11174/icon?size=32,Keres,100\n'
             '61,https://images.evetech.net/types/37482/icon?size=32,Stork,100\n')

def test_parse_doctrine_csvs():
    from moonbot.doctrine import parse_modules_csv, parse_ships_csv
    assert parse_modules_csv(MODULES_CSV) == [(8105, "'Arbalest' Heavy Missile Launcher"),
                                              (12068, "100MN Afterburner II, test")]
    assert parse_ships_csv(SHIPS_CSV) == [(11174, "Keres"), (37482, "Stork")]

def test_parse_doctrine_rejects_wrong_file():
    import pytest
    from moonbot.doctrine import parse_modules_csv
    with pytest.raises(ValueError):
        parse_modules_csv("Name,TypeID\nBantam,582\n")
```

```python
# tests/test_store.py
def test_doctrine_replace_per_source():
    s = Store(":memory:")
    s.set_doctrine("module", [(1, "a"), (2, "b")])
    s.set_doctrine("ship", [(3, "c")])
    s.set_doctrine("module", [(2, "b")])
    assert s.doctrine_ids() == {2, 3} and s.doctrine_counts() == {"module": 1, "ship": 1}
```

- [ ] **Step 2: Run** `python -m pytest -q -k doctrine` — expected: FAIL.
- [ ] **Step 3: Implement parsers (`csv.DictReader` over `io.StringIO`) and store methods.**
- [ ] **Step 4: Run** `python -m pytest -q` — expected: all pass.
- [ ] **Step 5: Commit** `"event: doctrine list import"`.

---

### Task 5: Data loading and the Market category in refreshes

**Files:**
- Modify: `moonbot/clients.py` (SeatDb methods, `EsiClient.jita_prices`), `moonbot/event.py` (registry), `moonbot/event_bot.py` (`event_market`, `compute`, `post`), `moonbot/event_messages.py` (`build_category` note)
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: Tasks 2–4.
- Produces:
  - `SeatDb.event_orders(char_ids, station: int) -> list[dict]` — `character_orders WHERE character_id IN (…) AND location_id = %s AND is_buy_order = 0` (window and type filters stay in `score_market`).
  - `SeatDb.event_self_sales(char_ids, station: int, window) -> list[dict]` — `character_wallet_transactions` with `is_buy = 0`, `location_id = station`, `client_id IN (char_ids)`, `date` in window.
  - `SeatDb.type_info(type_ids) -> dict[int, tuple[int, int, int | None]]` — `invTypes t JOIN invGroups g` (+ `LEFT JOIN invMetaTypes m ON m.typeID = t.typeID`); if that query fails, retry without `invMetaTypes` (meta None) and log once.
  - `SeatDb.keepstars(query: str) -> list[tuple[int, str]]` — `universe_structures WHERE type_id = 35834 OR name LIKE %s`, up to 25.
  - `EsiClient.jita_prices(type_ids) -> dict[int, float]` — Fuzzwork, chunks of 200, `float(entry["sell"]["percentile"])`, entries ≤ 0 skipped.
  - `merge_prices(jita: dict[int, float], esi: dict[int, float], type_ids) -> dict[int, float]` in `event.py` — Jita where present, else ESI.
  - `EventManager.market_configured() -> bool`; `EventManager.event_market(char_ids, window) -> dict` (data dict of Task 3; prices from `jita_prices` with `bot.get_prices()` fallback; Fuzzwork failure logged, ESI only).
  - `compute()`: a category whose `fetch` exists on the manager is fetched there; `market` is skipped (neither standings nor stale) when not configured.
  - `build_category(cat, rows, updated, stale, note: str | None = None)` — `note` replaces "No activity yet" when rows are empty.
  - `CATEGORIES` gains `Category("market", "Market", "💰", "pts", "event_market", score_market)` last.

- [ ] **Step 1: Write failing tests**

```python
def test_merge_prices_prefers_jita():
    from moonbot.event import merge_prices
    assert merge_prices({1: 5.0}, {1: 9.0, 2: 7.0}, [1, 2, 3]) == {1: 5.0, 2: 7.0}

def test_market_not_set_up_is_skipped_not_stale():
    m = _manager()
    standings, stale, _ = asyncio.run(m.compute())
    assert "market" not in standings and "market" not in stale and "mining" in standings

def test_category_embed_note_when_not_set_up():
    from moonbot.event import CATEGORIES
    from moonbot.event_messages import build_category
    e = build_category(CATEGORIES[-1], [], None, stale=False, note="Not set up yet")
    assert CATEGORIES[-1].key == "market" and e["description"] == "Not set up yet"

def test_jita_prices_parses_fuzzwork_strings():
    from moonbot.clients import parse_fuzzwork
    raw = {"34": {"sell": {"percentile": "5.12"}}, "35": {"sell": {"percentile": "0"}}}
    assert parse_fuzzwork(raw) == {34: 5.12}
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -q` — expected: FAIL.
- [ ] **Step 3: Implement the methods above** (`parse_fuzzwork(raw: dict) -> dict[int, float]` is the pure part of `jita_prices`).
- [ ] **Step 4: Run** `python -m pytest -q` — expected: all pass.
- [ ] **Step 5: Commit** `"event: market category data and refresh"`.

---

### Task 6: Commands and README

**Files:**
- Modify: `moonbot/event_bot.py` (`market`, `doctrine` commands; `post` passes the note), `README.md`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: `SeatDb.keepstars`, `parse_modules_csv`, `parse_ships_csv`, `Store.set_doctrine`, `Store.doctrine_counts`.
- Produces:
  - `/event market station:` — autocomplete from `keepstars(current)`, value = structure id; stores `event_market_station`.
  - `/event doctrine modules: ships:` — two optional `discord.Attachment`; each read with `await att.read()` and decoded `utf-8-sig`; parsed, stored with `set_doctrine`; reply lists counts per source; a `ValueError` replies with the message and keeps the old list.
  - `EventManager.load_doctrine(source: str, text: str) -> int` — parse + store, returns count (the command calls it; the test uses it).
  - `post()` passes `note="Not set up yet (/event market, /event doctrine)"` for market when `not market_configured()`.
  - README: two new rows in the `/event` table and the three dry-run checks from the spec.

- [ ] **Step 1: Write failing test**

```python
def test_load_doctrine_and_configured():
    m = _manager()
    assert not m.market_configured()
    assert m.load_doctrine("module", MODULES_CSV) == 2
    m.store.set("event_market_station", "1")
    assert m.market_configured()
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k load_doctrine -q` — expected: FAIL.
- [ ] **Step 3: Implement `load_doctrine`, the two commands, the post note, README rows.**
- [ ] **Step 4: Run** `python -m pytest -q` — expected: all pass; and the dummy-env import check from phase 1 lists `market` and `doctrine` in the `event` group.
- [ ] **Step 5: Commit** `"event: /event market and /event doctrine commands"`.
