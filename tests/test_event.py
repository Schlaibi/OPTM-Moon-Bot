import asyncio
from datetime import date, datetime

from moonbot.event import (DEFAULT_WINDOW, UTC, Score, Window, rank, should_refresh)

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
