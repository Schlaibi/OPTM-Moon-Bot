from datetime import datetime, timezone

from moonbot import logic as L
from moonbot.store import Store

UTC = timezone.utc


def ev(t="MoonminingLaserFired", minute=0):
    return L.MoonEvent(t, datetime(2026, 11, 17, 9, minute, tzinfo=UTC), 42, moon_id=7,
                       ready_time=datetime(2026, 11, 17, 6, tzinfo=UTC), volumes=[1.5, 2.5])


def test_event_roundtrip_and_dedup():
    s = Store(":memory:")
    assert s.add_event(ev(), announced=False) == "new"
    assert s.add_event(ev(), announced=False) == "same"  # same key from another char
    assert s.add_event(ev(minute=5), announced=True) == "new"
    back = s.events_for(42)
    assert len(back) == 2 and back[0].volumes == [1.5, 2.5] and back[0].ready_time.tzinfo


def test_event_upgraded_when_ore_ids_arrive():
    s = Store(":memory:")
    s.add_event(ev(), announced=True)           # from SeAT API: no type ids
    with_ids = ev()
    with_ids.ore_types = [45490, 45491]
    assert s.add_event(with_ids, announced=True) == "updated"  # from SeAT DB
    assert s.events_for(42)[0].ore_types == [45490, 45491]
    assert s.add_event(with_ids, announced=True) == "same"


def test_settings_messages_names():
    s = Store(":memory:")
    s.set("a", "1"); assert s.get("a") == "1"
    s.set("a", None); assert s.get("a", "x") == "x"
    s.set_status_message(42, 1, 2); assert s.status_messages() == {42: (1, 2)}
    s.drop_status_message(42); assert s.status_messages() == {}
    s.save_names({7: "Moon"}); assert s.names([7, 8]) == {7: "Moon"}
    assert s.moon_ores(7) is None
    s.set_moon_ores(7, [45501, 45491]); assert s.moon_ores(7) == [45491, 45501]


def test_parse_structure_filters_athanor():
    raw = {"structure_id": 42, "fuel_expires": "2026-12-10 12:00:00",
           "info": {"name": "XX-TEST - Test Refinery"}, "type": {"typeID": 35835},
           "solar_system": {"name": "XX-TEST"},
           "services": [{"name": "Moon Drilling", "state": "offline"}]}
    s = L.parse_structure(raw)
    assert s.name.startswith("XX-TEST") and s.fuel_expires.day == 10 and not s.drill_online
    assert L.parse_structure({**raw, "type": {"typeID": 81826}}) is None  # Metenox
    assert L.parse_structure({**raw, "fuel_expires": None}).fuel_expires is None


def test_watch_list_and_structures_seen():
    s = Store(":memory:")
    assert s.watched() == {}
    s.add_watched(99, 98000001, "Rented - Moon Thing", "tester")
    assert s.watched() == {99: (98000001, "Rented - Moon Thing")}
    assert s.remove_watched(99) and not s.remove_watched(99)
    e1 = ev(minute=1); e1.structure_name = "Old name"
    e2 = ev(minute=2); e2.structure_name = "New name"
    s.add_event(e1, True); s.add_event(e2, True)
    assert s.structures_seen()[42].structure_name == "New name"


def test_standings_replace_and_freeze():
    from moonbot.event import Standing
    s = Store(":memory:")
    s.save_standings("pve", [Standing(1, "A", 3, 0, 1, False)])
    s.save_standings("pve", [Standing(2, "B", 5, 0, 1, True)])
    assert [x.player_id for x in s.standings("pve")] == [2] and not s.standings_frozen()
    assert s.standings("pve")[0].newbro is True
    s.save_standings("pve", [Standing(2, "B", 6, 0, 1, True)], frozen=True)
    s.save_standings("pve", [Standing(3, "C", 9, 0, 1, False)])
    assert s.standings("pve")[0].points == 6 and s.standings_frozen()


def test_event_messages_and_draws():
    s = Store(":memory:")
    s.set_event_message("header", 5, 50)
    s.set_event_message("header", 5, 51)
    assert s.event_messages() == {"header": (5, 51)}
    assert s.last_draw() is None
    s.add_draw("seed", "pve · A", '[["Big", 1]]')
    assert s.last_draw()["seed"] == "seed"


def test_doctrine_replace_per_source():
    s = Store(":memory:")
    s.set_doctrine("module", [(1, "a"), (2, "b")])
    s.set_doctrine("ship", [(3, "c")])
    s.set_doctrine("module", [(2, "b")])
    assert s.doctrine_ids() == {2, 3} and s.doctrine_counts() == {"module": 1, "ship": 1}


def test_killmail_cache_roundtrip():
    s = Store(":memory:")
    s.save_killmail(5, {"killmail_id": 5, "attackers": []})
    assert s.cached_killmails() == {5: {"killmail_id": 5, "attackers": []}}
