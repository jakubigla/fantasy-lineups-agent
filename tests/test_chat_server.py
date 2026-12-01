import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from lineups_agent import chat_server as cs
from lineups_agent import paths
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


def test_import_does_not_load_browser():
    code = (
        "import sys, lineups_agent.chat_server;"
        "bad=[m for m in sys.modules if m.startswith('lineups_agent.browser') or m.startswith('playwright')];"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
