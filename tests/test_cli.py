import plistlib
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from lineups_agent import cli, paths
from lineups_agent.config import load_config
from lineups_agent.models import Move
from lineups_agent.runner import LeagueOutcome


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def fake_tools(monkeypatch):
    """Hermetic uv/claude: real executables that exist everywhere."""
    real = load_config

    def cfg(*a, **k):
        c = real(*a, **k)
        return replace(c, claude=replace(c.claude, uv=sys.executable, executable=sys.executable))

    monkeypatch.setattr(cli, "load_config", cfg)


def test_install_dry_run_prints_plist(capsys):
    assert cli.main(["install", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "<string>daemon</string>" in out
    assert str(cli.repo_root()) in out


def test_mode_live_updates_config():
    assert cli.main(["mode", "live"]) == 0
    assert load_config().mode == "live"


def test_notes_add_then_list(capsys):
    assert cli.main(["notes", "add", "bench", "Danny Wolf", "--league", "57007"]) == 0
    capsys.readouterr()
    assert cli.main(["notes", "list"]) == 0
    out = capsys.readouterr().out
    assert "Danny Wolf" in out and "57007" in out


def test_dry_run_path_and_exit_timeout(capsys):
    cli.main(["install", "--dry-run"])
    out = capsys.readouterr().out
    assert "<key>ExitTimeOut</key>" in out and "<integer>180</integer>" in out
    assert ":/usr/local/bin:/usr/bin:/bin</string>" in out
    assert "launchctl bootstrap" in out


class Fake:
    """A launchctl stand-in. ``lag``: prints still succeeding after a bootout."""

    def __init__(self, loaded):
        self.loaded = loaded
        self.lag = 0
        self.fail_bootstrap = False
        self.bootout_rc = None
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        verb, rc, err = cmd[1], 0, ""
        if verb == "print":
            if self.loaded and self.lag < 0:
                self.lag += 1
                self.loaded = self.lag < 0
            rc = 0 if self.loaded else 113
        elif verb == "bootout":
            if self.bootout_rc is not None:
                rc, err = self.bootout_rc, "boom"
            elif self.loaded:
                self.lag = -2  # still loaded for the next two prints
            else:
                rc = 3
        elif verb == "bootstrap" and self.fail_bootstrap:
            rc, err = 5, "boom"
        return subprocess.CompletedProcess(cmd, rc, "", err)


def test_install_idempotent_when_loaded(tmp_path):
    fake = Fake(loaded=True)
    la = tmp_path / "LA"
    assert cli.install(run=fake, agents_dir=la, sleep=lambda s: None) == 0
    verbs = [c[1] for c in fake.calls]
    assert verbs[:2] == ["print", "bootout"] and verbs[-1] == "bootstrap"
    data = plistlib.loads((la / "com.fantasy-lineups-agent.plist").read_bytes())
    assert data["ProcessType"] == "Background" and data["KeepAlive"] is True
    assert data["ProgramArguments"][-2:] == ["lineups", "daemon"]


def test_install_fresh_skips_bootout(tmp_path):
    fake = Fake(loaded=False)
    assert cli.install(run=fake, agents_dir=tmp_path, sleep=lambda s: None) == 0
    assert [c[1] for c in fake.calls] == ["print", "bootstrap"]


def test_uninstall_not_loaded(tmp_path):
    fake = Fake(loaded=False)
    plist = tmp_path / "com.fantasy-lineups-agent.plist"
    plist.write_text("x")
    assert cli.uninstall(run=fake, agents_dir=tmp_path) == 0
    assert not plist.exists()
    assert fake.calls[0][1] == "bootout"


def _outcome(wrote, shadow):
    from lineups_agent.models import KeptChoices

    return LeagueOutcome(
        "57007",
        date(2026, 11, 27),
        [Move("1", "Danny Wolf", "BN", "PG")],
        KeptChoices(frozenset(), frozenset()),
        False,
        "cap",
        wrote,
        shadow,
    )


def test_install_waits_for_bootout(tmp_path):
    fake = Fake(loaded=True)
    assert cli.install(run=fake, agents_dir=tmp_path, sleep=lambda s: None) == 0
    verbs = [c[1] for c in fake.calls]
    assert verbs[0] == "print" and verbs.count("print") == 3  # initial, then polled until it fails
    assert verbs[-1] == "bootstrap"


def test_install_bootstrap_failure_removes_plist(tmp_path, capsys):
    fake = Fake(loaded=False)
    fake.fail_bootstrap = True
    assert cli.install(run=fake, agents_dir=tmp_path, sleep=lambda s: None) == 1
    assert not (tmp_path / "com.fantasy-lineups-agent.plist").exists()
    assert "boom" in capsys.readouterr().out


def test_uninstall_real_failure_keeps_plist(tmp_path):
    fake = Fake(loaded=True)
    fake.bootout_rc = 5
    plist = tmp_path / "com.fantasy-lineups-agent.plist"
    plist.write_text("x")
    assert cli.uninstall(run=fake, agents_dir=tmp_path) == 1
    assert plist.exists()


def test_install_missing_uv_errors(tmp_path, monkeypatch, capsys):
    real = cli.load_config

    def cfg():
        c = real()
        return replace(c, claude=replace(c.claude, uv="/nonexistent/uv"))

    monkeypatch.setattr(cli, "load_config", cfg)
    assert cli.main(["install", "--dry-run"]) == 1
    assert "uv not found" in capsys.readouterr().out


def test_plist_carries_home(capsys, home):
    cli.main(["install", "--dry-run"])
    out = capsys.readouterr().out
    assert "<key>LINEUPS_AGENT_HOME</key>" in out and str(home) in out


class FakeSession:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _outcome(shadow):
    from lineups_agent.models import KeptChoices

    return LeagueOutcome(
        "57007",
        date(2026, 11, 27),
        [Move("1", "Danny Wolf", "BN", "PG")],
        KeptChoices(frozenset(), frozenset()),
        False,
        "cap",
        False,
        shadow,
    )


@pytest.fixture
def wired(monkeypatch):
    seen = []
    built = []

    def sessions(cfg, store, blocks):
        def make(account):
            built.append((account, store, blocks))
            return FakeSession()

        return make

    monkeypatch.setattr(cli, "_sessions", sessions)
    monkeypatch.setattr(
        cli.runner,
        "load_leagues",
        lambda *a, **k: [SimpleNamespace(league_id="57007", name="Main")],
    )

    def fake_run_pass(session, account, leagues, fdates, now, **k):
        assert "projections" not in k  # no BBM: roto plans from Yahoo ranks
        seen.append((account, k["cfg"].mode, len(fdates)))
        k["store"].log("pass", {"account": account, "result": "ok"}, now)
        return [_outcome(k["cfg"].mode == "shadow")]

    monkeypatch.setattr(cli.runner, "run_pass", fake_run_pass)
    monkeypatch.setattr(cli, "Adviser", lambda *a, **k: None)
    monkeypatch.setattr(cli.daemon, "configure_logging", lambda: None)
    return seen, built


@pytest.mark.parametrize(
    "mode,live_ok,expected",
    [("live", False, "shadow"), ("live", True, "live"), ("shadow", True, "shadow")],
)
def test_run_once_forces_shadow(wired, capsys, mode, live_ok, expected):
    seen, _ = wired
    cli.main(["mode", mode])
    args = ["run-once"] + (["--live-ok"] if live_ok else [])
    assert cli.main(args) == 0
    assert [s[1] for s in seen] == [expected, expected]
    assert [s[0] for s in seen] == ["h2h", "roto"]
    assert all(s[2] == 3 for s in seen)  # today plus two preset days
    assert "Danny Wolf: BN\u2192PG" in capsys.readouterr().out


def test_run_once_marks_the_moves_a_failed_save_left_on_yahoo():
    # #126: of a failed save, the moves Yahoo holds anyway, then the rest
    o = replace(_outcome(False), landed=[Move("2", "Kel'el Ware", "BN", "C")])
    assert (
        cli._row("h2h", o, "Main")[3] == "Kel'el Ware: BN\u2192C (on Yahoo), Danny Wolf: BN\u2192PG"
    )


def test_session_factory_has_page_counter_and_on_block(monkeypatch):
    from lineups_agent import daemon
    from lineups_agent.state import StateStore

    got = {}

    class Spy:
        def __init__(self, account, own, limits, on_block=None, **kw):
            got.update(on_block=on_block, counter=kw.get("page_counter"))

    monkeypatch.setattr(daemon, "BrowserSession", Spy)
    store = StateStore(paths.state_db())
    try:
        factory = cli._sessions(load_config(), store, daemon.GuardBlocks())
        factory("h2h")
    finally:
        store.close()
    assert callable(got["on_block"]) and callable(got["counter"])


def test_run_once_parse_error_is_one_line(wired, monkeypatch, capsys):
    from lineups_agent.yahoo.parsers import ParseError

    def boom(*a, **k):
        raise ParseError("home", "bad page")

    monkeypatch.setattr(cli.runner, "load_leagues", boom)
    assert cli.main(["run-once", "--account", "h2h"]) == 1
    out = capsys.readouterr().out
    assert "bad page" in out and "Traceback" not in out


def test_run_once_reports_mid_pass_failure(wired, monkeypatch, capsys):
    def run_pass(session, account, leagues, fdates, now, **k):
        k["store"].log("pass", {"account": account, "result": "needs_login"}, now)
        return []

    monkeypatch.setattr(cli.runner, "run_pass", run_pass)
    assert cli.main(["run-once", "--account", "roto"]) == 1
    assert "roto: needs login (run `lineups login roto`" in capsys.readouterr().out


def test_main_turns_unexpected_errors_into_one_line(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_status", lambda: 1 / 0)
    assert cli.main(["status"]) == 1
    assert "division by zero" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_status", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        cli.main(["status"])


def test_droppable_add_list_remove(capsys):
    assert cli.main(["droppable", "add", "Danny Wolf", "--league", "1001"]) == 0
    assert cli.main(["droppable", "add", "A B", "--league", "1001", "--until", "2099-01-01"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "droppable 1: Danny Wolf in league 1001 until removed",
        "droppable 2: A B in league 1001 until 2099-01-01",
    ]
    assert cli.main(["droppable", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "1  Danny Wolf  league=1001  by owner  until removed",
        "2  A B  league=1001  by owner  until 2099-01-01",
    ]
    assert cli.main(["droppable", "remove", "1"]) == 0
    assert cli.main(["droppable", "remove", "1"]) == 1
    assert capsys.readouterr().out.splitlines() == ["droppable 1 removed", "no droppable 1"]


def test_droppable_empty_list_and_errors(capsys, home):
    assert cli.main(["droppable", "list"]) == 0
    assert capsys.readouterr().out == "no droppable players\n"
    assert cli.main(["droppable", "add", "A B", "--league", "roto"]) == 1
    assert "error: league must be" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["droppable", "add", "A B"])  # --league is required
    capsys.readouterr()
    data = paths.droppable_file()
    data.parent.mkdir(parents=True, exist_ok=True)
    data.write_text("{not json")
    assert cli.main(["droppable", "list"]) == 1
    assert cli.main(["droppable", "remove", "1"]) == 1
    bad_json = "error: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    assert capsys.readouterr().out.splitlines() == [bad_json, bad_json]


def test_status_prints_the_adds_mode(capsys):
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["mode:    shadow", "adds:    off"]


def test_adds_mode_switches_off_shadow_and_live(capsys):
    assert cli.main(["adds-mode", "shadow"]) == 0
    assert load_config().adds.mode == "shadow"
    assert cli.main(["adds-mode", "live"]) == 0
    assert load_config().adds.mode == "live"
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("adds mode is now shadow.") and "adds_per_league_day" not in out[0]
    assert out[1].startswith("adds mode is now live.")
    assert "adds_per_league_day per league a day: keep it at 1" in out[1]
    assert cli.main(["adds-mode", "off"]) == 0 and load_config().adds.mode == "off"


@pytest.mark.parametrize(
    ("counts", "leagues"),
    [
        ('"leagues": 1', "1 leagues read, 0 on their last read"),  # from before #57
        ('"leagues": 8, "leagues_read": 2', "2 leagues read, 6 on their last read"),
    ],
)
def test_status_prints_the_last_watch_pass(capsys, counts, leagues):
    from lineups_agent.state import StateStore

    assert cli.main(["status"]) == 0
    assert "adds watch: no pass yet" in capsys.readouterr().out
    st = StateStore(paths.state_db())
    st.set_value(
        "adds:last_pass",
        '{"at": "2026-12-03T02:14:00+01:00", "result": "ok", "events": 2, '
        + counts
        + ', "adds": 1}',
    )
    st.close()
    assert cli.main(["status"]) == 0
    assert (
        f"adds watch: last pass 2026-12-03T02:14:00+01:00 (ok): 2 events, {leagues}, "
        "1 adds decided; Claude 0/10 add calls today"
    ) in capsys.readouterr().out


def test_status_says_how_the_last_passs_bbm_read_went(capsys):
    from lineups_agent.state import StateStore

    st = StateStore(paths.state_db())
    last = '{"at": "2026-12-03T02:14:00+01:00", "result": "ok", "leagues": 1, "adds": 0'
    st.set_value("adds:last_pass", last + "}")
    st.close()
    assert cli.main(["status"]) == 0
    assert "adds BBM" not in capsys.readouterr().out  # no read asked for
    st = StateStore(paths.state_db())
    st.set_value("adds:last_pass", last + ', "bbm": "needs login: run `lineups login bbm`"}')
    st.close()
    assert cli.main(["status"]) == 0
    assert "adds BBM:  needs login: run `lineups login bbm`" in capsys.readouterr().out


def test_status_prints_the_watch_passes_pages_today_and_the_lineups_reserve(capsys, monkeypatch):
    from lineups_agent import chat_server as cs
    from lineups_agent.state import StateStore, watch_pages

    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 4, 6, 0, tzinfo=UTC))
    today = date(2026, 12, 4)  # in Warsaw
    st = StateStore(paths.state_db())
    st.bump("pages:roto", today, 120)
    st.bump(watch_pages("roto"), today, 96)
    st.bump("pages:roto", today - timedelta(days=1), 300)  # the lineups' 300 twice: 340 kept
    st.bump("pages:roto", today - timedelta(days=2), 300)
    st.close()
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert (
        "adds pages: 96 Yahoo pages read by watch passes today; roto 120 of 400, "
        "the last 340 kept for lineups\n"
    ) in out


@pytest.mark.parametrize(
    ("pages", "line"),
    [
        (
            360,
            "roto 0 of 400, the last 400 kept for lineups: the watch passes can read no Yahoo "
            "page today\n",
        ),  # 360 twice: 400 kept, all of it
        (359, "roto 0 of 400, the last 399 kept for lineups\n"),  # one page left: no shut-out
    ],
)
def test_status_says_when_the_reserve_leaves_the_watch_passes_no_page(
    capsys, monkeypatch, pages, line
):
    from lineups_agent import chat_server as cs
    from lineups_agent.state import StateStore

    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 4, 6, 0, tzinfo=UTC))
    today = date(2026, 12, 4)  # in Warsaw
    st = StateStore(paths.state_db())
    st.bump("pages:roto", today - timedelta(days=1), pages)
    st.bump("pages:roto", today - timedelta(days=2), pages)
    st.close()
    assert cli.main(["status"]) == 0
    assert line in capsys.readouterr().out


@pytest.mark.parametrize(
    ("payload", "line"),
    [
        (None, "daemon:  not running"),
        ({"busy": None, "busy_s": 4}, "daemon:  running (heartbeat 30s ago)"),
        ({}, "daemon:  running (heartbeat 30s ago)"),
        ({"busy": "tick", "busy_s": 30}, "daemon:  running (heartbeat 30s ago)"),
        ({"busy": "watch", "busy_s": 1079}, "daemon:  busy: watch for 17 min (heartbeat 30s ago)"),
        (
            {"busy": "day_pass h2h", "busy_s": 7800},
            "daemon:  not running: day_pass h2h hung for 130 min (heartbeat 30s ago)",
        ),
    ],
)
def test_status_prints_what_the_daemon_is_doing(capsys, monkeypatch, payload, line):
    """The CLI line says what the plugin's status says: one reading of the last beat."""
    from lineups_agent import chat_server as cs
    from lineups_agent.state import StateStore

    now = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
    monkeypatch.setattr(cs, "_now", lambda: now)
    if payload is not None:
        st = StateStore(paths.state_db())
        st.log("heartbeat", payload, now - timedelta(seconds=30))
        st.close()
    assert cli.main(["status"]) == 0
    assert [s for s in capsys.readouterr().out.splitlines() if s.startswith("daemon:")] == [line]
    d = cs.status()["daemon"]
    assert line.removeprefix("daemon:  ").startswith(d if isinstance(d, str) else d["state"])


def test_status_says_when_the_sessions_chrome_is_not_the_tested_one(capsys, monkeypatch):
    from lineups_agent import tested_chrome
    from lineups_agent.state import StateStore

    monkeypatch.setattr(tested_chrome, "TESTED_CHROME_MAJOR", 158)

    def chrome_line() -> str:
        assert cli.main(["status"]) == 0
        (line,) = [s for s in capsys.readouterr().out.splitlines() if s.startswith("chrome:")]
        return line

    assert chrome_line() == (
        "chrome:  no session yet (the browser tests last passed on Chrome 158)"
    )
    st = StateStore(paths.state_db())
    st.set_value("chrome:version", "158.0.8127.108")
    st.close()
    assert chrome_line() == (
        "chrome:  158.0.8127.108 (the browser tests last passed on Chrome 158)"
    )
    st = StateStore(paths.state_db())
    st.set_value("chrome:version", "159.0.1.2")
    st.close()
    assert chrome_line() == "chrome:  " + tested_chrome.untested("159.0.1.2")
    assert "Chrome 159.0.1.2 runs the sessions" in chrome_line()


def test_adds_replay_with_no_recorded_night_says_so(capsys):
    assert cli.main(["adds-replay", "2026-11-28"]) == 1
    assert capsys.readouterr().out == "no recorded watch passes for 2026-11-28\n"


def test_adds_replay_prints_each_pass_and_asks_claude_only_with_the_flag(monkeypatch, capsys):
    from lineups_agent import adds_runner
    from lineups_agent.adviser.claude import AddAdviser

    asked = []

    def fake_replay(nights, fdate, history, adviser, *, timeout_s):
        asked.append((nights, fdate, history, adviser, timeout_s))
        return ["pass"]

    monkeypatch.setattr(adds_runner, "replay", fake_replay)
    monkeypatch.setattr(adds_runner, "replay_lines", lambda passes: ["02:14 line"])
    assert cli.main(["adds-replay", "2026-11-28"]) == 0
    assert capsys.readouterr().out == "02:14 line\n"
    nights, fdate, history, adviser, timeout_s = asked[0]
    assert nights == paths.data_dir() / "nights" and fdate == date(2026, 11, 28)
    assert history == () and adviser is None and timeout_s == 180
    assert cli.main(["adds-replay", "2026-11-28", "--claude"]) == 0
    assert isinstance(asked[1][3], AddAdviser) and asked[1][3]._cap == 10


@pytest.mark.parametrize(
    ("argv", "result", "lines"),
    [
        (
            ["dashboard"],
            {"url": "http://127.0.0.1:5/open?token=t", "reused": False, "opened": True},
            ["started the cockpit: http://127.0.0.1:5/open?token=t", "opened in your browser"],
        ),
        (
            ["dashboard", "--no-open"],
            {"url": "http://127.0.0.1:5/open?token=t", "reused": True, "opened": False},
            ["reused the running cockpit: http://127.0.0.1:5/open?token=t"],
        ),
    ],
)
def test_dashboard_starts_or_reuses_the_cockpit_and_prints_its_url(
    monkeypatch, capsys, argv, result, lines
):
    from lineups_agent.dashboard import launch

    seen = []
    monkeypatch.setattr(
        launch, "open_dashboard", lambda open_browser: seen.append(open_browser) or result
    )
    assert cli.main(argv) == 0
    assert capsys.readouterr().out.splitlines() == lines
    assert seen == ["--no-open" not in argv]


def test_dashboard_prints_an_error_and_fails(monkeypatch, capsys):
    from lineups_agent.dashboard import launch

    monkeypatch.setattr(launch, "open_dashboard", lambda open_browser: {"error": "no server"})
    assert cli.main(["dashboard", "--no-open"]) == 1
    assert capsys.readouterr().out == "error: no server\n"


def test_status_names_a_failing_source_first_with_its_reason(capsys):
    from lineups_agent.state import StateStore

    assert cli.main(["status"]) == 0
    assert "adds sources: no watch pass has read them yet" in capsys.readouterr().out
    at = datetime.now(UTC).replace(microsecond=0)
    lines = [
        {"source": "X", "status": "ok", "count": 35, "reason": ""},
        {"source": "Reddit", "status": "off", "count": 0, "reason": "no API key"},
        {"source": "Bluesky", "status": "not configured", "count": 0, "reason": ""},
        {"source": "BBM", "status": "someday"},  # a shape this version can't read: skipped
    ]
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-03", "sources": lines}, at)
    st.close()
    assert cli.main(["status"]) == 0
    local = at.astimezone(ZoneInfo(load_config().local_tz)).isoformat()
    assert (
        f"adds sources: 1 failing, last read {local}: Reddit: off: no API key; X: 35 posts; "
        "Bluesky: not configured"
    ) in capsys.readouterr().out


def test_status_with_every_source_fine_says_none_is_failing(capsys):
    from lineups_agent.state import StateStore

    at = datetime.now(UTC).replace(microsecond=0)
    ok = {"source": "X", "status": "ok", "count": 1, "reason": ""}
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-03", "sources": [ok]}, at)
    st.close()
    assert cli.main(["status"]) == 0
    local = at.astimezone(ZoneInfo(load_config().local_tz)).isoformat()
    assert f"adds sources: last read {local}: X: 1 post\n" in capsys.readouterr().out


def test_status_says_when_an_earlier_pass_read_a_source_the_last_did_not(capsys):
    from lineups_agent.state import StateStore

    at = datetime.now(UTC).replace(microsecond=0)
    x = {"source": "X", "status": "ok", "count": 2, "reason": ""}
    off = {"source": "Reddit", "status": "off", "count": 0, "reason": "no API key"}
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [x, off]}, at - timedelta(hours=1))
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [x]}, at)  # stopped after X
    st.close()
    assert cli.main(["status"]) == 0
    tz = ZoneInfo(load_config().local_tz)
    last, before = (
        at.astimezone(tz).isoformat(),
        (at - timedelta(hours=1)).astimezone(tz).isoformat(),
    )
    assert (
        f"adds sources: 1 failing, last read {last}: Reddit: off: no API key (read {before}); "
        "X: 2 posts\n"
    ) in capsys.readouterr().out


def test_status_counts_a_failure_from_before_the_daemons_start_as_not_read(capsys, monkeypatch):
    from lineups_agent import chat_server as cs
    from lineups_agent.signals import health
    from lineups_agent.state import StateStore

    tz = ZoneInfo("Europe/Warsaw")
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 6, 9, 30, tzinfo=tz))
    x = {"source": "X", "status": "ok", "count": 1, "reason": ""}
    down = {"source": "BBM", "status": "failed", "count": 0, "reason": "Playwright error"}
    idle = {"source": "BBM", "status": "not read", "count": 0, "reason": "no add call"}
    failed, last = datetime(2026, 12, 5, 10, 16, tzinfo=tz), datetime(2026, 12, 6, 0, 45, tzinfo=tz)
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-05", "sources": [x, down]}, failed)
    st.log("adds_sources", {"fdate": "2026-12-05", "sources": [x, idle]}, last)
    st.set_value(health.STARTED, datetime(2026, 12, 5, 21, 0, tzinfo=tz).isoformat())
    st.close()
    assert cli.main(["status"]) == 0
    assert (  # now 6 Dec in Los Angeles too: 10:16 was an earlier fantasy night
        f"adds sources: last read {last.isoformat()}: X: 1 post; BBM: not read since the "
        f"restart (last read failed at Sat 5 Dec, 10:16: Playwright error) (read {failed.isoformat()})\n"
    ) in capsys.readouterr().out


def test_status_prints_how_far_last_season_has_come(capsys):
    from lineups_agent.state import StateStore

    assert cli.main(["status"]) == 0
    assert "history: last season: no day pass has reached it yet" in capsys.readouterr().out
    record = '{"at": "x", "past": {"season": "25", "held": 812, "error": %s}}'
    st = StateStore(paths.state_db())
    st.set_value("adds:backfill", record % "null")
    st.close()
    assert cli.main(["status"]) == 0
    assert "history: last season: 812/1230\n" in capsys.readouterr().out
    st = StateStore(paths.state_db())
    st.set_value("adds:backfill", record % '"could not read the box score of 0022500002"')
    st.close()
    assert cli.main(["status"]) == 0
    assert (
        "history: last season: 812/1230 (last error: could not read the box score of 0022500002)"
        in capsys.readouterr().out
    )


def test_status_prints_each_sources_count_and_what_x_cost_this_month(capsys):
    """#87 acceptance 5 (slice A): the report's players, X's posts, and the X reads spent."""
    from lineups_agent.signals.x_api import POSTS, USERS
    from lineups_agent.state import StateStore

    at = datetime.now(UTC).replace(microsecond=0)
    month = at.date().replace(day=1)
    lines = [
        {"source": "X", "status": "ok", "count": 3, "reason": ""},
        {"source": "NBA report", "status": "ok", "count": 65, "reason": "", "unit": "player"},
    ]
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-05", "sources": lines}, at)
    st.bump(POSTS, month, by=240)
    st.bump(USERS, month, by=5)
    st.close()
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    local = at.astimezone(ZoneInfo(load_config().local_tz)).isoformat()
    assert f"adds sources: last read {local}: X: 3 posts; NBA report: 65 players\n" in out
    assert (
        f"adds X: $1.25 of $20.00 in {month:%Y-%m}: 240 posts read, 5 accounts looked up\n"
    ) in out
