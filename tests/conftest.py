"""Suite-wide guards: no test may raise a real macOS notification."""

import subprocess

import pytest

from lineups_agent import notify


class Osascript:
    """Stands in for ``subprocess.run`` when it would start ``osascript``: records the
    call and starts nothing."""

    def __init__(self, real) -> None:
        self.real = real
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *args, **kwargs):
        if _is_osascript(cmd):
            self.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return self.real(cmd, *args, **kwargs)


def _is_osascript(cmd) -> bool:
    first = cmd[0] if isinstance(cmd, list | tuple) and cmd else cmd
    return isinstance(first, str) and first.rsplit("/", 1)[-1].startswith("osascript")


@pytest.fixture(autouse=True)
def no_osascript(monkeypatch):
    """Every test: ``notify.notify``'s default runner and ``subprocess.run`` never start
    ``osascript``. A test that tries fails at teardown, naming the notification; a test
    that means to (the guard's own test) clears ``calls`` first."""
    blocker = Osascript(subprocess.run)
    # notify's runner default was bound at import: replace it, not the module attribute.
    monkeypatch.setattr(notify.notify, "__defaults__", (blocker,))
    monkeypatch.setattr(subprocess, "run", blocker)
    yield blocker
    assert not blocker.calls, f"a test tried to raise a real macOS notification: {blocker.calls}"
