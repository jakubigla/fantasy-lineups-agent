"""A watch pass's Basketball Monster read (bbm.reader): once a pass, each page at most
hourly per league and date, never raising; a fake bbm session over h2h-advisor's
fixtures."""

import json
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.bbm import reader as bbm_reader
from lineups_agent.bbm import urls
from lineups_agent.bbm.parsers import ParseError, parse_page
from lineups_agent.bbm.reader import (
    LOGIN_ALERT,
    NEEDS_LOGIN,
    NOT_CONFIGURED,
    OK,
    BbmReader,
    projections_from,
)
from lineups_agent.bbm.source import BbmStateError
from lineups_agent.browser.session import BrowserBusy, NeedsLogin, PageBudgetExceeded
from lineups_agent.models import BbmProjections
from lineups_agent.signals import health
from lineups_agent.state import StateStore

FIXTURES = Path(__file__).parent / "fixtures" / "bbm"
DAILY = parse_page((FIXTURES / "daily_2026-11-25.html").read_text(encoding="utf-8"), "day")
ROS = parse_page((FIXTURES / "ros.html").read_text(encoding="utf-8"), "ros")
FDATE = date(2026, 11, 25)
NOW = datetime(2026, 11, 26, 3, 0, tzinfo=UTC)
LEAGUE = "30101"
WARSAW = ZoneInfo("Europe/Warsaw")  # the daemon writes its start in its own zone


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


class Bbm:
    """The bbm session's opener and ``source.read`` in one: what was opened and read, and
    an error to raise on entering or on reading a scope."""

    def __init__(self, monkeypatch, enter: Exception | None = None, **fail: Exception) -> None:
        self.enter, self.fail = enter, fail
        self.opened = 0
        self.reads: list[tuple[str, str, date | None]] = []
        monkeypatch.setattr(bbm_reader.source, "read", self.read)

    @contextmanager
    def __call__(self):
        self.opened += 1
        if self.enter is not None:
            raise self.enter
        sent = [("GET", urls.PROJECTIONS_PAGE["day"], "sent")]
        yield object(), sent

    def read(self, session, scope, league, day=None):
        self.reads.append((scope, league, day))
        if scope in self.fail:
            raise self.fail[scope]
        return DAILY if scope == "day" else ROS


def reader(store, bbm, *, league=LEAGUE, now=NOW, fdate=FDATE, requests=None, alerts=None):
    return BbmReader(
        store,
        bbm,
        league,
        fdate,
        now,
        requests if requests is not None else [],
        (lambda *a: alerts.append(a)) if alerts is not None else None,
    )


def test_both_pages_are_read_in_one_session_once_a_pass(store, monkeypatch):
    bbm, requests = Bbm(monkeypatch), []
    read = reader(store, bbm, requests=requests)
    assert not read.asked
    got = read()
    assert bbm.opened == 1 and bbm.reads == [("day", LEAGUE, FDATE), ("ros", LEAGUE, None)]
    assert got == BbmProjections(DAILY.rows, NOW, ROS.rows, NOW)
    assert (read.status, read.asked) == (OK, True)
    assert requests == [("GET", urls.PROJECTIONS_PAGE["day"], "sent")]
    assert read() is got and bbm.opened == 1  # once a pass


def test_a_page_read_within_the_hour_comes_from_the_state_db(store, monkeypatch):
    bbm = Bbm(monkeypatch)
    reader(store, bbm)()
    later = reader(store, bbm, now=NOW + timedelta(minutes=59))
    got = later()
    assert bbm.opened == 1 and later.status == OK
    assert got == BbmProjections(DAILY.rows, NOW, ROS.rows, NOW)  # read at its first read


@pytest.mark.parametrize(
    ("change", "scopes"),
    [
        ({"now": NOW + timedelta(hours=1)}, ["day", "ros"]),
        ({"now": NOW - timedelta(minutes=1)}, ["day", "ros"]),  # a clock moved back
        ({"league": "703"}, ["day", "ros"]),
        ({"fdate": FDATE + timedelta(days=1)}, ["day"]),  # the season's page has no date
    ],
)
def test_a_page_is_read_again_an_hour_on_or_for_another_league_or_date(
    store, monkeypatch, change, scopes
):
    bbm = Bbm(monkeypatch)
    reader(store, bbm)()
    bbm.reads.clear()
    reader(store, bbm, **change)()
    assert [s for s, _, _ in bbm.reads] == scopes


def test_a_cache_entry_that_does_not_read_is_read_again(store, monkeypatch):
    store.set_value("bbm:day", json.dumps({"league": LEAGUE}))
    store.set_value("bbm:ros", "not json")
    bbm = Bbm(monkeypatch)
    assert reader(store, bbm)() is not None and len(bbm.reads) == 2


def test_without_a_league_bbm_is_never_opened(store, monkeypatch):
    bbm = Bbm(monkeypatch)
    for read in (reader(store, bbm, league=None), reader(store, None)):
        assert read() is None and read.status == NOT_CONFIGURED
    assert bbm.opened == 0


def test_logged_out_is_a_login_alert_and_no_projections(store, monkeypatch):
    alerts: list[tuple] = []
    bbm = Bbm(monkeypatch, day=NeedsLogin("bbm", "logged out of Basketball Monster"))
    requests: list = []
    read = reader(store, bbm, alerts=alerts, requests=requests)
    assert read() is None and read.status == NEEDS_LOGIN
    ((key, title, body, at),) = alerts
    assert key == LOGIN_ALERT and "lineups login bbm" in body and at == NOW
    assert "logged out of Basketball Monster" in body and "Basketball Monster" in title
    assert requests  # what the session sent before it saw the login page is kept


def test_a_login_with_no_alert_sink_still_goes_on(store, monkeypatch):
    bbm = Bbm(monkeypatch, enter=NeedsLogin("bbm", "login page"))
    assert reader(store, bbm)() is None


@pytest.mark.parametrize(
    ("enter", "fail", "why"),
    [
        (BrowserBusy(), {}, "browser busy"),
        (None, {"day": BbmStateError("BBM page shows league '703'")}, "league '703'"),
        (None, {"day": RuntimeError("Chrome went away")}, "Chrome went away"),
    ],
)
def test_any_other_failure_is_a_status_never_a_raise(store, monkeypatch, enter, fail, why):
    read = reader(store, Bbm(monkeypatch, enter=enter, **fail))
    assert read() is None
    assert read.status.startswith("could not read BBM: ") and why in read.status


def test_a_page_read_before_a_failure_is_kept(store, monkeypatch):
    bbm = Bbm(monkeypatch, ros=BbmStateError("filter 'MyPlayers'"))
    read = reader(store, bbm)
    assert read() == BbmProjections(DAILY.rows, NOW, (), None)
    assert "filter 'MyPlayers'" in read.status
    bbm.reads.clear()
    bbm.fail = {}
    later = reader(store, bbm, now=NOW + timedelta(minutes=5))
    # Today's page is still fresh, and the season page's failure is remembered.
    assert later() == BbmProjections(DAILY.rows, NOW, (), None)
    assert bbm.reads == [] and later.status == read.status
    reader(store, bbm, now=NOW + timedelta(hours=1))()
    assert bbm.reads == [("day", LEAGUE, FDATE), ("ros", LEAGUE, None)]


@pytest.mark.parametrize(
    ("enter", "fail", "status"),
    [
        (NeedsLogin("bbm", "login page"), {}, NEEDS_LOGIN),
        (None, {"day": NeedsLogin("bbm", "logged out")}, NEEDS_LOGIN),
        (None, {"day": ParseError("daily", "no player table")}, "no player table"),
        (None, {"day": BbmStateError("BBM page shows league '703'")}, "league '703'"),
        (BrowserBusy(), {}, "browser busy"),
        (PageBudgetExceeded("bbm"), {}, "daily page budget spent"),
    ],
)
def test_a_failed_read_counts_as_one_for_the_hour(store, monkeypatch, enter, fail, status):
    alerts: list[tuple] = []
    bbm = Bbm(monkeypatch, enter=enter, **fail)
    first = reader(store, bbm, alerts=alerts)
    assert first() is None and status in first.status
    opened, logins = bbm.opened, len(alerts)
    assert opened == 1
    bbm.enter, bbm.fail = None, {}
    second = reader(store, bbm, now=NOW + timedelta(minutes=59), alerts=alerts)
    assert second() is None
    assert second.status == first.status  # the remembered status, Chrome not opened
    assert bbm.opened == opened and len(alerts) == logins  # login:bbm: no second alert
    for change in ({"now": NOW + timedelta(hours=1)}, {"league": "703"}):
        again = reader(store, bbm, **change)
        assert again() is not None and again.status == OK


def test_a_failure_remembered_for_one_page_is_reported_beside_the_other_read(store, monkeypatch):
    bbm = Bbm(monkeypatch, day=BbmStateError("date 2026-11-24"))
    reader(store, bbm)()
    # The season page failed too (never reached): both remembered.
    assert json.loads(store.value("bbm:ros"))["failed"] == "could not read BBM: date 2026-11-24"
    store.set_value("bbm:ros", "")  # the season page forgotten: read it now
    bbm.reads.clear()
    bbm.fail = {}
    read = reader(store, bbm, now=NOW + timedelta(minutes=10))
    assert read() == BbmProjections((), None, ROS.rows, NOW + timedelta(minutes=10))
    assert bbm.reads == [("ros", LEAGUE, None)]
    assert read.status == "could not read BBM: date 2026-11-24"


def test_a_season_page_still_fresh_is_kept_when_todays_read_fails(store, monkeypatch):
    bbm = Bbm(monkeypatch)
    reader(store, bbm)()
    bbm.fail = {"day": BbmStateError("date 2026-11-25, wanted 2026-11-26")}
    read = reader(store, bbm, fdate=FDATE + timedelta(days=1), now=NOW + timedelta(minutes=5))
    assert read() == BbmProjections((), None, ROS.rows, NOW)
    assert "wanted 2026-11-26" in read.status


def test_only_a_season_page_read_gives_no_today():
    got = BbmProjections((), None, ROS.rows[:1], NOW)
    assert projections_from(json.loads(json.dumps(asdict(got), default=str))) == got


def test_projections_round_trip_as_json():
    tagged = next(r for r in DAILY.rows if r.tags)
    got = BbmProjections((tagged, replace(tagged, status=None)), NOW, ROS.rows[:3], NOW)
    raw = json.loads(json.dumps(asdict(got), default=str))
    assert projections_from(raw) == got
    assert projections_from(None) is None


def test_a_read_that_fails_now_reports_its_own_status_over_a_remembered_one(store, monkeypatch):
    bbm = Bbm(monkeypatch, day=BbmStateError("date 2026-11-24"))
    reader(store, bbm)()
    store.set_value("bbm:ros", "")  # the season page forgotten: read it now, and it fails
    bbm.enter, bbm.fail = BrowserBusy(), {}
    read = reader(store, bbm, now=NOW + timedelta(minutes=10))
    assert read() is None and read.status == "could not read BBM: browser busy in another session"


def test_a_failure_kept_from_before_a_restart_is_read_again(store, monkeypatch):
    # The owner ships a parser fix for a changed BBM layout and restarts the daemon: the next
    # add call tries the fixed code, not the failure kept from the old one (#153).
    bbm = Bbm(monkeypatch, day=ParseError("daily", "no player table"))
    reader(store, bbm)()
    store.set_value(health.STARTED, (NOW + timedelta(minutes=10)).astimezone(WARSAW).isoformat())
    bbm.fail, requests, later = {}, [], NOW + timedelta(minutes=15)
    bbm.reads.clear()
    read = reader(store, bbm, now=later, requests=requests)
    got = read()
    assert bbm.opened == 2 and len(requests) == 1
    assert bbm.reads == [("day", LEAGUE, FDATE), ("ros", LEAGUE, None)]
    assert got == BbmProjections(DAILY.rows, later, ROS.rows, later)
    assert read.status == OK
    assert bbm_reader.health(read.status, LEAGUE, got).line == f"BBM: {len(DAILY.rows)} players"


def test_a_failure_before_a_restart_in_the_fall_back_hour_is_read_again(store, monkeypatch):
    # 25 Oct 2026, Warsaw falls back at 03:00: the failure at 02:40+02:00 (00:40 UTC), the
    # restart at 02:10+01:00 (01:10 UTC). Its clock reads earlier; the instant is later.
    failed_at = datetime(2026, 10, 25, 2, 40, tzinfo=WARSAW)
    started = datetime(2026, 10, 25, 2, 10, tzinfo=WARSAW, fold=1)
    bbm = Bbm(monkeypatch, day=ParseError("daily", "no player table"))
    reader(store, bbm, now=failed_at)()
    store.set_value(health.STARTED, started.isoformat())
    bbm.fail = {}
    later = (started.astimezone(UTC) + timedelta(minutes=5)).astimezone(WARSAW)  # 02:15+01:00
    assert (failed_at.utcoffset(), started.utcoffset(), later.utcoffset()) == (
        timedelta(hours=2),
        timedelta(hours=1),
        timedelta(hours=1),
    )
    read = reader(store, bbm, now=later)
    assert read() is not None and bbm.opened == 2 and read.status == OK


@pytest.mark.parametrize(
    "started",
    [
        # Its clock reads later than the failure's 03:00+00:00 (03:59+01:00); the instant is
        # earlier.
        (NOW - timedelta(minutes=1)).astimezone(WARSAW).isoformat(),
        NOW.astimezone(WARSAW).isoformat(),
        None,
        "not a time",
    ],
    ids=["started-before-the-failure", "started-as-it-failed", "no-start", "start-unreadable"],
)
def test_a_failure_with_no_restart_after_it_is_kept(store, monkeypatch, started):
    bbm = Bbm(monkeypatch, day=ParseError("daily", "no player table"))
    first = reader(store, bbm)
    first()
    if started is not None:
        store.set_value(health.STARTED, started)
    bbm.fail = {}
    read = reader(store, bbm, now=NOW + timedelta(minutes=15))
    assert read() is None and bbm.opened == 1 and read.status == first.status


def test_a_page_read_before_a_restart_is_kept(store, monkeypatch):
    bbm = Bbm(monkeypatch)
    reader(store, bbm)()
    store.set_value(health.STARTED, (NOW + timedelta(minutes=10)).isoformat())
    read = reader(store, bbm, now=NOW + timedelta(minutes=15))
    assert read() == BbmProjections(DAILY.rows, NOW, ROS.rows, NOW)
    assert bbm.opened == 1 and read.status == OK


# --- its source health line (#74) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "league", "line"),
    [
        (OK, "30101", "BBM: 1 player"),
        (NEEDS_LOGIN, "30101", "BBM: off: needs login: run `lineups login bbm`"),
        ("could not read BBM: page did not load\nmore", "30101", "BBM: failed: page did not load"),
        (NOT_CONFIGURED, "30101", "BBM: not configured"),
        (None, None, "BBM: not configured"),
        (None, "30101", "BBM: not read: no add call"),
    ],
)
def test_bbm_health_line_follows_the_readers_status(status, league, line):
    projections = BbmProjections(today=DAILY.rows[:1])
    got = bbm_reader.health(status, league, projections)
    assert got.line == line
    assert got.failing == (line.startswith(("BBM: off", "BBM: failed")))


def test_bbm_health_without_projections_counts_no_player():
    assert bbm_reader.health(OK, "30101", None).line == "BBM: 0 players"
