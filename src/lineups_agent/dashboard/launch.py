"""Start or reuse the cockpit server: ``lineups dashboard`` and the ``open_dashboard`` tool.

A server that answers on the port its state file names is reused. Otherwise a new one is
started detached (its own session, so it outlives the caller) and waited for until it
answers.
"""

from __future__ import annotations

import fcntl
import subprocess
import sys
import time
import urllib.request
import webbrowser
from dataclasses import dataclass

from lineups_agent import paths
from lineups_agent.dashboard.server import COOKIE, HOST, PING, ServerState, read_state

START_WAIT_S = 15.0


@dataclass(frozen=True)
class Opened:
    url: str
    reused: bool


def answers(state: ServerState, timeout: float = 2.0) -> bool:
    """True when the server the state file names is up and is the cockpit."""
    req = urllib.request.Request(
        f"http://{HOST}:{state.port}/ping", headers={"Cookie": f"{COOKIE}={state.token}"}
    )
    # Straight to 127.0.0.1: no proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status == 200 and r.read() == PING
    except OSError:
        return False


def start_server() -> int:
    """Start the server process detached; its pid."""
    log = paths.dashboard_log()
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "lineups_agent.dashboard"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


def ensure(wait_s: float = START_WAIT_S) -> Opened:
    """The URL of a running cockpit server, started when none answers."""
    path = paths.dashboard_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one launcher at a time starts a server
        state = read_state(path)
        if state is not None and answers(state):
            return Opened(state.url, reused=True)
        pid = start_server()
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            state = read_state(path)
            if state is not None and state.pid == pid and answers(state):
                return Opened(state.url, reused=False)
            time.sleep(0.1)
    raise RuntimeError(f"the dashboard server did not start; see {paths.dashboard_log()}")


def open_dashboard(open_browser: bool = True) -> dict:
    """Start or reuse the server, open it in the default browser unless told not to, and
    return its URL. Never raises: a failure is an ``error``."""
    try:
        opened = ensure()
        shown = bool(webbrowser.open(opened.url)) if open_browser else False
    except Exception as exc:  # noqa: BLE001 - the tool and the command print one line
        return {"error": str(exc)}
    return {"url": opened.url, "reused": opened.reused, "opened": shown}
