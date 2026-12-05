"""``lineups login <profile>``: a plain Chrome on the profile.

It starts an ordinary Google Chrome (no Playwright, no automation or
remote-debugging flags) so a human can sign in; Yahoo and Google refuse sign-in
in automation-controlled browsers. Afterwards the guarded headless session
reuses the saved cookies. ``h2h`` and ``roto`` open at Yahoo's login page, ``bbm``
at Basketball Monster's (#75): that profile never holds a Yahoo session.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType

from lineups_agent import paths
from lineups_agent.browser.session import (
    CHROME_ENV,
    BrowserBusy,
    ProfileLock,
    chrome_binary,
    disable_session_restore,
)
from lineups_agent.paths import BBM, Profile

YAHOO_LOGIN_URL = "https://login.yahoo.com/"
BBM_LOGIN_URL = "https://basketballmonster.com/login.aspx"
# No automation flag: Yahoo and Google refuse sign-in in an automated browser. No
# component updates land in the profile. Background networking stays on, so Safe
# Browsing's lists are current while the owner types the password; the variations seed
# it also fetches is deleted before every session (``forget_variations_seed``).
LOGIN_CHROME_ARGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--new-window",
    "--disable-component-update",
)
# Time Chrome gets after SIGTERM to flush cookies to disk before it is killed.
CHROME_QUIT_TIMEOUT_S = 15
CHROME_POLL_INTERVAL_S = 0.2
# Chrome exiting this soon means it handed off to a Chrome already on the profile
# (or could not start at all).
CHROME_STARTUP_GRACE_S = 3
PROFILE_IN_USE = "That Chrome profile is already open — quit it (Cmd+Q) and rerun"
QUIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


def _wait_for_enter_or_exit(
    proc: subprocess.Popen[bytes], read_line: Callable[[str], object]
) -> bool:
    """True if Enter (or EOF) came first, False if Chrome exited first."""
    entered = threading.Event()

    def reader() -> None:
        try:
            read_line("")
        except (EOFError, OSError):
            pass
        finally:
            entered.set()

    threading.Thread(target=reader, daemon=True).start()
    while proc.poll() is None:
        if entered.wait(CHROME_POLL_INTERVAL_S):
            return True
    return False


def _quit_chrome(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=CHROME_QUIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        print(
            f"Chrome ignored SIGTERM for {CHROME_QUIT_TIMEOUT_S} s and was killed; "
            "cookies may not have been saved.",
            file=sys.stderr,
        )


class _LoginInterrupted(Exception):
    pass


def _on_quit_signal(signum: int, frame: FrameType | None) -> None:
    for sig in QUIT_SIGNALS:  # a second signal must not interrupt the cleanup
        signal.signal(sig, signal.SIG_IGN)
    raise _LoginInterrupted(signal.Signals(signum).name)


def _profile_in_use(profile: Path) -> bool:
    """A live process owns Chrome's ``SingletonLock`` (symlink to "<host>-<pid>")."""
    try:
        target = os.readlink(profile / "SingletonLock")
    except OSError:
        return False
    pid_text = target.rpartition("-")[2]
    if not pid_text.isdigit():
        return False
    try:
        os.kill(int(pid_text), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _site(account: Profile) -> tuple[str, str]:
    """The login page a profile opens at, and the site's name for the prompt."""
    return (BBM_LOGIN_URL, "Basketball Monster") if account == BBM else (YAHOO_LOGIN_URL, "Yahoo")


def _supervise(
    proc: subprocess.Popen[bytes],
    stdin_is_tty: bool,
    read_line: Callable[[str], object],
    site: str = "Yahoo",
) -> int:
    try:
        proc.wait(timeout=CHROME_STARTUP_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    else:
        print(
            f"{PROFILE_IN_USE} (or Chrome failed to start; status {proc.returncode}).",
            file=sys.stderr,
        )
        return 1
    if stdin_is_tty:
        print(
            f"Log into {site} in the Chrome window, then press Enter here "
            "(or quit that Chrome window with Cmd+Q)."
        )
        if _wait_for_enter_or_exit(proc, read_line):
            _quit_chrome(proc)
            return 0
    else:
        print(
            f"Log into {site} in the Chrome window, then quit that Chrome window with "
            "Cmd+Q (closing the window alone keeps Chrome running on macOS)."
        )
        proc.wait()
    if proc.returncode != 0:
        print(f"Chrome exited with status {proc.returncode}.", file=sys.stderr)
        return 1
    return 0


def login(
    account: Profile,
    *,
    stdin_is_tty: bool | None = None,
    read_line: Callable[[str], object] = input,
) -> int:
    """Open a plain Chrome on ``account``'s profile and wait until the human is done."""
    binary = chrome_binary()
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        print(
            f"Google Chrome not found at {binary} (set {CHROME_ENV} to its binary)",
            file=sys.stderr,
        )
        return 1
    if stdin_is_tty is None:
        stdin_is_tty = sys.stdin.isatty()
    profile = paths.profile_dir(account)
    try:
        lock = ProfileLock(profile).__enter__()
    except BrowserBusy as exc:
        print(f"{exc}: the {account} profile is in use", file=sys.stderr)
        return 1
    try:
        return _login_locked(lock, binary, profile, account, stdin_is_tty, read_line)
    finally:
        lock.__exit__(None, None, None)


def _login_locked(
    lock: ProfileLock,
    binary: Path,
    profile: Path,
    account: Profile,
    stdin_is_tty: bool,
    read_line: Callable[[str], object],
) -> int:
    if _profile_in_use(profile):
        print(PROFILE_IN_USE, file=sys.stderr)
        return 1
    # Safe Browsing stays on here, for the owner typing the password; the next
    # session turns it off again before its Chrome starts.
    disable_session_restore(profile, safe_browsing=True)
    url, site = _site(account)
    argv = [str(binary), f"--user-data-dir={profile}", *LOGIN_CHROME_ARGS, url]
    previous = {sig: signal.signal(sig, _on_quit_signal) for sig in QUIT_SIGNALS}
    try:
        try:
            # Chrome inherits the locked fd, so the profile stays locked for
            # Chrome's whole life even if this process dies. Its own session
            # keeps terminal signals away; ours are forwarded by _quit_chrome.
            proc = subprocess.Popen(
                argv,
                pass_fds=(lock.fileno(),),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            print(f"could not start Google Chrome at {binary}: {exc}", file=sys.stderr)
            return 1
        try:
            print(
                f"Opened a separate Chrome on the {account} profile; it runs as an "
                "independent instance even if your normal Chrome is open."
            )
            status = _supervise(proc, stdin_is_tty, read_line, site)
        except _LoginInterrupted as exc:
            _quit_chrome(proc)
            print(f"login interrupted ({exc}); Chrome closed.", file=sys.stderr)
            return 1
        except BaseException:
            # Never leave Chrome running once this process stops supervising it.
            if proc.poll() is None:
                _quit_chrome(proc)
            raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if status == 0:
        print("Login session saved to the profile.")
    return status
