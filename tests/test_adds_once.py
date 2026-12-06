"""``lineups adds-once``: the supervised first add/drop (#20), on recorded pages only."""

import contextlib
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from lineups_agent import adds_once, cli, paths
from lineups_agent.adds_once import adds_counter, effective_date, run_adds_once
from lineups_agent.browser.guard import AddDrop
from lineups_agent.browser.session import (
    AddDropResult,
    AddDropUnconfirmed,
    BrowserBusy,
    FetchFailed,
    NeedsLogin,
    PageResult,
)
from lineups_agent.config import AddsConfig, Config, load_config
from lineups_agent.engine.droppable import Droppable
from lineups_agent.notify import Alerts
from lineups_agent.runner import agent_added
from lineups_agent.state import ADD_DROP, StateStore
from lineups_agent.yahoo import urls

FIX = Path(__file__).parent / "fixtures/yahoo/roto"
WARSAW = ZoneInfo("Europe/Warsaw")
# 2026-12-02 in Los Angeles (Yahoo's fantasy date), 2026-12-03 01:00 in Warsaw.
NOW = datetime(2026, 12, 3, 1, 0, tzinfo=WARSAW)
FDATE = date(2026, 12, 2)
LEAGUE, TEAM = "2902", "5"
ADD, DROP = "4614", "5012"  # DeMar DeRozan (FA, healthy); Damian Lillard (on the roster)
LILLARD = Droppable(1, LEAGUE, "Damian Lillard", "owner")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Hermetic: config defaults and paths hang off a scratch home."""
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    real = load_config

    def cfg(*a, **k):
        c = real(*a, **k)
        return replace(c, claude=replace(c.claude, uv=sys.executable, executable=sys.executable))

    monkeypatch.setattr(cli, "load_config", cfg)
    monkeypatch.setattr(cli.daemon, "configure_logging", lambda: None)
    return tmp_path


def page(url: str, name: str) -> PageResult:
    return PageResult(url, url, (FIX / name).read_text(), datetime.now(UTC))


class FakeSession:
    """Recorded pages by URL; records the registration and the submit."""

    def __init__(self, result=None, settings="live/settings_2902.html"):
        self.pages = {
            urls.home(): "live/home.html",
            urls.settings(LEAGUE): settings,
            urls.team(LEAGUE, TEAM, FDATE): "live/team_2902.html",
            urls.free_agents(LEAGUE): "adds/players_2902.html",
        }
        self.result = result or AddDropResult(
            True, 1, None, (("add_page", page("add", "adds/addplayer_2902.html")),)
        )
        self.fetched: list[str] = []
        self.calls: list[tuple] = []
        self.own: frozenset = frozenset()

    def fetch(self, url):
        self.fetched.append(url)
        if url not in self.pages:
            raise FetchFailed("roto", 404)
        return page(url, self.pages[url])

    def set_own_teams(self, teams):
        self.own = teams

    def expect_add_drop(self, league, add_id, drop_id):
        self.calls.append(("expect", league, add_id, drop_id))

    def submit_add_drop(self, league, team, verify_date, *, alert):
        self.calls.append(("submit", league, team, verify_date))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.db")
    yield s
    s.close()


def run(
    session, store, tmp_path, add=ADD, drop=DROP, droppable=(LILLARD,), cfg=None, league=LEAGUE
):
    cfg = cfg or Config(adds=AddsConfig(mode="off"))
    return run_adds_once(
        session,
        league,
        add,
        drop,
        cfg=cfg,
        store=store,
        droppable=list(droppable),
        now=NOW,
        alert=lambda *a: None,
        out_dir=tmp_path / "out",
    )


def test_a_valid_pair_is_registered_saved_counted_and_its_pages_kept(store, tmp_path):
    session = FakeSession()
    done = run(session, store, tmp_path)
    assert done.problems == [] and done.saved
    assert session.calls == [
        ("expect", LEAGUE, ADD, DROP),
        ("submit", LEAGUE, TEAM, FDATE),  # a "today" league: the add shows today
    ]
    assert (LEAGUE, TEAM) in session.own
    assert store.count(adds_counter(LEAGUE), FDATE) == 1
    [event] = store.events(NOW.replace(hour=0), ["add_drop"])
    want = {"league": LEAGUE, "add": ADD, "drop": DROP, "saved": True, "supervised": True}
    assert want.items() <= event["payload"].items()
    names = [p.name for p in done.saved_pages]
    assert names == ["01_team.html", "02_free_agents.html", "03_add_page.html"]
    assert "add-drop-players-form" in done.saved_pages[2].read_text()


def test_a_save_sent_but_unconfirmed_is_counted_logged_and_raised(store, tmp_path):
    unconfirmed = AddDropUnconfirmed(LEAGUE, AddDrop(LEAGUE, ADD, DROP), 1, "budget spent")
    with pytest.raises(AddDropUnconfirmed):
        run(FakeSession(unconfirmed), store, tmp_path)
    assert store.count(adds_counter(LEAGUE), FDATE) == 1  # perhaps kept: the cap counts it
    [event] = store.events(NOW.replace(hour=0), ["add_drop"])
    assert event["payload"]["saved"] is None and event["payload"]["posts"] == 1
    assert "budget spent" in event["payload"]["problem"]


def test_an_unconfirmed_save_keeps_every_page_it_read(store, tmp_path):
    secret = PageResult("u", "u", '<input name="crumb" value="s3cr3t">', NOW)
    pages = (("add_page", secret), ("team", secret))
    unconfirmed = AddDropUnconfirmed(LEAGUE, AddDrop(LEAGUE, ADD, DROP), 1, "budget", pages)
    with pytest.raises(AddDropUnconfirmed):
        run(FakeSession(unconfirmed), store, tmp_path)
    kept = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert kept == ["01_team.html", "02_free_agents.html", "03_add_page.html", "04_team.html"]
    assert "s3cr3t" not in (tmp_path / "out" / "03_add_page.html").read_text()


def test_a_pair_refused_before_submit_keeps_the_pages_it_was_checked_on(store, tmp_path):
    done = run(FakeSession(), store, tmp_path, droppable=())
    assert done.problems and done.result is None
    assert [p.name for p in done.saved_pages] == ["01_team.html", "02_free_agents.html"]


def test_pages_are_kept_sanitized(store, tmp_path):
    secret = PageResult("u", "u", '<input name="crumb" value="s3cr3t"> a@b.com', NOW)
    session = FakeSession(AddDropResult(False, 2, "not kept", (("response", secret),)))
    done = run(session, store, tmp_path)
    assert not done.saved
    text = done.saved_pages[0].read_text()
    assert "s3cr3t" not in text and "a@b.com" not in text
    assert store.count(adds_counter(LEAGUE), FDATE) == 1  # sent: it counts, kept or not


def test_a_pair_refused_before_any_post_is_not_counted(store, tmp_path):
    refused = AddDropResult(False, 0, "Yahoo won't let Damian Lillard (5012) be dropped now", ())
    done = run(FakeSession(refused), store, tmp_path)
    assert not done.saved and "won't let" in done.result.problem
    assert store.count(adds_counter(LEAGUE), FDATE) == 0


def test_an_unconfirmed_save_is_raised_even_when_it_cannot_be_recorded(
    store, tmp_path, monkeypatch
):
    unconfirmed = AddDropUnconfirmed(LEAGUE, AddDrop(LEAGUE, ADD, DROP), 1, "budget spent")

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(store, "bump", broken)
    with pytest.raises(AddDropUnconfirmed):
        run(FakeSession(unconfirmed), store, tmp_path)
    assert (tmp_path / "out" / "01_team.html").exists()  # the pages are kept all the same


@pytest.mark.parametrize(
    "result",
    [
        AddDropResult(True, 1, None, ()),
        AddDropResult(False, 2, "not kept", ()),
        AddDropResult(False, 0, "Yahoo won't let Damian Lillard (5012) be dropped now", ()),
    ],
    ids=["saved", "not-kept", "refused-on-add-page"],
)
def test_a_failing_keep_never_hides_the_save(store, tmp_path, result):
    """From the verifier's repro (PR #36 pass 2): --out naming a file, a full disk."""
    (tmp_path / "out").write_text("a file where the pages should go")
    done = run(FakeSession(result), store, tmp_path)
    assert done.result == result and done.saved_pages == ()
    assert "File exists" in done.keep_problem
    assert store.count(adds_counter(LEAGUE), FDATE) == (1 if result.posts else 0)


def test_a_failing_keep_never_hides_why_a_pair_was_refused(store, tmp_path):
    (tmp_path / "out").write_text("a file where the pages should go")
    done = run(FakeSession(), store, tmp_path, droppable=())
    assert done.problems and done.result is None and done.saved_pages == ()
    assert done.keep_problem


def test_an_unconfirmed_save_is_recorded_even_when_its_pages_cannot_be_kept(
    store, tmp_path, monkeypatch
):
    unconfirmed = AddDropUnconfirmed(LEAGUE, AddDrop(LEAGUE, ADD, DROP), 1, "budget spent")

    def broken(pages, out_dir):
        raise OSError("disk full")

    monkeypatch.setattr(adds_once, "_keep", broken)
    with pytest.raises(AddDropUnconfirmed):
        run(FakeSession(unconfirmed), store, tmp_path)
    assert store.count(adds_counter(LEAGUE), FDATE) == 1


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"droppable": ()}, "not on the droppable list"),
        ({"add": "6702"}, "is out"),  # Jalen Williams, FA but out
        ({"add": "6721"}, "not a free agent"),  # Andrew Nembhard, on waivers: a claim
        ({"add": "99999"}, "choose a free agent shown on"),
        ({"drop": "99999"}, "not on the roster"),
        ({"cfg": "cap0"}, "cap 0"),
    ],
)
def test_a_pair_validate_add_refuses_is_never_sent(store, tmp_path, kwargs, why):
    if kwargs.get("cfg") == "cap0":
        kwargs = {"cfg": Config(adds=AddsConfig(adds_per_league_day=0))}
    session = FakeSession()
    done = run(session, store, tmp_path, **kwargs)
    assert any(why in p for p in done.problems), done.problems
    assert session.calls == [] and done.result is None
    assert not any("addplayer" in u for u in session.fetched)


def test_the_league_cap_counts_earlier_adds(store, tmp_path):
    store.bump(adds_counter(LEAGUE), FDATE)
    cfg = Config(adds=AddsConfig(adds_per_league_day=1))
    done = run(FakeSession(), store, tmp_path, cfg=cfg)
    assert any("cap 1" in p for p in done.problems)


def test_the_night_cap_counts_adds_in_every_roto_league(store, tmp_path):
    store.bump(adds_counter("1801"), FDATE)  # another roto league of the account
    cfg = Config(adds=AddsConfig(adds_per_night=1))
    session = FakeSession()
    session.pages[urls.settings("1801")] = "live/settings_1801.html"
    done = run(session, store, tmp_path, cfg=cfg)
    assert any("1 adds tonight, cap 1" in p for p in done.problems), done.problems
    assert session.calls == []


def test_a_league_outside_the_roto_account_is_refused(store, tmp_path):
    session = FakeSession()
    done = run(session, store, tmp_path, league="51006")
    assert done.problems == ["league 51006 is not one of the roto account's leagues"]
    assert session.calls == []


@pytest.mark.parametrize(("deadline", "shown"), [("today", 0), ("tomorrow", 1), ("weekly", None)])
def test_effective_date_follows_the_league_deadline(deadline, shown):
    league = SimpleNamespace(deadline=deadline)
    expected = None if shown is None else date(2026, 12, 2 + shown)
    assert effective_date(league, FDATE) == expected


def test_a_weekly_league_is_refused(store, tmp_path, monkeypatch):
    real = adds_once.runner.load_leagues

    def weekly(*a, **k):
        return [replace(lg, deadline="weekly") for lg in real(*a, **k)]

    monkeypatch.setattr(adds_once.runner, "load_leagues", weekly)
    session = FakeSession()
    done = run(session, store, tmp_path)
    assert done.problems == ["league 2902 changes rosters weekly: not supported"]
    assert session.calls == []


# -- the lineup passes after it (#140) ---------------------------------------------


def roto_leagues(store, deadline="today"):
    """The roto account's leagues as the lineup passes load them."""
    loaded = adds_once.runner.load_leagues(FakeSession(), "roto", store, NOW.date(), now=NOW)
    return {lg.league_id: replace(lg, deadline=deadline) for lg in loaded}


def test_a_kept_add_lifts_the_rank_floor_for_that_fantasy_day(store, tmp_path):
    assert run(FakeSession(), store, tmp_path).saved
    league = roto_leagues(store)[LEAGUE]
    # The lineup passes read the add as a live watch pass's: past the floor today only.
    assert agent_added(store, league, FDATE, NOW) == {ADD}
    assert agent_added(store, league, FDATE + timedelta(days=1), NOW) == frozenset()
    other = replace(league, league_id="2903")
    assert agent_added(store, other, FDATE, NOW) == frozenset()


@pytest.mark.parametrize(
    "result",
    [
        AddDropResult(False, 2, "Yahoo did not keep the add/drop", ()),
        AddDropUnconfirmed(LEAGUE, AddDrop(LEAGUE, ADD, DROP), 1, "budget spent"),
    ],
    ids=["not-kept", "unconfirmed"],
)
def test_an_add_not_seen_kept_leaves_the_floor(store, tmp_path, result):
    with contextlib.suppress(AddDropUnconfirmed):
        run(FakeSession(result), store, tmp_path)
    assert store.events(NOW.replace(hour=0), [ADD_DROP])  # recorded, but not kept
    assert agent_added(store, roto_leagues(store)[LEAGUE], FDATE, NOW) == frozenset()


def test_a_kept_add_in_a_tomorrow_league_lifts_the_floor_the_day_he_shows(
    store, tmp_path, monkeypatch
):
    real = adds_once.runner.load_leagues

    def tomorrow(*a, **k):
        return [replace(lg, deadline="tomorrow") for lg in real(*a, **k)]

    monkeypatch.setattr(adds_once.runner, "load_leagues", tomorrow)
    shows = FDATE + timedelta(days=1)
    session = FakeSession()
    session.pages[urls.team(LEAGUE, TEAM, shows)] = "live/team_2902.html"
    assert run(session, store, tmp_path).saved
    league = roto_leagues(store, "tomorrow")[LEAGUE]
    assert agent_added(store, league, FDATE, NOW) == frozenset()
    assert agent_added(store, league, shows, NOW) == {ADD}


# -- the command ------------------------------------------------------------------


class CliSession:
    built: list[dict] = []

    def __init__(self, account, own, limits, on_block, **kwargs):
        type(self).built.append({"account": account, "own": own, **kwargs})
        self.on_block = on_block

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def wired(home, monkeypatch):
    CliSession.built = []
    seen: list = []
    monkeypatch.setattr(cli, "BrowserSession", CliSession)
    notified: list = []
    # A notifying alert (guard:, roster:) is recorded, never shown on this Mac.
    monkeypatch.setattr(
        cli, "Alerts", lambda store: Alerts(store, notifier=lambda t, b: notified.append(t))
    )

    def fake_run(session, league, add, drop, **kw):
        seen.append((league, add, drop, kw))
        session.on_block("POST", "https://x/nba/2902/5/addplayer", "adds mode", True)
        return seen_result[0]

    seen_result = [adds_once.AddsOnce([], AddDropResult(True, 1, None, ()))]
    monkeypatch.setattr(cli.adds_once, "run_adds_once", fake_run)
    return seen, seen_result, notified


def test_adds_once_refuses_without_live_ok(wired, capsys):
    seen, _, _ = wired
    assert cli.main(["adds-once", LEAGUE, ADD, DROP]) == 1
    assert "--live-ok" in capsys.readouterr().out
    assert CliSession.built == [] and seen == []


def test_adds_once_runs_a_live_roto_session_and_reports(wired, capsys, home):
    seen, _, notified = wired
    assert cli.main(["adds-once", LEAGUE, ADD, DROP, "--live-ok", "--out", "o"]) == 0
    [built] = CliSession.built
    assert built["account"] == "roto" and built["adds_mode"] == "live"
    assert built["own"] == frozenset()
    [(league, add, drop, kw)] = seen
    assert (league, add, drop, kw["out_dir"]) == (LEAGUE, ADD, DROP, Path("o"))
    out = capsys.readouterr().out
    assert "saved" in out and "POSTs sent: 1" in out
    # The guard's block during the command became a guard: alert.
    store = StateStore(paths.state_db())
    try:
        keys = [e["payload"]["key"] for e in store.events(NOW.replace(year=2000), ["alert"])]
    finally:
        store.close()
    assert keys == ["guard:roto"]
    assert notified == ["Request blocked"]


def test_adds_once_reports_refusals_and_failures(wired, capsys):
    _, result, _ = wired
    result[0] = adds_once.AddsOnce(["drop 1 is locked"])
    assert cli.main(["adds-once", LEAGUE, ADD, DROP, "--live-ok"]) == 1
    out = capsys.readouterr().out
    assert "not sent: drop 1 is locked" in out and "pages kept" not in out
    result[0] = adds_once.AddsOnce(["drop 1 is locked"], saved_pages=(Path("01_team.html"),))
    assert cli.main(["adds-once", LEAGUE, ADD, DROP, "--live-ok"]) == 1
    assert "pages kept in" in capsys.readouterr().out
    result[0] = adds_once.AddsOnce(
        [], AddDropResult(True, 1, None, ()), keep_problem="[Errno 17] File exists: 'out'"
    )
    assert cli.main(["adds-once", LEAGUE, ADD, DROP, "--live-ok"]) == 0
    out = capsys.readouterr().out
    assert "saved" in out and "POSTs sent: 1" in out
    assert "pages not kept: [Errno 17] File exists: 'out'" in out and "pages kept in" not in out
    result[0] = adds_once.AddsOnce([], AddDropResult(False, 2, "not kept", ()))
    assert cli.main(["adds-once", LEAGUE, ADD, DROP, "--live-ok"]) == 1
    out = capsys.readouterr().out
    assert "not saved: not kept" in out and "POSTs sent: 2" in out


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (NeedsLogin("roto", "redirected to login"), "needs login"),
        (BrowserBusy(), "browser busy"),
        (FetchFailed("roto", 503), "fetch failed"),
        (ValueError("add/drop ids must be Yahoo ids"), "Yahoo ids"),
        (AddDropUnconfirmed(LEAGUE, AddDrop(LEAGUE, ADD, DROP), 1, "x"), "UNCONFIRMED"),
    ],
)
def test_adds_once_failures_are_one_line(wired, monkeypatch, capsys, error, said):
    def boom(*a, out_dir, **k):
        out_dir.mkdir(parents=True)  # pages kept before the failure
        raise error

    monkeypatch.setattr(cli.adds_once, "run_adds_once", boom)
    assert cli.main(["adds-once", LEAGUE, ADD, DROP, "--live-ok"]) == 1
    out = capsys.readouterr().out
    assert said in out
    assert ("pages kept in" in out) == (said == "UNCONFIRMED")
    assert ("scripts/sanitize_fixture.py" in out) == (said == "UNCONFIRMED")
