import subprocess
from datetime import UTC, date, datetime, timedelta

import pytest

from lineups_agent.notify import Alerts, notify, write_summary
from lineups_agent.state import StateStore

T0 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


class FakeRunner:
    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(cmd, 0)


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


def test_notify_escapes_applescript_quotes():
    r = FakeRunner()
    notify('He said "out"', "a\\b\nc", runner=r)
    cmd, kwargs = r.calls[0]
    assert cmd[:2] == ["osascript", "-e"]
    assert cmd[2] == 'display notification "a\\\\b c" with title "He said \\"out\\""'
    assert kwargs["check"] is False
    assert kwargs["timeout"] == 10


def test_notify_never_raises(capsys):
    notify("t", "b", runner=FakeRunner(exc=subprocess.TimeoutExpired("osascript", 10)))
    notify("t", "b", runner=FakeRunner(exc=FileNotFoundError("osascript")))
    assert capsys.readouterr().err


def test_alert_deduped_within_six_hours(store):
    sent = []
    alerts = Alerts(store, notifier=lambda t, b: sent.append((t, b)))
    assert alerts.alert("login:h2h", "Login", "needed", T0) is True
    assert alerts.alert("login:h2h", "Login", "needed", T0 + timedelta(hours=5)) is False
    assert alerts.alert("crash", "X", "y", T0 + timedelta(hours=5)) is True
    assert alerts.alert("login:h2h", "Login", "needed", T0 + timedelta(hours=6)) is True
    assert len(sent) == 3
    logged = store.events(T0 - timedelta(hours=1), ["alert"])
    assert [e["payload"]["sent"] for e in logged] == [True, False, True, True]
    assert logged[0]["payload"] == {
        "key": "login:h2h",
        "title": "Login",
        "body": "needed",
        "sent": True,
        "notified": True,
    }


def test_only_actionable_alerts_notify(store):
    sent = []
    alerts = Alerts(store, notifier=lambda t, b: sent.append(t))
    for key in (
        "fetch:1",
        "unfilled:1:x",
        "claude",
        "save_failed:1",
        "login:h2h",
        "guard:roto",
        "roster:2902:6702",
        "roster:2902",
        "crash",
        "battery",
    ):
        assert alerts.alert(key, key, "body", T0) is True
    assert sent == [
        "login:h2h",
        "guard:roto",
        "roster:2902:6702",
        "roster:2902",
        "crash",
        "battery",
    ]
    logged = {e["payload"]["key"]: e["payload"] for e in store.events(T0, ["alert"])}
    assert logged["fetch:1"]["sent"] is True and logged["fetch:1"]["notified"] is False
    assert logged["crash"]["notified"] is True
    # A quiet alert still uses the de-dup window: a repeat within 6 h is throttled.
    assert alerts.alert("fetch:1", "f", "b", T0 + timedelta(hours=1)) is False


def _item(**kw):
    base = {
        "league_id": "1",
        "league_name": "League One",
        "account": "h2h",
        "moves": [],
        "late_swaps": [],
        "not_saved": [],
        "kept_manual": [],
        "used_claude": True,
        "fallback_reason": None,
        "problems": [],
        "shadow": False,
    }
    return base | kw


def test_write_summary(tmp_path):
    out = tmp_path / "new" / "summaries"
    items = [
        _item(
            moves=[{"name": "Wembanyama", "from": "Util", "to": "BN"}],
            late_swaps=[{"name": "Jokic", "from": "BN", "to": "C"}],
            kept_manual=["Curry"],
        ),
        _item(
            league_name="Roto",
            account="roto",
            used_claude=False,
            fallback_reason="timeout",
            problems=["a", "b"],
            shadow=True,
        ),
    ]
    path = write_summary(items, date(2026, 11, 26), out)
    assert path == out / "2026-11-26.md"
    text = path.read_text()
    lines = text.splitlines()
    assert lines[0] == "# Lineups — 2026-11-26"
    assert "2 leagues · 1 saved · 0 not saved · 1 late swaps · 2 problems" in lines
    assert "## League One (h2h)" in text
    assert "- Wembanyama: Util → BN" in text
    assert "Curry" in text
    assert "Shadow mode: nothing was saved." in text
    assert "Rules (fallback: timeout)" in text
    assert "Claude" in text
    assert "### Not saved" not in text
    assert not list(out.glob("*.tmp"))


def test_write_summary_not_saved(tmp_path):
    items = [
        _item(
            not_saved=[{"name": "Gobert", "from": "BN", "to": "Util"}],
            problems=["fetch failed: navigation blocked by guard"],
        ),
        _item(league_name="Quiet"),
    ]
    text = write_summary(items, date(2026, 11, 27), tmp_path).read_text()
    assert "2 leagues · 0 saved · 1 not saved · 0 late swaps · 1 problems" in text
    assert "### Not saved\n\n- Gobert: BN → Util" in text
    assert "### Moves" not in text and "### Late swaps" not in text


def test_no_test_can_start_osascript(no_osascript, store):
    """tests/conftest.py: the default notifier, Alerts and subprocess.run all stop at the
    stand-in, which starts nothing and fails the test that tried at teardown."""
    notify("t", "b")
    Alerts(store).alert("guard:roto", "Request blocked", "body", T0)
    subprocess.run(["/usr/bin/osascript", "-e", "beep"], check=False)
    assert [c[0] for c in no_osascript.calls] == ["osascript", "osascript", "/usr/bin/osascript"]
    assert subprocess.run(["true"], check=False).returncode == 0  # anything else still runs
    no_osascript.calls.clear()


def test_write_summary_shows_the_nights_adds_under_their_own_heading(tmp_path):
    lines = ["02:14 would add A B for C D in League 1 — starts tonight", "3 watch passes"]
    text = write_summary([], date(2026, 11, 26), tmp_path, lines).read_text()
    assert "## Overnight adds (shadow)\n\nShadow mode: nothing was added or dropped.\n" in text
    assert "- 02:14 would add A B for C D in League 1 — starts tonight\n- 3 watch passes\n" in text
    live = write_summary([], date(2026, 11, 27), tmp_path, lines, "live").read_text()
    assert "## Overnight adds (live)" in live and "Shadow mode" not in live
    assert "Overnight adds" not in write_summary([], date(2026, 11, 28), tmp_path).read_text()
