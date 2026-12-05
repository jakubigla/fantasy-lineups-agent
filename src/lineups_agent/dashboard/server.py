"""The cockpit's on-demand server (ADR 0003): stdlib ``http.server`` on 127.0.0.1.

- It binds 127.0.0.1 on a free port. ``/open?token=<token>`` sets an HttpOnly, SameSite=Strict
  cookie and redirects to ``/``; every other request needs that cookie and a Host of
  ``127.0.0.1:<port>`` or ``localhost:<port>``, else 403.
- Pages: ``/`` (tonight; ``?show=`` filters the leagues), ``/league/<account>/<league>`` (one
  league, ``?tab=``; 404 for one it does not know) and ``/gains`` (who gains when a regular is
  out; ``?team=``, ``?q=``, ``?open=``); the old ``/saved`` and ``/leagues`` redirect home.
  The model picks each choice, and anything unknown is its default.
- Verdicts are form POSTs to ``/verdict`` with a redirect back to the page they came from,
  only ever a page of this server (a league page keeps its tab).
- Its state (pid, port, token, started) goes to ``paths.dashboard_file()``; it exits after
  ``IDLE_S`` without a request. It runs in its own process, never inside the daemon.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from lineups_agent import paths
from lineups_agent.dashboard import model, render
from lineups_agent.engine.droppable import Droppable, DroppableStore
from lineups_agent.engine.hints import Hint, HintStore
from lineups_agent.gains_map import GainsMap, MapRow
from lineups_agent.models import Verdict
from lineups_agent.state import StateStore

HOST = "127.0.0.1"
IDLE_S = 2 * 3600
COOKIE = "lineups_cockpit"
PING = b"lineups-cockpit"
MAX_FORM = 4096
MAX_QUERY = 100  # a search's length
GONE = ("/saved", "/leagues")  # earlier pages, now home and the league pages
LEAGUE_PATH = re.compile(rf"/league/({'|'.join(model.ACCOUNTS)})/([0-9]+)")


@dataclass(frozen=True)
class ServerState:
    """What the launcher needs to reuse a running server."""

    pid: int
    port: int
    token: str
    started: str  # ISO-8601

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}/open?token={self.token}"


def write_state(path: Path, state: ServerState) -> None:
    """Write the state file, readable by the owner only, replacing it in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(asdict(state), f)
    os.replace(tmp, path)


def read_state(path: Path) -> ServerState | None:
    try:
        raw = json.loads(path.read_text())
        return ServerState(int(raw["pid"]), int(raw["port"]), str(raw["token"]), raw["started"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _status() -> dict:
    from lineups_agent import chat_server  # the plugin's status(), read the same way

    return chat_server.status()


@dataclass(frozen=True)
class Settings:
    tz: ZoneInfo  # the owner's local zone
    fantasy_tz: ZoneInfo  # Yahoo's fantasy-day zone
    adds_cap: int  # [adds] adds_per_league_day


def _settings() -> Settings:
    """What the page needs from the config."""
    from lineups_agent.config import load_config

    try:
        cfg = load_config()
        return Settings(
            ZoneInfo(cfg.local_tz), ZoneInfo(cfg.fantasy_day_tz), cfg.adds.adds_per_league_day
        )
    except Exception:  # noqa: BLE001 - a broken config still shows the page
        return Settings(ZoneInfo("UTC"), model.FANTASY_TZ, model.ADDS_CAP)


def _droppable(today: date) -> list[Droppable] | None:
    """Every league's droppable list on fantasy date ``today``; None when the file can't be
    read."""
    try:
        return DroppableStore(paths.droppable_file()).all(today)
    except Exception:  # noqa: BLE001 - the page says so
        return None


def load_cockpit(now: datetime) -> model.Cockpit:
    """The model from the state DB and the droppable file as they are now."""
    cfg = _settings()
    store = StateStore(paths.state_db())
    try:
        snap = model.snapshot(
            store,
            _status(),
            now,
            cfg.tz,
            cfg.fantasy_tz,
            droppable=_droppable(now.astimezone(cfg.fantasy_tz).date()),
            adds_cap=cfg.adds_cap,
        )
    finally:
        store.close()
    return model.build(snap)


def load_gains(now: datetime, absences: Sequence[model.Absence] = ()) -> model.GainsView:
    """The who-gains map and the owner's hints in force, as they are now, with the night's
    ``absences``. Read only: the hints are not retired here (the chat does that)."""
    cfg = _settings()
    rows: list[MapRow] | None
    try:
        gains_map = GainsMap()
        rows, rosters = gains_map.all(), gains_map.rosters()
    except Exception:  # noqa: BLE001 - the page says so
        rows, rosters = None, {}
    hints: list[Hint] | None
    try:
        hints = HintStore(paths.hints_file()).all(now.astimezone(cfg.fantasy_tz).date())
    except Exception:  # noqa: BLE001 - the page says so
        hints = None
    return model.who_gains(rows, rosters, hints, cfg.tz, absences)


def save_verdict(v: Verdict) -> None:
    store = StateStore(paths.state_db())
    try:
        store.set_verdict(v)
    finally:
        store.close()


class CockpitServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        token: str,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__((HOST, 0), Handler)  # a free port
        self.token = token
        self.now = now
        self.last_request = time.monotonic()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def hosts(self) -> frozenset[str]:
        return frozenset({f"{HOST}:{self.port}", f"localhost:{self.port}"})


class Handler(BaseHTTPRequestHandler):
    server: CockpitServer
    timeout = 30  # a connection that sends nothing is dropped

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Quiet: the request line carries the token on ``/open``."""

    # -- access ----------------------------------------------------------------------------

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self.server.hosts()

    def _cookie_ok(self) -> bool:
        got = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)  # malformed: empty
        return got is not None and hmac.compare_digest(got.value, self.server.token)

    def _refuse(self) -> None:
        self._message(HTTPStatus.FORBIDDEN, "Not allowed", _FORBIDDEN)

    def _send(
        self,
        status: HTTPStatus,
        body: str | bytes,
        *,
        nonce: str = "",
        type_: str = "text/html; charset=utf-8",
        headers: dict[str, str] | None = None,
    ) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # same-origin, not no-referrer: under no-referrer a form POST's Origin is "null"
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        src = f"'nonce-{nonce}'" if nonce else "'none'"
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; style-src {src}; script-src {src}; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'",
        )
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to: str, headers: dict[str, str] | None = None) -> None:
        self._send(HTTPStatus.SEE_OTHER, b"", headers={"Location": to, **(headers or {})})

    def _guard(self, active: bool = True) -> bool:
        """Host and cookie checked: False when the request was refused. Only an ``active``
        request (the owner's, not the page's own reload) keeps the server up."""
        if not (self._host_ok() and self._cookie_ok()):
            self._refuse()
            return False
        if active:
            self.server.last_request = time.monotonic()
        return True

    # -- routes ----------------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/open":
            self._open(url.query)
            return
        if not self._guard(active="auto" not in parse_qs(url.query)):
            return
        if url.path == "/ping":
            self._send(HTTPStatus.OK, PING, type_="text/plain")
            return
        if url.path in GONE:
            self._redirect("/")
            return
        match = LEAGUE_PATH.fullmatch(url.path)
        if url.path not in ("/", "/gains") and match is None:
            self._message(HTTPStatus.NOT_FOUND, "Not found", _NOT_FOUND)
            return
        cockpit = load_cockpit(self.server.now())
        nonce = _nonce()
        query = parse_qs(url.query)

        def arg(name: str) -> str:
            return query.get(name, [""])[0][:MAX_QUERY]

        if match is not None:
            league = cockpit.league(*match.groups())
            if league is None:
                self._message(HTTPStatus.NOT_FOUND, "Not found", _NO_LEAGUE)
                return
            body = render.league(cockpit, league, back=url.path, nonce=nonce, tab=arg("tab"))
        elif url.path == "/gains":
            g = load_gains(self.server.now(), cockpit.out_tonight)
            body = render.gains(
                cockpit, g, nonce=nonce, team=arg("team"), q=arg("q"), open_=arg("open")
            )
        else:
            body = render.home(cockpit, nonce=nonce, show=arg("show"))
        self._send(HTTPStatus.OK, body, nonce=nonce)

    def _open(self, query: str) -> None:
        token = parse_qs(query).get("token", [""])[0]
        if not (self._host_ok() and hmac.compare_digest(token, self.server.token)):
            self._refuse()
            return
        self.server.last_request = time.monotonic()
        cookie = f"{COOKIE}={self.server.token}; HttpOnly; SameSite=Strict; Path=/"
        self._redirect("/", {"Set-Cookie": cookie})

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        origin = self.headers.get("Origin")
        if origin is not None and urlsplit(origin).netloc not in self.server.hosts():
            self._refuse()
            return
        if urlsplit(self.path).path != "/verdict":
            self._message(HTTPStatus.NOT_FOUND, "Not found", _NOT_FOUND)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_FORM:
            self._bad("The form is too large.")
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        key = form.get("key", [""])[0]
        verdict = form.get("verdict", [""])[0]
        note = form.get("note", [""])[0].strip()[:500]
        now = self.server.now()
        card = load_cockpit(now).card(key)
        if card is None or verdict not in ("agree", "disagree"):
            self._bad("That decision is no longer on the page, or the verdict is unknown.")
            return
        save_verdict(
            Verdict(card.key, card.kind, card.account, card.league, card.fdate, verdict, note, now)  # type: ignore[arg-type]
        )
        back = _back(form.get("back", ["/"])[0])
        self._redirect(f"{back}#{render.card_id(card.key)}")

    def _bad(self, text: str) -> None:
        self._message(HTTPStatus.BAD_REQUEST, "Not saved", text)

    def _message(self, status: HTTPStatus, title: str, text: str) -> None:
        nonce = _nonce()
        self._send(status, render.message(title, text, nonce), nonce=nonce)


_FORBIDDEN = "Open the cockpit with `lineups dashboard` or by asking Claude to open the dashboard."
_NOT_FOUND = "There is no page here."
_NO_LEAGUE = "The agent has no league by that id in the last two weeks."


def _nonce() -> str:
    return secrets.token_urlsafe(16)


def _back(raw: str) -> str:
    """A redirect target on this server only: one of its pages, by path alone, but for a
    league page's tab other than the first."""
    url = urlsplit(raw)
    if url.scheme or url.netloc:
        return "/"
    if url.path == "/":
        return url.path
    if LEAGUE_PATH.fullmatch(url.path):
        tab = parse_qs(url.query).get("tab", [""])[0]
        return f"{url.path}?tab={tab}" if tab in model.TABS[1:] else url.path
    return "/"


def serve_until_idle(httpd: CockpitServer, idle_s: float, poll_s: float = 5.0) -> None:
    """Serve until ``idle_s`` pass without a request, then stop and close the socket."""
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2})
    thread.daemon = True
    thread.start()
    try:
        while time.monotonic() - httpd.last_request < idle_s:
            time.sleep(poll_s)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def main(idle_s: float = IDLE_S) -> int:
    """The detached server process: bind, record the state file, serve until idle."""
    httpd = CockpitServer(secrets.token_urlsafe(32))
    state = ServerState(os.getpid(), httpd.port, httpd.token, datetime.now(UTC).isoformat())
    path = paths.dashboard_file()
    write_state(path, state)
    try:
        serve_until_idle(httpd, idle_s, poll_s=min(5.0, idle_s / 4))
    finally:
        if read_state(path) == state:  # a newer server may have taken the file
            with contextlib.suppress(OSError):
                path.unlink()
    return 0
