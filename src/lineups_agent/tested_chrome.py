"""The Chrome major version the browser tests last passed on, and the daemon's own.

The guard rests on what only the browser tests prove (``browser/session.py``, its
limits): what the init script removes from every frame, what Chrome's "Preload
pages" setting turns off, and that Chrome, held to HTTP/1.1, ignores a 103 Early Hints
response. They prove it for the Chrome they ran on, while the session runs the system
Chrome, which updates itself. So each session records the version it
started (``VERSION_KEY``), and one that differs from the pin is an alert and a line
in ``lineups status``: rerun the browser tests on it.

To move the pin, run ``uv run pytest tests/test_session.py -m browser`` on the new
Chrome; once they pass, set ``TESTED_CHROME_MAJOR`` to the major version
``test_the_pin_is_the_chrome_the_browser_tests_run_on`` names (it fails until they
match). The chat server reads this module, so it never imports the browser package.
"""

from __future__ import annotations

TESTED_CHROME_MAJOR = 158
# The state store's key for the version the latest session started, and the alert's.
VERSION_KEY = "chrome:version"
ALERT_KEY = "chrome:untested"
RERUN = "uv run pytest tests/test_session.py -m browser"


def major(version: str) -> int | None:
    """``158`` for ``158.0.8127.108``; None for anything else."""
    head = version.split(".", 1)[0]
    return int(head) if head.isascii() and head.isdigit() else None


def untested(version: str) -> str | None:
    """What to do when ``version`` is not the Chrome the browser tests last passed on;
    None when it is."""
    if major(version) == TESTED_CHROME_MAJOR:
        return None
    return (
        f"Chrome {version} runs the sessions, but the browser tests last passed on Chrome"
        f" {TESTED_CHROME_MAJOR}: rerun them ({RERUN}), then set TESTED_CHROME_MAJOR in"
        " tested_chrome.py. Until then, what they prove about the guard is unproven"
        " on this Chrome."
    )
