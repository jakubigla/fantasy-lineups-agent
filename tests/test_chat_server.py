import json
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from helpers import ISAAC, VUCEVIC, WCJ, nba_game, nba_line, orlando_seasons

from lineups_agent import chat_server as cs
from lineups_agent import paths
from lineups_agent.config import Limits
from lineups_agent.engine.droppable import DroppableStore
from lineups_agent.gains_map import GainsMap, rebuild
from lineups_agent.signals import health
from lineups_agent.signals.nba_history import BoxScoreStore
from lineups_agent.state import StateStore


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    return tmp_path


def test_add_then_list():
    r = cs.add_note("bench", "rest Wemby", player="Victor Wembanyama")
    assert r["note"]["id"] == 1 and r["note"]["until"]
    notes = cs.list_notes()["notes"]
    assert [n["player"] for n in notes] == ["Victor Wembanyama"]


def test_remove_unknown_id():
    assert cs.remove_note(99)["removed"] is False


def test_remove_known():
    nid = cs.add_note("guidance", "keep him")["note"]["id"]
    assert cs.remove_note(nid)["removed"] is True
    assert cs.list_notes()["notes"] == []


def test_invalid_kind_returns_error():
    assert "error" in cs.add_note("drop", "x", player="A B")
    assert "error" in cs.add_note("bench", "x")  # player required


def test_tonight_resolves_to_fantasy_date(monkeypatch):
    # 03:00 Warsaw on the 27th is still the 26th in Los Angeles.
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 11, 27, 2, 0, tzinfo=UTC))
    r = cs.add_note("bench", "rest", player="A B", until="tonight")
    assert r["note"]["until"] == "2026-11-26"
    assert (
        cs.add_note("bench", "rest", player="A B", until="today")["note"]["until"] == "2026-11-26"
    )


def test_until_iso_and_default(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 11, 27, 20, 0, tzinfo=UTC))
    assert cs.add_note("guidance", "g", until="2026-12-01")["note"]["until"] == "2026-12-01"
    assert cs.add_note("guidance", "g")["note"]["until"] == "2026-12-11"
    assert "error" in cs.add_note("guidance", "g", until="soon")


def test_status_no_events():
    s = cs.status()
    assert s["daemon"] == "not running"
    assert s["mode"] == "shadow"
    assert s["claude"] == {"used_today": 0, "cap": 20}
    assert s["alerts"] == []


def test_status_with_events():
    now = datetime.now(UTC)
    st = StateStore(paths.state_db())
    st.log("heartbeat", {}, now - timedelta(seconds=30))
    st.log("pass", {"account": "h2h", "result": "ok"}, now - timedelta(minutes=5))
    st.log("pass", {"account": "roto", "result": "needs_login"}, now - timedelta(minutes=4))
    st.log("alert", {"key": "login:roto", "title": "Log in", "body": "b", "sent": True}, now)
    st.log("alert", {"key": "throttled", "title": "T", "body": "b", "sent": False}, now)
    st.log(
        "alert",
        {"key": "fetch:1", "title": "F", "body": "timeout", "sent": True, "notified": False},
        now,
    )
    st.log(
        "alert",
        {"key": "old", "title": "Old", "body": "b", "sent": True},
        now - timedelta(hours=30),
    )
    for _ in range(3):
        st.bump("claude", cs.fantasy_date(now, "America/Los_Angeles"))
    st.close()
    s = cs.status()
    assert s["daemon"]["state"] == "running" and 25 <= s["daemon"]["heartbeat_age_s"] <= 40
    assert s["logins"]["h2h"]["result"] == "ok"
    assert s["logins"]["roto"]["result"] == "needs_login"
    assert s["claude"]["used_today"] == 3
    assert [(a["key"], a["sent"], a["notified"]) for a in s["alerts"]] == [
        ("login:roto", True, True),  # logged before "notified" existed: sent means notified
        ("throttled", False, False),
        ("fetch:1", True, False),
    ]
    assert s["alerts"][2]["body"] == "timeout"


def test_status_stale_heartbeat():
    st = StateStore(paths.state_db())
    st.log("heartbeat", {}, datetime.now(UTC) - timedelta(minutes=6))
    st.close()
    assert cs.status()["daemon"] == "not running"


NOW = datetime(2026, 12, 4, 8, 45, tzinfo=UTC)


def beat(busy, busy_s, ago_s=30) -> dict:
    return {"at": NOW - timedelta(seconds=ago_s), "payload": {"busy": busy, "busy_s": busy_s}}


@pytest.mark.parametrize(
    ("last", "state"),
    [
        (None, "not running"),  # no beat in five minutes: the process is gone
        (beat(None, 12), {"state": "running", "heartbeat_age_s": 30}),
        # A step shows as busy only once it has run over a minute.
        (beat("tick", cs.BUSY_AFTER_S), {"state": "running", "heartbeat_age_s": 30}),
        (
            beat("watch", cs.BUSY_AFTER_S + 1),
            {"state": "busy", "busy": "watch", "busy_s": 61, "heartbeat_age_s": 30},
        ),
        (
            beat("watch", 1020),
            {"state": "busy", "busy": "watch", "busy_s": 1020, "heartbeat_age_s": 30},
        ),
        (
            beat("watch", 7200),
            {"state": "busy", "busy": "watch", "busy_s": 7200, "heartbeat_age_s": 30},
        ),
        (
            beat("watch", 7201),
            {"state": "not running", "hung": "watch", "hung_s": 7201, "heartbeat_age_s": 30},
        ),
        (
            beat(None, 7201),
            {
                "state": "not running",
                "hung": "the main loop",
                "hung_s": 7201,
                "heartbeat_age_s": 30,
            },
        ),
        # A daemon from before the busy field: its beat alone says it runs.
        (
            {"at": NOW - timedelta(seconds=30), "payload": {}},
            {"state": "running", "heartbeat_age_s": 30},
        ),
    ],
)
def test_the_last_beat_says_whether_the_daemon_runs_is_busy_or_is_gone(last, state):
    assert cs.daemon_state(last, NOW, 7200) == state


@pytest.mark.parametrize(("pages", "hung_after"), [(400, 7200), (600, 9000)])
def test_a_step_is_hung_only_past_a_whole_days_pages(pages, hung_after):
    """400 pages at 9 + 3 s and the margin is 6600 s: the two-hour floor. 600 is 9000 s."""
    assert cs.hung_after_s(Limits(yahoo_daily_pages=pages)) == hung_after


def test_status_reads_hung_against_the_configured_page_budget(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: NOW)
    paths.config_file().parent.mkdir(parents=True, exist_ok=True)
    paths.config_file().write_text("[limits]\nyahoo_daily_pages = 600\n")
    st = StateStore(paths.state_db())
    st.log("heartbeat", {"busy": "day_pass h2h", "busy_s": 9000}, NOW - timedelta(seconds=30))
    st.close()
    assert cs.status()["daemon"]["state"] == "busy"
    st = StateStore(paths.state_db())
    st.log("heartbeat", {"busy": "day_pass h2h", "busy_s": 9001}, NOW - timedelta(seconds=20))
    st.close()
    assert cs.status()["daemon"]["state"] == "not running"


def test_status_reads_the_last_beat(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: NOW)
    st = StateStore(paths.state_db())
    st.log("heartbeat", {"busy": None, "busy_s": 3}, NOW - timedelta(minutes=2))
    st.log("heartbeat", {"busy": "watch", "busy_s": 600}, NOW - timedelta(minutes=1))
    st.close()
    assert cs.status()["daemon"] == {
        "state": "busy",
        "busy": "watch",
        "busy_s": 600,
        "heartbeat_age_s": 60,
    }


def test_last_night_empty_and_present():
    assert "no summaries" in cs.last_night()["message"]
    paths.summaries_dir().mkdir(parents=True)
    (paths.summaries_dir() / "2026-11-25.md").write_text("old")
    (paths.summaries_dir() / "2026-11-26.md").write_text("# new")
    r = cs.last_night()
    assert r["markdown"] == "# new" and r["path"].endswith("2026-11-26.md")


def test_set_mode_validates_and_writes():
    assert "error" in cs.set_mode("yolo")
    r = cs.set_mode("live")
    assert r["mode"] == "live" and "12:00" in r["message"]
    assert cs.status()["mode"] == "live"
    assert r["message"] == cs._PICKUP  # adds off: nothing more to say


@pytest.mark.parametrize("adds", ["shadow", "live"])
def test_the_lineups_mode_reply_says_the_adds_keep_their_own_mode(adds):
    """Verifier V13 (PR #36 pass 3): "back to shadow" stops lineup saves only; with adds
    live the agent still adds and drops, and the reply says so."""
    assert "error" not in cs.set_mode(adds, target="adds")
    r = cs.set_mode("shadow")
    assert (r["target"], r["mode"]) == ("lineups", "shadow")
    assert r["message"] == f"{cs._PICKUP} {cs.ADDS_OWN_MODE.format(adds=adds)}"
    assert f"keep their own mode, {adds}" in r["message"]
    assert cs.status()["adds_mode"] == adds


def test_import_does_not_load_browser():
    code = (
        "import sys, lineups_agent.chat_server;"
        "bad=[m for m in sys.modules if m.startswith('lineups_agent.browser') or m.startswith('playwright')];"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_droppable_set_list_remove_on_a_scratch_home(home):
    r = cs.set_droppable("Danny Wolf", "1001")
    assert r["droppable"] == {
        "id": 1,
        "league": "1001",
        "player": "Danny Wolf",
        "added_by": "owner",
        "until": None,
        "seen": False,
        "shows_from": None,
    }
    assert (home / ".local/share/fantasy-lineups-agent/droppable.json").exists()
    assert cs.list_droppable()["droppable"] == [r["droppable"]]
    assert cs.remove_droppable(1) == {"removed": True, "id": 1}
    assert cs.remove_droppable(1) == {"removed": False, "id": 1}
    assert cs.list_droppable()["droppable"] == []


def test_an_agent_add_lists_the_day_the_roster_shows_him(home):
    store = DroppableStore(paths.droppable_file())
    store.mark_agent_added("1001", "Stream Guy", date(2026, 12, 5))
    (listed,) = cs.list_droppable()["droppable"]
    assert (listed["added_by"], listed["shows_from"]) == ("agent", "2026-12-05")
    json.dumps(listed)  # plain JSON for the chat


def test_set_droppable_until_resolves_to_the_fantasy_date(monkeypatch):
    # 03:00 Warsaw on the 2nd is still the 1st in Los Angeles.
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 2, 2, 0, tzinfo=UTC))
    assert cs.set_droppable("A B", "1001", until="tonight")["droppable"]["until"] == "2026-12-01"
    assert cs.set_droppable("C D", "1001", until="2026-12-05")["droppable"]["until"] == "2026-12-05"
    assert [e["player"] for e in cs.list_droppable()["droppable"]] == ["A B", "C D"]
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 2, 20, 0, tzinfo=UTC))
    assert [e["player"] for e in cs.list_droppable()["droppable"]] == ["C D"]


def test_set_droppable_errors_are_returned_not_raised(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 2, 20, 0, tzinfo=UTC))
    assert "league" in cs.set_droppable("A B", "my roto league")["error"]
    assert "already past" in cs.set_droppable("A B", "1001", until="2026-12-01")["error"]
    assert "error" in cs.set_droppable("A B", "1001", until="soon")
    assert cs.list_droppable()["droppable"] == []


def test_droppable_tools_report_an_unreadable_file(home):
    (home / ".local/share/fantasy-lineups-agent/droppable.json").mkdir(parents=True)
    assert "could not store" in cs.set_droppable("A B", "1001")["error"]
    assert "error" in cs.list_droppable()
    r = cs.remove_droppable(1)
    assert r["removed"] is False and "error" in r


def test_status_shows_the_adds_mode(home):
    assert cs.status()["adds_mode"] == "off"
    cfg = home / ".config/fantasy-lineups-agent/config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[adds]\nmode = "shadow"\n')
    assert cs.status()["adds_mode"] == "shadow"


def test_set_mode_with_the_adds_target_sets_only_the_adds_mode():
    r = cs.set_mode("shadow", target="adds")
    assert r == {"target": "adds", "mode": "shadow", "message": cs._PICKUP}
    s = cs.status()
    assert (s["mode"], s["adds_mode"]) == ("shadow", "shadow")
    assert cs.set_mode("off", target="adds")["mode"] == "off"
    assert cs.status()["adds_mode"] == "off"


def test_adds_live_is_set_on_the_owners_word_with_the_first_week_note():
    r = cs.set_mode("live", target="adds")
    assert (r["target"], r["mode"]) == ("adds", "live")
    assert r["message"] == f"{cs._PICKUP} {cs.ADDS_LIVE_NOTE}"
    assert cs.status()["adds_mode"] == "live"
    assert cs.set_mode("off", target="adds")["mode"] == "off"


def test_bad_adds_modes_and_targets_are_errors():
    assert "'on'" in cs.set_mode("on", target="adds")["error"]
    assert "target must be" in cs.set_mode("shadow", target="h2h")["error"]
    assert cs.status()["adds_mode"] == "off"


def test_set_adds_mode_errors_are_returned_not_raised(monkeypatch):
    def broken(mode):
        raise OSError("read-only")

    monkeypatch.setattr(cs, "_set_adds_mode", broken)
    assert cs.set_mode("shadow", target="adds") == {"error": "read-only"}


def test_status_shows_the_last_watch_pass_and_the_add_calls():
    assert cs.status()["adds"] == {
        "claude_used_today": 0,
        "claude_cap": 10,
        "last_watch_pass": None,
        "pages": {
            "watch_today": 0,
            "roto_today": 0,
            "cap": 400,
            "reserve": 120,
            "watch_shut_out": False,
        },
        "sources": None,
        "x": {
            "month": f"{datetime.now(UTC):%Y-%m}",
            "posts": 0,
            "users": 0,
            "spent_usd": 0.0,
            "budget_usd": 20.0,
        },
        "last_season": None,
    }
    st = StateStore(paths.state_db())
    st.set_value("adds:last_pass", '{"at": "2026-12-03T02:14:00+01:00", "result": "ok"}')
    st.close()
    assert cs.status()["adds"]["last_watch_pass"]["result"] == "ok"


def test_status_shows_the_sessions_chrome_against_the_tested_one(monkeypatch):
    from lineups_agent import tested_chrome

    monkeypatch.setattr(tested_chrome, "TESTED_CHROME_MAJOR", 158)
    assert cs.status()["chrome"] == {"version": None, "tested_major": 158, "untested": None}
    st = StateStore(paths.state_db())
    st.set_value("chrome:version", "158.0.8127.108")
    st.close()
    assert cs.status()["chrome"] == {
        "version": "158.0.8127.108",
        "tested_major": 158,
        "untested": None,
    }
    st = StateStore(paths.state_db())
    st.set_value("chrome:version", "159.0.1.2")
    st.close()
    chrome = cs.status()["chrome"]
    assert chrome["version"] == "159.0.1.2"
    assert "last passed on Chrome 158" in chrome["untested"]


def test_open_dashboard_starts_the_cockpit_opens_the_browser_and_returns_the_url(monkeypatch):
    import threading

    from lineups_agent.dashboard import launch, server

    started: list[server.CockpitServer] = []

    def start() -> int:  # the detached process, faked: a server in a thread
        httpd = server.CockpitServer("token-1")
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}).start()
        started.append(httpd)
        state = server.ServerState(4242, httpd.port, httpd.token, "2026-12-04T12:00:00+00:00")
        server.write_state(paths.dashboard_file(), state)
        return 4242

    opened: list[str] = []
    monkeypatch.setattr(launch, "start_server", start)
    monkeypatch.setattr(launch.webbrowser, "open", lambda url: opened.append(url) or True)
    try:
        first = cs.open_dashboard()
        again = cs.open_dashboard()
    finally:
        for httpd in started:
            httpd.shutdown()
            httpd.server_close()
    url = f"http://127.0.0.1:{started[0].port}/open?token=token-1"
    assert first == {"url": url, "reused": False, "opened": True}
    assert again == {"url": url, "reused": True, "opened": True}
    assert opened == [url, url] and len(started) == 1


def test_open_dashboard_reports_an_error_without_raising(monkeypatch):
    from lineups_agent.dashboard import launch

    def boom():
        raise RuntimeError("the dashboard server did not start")

    monkeypatch.setattr(launch, "ensure", boom)
    assert cs.open_dashboard() == {"error": "the dashboard server did not start"}


def test_the_dashboard_does_not_load_the_browser_package():
    code = (
        "import sys, lineups_agent.dashboard.launch, lineups_agent.dashboard.server;"
        "bad=[m for m in sys.modules if m.startswith('lineups_agent.browser') or m.startswith('playwright')];"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_status_names_what_each_source_gave_the_last_watch_pass_that_read_them():
    now = datetime.now(UTC)
    off = {"source": "Reddit", "status": "off", "count": 0, "reason": "no API key"}
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-03", "sources": [off]}, now - timedelta(days=8))
    assert cs.status()["adds"]["sources"] is None  # older than a week
    ok = {"source": "X", "status": "ok", "count": 35, "reason": ""}
    st.log("adds_sources", {"fdate": "2026-12-03", "sources": [ok]}, now - timedelta(hours=2))
    st.log("adds_sources", {"fdate": "2026-12-03", "sources": [ok, off]}, now - timedelta(hours=1))
    st.close()
    sources = cs.status()["adds"]["sources"]
    assert [{k: v for k, v in line.items() if k != "at"} for line in sources["lines"]] == [ok, off]
    assert datetime.fromisoformat(sources["at"]) == now - timedelta(hours=1)
    assert {datetime.fromisoformat(line["at"]) for line in sources["lines"]} == {
        now - timedelta(hours=1)
    }


def test_status_gives_this_months_x_reads_and_their_cost():
    from lineups_agent.signals.x_api import POSTS, USERS

    now = datetime.now(UTC)
    st = StateStore(paths.state_db())
    st.bump(POSTS, now.date().replace(day=1), by=100)
    st.bump(USERS, now.date().replace(day=1), by=2)
    st.close()
    assert cs.status()["adds"]["x"] == {
        "month": f"{now:%Y-%m}",
        "posts": 100,
        "users": 2,
        "spent_usd": 0.52,
        "budget_usd": 20.0,
    }


def test_status_keeps_a_failing_source_a_partial_pass_did_not_read():
    """V1-2: a pass that stopped for a lineup check after X keeps Reddit's earlier off line."""
    now = datetime.now(UTC)
    x = {"source": "X", "status": "ok", "count": 0, "reason": ""}
    off = {"source": "Reddit", "status": "off", "count": 0, "reason": "no API key"}
    bsky = {"source": "Bluesky", "status": "not configured", "count": 0, "reason": ""}
    st = StateStore(paths.state_db())
    st.log(
        "adds_sources", {"fdate": "2026-12-06", "sources": [x, bsky, off]}, now - timedelta(hours=1)
    )
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [x]}, now)  # stopped after X
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [{"lines": "of another shape"}]}, now)
    st.close()
    sources = cs.status()["adds"]["sources"]
    assert [(line["source"], datetime.fromisoformat(line["at"])) for line in sources["lines"]] == [
        ("X", now),
        ("Bluesky", now - timedelta(hours=1)),
        ("Reddit", now - timedelta(hours=1)),
    ]
    assert datetime.fromisoformat(sources["at"]) == now


def test_status_keeps_bbms_last_real_read_over_a_pass_without_an_add_call():
    now = datetime.now(UTC)
    idle = {"source": "BBM", "status": "not read", "count": 0, "reason": "no add call"}
    ok = {"source": "BBM", "status": "ok", "count": 2, "reason": "", "unit": "player"}
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [idle]}, now - timedelta(hours=2))
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [ok]}, now - timedelta(hours=1))
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [idle]}, now)
    st.close()
    (line,) = cs.status()["adds"]["sources"]["lines"]
    assert line["status"] == "ok" and datetime.fromisoformat(line["at"]) == now - timedelta(hours=1)


def test_status_says_bbm_is_not_read_once_configured_not_still_unconfigured():
    """#86 V3-2: the owner set bbm_league_id after a pass that found none."""
    now = datetime.now(UTC)
    none = {"source": "BBM", "status": "not configured", "count": 0, "reason": ""}
    idle = {"source": "BBM", "status": "not read", "count": 0, "reason": "no add call"}
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-05", "sources": [none]}, now - timedelta(days=1))
    st.log("adds_sources", {"fdate": "2026-12-06", "sources": [idle]}, now)
    st.close()
    (line,) = cs.status()["adds"]["sources"]["lines"]
    assert {k: v for k, v in line.items() if k != "at"} == idle
    assert datetime.fromisoformat(line["at"]) == now


def test_status_keeps_a_login_needed_nights_ago_failing_through_nights_bbm_was_not_read():
    """#107: the cockpit carries it the same way (test_dashboard_model)."""
    now = datetime.now(UTC)
    login = {"source": "BBM", "status": "off", "count": 0, "reason": "needs login"}
    idle = {"source": "BBM", "status": "not read", "count": 0, "reason": "no add call"}
    st = StateStore(paths.state_db())
    st.log("adds_sources", {"fdate": "2026-12-03", "sources": [login]}, now - timedelta(days=3))
    for days in (2, 1, 0):
        st.log(
            "adds_sources", {"fdate": "2026-12-06", "sources": [idle]}, now - timedelta(days=days)
        )
    st.close()
    (line,) = cs.status()["adds"]["sources"]["lines"]
    assert {k: v for k, v in line.items() if k != "at"} == login
    assert datetime.fromisoformat(line["at"]) == now - timedelta(days=3)


# A BBM failure at 10:16, the daemon restarted at 21:00, then passes without an add call (#105).
WARSAW = ZoneInfo("Europe/Warsaw")
BBM_DOWN = {"source": "BBM", "status": "failed", "count": 0, "reason": "Playwright error"}
BBM_IDLE = {"source": "BBM", "status": "not read", "count": 0, "reason": "no add call"}
BBM_LOGIN = {"source": "BBM", "status": "off", "count": 0, "reason": "needs login"}


def restarted(monkeypatch, *passes: tuple[int, int, dict]) -> list[dict]:
    """``status()``'s source lines after BBM passes at (hour, minute) on 5 Dec, the daemon
    started at 21:00 and read at 00:45 on 6 Dec (5 Dec in Los Angeles)."""
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 6, 0, 45, tzinfo=WARSAW))
    st = StateStore(paths.state_db())
    for hour, minute, line in passes:
        at = datetime(2026, 12, 5, hour, minute, tzinfo=WARSAW)
        st.log("adds_sources", {"fdate": "2026-12-05", "sources": [line]}, at)
    st.set_value(health.STARTED, datetime(2026, 12, 5, 21, 0, tzinfo=WARSAW).isoformat())
    st.close()
    return cs.status()["adds"]["sources"]["lines"]


def test_status_shows_a_failure_from_before_the_daemons_start_as_not_read_since_the_restart(
    monkeypatch,
):
    (line,) = restarted(monkeypatch, (10, 16, BBM_DOWN), (12, 7, BBM_IDLE), (21, 6, BBM_IDLE))
    assert line["status"] == "not read"
    assert line["line"] == (
        "BBM: not read since the restart (last read failed at Sat 5 Dec, 10:16: Playwright error)"
    )
    assert datetime.fromisoformat(line["at"]) == datetime(2026, 12, 5, 10, 16, tzinfo=WARSAW)


def test_status_keeps_a_failure_read_since_the_daemons_start_failing(monkeypatch):
    (line,) = restarted(monkeypatch, (10, 16, BBM_IDLE), (21, 6, BBM_DOWN), (23, 45, BBM_IDLE))
    assert {k: v for k, v in line.items() if k != "at"} == BBM_DOWN


def test_status_keeps_a_login_needed_from_before_the_daemons_start_for_the_owner(monkeypatch):
    (line,) = restarted(monkeypatch, (10, 16, BBM_LOGIN), (21, 6, BBM_IDLE))
    assert {k: v for k, v in line.items() if k != "at"} == BBM_LOGIN


def test_status_says_how_far_last_season_has_come():
    assert cs.status()["adds"]["last_season"] is None  # no day pass has backfilled yet
    st = StateStore(paths.state_db())
    st.set_value("adds:backfill", '{"at": "x", "fetched": 0, "remaining": 0, "past": null}')
    st.close()
    assert cs.status()["adds"]["last_season"] is None  # the schedule did not read
    st = StateStore(paths.state_db())
    st.set_value(
        "adds:backfill",
        '{"at": "x", "fetched": 0, "remaining": 0,'
        ' "past": {"season": "25", "held": 812, "fetched": 400, "error": "could not read y"}}',
    )
    st.close()
    assert cs.status()["adds"]["last_season"] == {
        "season": "25",
        "held": 812,
        "of": 1230,
        "error": "could not read y",
    }


# --- who gains and the owner's hints ---------------------------------------------------------

WHEN = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)


def built_map() -> None:
    """The constructed Orlando history in the scratch home's store, and its map."""
    history = BoxScoreStore()
    for games in orlando_seasons():
        for box in games:
            history.add(box)
    rebuild(history, GainsMap(), WHEN)


def test_who_gains_returns_the_learned_teammates_best_first_and_the_owners_hint(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: WHEN)
    built_map()
    hint = cs.add_hint("Wendell Carter Jr.", "Jonathan Isaac", note="minutes at the 4")["hint"]
    assert hint == {
        "id": 1,
        "out": "Wendell Carter Jr.",
        "gains": "Jonathan Isaac",
        "note": "minutes at the 4",
        "until": None,
        "team": "ORL",
        "by": "owner",
    }

    r = cs.who_gains("Wendell Carter Jr.")
    (entry,) = r["map"]
    assert (entry["player"], entry["team"], entry["position"], entry["basis"]) == (
        "Wendell Carter Jr.",
        "ORL",
        None,
        "learned",
    )
    assert [line.split(":")[0] for line in entry["lines"]] == [
        "Goga Bitadze (learned)",
        "Nikola Vučević (learned)",
        "Franz Wagner (learned)",
    ]  # Jonathan Isaac gained nothing: not listed
    assert entry["lines"][0].startswith("Goga Bitadze (learned): value +")
    assert "this season and 3 (vs 7 with) last season, at half weight" in entry["lines"][0]
    assert entry["sample"] == {
        "this_season": {"missed": 4, "played": 6},
        "last_season": {"missed": 3, "played": 7},
    }
    assert entry["confidence"] == "medium"
    assert entry["computed_at"] == WHEN.isoformat()
    assert entry["note"].startswith("learned from 4 games without Wendell Carter Jr.")
    assert r["hints"] == [hint]


def test_who_gains_says_when_a_player_is_no_regular_or_has_no_sample(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: WHEN)
    built_map()
    bench = cs.who_gains("Goga Bitadze")
    assert bench["map"] == [] and "not a regular" in bench["message"]
    (franz,) = cs.who_gains("franz wagner")["map"]
    assert franz["basis"] == "position"
    assert franz["lines"] == []  # no start in this history: no position, so no backups
    assert franz["message"] == (
        "no sample to learn from: Franz Wagner: 0 games missed, 10 played this season, "
        "0 games missed, 10 played last season (needs 3 of each)"
    )


def test_who_gains_before_the_map_is_built_still_shows_the_owners_hints():
    cs.add_hint("Tyrese Haliburton", "Andrew Nembhard")
    r = cs.who_gains("Tyrese Haliburton")
    assert r["map"] is None and "not built yet" in r["message"]
    assert [h["gains"] for h in r["hints"]] == ["Andrew Nembhard"]


@pytest.mark.parametrize("first", ["who_gains", "list_hints"])
def test_a_hint_whose_teammate_has_left_no_longer_shows(monkeypatch, first):
    monkeypatch.setattr(cs, "_now", lambda: WHEN)
    built_map()
    cs.add_hint("Wendell Carter Jr.", "Nikola Vucevic")
    assert [h["gains"] for h in cs.list_hints()["hints"]] == ["Nikola Vucevic"]
    # Vučević is traded: his newest row is for Chicago, and the map is rebuilt.
    history = BoxScoreStore()
    history.add(
        nba_game("26", 10, nba_line(WCJ, 30), nba_line(ISAAC, 8), nba_line(VUCEVIC, 20, "CHI"))
    )
    rebuild(history, GainsMap(), WHEN)
    reads = {
        "who_gains": lambda: cs.who_gains("Wendell Carter Jr.")["hints"],
        "list_hints": lambda: cs.list_hints()["hints"],
    }
    assert reads[first]() == []  # either tool retires it
    assert [read() for read in reads.values()] == [[], []]


def test_hint_tools_add_list_remove_and_refuse(monkeypatch):
    monkeypatch.setattr(cs, "_now", lambda: datetime(2026, 12, 2, 2, 0, tzinfo=UTC))
    built_map()
    assert cs.add_hint("A B", "C D", until="tonight")["hint"]["until"] == "2026-12-01"
    assert "already past" in cs.add_hint("A B", "E F", until="2026-11-30")["error"]
    assert "error" in cs.add_hint("A B", "E F", until="soon")
    assert "his own absence" in cs.add_hint("A B", "a b")["error"]
    assert [h["id"] for h in cs.list_hints()["hints"]] == [1]
    assert cs.remove_hint(1) == {"removed": True, "id": 1}
    assert cs.remove_hint(1) == {"removed": False, "id": 1}
    assert cs.list_hints()["hints"] == []


def test_hint_tools_report_an_unreadable_file(home):
    (home / ".local/share/fantasy-lineups-agent/hints.json").mkdir(parents=True)
    assert "could not store hint" in cs.add_hint("A B", "C D")["error"]
    assert "error" in cs.list_hints()
    assert "error" in cs.who_gains("A B")
    r = cs.remove_hint(1)
    assert r["removed"] is False and "error" in r
