# Christmas Event Trackers — Design

Date: 2026-11-30 · Status: draft for review

## Goal

Run the OPTM Christmas Event 2026 from the Moon Bot: activity leaderboards for
1–24 December, read from SeAT, posted live in Discord, ending in 18 corp medals
(top 3 per category, awarded by hand in game) and a Christmas Eve raffle drawn
live by a director. Fair for newbros and veterans: active days count more than
volume, and all alts of a player count as one player.

## Decisions already made

- The bot has working read-only access to SeAT's MariaDB (`SEAT_DB_HOST`).
- A player = one SeAT account. A player takes part if their SeAT **main is in
  OPTM** (`CORP_ID`). All their registered alts add points, also alts in other corps.
- Standings: one live post per category, edited after each daily refresh.
- Raffle: a director runs `/event draw` live on 24 December.
- No advent calendar.

## Scope and phases

| Phase | Content | In this spec's implementation plan |
|---|---|---|
| 1 | Players, mining, PvE, PvP, industry, live posts, freeze, medals list, raffle | Yes |
| 2 | Fleets: `/fleet log` (FC pastes the in-game fleet member list) | No, own spec |
| 3 | Market: doctrine items sold, weighted by type | No, own spec, waits for leadership (doctrine list, station) |

Categories are pluggable (see *Category interface*), so phases 2 and 3 add one
category each without touching the rest. The raffle uses whatever categories exist
when the standings freeze.

## Approach

Recompute, don't import. Once a day after downtime (and on `/event refresh`) the
bot runs one read-only SELECT per category over the whole event window, scores the
rows in pure Python, and stores only the finished standings in its own SQLite.
Late SeAT data is picked up automatically on the next run; nothing can double count;
a scoring fix applies retroactively on the next run.

## Event window

All times EVE (UTC).

- Start: 1 Dec 2026 00:00.
- End / freeze: 24 Dec 2026 11:00 (downtime before the draw).
- Mining ledger rows only have a date: dates 1–24 Dec count, as recorded at freeze.
- The window is stored as settings (`event_start`, `event_end`), defaults as above,
  so a dry run on November data is possible.

## Players

Source tables: `refresh_tokens` (`user_id`, `character_id`, `deleted_at IS NULL`),
`users.main_character_id`, `character_affiliations.corporation_id`.

- Group characters by `user_id`. The player's name is the main's name.
- Keep the player if the main's current corporation is `CORP_ID`.
- Characters not registered in SeAT score nothing.
- `registered_ids`: all character ids in `refresh_tokens` (any account, any corp),
  used for the PvP own-alt exclusion.
- Newbro: every character of the player has `character_info_skills.total_sp` below
  20,000,000 (missing skill data counts as not newbro).

## Scoring

### ⛏️ Mining — `character_minings`

- Kinds by item group (SDE `invTypes.groupID`): **moon ore** groups 1884, 1920,
  1921, 1922, 1923; **ice** group 465; **gas** group 711; **ore** any other type in
  category 25 (Asteroid).
- Per player per date with any mining: 1 point + 1 per extra kind that date
  (max 4 points per day). Alts on the same date add kinds, not days.
- Tiebreak: number of distinct days mined.

### 👾 PvE — `character_wallet_journals`

- Ref types: `bounty_prizes`, `ess_escrow_transfer`, `agent_mission_reward`.
- 1 point per date with at least one such entry (player level, alts merged).
- Tiebreak: rats killed per active day. Rats come from the `reason` field of
  `bounty_prizes` entries, format `typeID: count,typeID: count`. Missing or
  unparsable reason → that entry counts as 1. If no entry in the data has a
  parsable reason, the tiebreak is in effect bounty payouts per day.
- To verify on real data during implementation: the `reason` format.

### ⚔️ PvP — `killmail_attackers`, `killmail_details`, `killmail_victims`

- Killmails with `killmail_time` in the window and at least one attacker
  character of the player.
- 1 point per killmail, +1 if the final blow was one of the player's characters.
  One killmail counts once per player.
- Excluded: victim corporation is `CORP_ID`; victim character is in `registered_ids`.
- Tiebreak: number of final blows.

### 🏭 Industry — `character_industry_jobs`, `corporation_industry_jobs`

- Credited to `installer_id`. Deduplicated by `job_id` across both tables.
- Counts if `status` in (`ready`, `delivered`) and `end_date` in the window.
- 1 point per job, ½ point if `duration` < 3600 s.
- All activities count. Cancelled / reverted / active jobs don't.
- Tiebreak: total job count.

## Ranking

- Sort by points, then tiebreak, descending. Equal points and tiebreak share a rank
  (1, 2, 2, 4).
- Medals: rank 1 Gold, 2 Silver, 3 Bronze. Shared ranks share the medal.
- Raffle places: every player with rank ≤ 10 (a tie at 10th lets everyone tied in).
- Newbro option (setting `newbro_tickets`, default off): the top 3 newbros per
  category who are not already rank ≤ 10 also get a ticket for that category.

## Category interface (`moonbot/event.py`)

Pure functions, no I/O, unit tested:

```python
@dataclass
class Score:
    player_id: int        # SeAT user id
    points: float
    tiebreak: float

def score_mining(rows, char_to_player, window) -> list[Score]
def score_pve(rows, char_to_player, window) -> list[Score]
def score_pvp(attackers, victims, char_to_player, registered_ids, corp_id, window) -> list[Score]
def score_industry(rows, char_to_player, window) -> list[Score]
def rank(scores) -> list[Ranked]          # adds shared rank
def raffle_tickets(standings, newbros, newbro_tickets: bool) -> list[Ticket]
def draw(tickets, prizes, seed: str) -> list[tuple[str, int]]   # (prize, player)
```

`CATEGORIES` is an ordered registry: key, title, emoji, unit text, fetch+score
callable. Phases 2/3 append to it.

## Data access (`SeatDb`)

New read-only methods, each one SELECT, run in `asyncio.to_thread` like the
existing ones: `event_players()`, `event_mining(char_ids, start, end)`,
`event_pve(...)`, `event_pvp(...)`, `event_industry(...)`, `event_skill_points(char_ids)`.

## Storage (bot SQLite)

- `settings`: `event_channel`, `event_start`, `event_end`, `newbro_tickets`,
  `event_last_refresh`.
- `event_messages(category TEXT PRIMARY KEY, channel_id, message_id)` — live posts.
- `event_standings(category, player_id, name, points, tiebreak, rank, newbro, frozen)`
  — replaced on each refresh; rows with `frozen=1` are never overwritten.
- `event_draws(drawn_at, seed, tickets_json, results_json)` — audit trail.

## Discord

Command group `/event`, manager-only (`manage_guild`, like `/moons`):

- `setup channel:` — event channel; posts the header and one post per category.
- `refresh` — recompute now and update the posts.
- `newbros enabled:` — toggle newbro raffle tickets.
- `window start: end:` — change the event window (dates, EVE time); used for a dry run on November data, then set back to the defaults.
- `freeze` — recompute one last time and freeze standings (also happens
  automatically on the first refresh after `event_end`). Posts the medal winners
  list (for the director awarding medals in game) and the raffle ticket list.
- `draw prizes: seed:` — only after freeze. `prizes` is a `;` separated list, drawn
  in the order given (put the biggest first). `seed` is optional free text (e.g.
  spoken in comms); default is a random value. Posts the seed and ticket list,
  then the winners one by one, a few seconds apart.

Live posts: a header (event window, players taking part, last update) and one embed
per category with the top 15: rank, 🥇🥈🥉, player name, points (tiebreak in
brackets), a line marking the raffle cut-off, newbros marked 🌱.

Schedule: a new `tasks.loop` once per hour that refreshes when the last refresh
was before today's 11:30 EVE (so daily just after downtime, and again after a bot
restart). Uses the existing lock.

## Raffle draw

- Tickets: one per (player, category) placement. A player in 3 categories has 3 tickets.
- RNG: `random.Random(sha256(seed + ticket list text))`, so anyone can redo the draw
  from the posted seed and ticket list.
- For each prize in order: pick a ticket uniformly, the ticket's player wins, remove
  all of that player's tickets (one prize per player). Stop when prizes or tickets
  run out.
- The result is stored in `event_draws`. Running `draw` again needs a `confirm`
  flag and posts that it is a re-draw.

## Error handling

- No SeAT DB configured: `/event` commands answer that the event needs
  `SEAT_DB_HOST`; the loop does nothing.
- A category query fails: log it, keep that category's previous standings and show
  "last updated <time>" on its post; other categories still update.
- Deleted or missing live post: recreate it (same as `/moons` status posts).
- Unknown main name: fall back to "Player <user_id>".

## Testing

- Unit tests in `tests/test_event.py` for every scoring function with hand-made
  rows: alts merged into days, kinds bonus, own-alt and corpie kill exclusion,
  final blow once per killmail, industry dedupe and half points, window edges,
  shared ranks and tie at 10th, newbro tickets, deterministic draw from a seed,
  one prize per player.
- Manual check before going live: `/event window` set to November, `/event setup` on
  the live server, look at the posts, compare a few players with SeAT's own pages;
  verify the bounty `reason` format.

## Out of scope

- Awarding medals through ESI (not possible; done in game).
- Fleets and market (phases 2 and 3).
- Corporation Projects.
- Paying out prizes.
