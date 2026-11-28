import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from helpers import make_row

from lineups_agent.bbm import BbmProjections, BbmUnavailable, make_source, parse_day
from lineups_agent.config import ClaudeConfig

FIXTURE = Path(__file__).resolve().parent / "fixtures/bbm/day_2026-11-27.json"
D = date(2026, 11, 27)


def row(name: str, team: str):
    return replace(make_row("1", ("PG",)), name=name, nba_team=team)


@pytest.fixture
def day():
    return parse_day(json.loads(FIXTURE.read_text()))


def test_value_by_name_and_team(day):
    assert day.value_for(row("Jeremiah Fears", "NOP")) == 0.08
    assert day.value_for(row("Nikola Jokić", "DEN")) == 1.02  # accents ignored
    assert day.value_for(row("Danny Wolf", "BKN")) == -0.34


def test_no_game_is_unprojected(day):
    assert day.value_for(row("Harrison Ingram", "SAS")) is None


def test_unknown_player_is_unprojected(day):
    assert day.value_for(row("Nobody Atall", "LAL")) is None


def test_unique_name_matches_across_teams(day):
    # Just traded: Yahoo already shows the new team, BBM the old one.
    assert day.value_for(row("Jordan Poole", "LAL")) == -0.33


def test_same_name_on_two_teams_needs_the_team():
    payload = {
        "data": {
            "rows": [
                {"games": 1, "projection": {"name": "Jalen Williams", "nba_team": "OKC", "value": 0.5}},
                {"games": 1, "projection": {"name": "Jalen Williams", "nba_team": "PHX", "value": -0.4}},
            ]
        }
    }
    day = parse_day(payload)
    assert day.value_for(row("Jalen Williams", "PHX")) == -0.4
    assert day.value_for(row("Jalen Williams", "OKC")) == 0.5
    assert day.value_for(row("Jalen Williams", "LAL")) is None


def test_shortened_and_suffixed_names_match_within_the_team():
    payload = {
        "data": {
            "rows": [
                {"games": 1, "projection": {"name": "Nickeil Alexander-Walker", "nba_team": "ATL", "value": 0.2}},
                {"games": 1, "projection": {"name": "Mikel Brown", "nba_team": "POR", "value": -0.1}},
            ]
        }
    }
    day = parse_day(payload)
    assert day.value_for(row("N. Alexander-Walker", "ATL")) == 0.2
    assert day.value_for(row("Mikel Brown Jr.", "POR")) == -0.1
    assert day.value_for(row("N. Alexander-Walker", "BOS")) is None


def test_malformed_rows_are_skipped():
    payload = {"data": {"rows": [{"games": 1}, {"games": 1, "projection": {"name": "A B", "nba_team": "LAL", "value": "x"}}]}}
    assert parse_day(payload).value_for(row("A B", "LAL")) is None


def test_no_data_raises_with_notices():
    with pytest.raises(BbmUnavailable, match="bbm needs login"):
        parse_day({"data": None, "notices": ["bbm needs login"]})


def test_fetch_errors_become_unavailable():
    def boom(d, refresh):
        raise RuntimeError("server died")

    with pytest.raises(BbmUnavailable, match="RuntimeError: server died"):
        BbmProjections("uv", "/x", fetch=boom).day(D)


FETCHED = datetime(2026, 11, 27, 7, 39, tzinfo=UTC)  # the fixture's ages[].fetched_at


def recording(fail_refresh=False):
    seen = []

    def fetch(d, refresh):
        seen.append((d, refresh))
        if refresh and fail_refresh:
            raise RuntimeError("bbm down")
        return json.loads(FIXTURE.read_text())

    return seen, fetch


def test_cached_data_used_without_max_age():
    seen, fetch = recording()
    BbmProjections("uv", "/x", fetch=fetch, clock=lambda: FETCHED + timedelta(hours=2)).day(D)
    assert seen == [(D, False)]


def test_fresh_enough_data_not_reloaded():
    seen, fetch = recording()
    src = BbmProjections("uv", "/x", fetch=fetch, clock=lambda: FETCHED + timedelta(minutes=30))
    src.day(D, max_age=timedelta(minutes=45))
    assert seen == [(D, False)]


def test_old_data_reloaded_before_a_game():
    seen, fetch = recording()
    src = BbmProjections("uv", "/x", fetch=fetch, clock=lambda: FETCHED + timedelta(minutes=50))
    src.day(D, max_age=timedelta(minutes=45))
    assert seen == [(D, False), (D, True)]


def test_failed_reload_keeps_cached_data():
    seen, fetch = recording(fail_refresh=True)
    src = BbmProjections("uv", "/x", fetch=fetch, clock=lambda: FETCHED + timedelta(hours=1))
    day = src.day(D, max_age=timedelta(minutes=45))
    assert seen == [(D, False), (D, True)]
    assert day.value_for(row("Jeremiah Fears", "NOP")) == 0.08


def test_timeout_becomes_unavailable(monkeypatch):
    src = BbmProjections("uv", "/x", timeout_s=0.01)

    async def slow(args):
        import asyncio

        await asyncio.sleep(1)

    monkeypatch.setattr(src, "_call", slow)
    with pytest.raises(BbmUnavailable, match="timed out"):
        src.day(D)


def test_make_source_needs_the_plugin():
    assert make_source(ClaudeConfig(h2h_advisor_dir=None)) is None
    assert isinstance(make_source(ClaudeConfig(h2h_advisor_dir="/p", uv="uv")), BbmProjections)


def test_works_inside_a_running_event_loop(monkeypatch):
    # Playwright's sync API runs an event loop in the calling thread.
    import asyncio

    src = BbmProjections("uv", "/x", clock=lambda: FETCHED)

    async def fake_call(args):
        return json.loads(FIXTURE.read_text())

    monkeypatch.setattr(src, "_call", fake_call)

    async def inside_loop():
        return src.day(D)

    day = asyncio.run(inside_loop())
    assert day.value_for(row("Jeremiah Fears", "NOP")) == 0.08


# --- review fixes: stale data, short pre-game calls, no escaping errors ----------


def payload_at(fetched: datetime, notices=()):
    p = json.loads(FIXTURE.read_text())
    p["ages"] = [{"source": "bbm:day:2026-11-27", "fetched_at": fetched.isoformat(), "stale": False}]
    p["notices"] = list(notices)
    return p


def test_needs_login_notice_is_unavailable_even_with_cached_rows():
    p = payload_at(FETCHED, ["bbm needs login: session expired"])
    src = BbmProjections("uv", "/x", fetch=lambda d, r: p, clock=lambda: FETCHED)
    with pytest.raises(BbmUnavailable, match="needs login"):
        src.day(D)


def test_data_older_than_six_hours_is_unavailable():
    p = payload_at(FETCHED, ["browser busy in another session; showing cached data"])
    src = BbmProjections("uv", "/x", fetch=lambda d, r: p, clock=lambda: FETCHED + timedelta(hours=7))
    with pytest.raises(BbmUnavailable, match="7 h old"):
        src.day(D)


def test_failed_refresh_parse_keeps_cached_data():
    good = payload_at(FETCHED)
    calls = []

    def fetch(d, refresh):
        calls.append(refresh)
        return {"data": None, "notices": ["parse error"]} if refresh else good

    src = BbmProjections("uv", "/x", fetch=fetch, clock=lambda: FETCHED + timedelta(hours=1))
    day = src.day(D, max_age=timedelta(minutes=45))
    assert calls == [False, True]
    assert day.value_for(row("Jeremiah Fears", "NOP")) == 0.08


def test_pregame_calls_use_the_short_timeout(monkeypatch):
    seen = []
    src = BbmProjections("uv", "/x", clock=lambda: FETCHED + timedelta(hours=1))

    def fake(d, refresh, timeout_s):
        seen.append((refresh, timeout_s))
        return payload_at(FETCHED)

    monkeypatch.setattr(src, "_mcp_fetch", fake)
    src.day(D, max_age=timedelta(minutes=45))
    src.day(D)
    assert seen == [(False, 30.0), (True, 30.0), (False, 120.0)]


def test_timeout_is_a_bbm_timeout(monkeypatch):
    from lineups_agent.bbm import BbmTimeout

    src = BbmProjections("uv", "/x", timeout_s=0.01)

    async def slow(args):
        import asyncio

        await asyncio.sleep(1)

    monkeypatch.setattr(src, "_call", slow)
    with pytest.raises(BbmTimeout):
        src.day(D)


def test_base_exceptions_from_the_worker_become_unavailable(monkeypatch):
    src = BbmProjections("uv", "/x")

    async def cancelled(args):
        raise BaseExceptionGroup("mcp", [KeyboardInterrupt()])

    monkeypatch.setattr(src, "_call", cancelled)
    with pytest.raises(BbmUnavailable):
        src.day(D)
