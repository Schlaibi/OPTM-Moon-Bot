# Christmas Event — Market Category (Phase 3) — Design

Date: 2026-12-01 · Status: draft for review
Builds on: `2026-11-30-christmas-event-trackers-design.md` (phase 1)

## Goal

Add a 💰 Market category to the Christmas event: players score for listing doctrine
items on our staging Keepstar's market, as long as the orders stay up or sell during
the event. Plus a hard guarantee that the bot can never write to SeAT's database.

## Decisions already made

- Only **sell orders** count, only **at the Keepstar**, only for **types on the
  doctrine lists** (the seeding tool's module export and ship export).
- Orders must be put up during the event, and they count only while they stay up or
  for the part that sold.
- Anti-farming price cap: **max(Jita sell × 1.5, Jita sell + 250,000 ISK)**.
- The bot's SeAT DB login is SeAT's own user (has write rights); no separate
  read-only user can be created.

## Read-only database session

`SeatDb` connection parameters get `init_command="SET SESSION TRANSACTION READ ONLY"`.
MariaDB then rejects any INSERT / UPDATE / DELETE / DDL on the bot's connections
(error 1792), in addition to the code only issuing SELECTs. Applies to all SeatDb
queries (moon tracker included). Unit test asserts the parameter is set.

## Data sources

- `character_orders` (SeAT): `character_id, order_id, type_id, location_id,
  is_buy_order, price, volume_total, volume_remain, issued, state`
  (`active | cancelled | expired`). SeAT's order job adds/updates open orders; its
  history job sets the final state. ESI reports a sold-out order as `expired` with
  `volume_remain = 0`.
- `character_wallet_transactions` (SeAT): `character_id, client_id, type_id,
  location_id, quantity, is_buy, date` — to find sales to the player's own alts.
- `invTypes` / `invGroups` (SeAT's SDE copy): category and group of each type.
  `invMetaTypes.metaGroupID` for faction/T2 cruisers, if that table exists.
- Jita prices: `https://market.fuzzwork.co.uk/aggregates/?region=10000002&types=<ids>`
  (public, no player data, chunks of 200 ids), using `sell.percentile`. Fallback per
  type: ESI `average_price` (already loaded by the bot). No price at all → the order
  is not capped. Loaded at most once per refresh.

## Which orders count

An order of one of the player's characters counts if all hold:

1. `is_buy_order` is false;
2. `location_id` is the configured Keepstar;
3. `type_id` is on the doctrine list;
4. `issued` is inside the event window (`issued` is also reset when an order is
   repriced, so a pre-December order counts once it is changed in December);
5. `price` ≤ cap for that type (cap computed with today's Jita price).

Orders placed for the corp by a player's character count for that player
(`character_orders` already holds them under the character).

Units per counting order:

| state | units |
|---|---|
| `active` | `volume_total` |
| `expired` with `volume_remain = 0` (sold out) | `volume_total` |
| `cancelled`, or `expired` with `volume_remain > 0` | `volume_total − volume_remain` |

Own-alt sales: per player and type, units sold at the Keepstar in the window where the
buyer (`client_id`) is one of the same player's characters (`is_buy = 0`) are
subtracted from that type's counted units (not below 0).

## Weights (points per unit)

By SDE category:

| category | points |
|---|---|
| 7 Module (rigs included) | 1 |
| 18 Drone | 0.5 |
| 8 Charge | 0.001 (1 per 1,000) |
| 6 Ship | by hull, below |
| anything else | 1 |

Hulls by group:

- **3** — frigate and destroyer size, T1 and T2: groups 25, 324, 420, 541, 830, 831,
  834, 893, 1022, 1283, 1305, 1527, 1534.
- **5** — T1 cruisers and battlecruisers: groups 26, 419, 1201 with metaGroupID not
  in {2 Tech II, 3 Storyline, 4 Faction} (or no meta data).
- **8** — every other ship: faction cruisers and battlecruisers, T2 cruisers (HAC,
  logi, recon, HIC), strategic cruisers, command ships, battleships, industrial
  command ships, etc.

## Score

- Points = Σ units × weight over all counting orders (after the own-alt deduction).
- Tiebreak = units actually sold (`volume_total − volume_remain`, after deduction).
- Ranked, medals and raffle exactly as the phase 1 categories.

## Setup and storage

- Setting `event_market_station` (structure id).
- Table `event_doctrine(type_id INTEGER PRIMARY KEY, name TEXT, source TEXT)` with
  `source` = `module` or `ship`.
- `/event market station:` — autocomplete over `universe_structures` whose
  `type_id` is 35834 (Keepstar) or whose name matches what was typed.
- `/event doctrine modules: ships:` — two optional CSV attachments in the seeding
  tool's export format. Modules: column `type_id`. Ships: hull type id taken from
  `image_url` (`/types/<id>/icon`). An uploaded file replaces that source's list.
  The reply says how many types were loaded and how many rows were skipped.
- Until station and doctrine list are set, the Market category is left out of the
  refresh and its post says "Not set up yet (/event market, /event doctrine)".

## Code shape

- `moonbot/event.py`: `item_weight(category_id, group_id, meta_group_id) -> float`,
  `price_cap(jita: float) -> float`, `score_market(data, players, window, corp_id)`
  where `data = {"orders", "self_sales", "types", "jita", "station", "doctrine"}`.
  `Category("market", "Market", "💰", "pts", "event_market", score_market)`.
- `moonbot/clients.py`: `SeatDb.event_orders(char_ids, station)`,
  `SeatDb.event_self_sales(char_ids, station, window)`,
  `SeatDb.type_info(type_ids)` → `{type_id: (category_id, group_id, meta_group_id)}`,
  `SeatDb.keepstars(query)`; `EsiClient.jita_prices(type_ids)` (Fuzzwork).
- `moonbot/event_bot.py`: `EventManager.event_market(char_ids, window)` assembles the
  data dict; `compute()` calls a category's fetch on the manager if it has it,
  otherwise on `SeatDb`. Commands `market` and `doctrine`.
- `moonbot/doctrine.py`: `parse_modules_csv(text) -> list[tuple[int, str]]`,
  `parse_ships_csv(text) -> list[tuple[int, str]]`.

## Error handling

- Fuzzwork down: fall back to ESI average prices, log it.
- `invMetaTypes` missing: treat all cruisers/battlecruisers as T1 (5), log once.
- Bad CSV (no `type_id` / `image_url` column): command replies with the error,
  stored list unchanged.
- Market query failure: same as other categories (stale, last standings kept).

## Testing

- Read-only: `SeatDb(...).params["init_command"] == "SET SESSION TRANSACTION READ ONLY"`.
- `score_market`: buy order ignored; wrong station ignored; non-doctrine type
  ignored; issued before window ignored; active counts all; sold-out counts all;
  cancelled counts sold part; over-cap order scores 0; own-alt sales deducted;
  alts merged; ammo 1 per 1,000; tiebreak = sold units.
- `item_weight`: Kestrel group 25 → 3, Osprey group 26 T1 → 5, Osprey Navy Issue
  group 26 meta 4 → 8, Muninn group 358 → 8, drone 0.5, charge 0.001.
- `price_cap`: 1,000 → 251,000; 10,000,000 → 15,000,000.
- CSV parsers on rows from the real exports (BOM, quoted names, image url).

## To verify on the dry run

- `SELECT state, COUNT(*) FROM character_orders GROUP BY state` — SeAT's order history
  job must run, or cancelled/sold orders stay `active`.
- The Keepstar appears in `/event market` autocomplete.
- `SELECT COUNT(*) FROM invMetaTypes` works.

## Out of scope

- Contracts (fitted ships on contracts don't count).
- Buy orders, other stations, and the seeding tool's targets.
