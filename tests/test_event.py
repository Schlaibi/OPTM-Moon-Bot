import asyncio
from datetime import date, datetime

from moonbot.event import (DEFAULT_WINDOW, UTC, Score, Window, build_players, rank,
                           should_refresh)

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
