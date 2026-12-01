import asyncio
from datetime import date, datetime

from moonbot.event import DEFAULT_WINDOW as E_DEFAULT  # noqa: E402
from moonbot.event import (DEFAULT_WINDOW, UTC, Score, Standing, Ticket, Window, draw,
                           medal_winners, raffle_tickets, build_players, rank,
                           rats_in_reason, score_industry, score_mining, score_pve,
                           score_pvp, should_refresh)

CORP = 98000001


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
    assert DEFAULT_WINDOW == w


def test_should_refresh_once_after_downtime():
    d = lambda h, m=0: datetime(2026, 12, 5, h, m, tzinfo=UTC)  # noqa: E731
    assert should_refresh(None, d(3))
    assert not should_refresh(d(3), d(11, 15))
    assert should_refresh(d(3), d(11, 45))
    assert not should_refresh(d(11, 45), d(20))


def prow(user, char, main, main_corp, main_name, sp=50_000_000):
    """One SeAT character row; main_corp / main_name describe the account's main."""
    return dict(user_id=user, character_id=char, main_character_id=main,
                main_corporation_id=main_corp, main_name=main_name, total_sp=sp)


def test_players_main_in_corp_with_outside_alt():
    p = build_players([prow(1, 10, 10, CORP, "Main"), prow(1, 11, 10, CORP, "Main")], CORP)
    assert p.char_to_player == {10: 1, 11: 1} and p.names == {1: "Main"}


def test_players_alt_in_corp_but_main_outside_is_excluded():
    p = build_players([prow(2, 20, 20, 999, "M"), prow(2, 21, 20, 999, "M")], CORP)
    assert p.char_to_player == {} and p.registered_ids == {20, 21}


def test_newbro_needs_all_chars_under_20m():
    rows = [prow(3, 30, 30, CORP, "N", 5_000_000), prow(4, 40, 40, CORP, "V", 5_000_000),
            prow(4, 41, 40, CORP, "V2", 25_000_000), prow(5, 50, 50, CORP, "U", None)]
    assert build_players(rows, CORP).newbros == {3}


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
    t = lambda d, h: datetime(2026, 12, d, h, tzinfo=UTC)  # noqa: E731
    rows = [dict(character_id=10, date=t(2, 1), ref_type="bounty_prizes", reason="1: 4"),
            dict(character_id=10, date=t(2, 9), ref_type="ess_escrow_transfer", reason=None),
            dict(character_id=10, date=t(5, 1), ref_type="agent_mission_reward", reason=None),
            dict(character_id=10, date=t(6, 1), ref_type="player_donation", reason=None)]
    assert score_pve(rows, players, DEFAULT_WINDOW, CORP) == [Score(1, 2, 2.0)]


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
    job = lambda i, st, dur: dict(job_id=i, installer_id=10, status=st, end_date=t, duration=dur)  # noqa: E731
    rows = [job(1, "delivered", 7200), job(1, "delivered", 7200), job(2, "ready", 600),
            job(3, "cancelled", 7200), job(4, "active", 7200)]
    # job 4 is "active" but SeatDb only returns active jobs whose end_date has passed
    assert score_industry(rows, players, DEFAULT_WINDOW, CORP) == [Score(1, 2.5, 3)]


def st(pid, r, newbro=False):
    return Standing(pid, f"P{pid}", 20 - r, 0, r, newbro)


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


def test_utc_makes_db_datetimes_comparable():
    from moonbot.clients import _utc
    assert DEFAULT_WINDOW.contains(_utc(datetime(2026, 12, 2, 5)))
    assert _utc(date(2026, 12, 2)) == date(2026, 12, 2)


def test_category_embed_cutoff_medals_and_halves():
    from moonbot.event import CATEGORIES
    from moonbot.event_messages import build_category
    rows = [Standing(i, f"P{i}", 20 - i + 0.5, 0, i, i == 2) for i in range(1, 13)]
    d = build_category(CATEGORIES[3], rows, None, stale=False)["description"]
    assert d.startswith("🥇 P1") and "P2 🌱" in d and "19½" in d and "4. P4" in d
    assert d.index("raffle cut-off") > d.index("P10") and d.index("raffle cut-off") < d.index("P11")


def test_category_embed_empty_and_stale():
    from moonbot.event import CATEGORIES
    from moonbot.event_messages import build_category
    e = build_category(CATEGORIES[0], [], None, stale=True)
    assert e["description"] == "No activity yet" and "SeAT query failed" in e["footer"]["text"]


def test_draw_embed_shows_undrawn_prizes():
    from moonbot.event_messages import build_draw
    d = build_draw("jingle", [("Big", "Alice"), ("Small", None)])["description"]
    assert "Alice" in d and "not drawn" in d and "jingle" in d


class FakeDb:
    async def event_players(self):
        return [prow(1, 10, 10, CORP, "M")]

    async def event_mining(self, ids, w):
        return [dict(character_id=10, date=date(2026, 12, 2), group_id=450, category_id=25)]

    async def event_pve(self, ids, w):
        raise RuntimeError("db down")

    async def event_pvp(self, ids, w):
        return {"attackers": [], "victims": []}

    async def event_industry(self, ids, w):
        return []


def test_compute_marks_failed_category_stale():
    from moonbot.event_bot import EventManager
    from moonbot.store import Store
    m = EventManager(bot=None, seatdb=FakeDb(), store=Store(":memory:"), corp_id=CORP)
    standings, stale, players = asyncio.run(m.compute())
    assert standings["mining"][0].points == 1 and stale == {"pve"} and players.names == {1: "M"}
    assert "pve" not in standings


def test_window_from_settings():
    from moonbot.event_bot import EventManager
    from moonbot.store import Store
    store = Store(":memory:")
    m = EventManager(bot=None, seatdb=None, store=store, corp_id=CORP)
    assert m.window() == DEFAULT_WINDOW
    store.set("event_start", "2026-11-01T00:00:00+00:00")
    assert m.window().start == datetime(2026, 11, 1, tzinfo=UTC)


def test_refresh_after_window_end_freezes_and_keeps_failed_category():
    from moonbot.event_bot import EventManager
    from moonbot.store import Store
    store = Store(":memory:")
    store.save_standings("pve", [Standing(1, "M", 3, 0, 1, False)])
    m = EventManager(bot=None, seatdb=FakeDb(), store=store, corp_id=CORP)
    asyncio.run(m.refresh(datetime(2026, 12, 24, 12, tzinfo=UTC)))
    assert store.standings_frozen()
    assert store.standings("pve")[0].points == 3 and store.standings("mining")[0].points == 1
    asyncio.run(m.refresh(datetime(2026, 12, 25, 12, tzinfo=UTC)))  # no-op once frozen


def test_players_main_without_live_token_still_counts():
    p = build_players([prow(1, 11, 10, CORP, "Main")], CORP)  # main's token deleted in SeAT
    assert p.char_to_player == {11: 1} and p.names == {1: "Main"}


def test_industry_counts_finished_jobs_still_shown_active():
    players = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    t = datetime(2026, 12, 4, tzinfo=UTC)
    rows = [dict(job_id=7, installer_id=10, status="active", end_date=t, duration=7200)]
    assert score_industry(rows, players, DEFAULT_WINDOW, CORP) == [Score(1, 1, 1)]


class EmptyDb(FakeDb):
    async def event_mining(self, ids, w):
        return []

    async def event_pve(self, ids, w):
        return []


def _manager(db=None, store=None):
    from moonbot.event_bot import EventManager
    from moonbot.store import Store
    return EventManager(bot=None, seatdb=db or FakeDb(), store=store or Store(":memory:"), corp_id=CORP)


def test_dry_run_on_past_window_does_not_freeze_and_window_reset_unfreezes():
    m = _manager()
    assert m.set_window(datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 24, 11, tzinfo=UTC))
    asyncio.run(m.refresh(datetime(2026, 11, 30, tzinfo=UTC), allow_freeze=False))
    assert not m.store.standings_frozen() and m.store.standings("mining") == []  # Dec row outside Nov
    asyncio.run(m.freeze())
    assert m.store.standings_frozen()
    assert m.set_window(E_DEFAULT.start, E_DEFAULT.end)
    assert not m.store.standings_frozen() and m.store.standings("pve") == []


def test_window_change_refused_after_draw():
    m = _manager()
    m.store.add_draw("s", "t", "[]")
    assert not m.set_window(E_DEFAULT.start, E_DEFAULT.end)


def test_freeze_with_no_activity_sticks_and_runs_once():
    m = _manager(EmptyDb())
    assert asyncio.run(m.freeze()) is True
    assert m.store.standings_frozen()
    assert asyncio.run(m.freeze()) is False


def test_newbro_toggle_refused_after_freeze():
    m = _manager(EmptyDb())
    assert m.set_newbros(True)
    asyncio.run(m.freeze())
    assert not m.set_newbros(False) and m.newbro_tickets()


class BrokenChannel:
    def __init__(self):
        self.sent = 0

    async def send(self, *a, **k):
        self.sent += 1
        if self.sent > 1:
            raise RuntimeError("discord hiccup")


def test_draw_is_recorded_before_announcing():
    m = _manager()
    m.store.save_standings("pve", [Standing(1, "A", 3, 0, 1, False)], frozen=True)
    m.store.set("event_frozen", "1")
    import pytest
    with pytest.raises(RuntimeError):
        asyncio.run(m.run_draw(BrokenChannel(), ["Big"], "seed", pause=0))
    assert m.store.last_draw()["seed"] == "seed"


def test_seatdb_sessions_are_read_only():
    from moonbot.clients import SeatDb
    db = SeatDb("h", 3306, "seat", "u", "p")
    assert db.params["init_command"] == "SET SESSION TRANSACTION READ ONLY"


def test_item_weight_by_category_and_hull():
    from moonbot.event import item_weight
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
    from moonbot.event import price_cap
    assert price_cap(1_000) == 251_000 and price_cap(10_000_000) == 15_000_000


def _order(oid, type_id=2961, price=100.0, total=10, remain=10, state="active",
           char=10, loc=1, buy=0, day=3, duration=90, corp=0):
    return dict(character_id=char, order_id=oid, type_id=type_id, location_id=loc,
                is_buy_order=buy, price=price, volume_total=total, volume_remain=remain,
                issued=datetime(2026, 12, day, tzinfo=UTC), state=state, duration=duration,
                is_corporation=corp)


def _market(orders, self_sales=(), jita=None, approved=None, now=None):
    return {"orders": orders, "self_sales": list(self_sales), "station": 1,
            "approved": approved or {}, "now": now or datetime(2026, 12, 10, tzinfo=UTC),
            "doctrine": {2961, 582, 2488},
            "types": {2961: (7, 55, 2), 582: (6, 25, 1), 2488: (8, 85, 1)},
            "jita": jita or {2961: 100.0, 582: 100.0, 2488: 1.0}}


def test_market_filters_and_unit_rules():
    from moonbot.event import score_market
    p = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "M")], CORP)
    orders = [_order(1),                                          # active: 10
              _order(2, total=4, remain=0, state="expired"),      # sold out: 4
              _order(3, total=10, remain=7, state="cancelled"),   # sold part: 3
              _order(4, total=10, remain=6, state="expired"),     # expired rest: 4
              _order(5, buy=1), _order(6, loc=2), _order(7, type_id=999),
              _order(8, day=1, total=1, remain=1, char=11),       # alt, 1 Dec: 1
              _order(9, type_id=582, total=2, remain=1, char=11),  # hull weight 3 -> 6
              _order(10, type_id=2488, total=5000, remain=5000)]  # ammo -> 5
    old = _order(11)
    old["issued"] = datetime(2026, 11, 20, tzinfo=UTC)
    s = score_market(_market(orders + [old]), p, DEFAULT_WINDOW, CORP)
    assert s == [Score(1, 10 + 4 + 3 + 4 + 1 + 6 + 5, 4 + 3 + 4 + 1)]


def test_market_price_cap_scores_zero_even_if_sold():
    from moonbot.event import score_market
    p = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    s = score_market(_market([_order(1, price=251_001, total=10, remain=2, state="cancelled")]),
                     p, DEFAULT_WINDOW, CORP)
    assert s in ([], [Score(1, 0, 0)])


def test_market_own_alt_sales_deducted_and_floored():
    from moonbot.event import score_market
    p = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "M"),
                       prow(2, 20, 20, CORP, "X")], CORP)
    # buyer-side rows: character_id = buyer, client_id = seller
    sales = [dict(character_id=11, client_id=10, type_id=2961, quantity=50),   # own alt bought
             dict(character_id=20, client_id=10, type_id=2961, quantity=3)]    # other player
    s = score_market(_market([_order(1, total=10, remain=4, state="cancelled")], sales),
                     p, DEFAULT_WINDOW, CORP)
    assert s in ([], [Score(1, 0, 0)])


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


class MarketDb(FakeDb):
    async def event_orders(self, ids, station):
        return [_order(1, total=10, remain=10)]

    async def event_self_sales(self, ids, station, w, corp_id):
        return []

    async def type_info(self, ids):
        return {2961: (7, 55, 2)}


def test_market_configured_scores_without_jita_prices():
    m = _manager(MarketDb())
    m.store.set("event_market_station", "1")
    m.store.set_doctrine("module", [(2961, "1400mm Howitzer Artillery II")])
    standings, stale, _ = asyncio.run(m.compute())
    assert stale == {"pve"} and standings["market"][0].points == 10


def test_load_doctrine_and_configured():
    m = _manager()
    assert not m.market_configured()
    assert m.load_doctrine("module", MODULES_CSV) == 2
    m.store.set("event_market_station", "1")
    assert m.market_configured()


def test_market_active_order_past_expiry_counts_only_sold():
    from moonbot.event import score_market
    p = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    o = _order(1, total=10, remain=7, day=3, duration=1)   # expired 4 Dec, SeAT still says active
    s = score_market(_market([o], now=datetime(2026, 12, 10, tzinfo=UTC)), p, DEFAULT_WINDOW, CORP)
    assert s == [Score(1, 3, 3)]


def test_market_corp_order_bought_by_own_alt_is_deducted():
    from moonbot.event import score_market
    p = build_players([prow(1, 10, 10, CORP, "M"), prow(1, 11, 10, CORP, "M")], CORP)
    o = _order(1, total=10, remain=0, state="expired", corp=1)
    buys = [dict(character_id=11, client_id=CORP, type_id=2961, quantity=4)]
    s = score_market(_market([o], buys), p, DEFAULT_WINDOW, CORP)
    assert s == [Score(1, 6, 6)]


def test_market_approved_price_survives_jita_drop():
    from moonbot.event import newly_approved, score_market
    p = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    o = _order(1, price=14_000_000)
    assert newly_approved([o], {2961: 10_000_000.0}, {2961}, 1) == {1: 14_000_000}
    data = _market([o], jita={2961: 8_000_000.0})                  # cap now 12M
    assert score_market(data, p, DEFAULT_WINDOW, CORP) in ([], [Score(1, 0, 0)])
    data = _market([o], jita={2961: 8_000_000.0}, approved={1: 14_000_000.0})
    assert score_market(data, p, DEFAULT_WINDOW, CORP) == [Score(1, 10, 0)]
    o2 = dict(o, price=15_000_000)                                  # repriced above cap
    data = _market([o2], jita={2961: 8_000_000.0}, approved={1: 14_000_000.0})
    assert score_market(data, p, DEFAULT_WINDOW, CORP) in ([], [Score(1, 0, 0)])


class _Cur:
    def __init__(self, value):
        self.value = value

    def execute(self, sql):
        self.sql = sql

    def fetchone(self):
        return (self.value,)


def test_verify_read_only_refuses_writable_session():
    import pytest
    from moonbot.clients import verify_read_only
    verify_read_only(_Cur(1))
    with pytest.raises(RuntimeError):
        verify_read_only(_Cur(0))


def test_keepstar_query_shape():
    from moonbot.clients import keepstar_query
    sql, args = keepstar_query("")
    assert "type_id = 35834" in sql and "LIKE" not in sql and args == []
    sql, args = keepstar_query("Jita")
    assert "LIKE" in sql and "(type_id = 35834) DESC" in sql and args == ["%Jita%"]
    assert "AS orders" in sql and "character_orders" in sql


def test_ships_parser_rejects_module_export():
    import pytest
    from moonbot.doctrine import parse_ships_csv
    with pytest.raises(ValueError):
        parse_ships_csv(MODULES_CSV)


def test_load_doctrine_turns_csv_errors_into_value_error():
    import pytest
    m = _manager()
    with pytest.raises(ValueError):
        m.load_doctrine("module", "type_id,type_name\n1," + '"' + "x" * 200_000 + '"\n')


ESI_KM = {"killmail_id": 77, "killmail_time": "2026-12-03T20:53:03Z",
          "victim": {"character_id": 500, "corporation_id": 1, "ship_type_id": 587},
          "attackers": [{"character_id": 10, "final_blow": False, "damage_done": 10},
                        {"character_id": 900, "final_blow": True, "damage_done": 90},
                        {"faction_id": 500010, "final_blow": False, "damage_done": 0}]}


def test_zkill_rows_converts_esi_killmail():
    from moonbot.event import zkill_rows
    rows = zkill_rows([ESI_KM])
    assert rows["victims"] == [dict(killmail_id=77, character_id=500, corporation_id=1)]
    assert [(a["character_id"], a["final_blow"]) for a in rows["attackers"]] == [(10, False), (900, True)]
    assert rows["attackers"][0]["killmail_time"] == datetime(2026, 12, 3, 20, 53, 3, tzinfo=UTC)


def test_fleet_member_without_final_blow_scores_via_zkill():
    from moonbot.event import merge_pvp, zkill_rows
    p = build_players([prow(1, 10, 10, CORP, "M")], CORP)
    seat = {"attackers": [], "victims": []}
    assert score_pvp(merge_pvp(seat, zkill_rows([ESI_KM])), p, DEFAULT_WINDOW, CORP) == [Score(1, 1, 0)]


def test_merge_pvp_keeps_seat_rows_and_adds_only_new_killmails():
    from moonbot.event import merge_pvp
    t = datetime(2026, 12, 3, tzinfo=UTC)
    seat = {"attackers": [dict(killmail_id=1, character_id=10, final_blow=1, killmail_time=t)],
            "victims": [dict(killmail_id=1, character_id=500, corporation_id=1)]}
    zk = {"attackers": [dict(killmail_id=1, character_id=10, final_blow=0, killmail_time=t),
                        dict(killmail_id=2, character_id=10, final_blow=0, killmail_time=t)],
          "victims": [dict(killmail_id=1, character_id=500, corporation_id=1),
                      dict(killmail_id=2, character_id=501, corporation_id=1)]}
    m = merge_pvp(seat, zk)
    assert sorted((a["killmail_id"], a["final_blow"]) for a in m["attackers"]) == [(1, 1), (2, 0)]
    assert sorted(v["killmail_id"] for v in m["victims"]) == [1, 2]


def test_parse_zkill_refs_skips_bad_entries():
    from moonbot.clients import parse_zkill_refs
    data = [{"killmail_id": 5, "zkb": {"hash": "abc"}}, {"killmail_id": 6}, "junk", {"zkb": {"hash": "x"}}]
    assert parse_zkill_refs(data) == [(5, "abc", None)]
    assert parse_zkill_refs({"error": "x"}) == []


def test_parse_zkill_refs_keeps_full_killmails():
    from moonbot.clients import parse_zkill_refs
    full = dict(ESI_KM, zkb={"hash": "h"})
    [(kid, khash, km)] = parse_zkill_refs([full])
    assert (kid, khash) == (77, "h") and km["attackers"] == ESI_KM["attackers"] and "zkb" not in km


class _FakeZkill:
    def __init__(self, refs=None, fail=False):
        self.refs, self.fail = refs or [], fail

    async def kill_refs(self, corp_id, window):
        if self.fail:
            raise RuntimeError("zkill down")
        return self.refs


class _FakeEsi:
    def __init__(self):
        self.fetched = []

    async def killmail(self, kid, khash):
        self.fetched.append(kid)
        return dict(ESI_KM, killmail_id=kid)


class _FakeBot:
    def __init__(self, zkill):
        self.zkill, self.esi = zkill, _FakeEsi()


def test_event_pvp_fetches_new_killmails_once_and_caches():
    m = _manager()
    m.bot = _FakeBot(_FakeZkill([(77, "h1", None), (78, "h2", None)]))
    data = asyncio.run(m.event_pvp([10], DEFAULT_WINDOW))
    assert sorted({a["killmail_id"] for a in data["attackers"]}) == [77, 78]
    asyncio.run(m.event_pvp([10], DEFAULT_WINDOW))
    assert sorted(m.bot.esi.fetched) == [77, 78]          # second run used the cache


def test_event_pvp_uses_cache_when_zkill_is_down():
    m = _manager()
    m.store.save_killmail(77, ESI_KM)
    m.bot = _FakeBot(_FakeZkill(fail=True))
    data = asyncio.run(m.event_pvp([10], DEFAULT_WINDOW))
    assert {a["killmail_id"] for a in data["attackers"]} == {77}


def test_event_pvp_uses_full_killmails_from_zkill_without_esi():
    m = _manager()
    m.bot = _FakeBot(_FakeZkill([(77, "h1", dict(ESI_KM))]))
    data = asyncio.run(m.event_pvp([10], DEFAULT_WINDOW))
    assert {a["killmail_id"] for a in data["attackers"]} == {77} and m.bot.esi.fetched == []
    assert 77 in m.store.cached_killmails()
