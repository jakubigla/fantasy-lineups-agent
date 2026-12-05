from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from lineups_agent.models import Fills, Verdict
from lineups_agent.state import StateStore, watch_pages

D1 = date(2026, 11, 26)
D2 = date(2026, 11, 27)
T0 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "sub" / "state.sqlite3")
    yield s
    s.close()


def test_saved_lineup_round_trip(store):
    assert store.saved_lineup("51006", D1) is None
    store.save_lineup("51006", D1, {"PG": "1", "C": "2"})
    assert store.saved_lineup("51006", D1) == {"PG": "1", "C": "2"}
    store.save_lineup("51006", D1, {"PG": "3"})
    assert store.saved_lineup("51006", D1) == {"PG": "3"}
    assert store.saved_lineup("51006", D2) is None


def test_shadow_league_key(store):
    store.save_lineup("shadow:51006", D1, {"PG": "1"})
    assert store.saved_lineup("shadow:51006", D1) == {"PG": "1"}
    assert store.saved_lineup("51006", D1) is None


def test_cache_hit_only_on_same_hash(store):
    store.cache_answer("1", D1, "h1", '{"a": 1}')
    assert store.cached_answer("1", D1, "h1") == '{"a": 1}'
    assert store.cached_answer("1", D1, "h2") is None
    assert store.cached_answer("2", D1, "h1") is None
    assert store.cached_answer("1", D2, "h1") is None


def test_latest_settings_are_each_leagues_newest_settings_answer_in_the_window(store):
    store.cache_answer("1", date(2026, 12, 1), "settings:3", '{"v": "too old"}')
    store.cache_answer("1", date(2026, 12, 4), "settings:3", '{"v": "newest"}')
    store.cache_answer("1", date(2026, 12, 3), "settings:3", '{"v": "older"}')
    store.cache_answer("2", date(2026, 12, 2), "settings:9", '{"v": "league 2"}')
    store.cache_answer("3", date(2026, 12, 4), "abc123", '{"v": "a Claude answer"}')
    assert store.latest_settings(date(2026, 12, 2)) == {
        "1": '{"v": "newest"}',
        "2": '{"v": "league 2"}',
    }


def test_bump_counts_per_day(store):
    assert store.count("claude", D1) == 0
    assert [store.bump("claude", D1) for _ in range(3)] == [1, 2, 3]
    assert store.count("claude", D1) == 3
    assert store.bump("claude", D2) == 1
    assert store.bump("pages:h2h", D1) == 1


def test_alert_allowed_window(store):
    assert store.alert_allowed("k", T0) is True
    assert store.alert_allowed("k", T0 + timedelta(hours=5, minutes=59)) is False
    assert store.alert_allowed("k", T0 + timedelta(hours=6)) is True
    assert store.alert_allowed("other", T0) is True


def test_events_ordered_and_filtered(store):
    store.log("b", {"n": 2}, T0 + timedelta(hours=1))
    store.log("a", {"n": 1}, T0)
    store.log("a", {"n": 3}, T0 + timedelta(hours=1))
    ev = store.events(T0)
    assert [e["payload"]["n"] for e in ev] == [1, 2, 3]
    assert ev[0]["at"] == T0 and ev[0]["at"].tzinfo is not None
    assert [e["kind"] for e in store.events(T0, kinds=["a"])] == ["a", "a"]
    assert len(store.events(T0 + timedelta(minutes=1))) == 2


def test_log_rejects_naive(store):
    with pytest.raises(ValueError):
        store.log("a", {}, datetime(2026, 11, 26, 12, 0))
    with pytest.raises(ValueError):
        store.alert_allowed("k", datetime(2026, 11, 26, 12, 0))


def test_persists_across_open(tmp_path):
    p = tmp_path / "s.sqlite3"
    a = StateStore(p)
    a.bump("claude", D1)
    a.close()
    b = StateStore(p)
    assert b.count("claude", D1) == 1
    b.close()


def test_page_counter_per_account_per_day(store):
    today = [D1]
    counter = store.page_counter(lambda: today[0])
    assert counter("h2h") == 1
    assert counter("h2h") == 2
    assert counter("roto") == 1
    assert store.count("pages:h2h", D1) == 2
    today[0] = D2
    assert counter("h2h") == 1


def test_latest_fills_on_or_before_the_date(store):
    a = Fills(started=frozenset({"1"}), benched=frozenset({"2"}))
    b = Fills(started=frozenset(), benched=frozenset({"3"}))
    assert store.latest_fills("51006", D1) is None
    store.save_fills("51006", D1, a)
    store.save_fills("51006", D1 + timedelta(days=2), b)
    assert store.latest_fills("51006", D1 - timedelta(days=1)) is None
    assert store.latest_fills("51006", D1) == a
    assert store.latest_fills("51006", D2) == a
    assert store.latest_fills("51006", D1 + timedelta(days=5)) == b
    assert store.latest_fills("other", D2) is None


def test_bump_adds_a_count_at_once(store):
    d = date(2026, 12, 1)
    assert store.bump("x_posts", d, by=25) == 25
    assert store.bump("x_posts", d, by=0) == 25
    assert store.bump("x_posts", d) == 26
    assert store.count("x_posts", d) == 26


def test_named_values_round_trip_and_persist(tmp_path):
    s = StateStore(tmp_path / "s.db")
    assert s.value("x:user:someone") is None
    s.set_value("x:user:someone", "12")
    s.set_value("x:user:someone", "13")
    s.close()
    s = StateStore(tmp_path / "s.db")
    assert s.value("x:user:someone") == "13"
    s.close()


def test_a_cleared_value_is_gone_and_clearing_twice_is_fine(store):
    store.set_value("x:since:search:q", "12")
    store.set_value("x:since:search:other", "13")
    store.clear_value("x:since:search:q")
    store.clear_value("x:since:search:q")
    assert store.value("x:since:search:q") is None
    assert store.value("x:since:search:other") == "13"


def test_lineup_pages_are_the_pages_less_the_watch_passes(store):
    store.bump("pages:roto", D1, 300)
    store.bump(watch_pages("roto"), D1, 96)
    assert (store.lineup_pages("roto", D1), store.lineup_pages("roto", D2)) == (204, 0)
    assert watch_pages("roto") == "pages:roto:watch" and store.lineup_pages("h2h", D1) == 0


# 28 Nov to 4 Dec 2026, the roto lineups' pages a day, 4 Dec (yesterday on 5 Dec) first: the
# restarts and live checks of 4 Dec read 569, and the reserve (then the busiest day + 40 = 609)
# went over the cap of 600, so the watch passes read nothing for a week (#88).
WEEK_TO_4_DEC = {1: 569, 2: 100, 3: 180, 4: 286, 5: 137, 6: 221, 7: 308}


@pytest.mark.parametrize(
    ("week", "reserve"),
    [
        ({}, 120),  # no use yet: the floor
        ({1: 70, 3: 60}, 120),  # the second busiest, 60 + 40, is under the floor
        ({1: 90, 3: 81}, 121),  # 81 + 40
        ({1: 600, 2: 100, 3: 100, 4: 100, 5: 100, 6: 100, 7: 100}, 140),  # one day at the cap
        ({1: 569, 2: 500, 3: 100}, 540),  # two heavy days: the second still counts
        (WEEK_TO_4_DEC, 348),  # 308 + 40, not 569 + 40
        ({1: 300}, 340),  # one day with pages (a fresh install, a week off): it counts
        ({5: 300, 6: 0}, 340),  # a day without pages is no day to rank
        ({1: 300, 7: 200}, 240),  # the week's last day still counts (alone, 300 would: 340)
        ({1: 300, 8: 200}, 340),  # older days do not (counted, 200 would: 240)
        ({0: 200, 1: 300}, 340),  # nor does today, still under way (counted: 240)
    ],
)
def test_the_lineups_reserve_is_their_second_busiest_day_this_week_plus_a_margin(
    store, week, reserve
):
    today = date(2026, 12, 10)
    for days_ago, pages in week.items():
        store.bump("pages:roto", today - timedelta(days=days_ago), pages + 50)
        store.bump(watch_pages("roto"), today - timedelta(days=days_ago), 50)  # not the lineups'
    assert store.lineup_reserve("roto", today, floor=120, margin=40) == reserve
    assert store.lineup_reserve("h2h", today, floor=120, margin=40) == 120  # per account


def _verdict(key="lineup|h2h|1001|2026-11-26|1:PG>BN", verdict="agree", note="", hour=12):
    return Verdict(
        key,
        "lineup",
        "h2h",
        "1001",
        D1,
        verdict,
        note,
        T0.replace(hour=hour),  # type: ignore[arg-type]
    )


def test_a_verdict_round_trips_and_a_second_one_on_its_key_replaces_it(tmp_path):
    path = tmp_path / "state.sqlite3"
    s = StateStore(path)
    s.set_verdict(_verdict(hour=12))
    s.set_verdict(_verdict(key="add|roto|1002|2026-11-26|7|", hour=11))
    s.set_verdict(_verdict(verdict="disagree", note="I'd start him", hour=13))
    s.close()
    again = StateStore(path)  # the table survives a reopen
    found = again.verdicts()
    again.close()
    assert [(v.key, v.verdict, v.note) for v in found] == [
        ("add|roto|1002|2026-11-26|7|", "agree", ""),
        ("lineup|h2h|1001|2026-11-26|1:PG>BN", "disagree", "I'd start him"),
    ]
    assert found[1].fdate == D1 and found[1].at == T0.replace(hour=13)


@pytest.mark.parametrize("field", ["kind", "verdict"])
def test_a_verdict_of_an_unknown_kind_or_value_is_refused(store, field):
    with pytest.raises(ValueError):
        store.set_verdict(replace(_verdict(), **{field: "maybe"}))
    assert store.verdicts() == []


def test_a_verdict_needs_an_aware_time(store):
    with pytest.raises(ValueError):
        store.set_verdict(replace(_verdict(), at=datetime(2026, 11, 26, 12)))
