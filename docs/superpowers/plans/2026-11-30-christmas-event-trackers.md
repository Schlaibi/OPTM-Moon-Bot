# Christmas Event Trackers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Phase 1 of the OPTM Christmas Event in the Moon Bot: mining, PvE, PvP and industry leaderboards from SeAT's DB, live Discord posts, freeze, medal list and a seeded `/event draw` raffle.

**Architecture:** Pure scoring in `moonbot/event.py` (rows in, standings out, no I/O). `SeatDb` gets read-only SELECTs that return those rows. `moonbot/event_bot.py` holds the Discord side (`EventManager` + `/event` command group) and is wired into `MoonBot` with one extra hourly loop. Standings are recomputed over the whole window on each refresh and stored in the bot's SQLite.

**Tech Stack:** Python 3, discord.py 2.7, PyMySQL (SeAT MariaDB, SELECT only), sqlite3, pytest.

**Spec:** `docs/superpowers/specs/2026-11-30-christmas-event-trackers-design.md`

## Global Constraints

- SeAT DB access is SELECT only, through `SeatDb._select` in `asyncio.to_thread`.
- All datetimes are timezone-aware UTC inside the bot; `SeatDb` converts naive DB values with `.replace(tzinfo=timezone.utc)`.
- Default window: start `2026-12-01 00:00` UTC, end `2026-12-24 11:00` UTC.
- Player = SeAT `user_id`; counts only if the main's `corporation_id == CORP_ID`.
- Newbro = every character of the player has `total_sp` < 20,000,000 (missing SP = not newbro).
- Mining groups: moon ore `{1884, 1920, 1921, 1922, 1923}`, ice `{465}`, gas `{711}`, ore = other types with `category_id == 25`.
- PvE ref types: `bounty_prizes`, `ess_escrow_transfer`, `agent_mission_reward`.
- Industry: status in `("ready", "delivered")`, half point if `duration < 3600`.
- Medals 🥇🥈🥉 for rank 1/2/3; raffle place for rank ≤ 10; newbro option adds top 3 newbros outside the top 10.
- `/event` group: `default_permissions=discord.Permissions(manage_guild=True)`, `guild_only=True` (same as `/moons`).
- Live posts show the top 15 per category.
- Tests run with `python -m pytest` from the repo root.

## Review Focus

- An alt in OPTM whose main is in another corp: the whole player is excluded (pinned in Task 2).
- Bounty entry with `reason` NULL, empty or garbled: counts as 1 rat, never crashes (pinned in Task 3).
- More prizes than players with tickets: the draw stops, leftover prizes are listed as "not drawn" (pinned in Task 5).
- A category with no activity yet (1 Dec morning): the post says "No activity yet" instead of an empty embed (pinned in Task 7).
- DB datetimes come back naive from PyMySQL; window comparisons must not raise `TypeError` (pinned in Task 6 via `_utc`).

---

### Task 1: Branch, spec commit, core types and ranking

**Files:**
- Create: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Produces:
  - `Window(start: datetime, end: datetime)` frozen dataclass with `contains(dt: datetime) -> bool` (start ≤ dt < end) and `contains_date(d: date) -> bool` (start.date() ≤ d ≤ end.date()).
  - `DEFAULT_WINDOW: Window`
  - `Score(player_id: int, points: float, tiebreak: float)` dataclass.
  - `Standing(player_id: int, name: str, points: float, tiebreak: float, rank: int, newbro: bool)` dataclass.
  - `rank(scores: list[Score], names: dict[int, str], newbros: set[int]) -> list[Standing]` — sorted by (points, tiebreak) desc, then name asc; competition ranking (1, 2, 2, 4); players with 0 points dropped; missing name → `f"Player {player_id}"`.
  - `should_refresh(last: datetime | None, now: datetime) -> bool` — True if `last is None` or `last < today_1130 <= now` where `today_1130 = now` at 11:30 UTC that day.

- [ ] **Step 1: Create branch and commit the spec**

```bash
git checkout -b feature/christmas-event
git add docs/superpowers/specs/2026-11-30-christmas-event-trackers-design.md docs/superpowers/plans/2026-11-30-christmas-event-trackers.md
git commit -m "Christmas event trackers: spec and plan"
```

- [ ] **Step 2: Write failing tests**

```python
def test_rank_shares_places_and_drops_zero():
    s = [Score(1, 5, 2), Score(2, 5, 2), Score(3, 7, 0), Score(4, 1, 0), Score(5, 0, 0)]
    out = rank(s, {1: "B", 2: "A", 3: "C"}, newbros={4})
    assert [(x.player_id, x.rank) for x in out] == [(3, 1), (2, 2), (1, 2), (4, 4)]
    assert out[-1].name == "Player 4" and out[-1].newbro

def test_window_edges():
    w = Window(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 24, 11, tzinfo=UTC))
    assert w.contains(datetime(2026, 12, 1, tzinfo=UTC))
    assert not w.contains(datetime(2026, 12, 24, 11, tzinfo=UTC))
    assert w.contains_date(date(2026, 12, 24)) and not w.contains_date(date(2026, 11, 30))

def test_should_refresh_once_after_downtime():
    d = lambda h, m=0: datetime(2026, 12, 5, h, m, tzinfo=UTC)
    assert should_refresh(None, d(3))
    assert not should_refresh(d(3), d(11, 15))
    assert should_refresh(d(3), d(11, 45))
    assert not should_refresh(d(11, 45), d(20))
```

- [ ] **Step 3: Run** `python -m pytest tests/test_event.py -v` — expected: FAIL, `ImportError`.
- [ ] **Step 4: Implement the types and functions above in `moonbot/event.py`.**
- [ ] **Step 5: Run** `python -m pytest tests/test_event.py -v` — expected: PASS.
- [ ] **Step 6: Commit** `git commit -am "event: core types, ranking, refresh schedule"` (add the new files first).

---

### Task 2: Players from SeAT accounts

**Files:**
- Modify: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `Players(char_to_player: dict[int, int], names: dict[int, str], registered_ids: set[int], newbros: set[int])` dataclass. `names` is keyed by player id (main's name).
  - `build_players(rows: list[dict], corp_id: int) -> Players`. Row keys: `user_id, character_id, main_character_id, corporation_id, name, total_sp` (any of the last three may be `None`).

Rules: `registered_ids` = every `character_id` in rows. Group by `user_id`; the main is the row where `character_id == main_character_id`; keep the player only if that row exists and its `corporation_id == corp_id`. Newbro if all of the player's rows have `total_sp` not None and < 20,000,000.

- [ ] **Step 1: Write failing tests**

```python
def prow(user, char, main, corp, name, sp=50_000_000):
    return dict(user_id=user, character_id=char, main_character_id=main,
                corporation_id=corp, name=name, total_sp=sp)

def test_players_main_in_corp_with_outside_alt():
    p = build_players([prow(1, 10, 10, CORP, "Main"), prow(1, 11, 10, 999, "Alt")], CORP)
    assert p.char_to_player == {10: 1, 11: 1} and p.names == {1: "Main"}

def test_players_alt_in_corp_but_main_outside_is_excluded():
    p = build_players([prow(2, 20, 20, 999, "M"), prow(2, 21, 20, CORP, "A")], CORP)
    assert p.char_to_player == {} and p.registered_ids == {20, 21}

def test_newbro_needs_all_chars_under_20m():
    rows = [prow(3, 30, 30, CORP, "N", 5_000_000), prow(4, 40, 40, CORP, "V", 5_000_000),
            prow(4, 41, 40, CORP, "V2", 25_000_000), prow(5, 50, 50, CORP, "U", None)]
    assert build_players(rows, CORP).newbros == {3}
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k players or newbro -v` — expected: FAIL.
- [ ] **Step 3: Implement `Players` and `build_players`.**
- [ ] **Step 4: Run** `python -m pytest tests/test_event.py -v` — expected: PASS.
- [ ] **Step 5: Commit** `"event: group characters into players"`.

---

### Task 3: Mining and PvE scoring

**Files:**
- Modify: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: `Players`, `Window`, `Score`.
- Produces (all four category scorers share this signature):
  - `score_mining(data: list[dict], players: Players, window: Window, corp_id: int) -> list[Score]` — rows `character_id, date (date), group_id, category_id`.
  - `score_pve(data: list[dict], players: Players, window: Window, corp_id: int) -> list[Score]` — rows `character_id, date (datetime), ref_type, reason`.
  - `mining_kind(group_id: int, category_id: int) -> str | None` returns `"moon"`, `"ice"`, `"gas"`, `"ore"` or `None`.
  - `rats_in_reason(reason: str | None) -> int` — sum of counts in `"typeID: count,typeID: count"`; 1 if None, empty or unparsable.

Mining: per player per date the set of kinds; points = Σ len(kinds) per day (1 + extra kinds); tiebreak = number of days. Unknown kinds and characters not in `players.char_to_player` are ignored; dates outside `window.contains_date` ignored.
PvE: active days = distinct dates (UTC) with a qualifying ref type; points = active days; tiebreak = Σ `rats_in_reason` over `bounty_prizes` rows ÷ active days, rounded to 1 decimal.

- [ ] **Step 1: Write failing tests**

```python
def test_mining_alts_merge_days_and_kinds():
    players = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "A")], CORP)
    rows = [dict(character_id=10, date=date(2026, 12, 2), group_id=450, category_id=25),
            dict(character_id=11, date=date(2026, 12, 2), group_id=465, category_id=25),
            dict(character_id=11, date=date(2026, 12, 2), group_id=1884, category_id=25),
            dict(character_id=10, date=date(2026, 12, 3), group_id=711, category_id=2),
            dict(character_id=10, date=date(2026, 11, 30), group_id=450, category_id=25),
            dict(character_id=99, date=date(2026, 12, 2), group_id=450, category_id=25)]
    assert score_mining(rows, players, DEFAULT_WINDOW, CORP) == [Score(1, 4, 2)]

def test_rats_in_reason_tolerates_garbage():
    assert rats_in_reason("23317: 3,23321: 2") == 5
    assert rats_in_reason(None) == 1 and rats_in_reason("") == 1 and rats_in_reason("abc") == 1

def test_pve_days_and_rats_per_day():
    players = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    t = lambda d, h: datetime(2026, 12, d, h, tzinfo=UTC)
    rows = [dict(character_id=10, date=t(2, 1), ref_type="bounty_prizes", reason="1: 4"),
            dict(character_id=10, date=t(2, 9), ref_type="ess_escrow_transfer", reason=None),
            dict(character_id=10, date=t(5, 1), ref_type="agent_mission_reward", reason=None),
            dict(character_id=10, date=t(6, 1), ref_type="player_donation", reason=None)]
    assert score_pve(rows, players, DEFAULT_WINDOW, CORP) == [Score(1, 2, 2.0)]
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k "mining or pve or rats" -v` — expected: FAIL.
- [ ] **Step 3: Implement the four functions.**
- [ ] **Step 4: Run** `python -m pytest tests/test_event.py -v` — expected: PASS.
- [ ] **Step 5: Commit** `"event: mining and PvE scoring"`.

---

### Task 4: PvP and industry scoring

**Files:**
- Modify: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: `Players`, `Window`, `Score`.
- Produces:
  - `score_pvp(data: dict, players, window, corp_id) -> list[Score]` — `data = {"attackers": [killmail_id, character_id, final_blow, killmail_time], "victims": [killmail_id, character_id, corporation_id]}`. Points per player per killmail: 1, +1 if any of the player's attacker rows has `final_blow` truthy. Skip killmails whose victim has `corporation_id == corp_id` or `character_id in players.registered_ids`, and killmails outside the window. Tiebreak = final blows.
  - `score_industry(data: list[dict], players, window, corp_id) -> list[Score]` — rows `job_id, installer_id, status, end_date, duration`. Dedupe by `job_id`; keep status in `("ready", "delivered")` and `end_date` in window; 1 point, 0.5 if `duration < 3600`. Tiebreak = job count.

- [ ] **Step 1: Write failing tests**

```python
def test_pvp_once_per_killmail_and_exclusions():
    players = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "A"),
                             prow(2, 20, 20, 777, "Other")], CORP)
    t = datetime(2026, 12, 3, tzinfo=UTC)
    data = {"attackers": [dict(killmail_id=1, character_id=10, final_blow=0, killmail_time=t),
                          dict(killmail_id=1, character_id=11, final_blow=1, killmail_time=t),
                          dict(killmail_id=2, character_id=10, final_blow=1, killmail_time=t),
                          dict(killmail_id=3, character_id=10, final_blow=1, killmail_time=t),
                          dict(killmail_id=4, character_id=10, final_blow=0, killmail_time=t)],
            "victims": [dict(killmail_id=1, character_id=500, corporation_id=1),
                        dict(killmail_id=2, character_id=501, corporation_id=CORP),
                        dict(killmail_id=3, character_id=20, corporation_id=777),
                        dict(killmail_id=4, character_id=None, corporation_id=5)]}
    assert score_pvp(data, players, DEFAULT_WINDOW, CORP) == [Score(1, 3, 1)]

def test_industry_dedupe_status_and_half_points():
    players = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    t = datetime(2026, 12, 4, tzinfo=UTC)
    job = lambda i, st, dur: dict(job_id=i, installer_id=10, status=st, end_date=t, duration=dur)
    rows = [job(1, "delivered", 7200), job(1, "delivered", 7200), job(2, "ready", 600),
            job(3, "cancelled", 7200), job(4, "active", 7200)]
    assert score_industry(rows, players, DEFAULT_WINDOW, CORP) == [Score(1, 1.5, 2)]
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k "pvp or industry" -v` — expected: FAIL.
- [ ] **Step 3: Implement both scorers.**
- [ ] **Step 4: Run** `python -m pytest tests/test_event.py -v` — expected: PASS.
- [ ] **Step 5: Commit** `"event: PvP and industry scoring"`.

---

### Task 5: Category registry, medals, raffle tickets and draw

**Files:**
- Modify: `moonbot/event.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: the four scorers, `rank`, `Standing`.
- Produces:
  - `Category(key: str, title: str, emoji: str, unit: str, fetch: str, score: Callable)` dataclass; `fetch` is the `SeatDb` method name.
  - `CATEGORIES: list[Category]` in order: `mining` ("Mining", "⛏️", "pts", "event_mining"), `pve` ("PvE", "👾", "days", "event_pve"), `pvp` ("PvP", "⚔️", "pts", "event_pvp"), `industry` ("Industry", "🏭", "jobs", "event_industry").
  - `Ticket(player_id: int, category: str)` frozen dataclass.
  - `medal_winners(standings: dict[str, list[Standing]]) -> dict[str, list[tuple[str, Standing]]]` — per category, `("Gold"|"Silver"|"Bronze", standing)` for rank 1/2/3.
  - `raffle_tickets(standings: dict[str, list[Standing]], newbro_tickets: bool) -> list[Ticket]` — rank ≤ 10, plus, if enabled, the first 3 newbros with rank > 10 per category. Order: category order of the dict, then rank.
  - `ticket_text(tickets: list[Ticket], names: dict[int, str]) -> str` — one line per ticket `f"{category} · {name}"`, sorted.
  - `draw(tickets: list[Ticket], prizes: list[str], seed: str, names: dict[int, str]) -> list[tuple[str, int | None]]` — `None` player when tickets ran out.

Draw algorithm (must be reproducible from posted data):

```python
rng = random.Random(hashlib.sha256((seed + "\n" + ticket_text(tickets, names)).encode()).hexdigest())
pool = sorted(tickets, key=lambda t: (t.category, names.get(t.player_id, ""), t.player_id))
for prize in prizes:
    if not pool: result.append((prize, None)); continue
    winner = rng.choice(pool).player_id
    result.append((prize, winner)); pool = [t for t in pool if t.player_id != winner]
```

- [ ] **Step 1: Write failing tests**

```python
def st(pid, r, newbro=False):
    return Standing(pid, f"P{pid}", 10 - r, 0, r, newbro)

def test_tickets_top10_ties_and_newbros():
    board = [st(i, i) for i in range(1, 10)] + [st(10, 10), st(11, 10), st(12, 12, True),
             st(13, 13), st(14, 14, True), st(15, 15, True), st(16, 16, True)]
    plain = raffle_tickets({"pve": board}, newbro_tickets=False)
    assert [t.player_id for t in plain] == list(range(1, 12))
    extra = raffle_tickets({"pve": board}, newbro_tickets=True)
    assert [t.player_id for t in extra][11:] == [12, 14, 15]

def test_medals_shared():
    m = medal_winners({"pvp": [st(1, 1), st(2, 1), st(3, 3), st(4, 4)]})
    assert [(medal, s.player_id) for medal, s in m["pvp"]] == [("Gold", 1), ("Gold", 2), ("Bronze", 3)]

def test_draw_reproducible_one_prize_per_player_runs_out():
    tickets = [Ticket(1, "pve"), Ticket(1, "pvp"), Ticket(2, "pve")]
    names = {1: "A", 2: "B"}
    a = draw(tickets, ["Big", "Mid", "Small"], "jingle", names)
    assert a == draw(list(reversed(tickets)), ["Big", "Mid", "Small"], "jingle", names)
    assert sorted(p for _, p in a[:2]) == [1, 2] and a[2] == ("Small", None)
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k "tickets or medals or draw" -v` — expected: FAIL.
- [ ] **Step 3: Implement registry, `medal_winners`, `raffle_tickets`, `ticket_text`, `draw`.**
- [ ] **Step 4: Run** `python -m pytest -v` — expected: PASS (all tests).
- [ ] **Step 5: Commit** `"event: categories, medals, raffle"`.

---

### Task 6: Storage and SeAT queries

**Files:**
- Modify: `moonbot/store.py` (append to `SCHEMA`, new methods)
- Modify: `moonbot/clients.py` (`SeatDb` methods + module helper `_utc`)
- Test: `tests/test_store.py`, `tests/test_event.py`

**Interfaces:**
- Consumes: `Standing` from `moonbot.event`.
- Produces on `Store`:
  - `save_standings(category: str, rows: list[Standing], frozen: bool = False) -> None` — replaces the category's rows, but does nothing if the category is already frozen.
  - `standings(category: str) -> list[Standing]` (ordered by rank, name).
  - `standings_frozen() -> bool` — any row frozen.
  - `event_messages() -> dict[str, tuple[int, int]]`, `set_event_message(key: str, channel_id: int, message_id: int)`.
  - `add_draw(seed: str, tickets: str, results_json: str) -> None`, `last_draw() -> dict | None`.
- Produces on `SeatDb` (all async, SELECT only, datetimes through `_utc`):
  - `event_players() -> list[dict]` — rows for `build_players`: `refresh_tokens rt JOIN users u ON u.id = rt.user_id LEFT JOIN character_affiliations a ON a.character_id = rt.character_id LEFT JOIN character_infos ci ON ci.character_id = rt.character_id LEFT JOIN character_info_skills s ON s.character_id = rt.character_id WHERE rt.deleted_at IS NULL`, selecting `rt.user_id, rt.character_id, u.main_character_id, a.corporation_id, ci.name, s.total_sp`.
  - `event_mining(char_ids, window) -> list[dict]` — `character_minings m JOIN invTypes t ON t.typeID = m.type_id JOIN invGroups g ON g.groupID = t.groupID`, `m.date BETWEEN start.date() AND end.date()`.
  - `event_pve(char_ids, window) -> list[dict]` — `character_wallet_journals`, ref types from Global Constraints, `date >= start AND date < end`.
  - `event_pvp(char_ids, window) -> dict` — attackers joined to `killmail_details` by time, then victims `WHERE killmail_id IN (...)` (skip the second query if no killmails).
  - `event_industry(char_ids, window) -> list[dict]` — `UNION ALL` of `character_industry_jobs` and `corporation_industry_jobs` on `installer_id`, status and `end_date` filters in SQL.
  - Empty `char_ids` → return empty result without querying.
- `_utc(v)` — `datetime` naive → UTC-aware; other values unchanged.

- [ ] **Step 1: Write failing tests**

```python
# tests/test_store.py
def test_standings_replace_and_freeze():
    s = Store(":memory:")
    s.save_standings("pve", [Standing(1, "A", 3, 0, 1, False)])
    s.save_standings("pve", [Standing(2, "B", 5, 0, 1, True)])
    assert [x.player_id for x in s.standings("pve")] == [2] and not s.standings_frozen()
    s.save_standings("pve", [Standing(2, "B", 6, 0, 1, True)], frozen=True)
    s.save_standings("pve", [Standing(3, "C", 9, 0, 1, False)])
    assert s.standings("pve")[0].points == 6 and s.standings_frozen()

# tests/test_event.py
def test_utc_makes_db_datetimes_comparable():
    assert DEFAULT_WINDOW.contains(_utc(datetime(2026, 12, 2, 5)))
```

- [ ] **Step 2: Run** `python -m pytest tests/test_store.py tests/test_event.py -v` — expected: FAIL.
- [ ] **Step 3: Implement the store tables (`event_messages`, `event_standings`, `event_draws` as in the spec) and methods, `_utc`, and the `SeatDb` methods.**
- [ ] **Step 4: Run** `python -m pytest -v` — expected: PASS.
- [ ] **Step 5: Commit** `"event: storage and SeAT queries"`.

---

### Task 7: Embeds

**Files:**
- Create: `moonbot/event_messages.py`
- Test: `tests/test_event.py`

**Interfaces:**
- Consumes: `Category`, `Standing`, `Window`.
- Produces (plain dicts for `discord.Embed.from_dict`, like `messages.build_pop`):
  - `build_header(window: Window, players: int, updated: datetime | None, frozen: bool) -> dict` — title "🎄 OPTM Christmas Event 2026", window as Discord timestamps `<t:…:f>`, player count, "Standings frozen" when frozen.
  - `build_category(cat: Category, rows: list[Standing], updated: datetime | None, stale: bool) -> dict` — title `f"{cat.emoji} {cat.title}"`; top 15 lines `"🥇 {name}"` for medal ranks and `"{rank}. {name}"` otherwise, each followed by `" 🌱"` if newbro and `" — {points} {cat.unit} ({tiebreak})"`; points shown without `.0`, half as `½` (e.g. `12½`); a line `"──── raffle cut-off ────"` after the last rank ≤ 10 row when more rows follow; empty rows → description `"No activity yet"`; `stale` adds `"⚠️ SeAT query failed, showing last update"` in the footer.
  - `build_results(medals: dict, tickets_text: str) -> dict` and `build_draw(seed: str, results: list[tuple[str, str | None]]) -> dict` — `None` winner shown as "not drawn (no tickets left)".

- [ ] **Step 1: Write failing tests**

```python
def test_category_embed_cutoff_medals_and_halves():
    rows = [Standing(i, f"P{i}", 20 - i + 0.5, 0, i, i == 2) for i in range(1, 13)]
    e = build_category(CATEGORIES[3], rows, None, stale=False)
    d = e["description"]
    assert d.startswith("🥇 P1") and "P2 🌱" in d and "19½" in d
    assert d.index("raffle cut-off") > d.index("P10") and d.index("raffle cut-off") < d.index("P11")

def test_category_embed_empty():
    assert build_category(CATEGORIES[0], [], None, stale=False)["description"] == "No activity yet"
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k embed -v` — expected: FAIL.
- [ ] **Step 3: Implement the four builders.**
- [ ] **Step 4: Run** `python -m pytest -v` — expected: PASS.
- [ ] **Step 5: Commit** `"event: Discord embeds"`.

---

### Task 8: EventManager, `/event` commands and the loop

**Files:**
- Create: `moonbot/event_bot.py`
- Modify: `moonbot/bot.py` (create manager in `setup_hook`, add command group, start loop)
- Test: `tests/test_event.py` (refresh with a fake `SeatDb` and fake store-backed poster)

**Interfaces:**
- Consumes: everything above; `MoonBot.lock`, `MoonBot.store`, `MoonBot.seatdb`, `MoonBot.get_channel`, `MoonBot.delete_message`, `CORP_ID`.
- Produces:
  - `class EventManager(bot, seatdb, store, corp_id)` with:
    - `window() -> Window` from settings `event_start` / `event_end` (ISO), else `DEFAULT_WINDOW`.
    - `async compute() -> tuple[dict[str, list[Standing]], set[str], Players]` — one `build_players`, then each category's fetch+score+rank; a category whose fetch raises is logged and returned in the stale set (store keeps its old rows).
    - `async refresh(now: datetime) -> None` — skip if frozen; if `now >= window.end` call `freeze` instead; else compute, `save_standings`, set `event_last_refresh`, `post()`.
    - `async freeze() -> None` — compute, save with `frozen=True`, post, then send `build_results` to the event channel.
    - `async post() -> None` — header + one message per category, edit or recreate via `event_messages` (same pattern as `MoonBot.upsert_message`, keys `"header"` and category keys).
    - `async tick(now) -> None` — `refresh(now)` when `should_refresh(last, now)`.
  - `build_event_commands(manager) -> app_commands.Group` named `event`: `setup(channel)`, `refresh`, `newbros(enabled: bool)`, `window(start: str, end: str)` (`YYYY-MM-DD HH:MM`, UTC; on change delete the non-frozen `event_standings` rows and run `refresh`), `freeze`, `draw(prizes: str, seed: str | None = None, confirm: bool = False)`. Without `bot.seatdb` every command replies "The event needs SEAT_DB_HOST." ephemerally. `draw` refuses before freeze and refuses a second draw unless `confirm`. Default seed: `secrets.token_hex(8)`. Draw posts seed + ticket list first, then each winner with `asyncio.sleep(3)` between messages, then `store.add_draw`.
  - In `bot.py`: `self.event = EventManager(...)` in `setup_hook`; `self.tree.add_command(build_event_commands(self.event))` (in `__init__` the group is created lazily from a manager reference—create the manager in `__init__` with `seatdb=None`, set `manager.seatdb` in `setup_hook`); new `@tasks.loop(minutes=60) event_loop` calling `self.event.tick(now)` inside `self.lock`, wrapped in try/except like the others, with the same `before_loop`.

- [ ] **Step 1: Write failing test**

```python
class FakeDb:
    async def event_players(self): return [prow(1, 10, 10, CORP, "M")]
    async def event_mining(self, ids, w): return [dict(character_id=10, date=date(2026, 12, 2), group_id=450, category_id=25)]
    async def event_pve(self, ids, w): raise RuntimeError("db down")
    async def event_pvp(self, ids, w): return {"attackers": [], "victims": []}
    async def event_industry(self, ids, w): return []

def test_compute_marks_failed_category_stale():
    m = EventManager(bot=None, seatdb=FakeDb(), store=Store(":memory:"), corp_id=CORP)
    standings, stale, players = asyncio.run(m.compute())
    assert standings["mining"][0].points == 1 and stale == {"pve"} and players.names == {1: "M"}
```

- [ ] **Step 2: Run** `python -m pytest tests/test_event.py -k compute -v` — expected: FAIL.
- [ ] **Step 3: Implement `EventManager`, the command group, and the `bot.py` wiring.**
- [ ] **Step 4: Run** `python -m pytest -v` — expected: PASS; also `python -c "import moonbot.bot"` with dummy env vars `DISCORD_TOKEN=x SEAT_URL=http://x SEAT_TOKEN=x CORP_ID=1 NOTIFY_CHAR_IDS=1 DB_PATH=:memory:` — expected: no error.
- [ ] **Step 5: Commit** `"event: /event commands, live posts, daily refresh"`.

---

### Task 9: README and live dry run

**Files:**
- Modify: `README.md` (new section "Christmas event")

- [ ] **Step 1: Document** the `/event` commands, that the event needs `SEAT_DB_HOST`, the window defaults, and the dry-run procedure below.
- [ ] **Step 2: Commit** `"docs: Christmas event commands"`.
- [ ] **Step 3: Dry run on the server (with the user):** deploy, `/event window start:2026-11-01 00:00 end:2026-11-24 11:00`, `/event setup channel:#test`, check the posts; compare 2–3 players against SeAT's character pages; look at a few `bounty_prizes` `reason` values (`SELECT reason FROM character_wallet_journals WHERE ref_type='bounty_prizes' ORDER BY date DESC LIMIT 5`). Then `/event window start:2026-12-01 00:00 end:2026-12-24 11:00` and `/event setup` in the real event channel.
