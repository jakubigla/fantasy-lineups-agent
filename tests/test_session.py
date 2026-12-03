"""Browser session, login and the ``lineups login`` command.

Browser tests (marked ``browser``) drive a real headless Chrome. The Yahoo origin
is stubbed with ``context.route`` (registered before the guard, so the guard
always runs first). Redirect hops and the POSTs the guard sends itself
(``route.fetch``) bypass every route, so Chrome is pointed at a local proxy: it
serves plain-HTTP hops from a canned table, answers ``CONNECT`` to the Yahoo host
with a TLS server (a throwaway self-signed certificate) that serves the same stub,
and refuses every other ``CONNECT``, so nothing the guard and the stub do not
handle reaches the internet.
"""

import dataclasses
import json
import os
import socket
import ssl
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import ClassVar
from urllib.parse import parse_qs, urlencode

import pytest

from lineups_agent import cli, paths
from lineups_agent.browser import login as login_mod
from lineups_agent.browser import session as session_mod
from lineups_agent.browser.guard import GuardRules
from lineups_agent.browser.session import (
    BrowserBusy,
    BrowserSession,
    FetchFailed,
    InMemoryPageCounter,
    MissingRoster,
    NeedsLogin,
    PageBudgetExceeded,
    ProfileLock,
    detect_auth_problem,
    disable_session_restore,
    il_player_slots,
)
from lineups_agent.config import Limits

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
class _FakeResponse:
    status: int = 200
    headers: dict = field(default_factory=dict)


@dataclass
class _FakeRoute:
    calls: list = field(default_factory=list)
    response: object = field(default_factory=_FakeResponse)

    def fallback(self) -> None:
        self.calls.append("fallback")

    def abort(self, reason: str) -> None:
        self.calls.append(f"abort:{reason}")

    def fetch(self, max_redirects: int | None = None) -> object:
        self.calls.append(f"fetch(max_redirects={max_redirects})")
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def fulfill(self, response: object) -> None:
        assert response is self.response
        self.calls.append("fulfill")


ADD_PAGE_URL = f"{BASE}/nba/51006/addplayer?apid=6632"
SUBFRAME = _FakeFrame(parent_frame=_FakeFrame())


def route_once(
    session: BrowserSession, request: _FakeRequest, route: _FakeRoute | None = None
) -> list:
    route = route or _FakeRoute()
    session._on_route(route, request)
    return route.calls


FORM_TYPE = "application/x-www-form-urlencoded"
SAVE_POST = _FakeRequest(
    f"{BASE}/nba/51006/9/editroster",
    method="POST",
    post_data=urlencode(
        [
            ("date", "2026-11-25"),
            ("stat1", "S"),
            ("stat2", "D"),
            ("crumb", "X"),
            ("jsubmit", "Save Changes"),
            ("6057", "Util"),
        ]
    ),
    headers={"content-type": FORM_TYPE},
)
FETCHED = "fetch(max_redirects=0)"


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
        "https://login.yahoo.com/",
    ]
    for flag in ("remote-debugging", "enable-automation", "headless", "mock-keychain"):
        assert flag not in " ".join(proc.argv)
    assert proc.calls[-2:] == ["terminate", f"wait({login_mod.CHROME_QUIT_TIMEOUT_S})"]
    assert len(kwargs["pass_fds"]) == 1  # Chrome itself keeps the profile lock
    prefs = json.loads((profile / "Default" / "Preferences").read_text())
    assert prefs["session"]["restore_on_startup"] == 5
    assert "Login session saved" in capsys.readouterr().out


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
    """Fake Yahoo: url -> (status, headers, body). Records every POST it receives."""

    pages: dict[str, tuple[int, dict[str, str], str]] = field(default_factory=dict)
    posts: list[tuple[str, str | None, dict[str, str]]] = field(default_factory=list)
    seen: list[str] = field(default_factory=list)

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
        status, headers, body = self.answer(
            request.method, request.url, request.post_data, request.headers
        )
        route.fulfill(status=status, headers=headers, body=body)


NOT_STUBBED = (404, {}, "not stubbed")
YAHOO_TUNNEL = "basketball.fantasysports.yahoo.com:443"


def html(body: str) -> tuple[int, dict[str, str], str]:
    return 200, {}, body


def redirect(location: str) -> tuple[int, dict[str, str], str]:
    return 302, {"Location": location}, ""


class YahooOrigin(BaseHTTPRequestHandler):
    """The Yahoo host behind the proxy's TLS tunnel: a real server answering from the
    session's ``Stub``, for what reaches the network (redirect hops, ``route.fetch``)."""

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
    to the Yahoo host into ``YahooOrigin`` while a ``yahoo`` stub is set, refuses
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
        if type(self).yahoo is None or tls is None or self.path != YAHOO_TUNNEL:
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
def yahoo_tls(tmp_path_factory) -> ssl.SSLContext:
    """A server context with a throwaway self-signed certificate for the Yahoo host."""
    folder = tmp_path_factory.mktemp("tls")
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-keyout", str(key), "-out", str(cert)]
        + ["-subj", "/CN=basketball.fantasysports.yahoo.com"],
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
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


def open_session(
    stub: Stub,
    proxy: dict,
    blocks: list | None = None,
    account: str = "h2h",
    alarms: list | None = None,
    **kwargs,
) -> BrowserSession:
    def on_block(method: str, url: str, reason: str, alarming: bool) -> None:
        if blocks is not None:
            blocks.append((method, url, reason))
        if alarms is not None:
            alarms.append(alarming)

    LocalProxy.yahoo = stub  # what reaches the network gets the same answers
    kwargs.setdefault("limits", FAST)
    return BrowserSession(
        account,
        OWN,
        on_block=on_block,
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


@pytest.mark.browser
def test_get_redirect_hops_are_checked_after_the_load(home, proxy):
    # A GET's hops bypass the route hook; the chain is walked after the load. An
    # http hop (served by the local proxy) is not a safe Yahoo page, so the call fails.
    hop = "http://basketball.fantasysports.yahoo.com/nba/51006/9"
    LocalProxy.pages[hop] = "<p>after redirect</p>"
    stub = Stub({TEAM_URL: redirect(hop)})
    with (
        open_session(stub, proxy) as session,
        pytest.raises(FetchFailed, match="unsafe redirect"),
    ):
        session.fetch(TEAM_URL)
    assert f"GET {hop}" in LocalProxy.seen


@pytest.mark.browser
@pytest.mark.parametrize("status", [307, 308])
def test_a_redirect_that_would_send_the_lineup_post_again_is_denied_before_it_leaves(
    home, proxy, status
):
    # The save reaches a real server (the TLS origin behind the proxy), which answers
    # with a redirect that keeps the method: Chrome would POST the body to the target
    # past the route hook. The route sees the redirect first and stops it.
    target = f"{BASE}/nba/51006/9/elsewhere"
    stub = Stub(
        {
            TEAM_URL: html(TEAM_HTML),
            ("POST", SAVE_URL): (status, {"Location": target}, ""),
            ("POST", target): html("sent again"),
        }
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
    assert blocks == [("POST", target, f"{status} redirect would send the POST again")]
    assert alarms == [True]


@pytest.mark.browser
def test_a_302_after_a_lineup_post_loads_the_get_target_the_guard_allows(home, proxy):
    stub = Stub({TEAM_URL: html(TEAM_HTML), ("POST", SAVE_URL): redirect("/nba/51006/9")})
    blocks: list = []
    with open_session(stub, proxy, blocks) as session:
        result = session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert blocks == []
    assert result.final_url == TEAM_URL and 'name="6057"' in result.html
    # Chrome sent the hop itself, to the real server: the route had checked it.
    assert f"TLS GET {TEAM_URL}" in LocalProxy.seen
    assert stub.seen == [f"GET {TEAM_URL}", f"POST {SAVE_URL}", f"GET {TEAM_URL}"]


@pytest.mark.browser
def test_a_302_after_a_lineup_post_to_a_page_the_guard_denies_never_leaves(home, proxy):
    target = f"{BASE}/nba/51006/9/dropplayer"
    stub = Stub(
        {
            TEAM_URL: html(TEAM_HTML),
            ("POST", SAVE_URL): redirect(target),
            target: html("dropped"),
        }
    )
    blocks: list = []
    alarms: list = []
    with (
        open_session(stub, proxy, blocks, alarms=alarms) as session,
        pytest.raises(FetchFailed, match="blocked by guard"),
    ):
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
    assert f"GET {target}" not in stub.seen
    assert blocks == [("GET", target, "redirect after POST: action pattern '/dropplayer'")]
    assert alarms == [True]


@pytest.mark.browser
def test_the_lineup_post_keeps_the_browsers_body_headers_and_cookies(home, proxy):
    stub = Stub(
        {
            TEAM_URL: (200, {"Set-Cookie": "T=page; Path=/; Secure"}, TEAM_HTML),
            ("POST", SAVE_URL): (200, {"Set-Cookie": "S=saved; Path=/; Secure"}, "saved"),
        }
    )
    with open_session(stub, proxy) as session:
        session.submit_lineup(TEAM_URL, FULL_FIELDS)
        user_agent = session._run_script("navigator.userAgent")
        cookies = session._run_script("document.cookie")
    [(_, body, headers)] = stub.posts
    assert sorted(parse_qs(body).items()) == sorted((k, [v]) for k, v in FULL_FIELDS)
    assert headers["content-type"] == FORM_TYPE
    assert headers["origin"] == BASE and headers["referer"] == TEAM_URL
    assert headers["user-agent"] == user_agent  # Chrome's, not the driver's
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
    # The hop skipped the route hook and went nowhere: the proxy refuses CONNECT.
    assert "CONNECT login.yahoo.com:443" in LocalProxy.seen
    assert not any(s.startswith("GET") for s in LocalProxy.seen)


@pytest.mark.browser
def test_loaded_login_page_in_redirect_chain_raises_needs_login(home, proxy):
    # Chrome upgrades http://login.yahoo.com (HSTS preload), so the proxy could not
    # serve it; a test-only login host stands in for a login page that did load.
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
    assert f"GET {hop}" in LocalProxy.seen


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


def sending(route: _FakeRoute, session: BrowserSession | None = None) -> tuple[list, list, list]:
    """Hand the route an allowed lineup POST: (route calls, sent, blocked)."""
    sent, blocked = [], []
    session = session or BrowserSession("h2h", OWN, FAST)
    session._on_block = lambda *b: blocked.append(b)
    session._on_request = lambda *r: sent.append(r)
    session._on_route(route, SAVE_POST)
    return route.calls, sent, blocked


def test_an_allowed_post_is_sent_from_the_route_following_no_redirect():
    calls, sent, blocked = sending(_FakeRoute())
    assert calls == [FETCHED, "fulfill"]
    assert sent == [("POST", SAVE_URL)] and blocked == []


@pytest.mark.parametrize(
    ("status", "location"),
    [
        (302, "/nba/51006/9"),  # a GET the guard allows
        (303, f"{BASE}/nba/51006/9?date=2026-11-25"),
        (301, None),  # no Location: Chrome shows the page as it is
        (300, f"{BASE}/nba/51006/9/dropplayer"),  # not a redirect Chrome follows
        (304, "https://evil.example.com/"),
    ],
)
def test_a_post_answer_chrome_may_follow_or_show_is_handed_back(status, location):
    headers = {} if location is None else {"location": location}
    calls, sent, blocked = sending(_FakeRoute(response=_FakeResponse(status, headers)))
    assert calls == [FETCHED, "fulfill"]
    assert sent == [("POST", SAVE_URL)] and blocked == []


@pytest.mark.parametrize(
    ("status", "location", "hop", "reason", "alarming"),
    [
        (
            307,
            "/nba/51006/9/x",
            ("POST", f"{BASE}/nba/51006/9/x"),
            "307 redirect would send the POST again",
            True,
        ),
        (308, SAVE_URL, ("POST", SAVE_URL), "308 redirect would send the POST again", True),
        (
            302,
            "/nba/51006/9/dropplayer",
            ("GET", f"{BASE}/nba/51006/9/dropplayer"),
            "redirect after POST: action pattern '/dropplayer'",
            True,
        ),
        (
            301,
            "https://evil.example.com/x",
            ("GET", "https://evil.example.com/x"),
            "redirect after POST: foreign host evil.example.com",
            True,
        ),
        (
            303,
            "http://basketball.fantasysports.yahoo.com/nba/51006/9",
            ("GET", "http://basketball.fantasysports.yahoo.com/nba/51006/9"),
            "redirect after POST: Yahoo requests must use https",
            False,  # a plain read: denied, but routine (is_alarming)
        ),
    ],
)
def test_a_redirect_after_a_post_the_guard_would_not_send_is_stopped_in_the_route(
    status, location, hop, reason, alarming
):
    route = _FakeRoute(response=_FakeResponse(status, {"location": location}))
    calls, sent, blocked = sending(route)
    assert calls == [FETCHED, "abort:blockedbyclient"]
    assert sent == [("POST", SAVE_URL)]
    assert blocked == [(*hop, reason, alarming)]


@pytest.mark.parametrize(
    "location",
    [
        "/\\evil.example.com/x",
        "\\\\evil.example.com/x",
        "\thttps://evil.example.com/",
        "/nba /x",
        "/nbá",
    ],
)
def test_a_redirect_after_a_post_chrome_may_read_otherwise_than_the_guard_is_stopped(location):
    route = _FakeRoute(response=_FakeResponse(302, {"location": location}))
    calls, _, blocked = sending(route)
    assert calls == [FETCHED, "abort:blockedbyclient"]
    [(method, _, reason, alarming)] = blocked
    assert (method, reason, alarming) == (
        "GET",
        f"redirect after POST: ambiguous Location {location!r}",
        True,
    )


def test_a_redirect_after_a_post_to_a_login_page_reads_as_needs_login_not_an_alarm():
    session = BrowserSession("h2h", OWN, FAST)
    route = _FakeRoute(response=_FakeResponse(302, {"location": "https://login.yahoo.com/?x"}))
    calls, _, blocked = sending(route, session)
    assert calls == [FETCHED, "abort:blockedbyclient"]
    assert blocked == [
        ("GET", "https://login.yahoo.com/?x", "redirect after POST: login page", False)
    ]
    assert session._saw_login_navigation


@pytest.mark.parametrize(
    ("location", "alarming"),
    [("https://login.yahoo.com/?x", False), ("https://evil.example.com/", False)],
)
def test_a_redirect_after_an_iframe_post_is_stopped_but_is_not_the_page_going_anywhere(
    location, alarming
):
    session = BrowserSession("h2h", OWN, FAST)
    blocked = []
    session._on_block = lambda *b: blocked.append(b)
    route = _FakeRoute(response=_FakeResponse(302, {"location": location}))
    session._on_route(route, dataclasses.replace(SAVE_POST, frame=SUBFRAME))
    assert route.calls == [FETCHED, "abort:blockedbyclient"]
    assert [b[3] for b in blocked] == [alarming]
    assert not session._saw_login_navigation


def test_a_post_whose_send_fails_is_reported_sent_once_and_fails_the_navigation():
    calls, sent, blocked = sending(_FakeRoute(response=RuntimeError("connection reset")))
    assert calls == [FETCHED, "abort:failed"]  # no retry, nothing handed back
    assert sent == [("POST", SAVE_URL)] and blocked == []


def test_a_post_answer_that_cannot_be_read_is_denied():
    class Unreadable:
        status = 302

        @property
        def headers(self):
            raise RuntimeError("disposed")

    calls, sent, blocked = sending(_FakeRoute(response=Unreadable()))
    assert calls == [FETCHED, "abort:blockedbyclient"]
    assert sent == [("POST", SAVE_URL)]
    assert blocked == [("POST", SAVE_URL, "redirect check error (RuntimeError)", True)]


def test_a_post_whose_page_is_gone_never_raises_from_the_route():
    class Gone(_FakeRoute):
        def fulfill(self, response: object) -> None:
            raise RuntimeError("the page is gone")

        def abort(self, reason: str) -> None:
            raise RuntimeError("the page is gone")

    _, sent, _ = sending(Gone())
    _, failed, _ = sending(Gone(response=RuntimeError("closed")))
    _, redirected, _ = sending(Gone(response=_FakeResponse(307, {"location": "/x"})))
    assert sent == failed == redirected == [("POST", SAVE_URL)]


class _Launched(Exception):
    """Stops BrowserSession.__enter__ once Chrome's launch options are known."""


def launch_options(session: BrowserSession, monkeypatch) -> dict:
    seen: dict = {}

    def launch(profile, **options):
        seen.update(options)
        raise _Launched

    fake = SimpleNamespace(
        start=lambda: SimpleNamespace(
            chromium=SimpleNamespace(launch_persistent_context=launch), stop=lambda: None
        )
    )
    monkeypatch.setattr(session_mod, "sync_playwright", lambda: fake)
    with pytest.raises(_Launched):
        session.__enter__()
    return seen


def test_chrome_checks_certificates_and_uses_no_proxy_unless_a_test_says_so(home, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_CHROME", "/chrome")
    options = launch_options(BrowserSession("h2h", OWN, FAST), monkeypatch)
    assert options == {
        "executable_path": "/chrome",
        "headless": True,
        "service_workers": "block",
        "ignore_default_args": ["--use-mock-keychain"],
    }
    proxy = {"server": "http://127.0.0.1:1"}
    seams = BrowserSession("h2h", OWN, FAST, proxy=proxy, ignore_https_errors=True)
    assert launch_options(seams, monkeypatch) == {
        **options,
        "proxy": proxy,
        "ignore_https_errors": True,
    }
