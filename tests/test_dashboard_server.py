"""The cockpit server in-process on a free port, and the start-or-reuse launcher."""

import http.client
import json
import os
import runpy
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import UTC, date, datetime
from urllib.parse import urlencode

import pytest

from lineups_agent import paths
from lineups_agent.dashboard import launch, render, server
from lineups_agent.dashboard.model import lineup_key
from lineups_agent.dashboard.render import card_id
from lineups_agent.dashboard.server import COOKIE, CockpitServer, ServerState
from lineups_agent.engine.droppable import DroppableStore
from lineups_agent.engine.hints import HintStore
from lineups_agent.gains_map import GainsMap
from lineups_agent.models import Beneficiaries, Gain, WhoGains
from lineups_agent.state import StateStore

TOKEN = "test-token"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
FD = "2026-12-06"
MOVES = [
    {"id": "101", "name": "Player A", "from": "PG", "to": "BN"},
    {"id": "102", "name": "Player B", "from": "BN", "to": "PG"},
]
KEY = lineup_key("h2h", "1001", FD, MOVES)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr("lineups_agent.power.on_ac_power", lambda: True)  # no pmset in tests
    return tmp_path


@pytest.fixture
def db():
    store = StateStore(paths.state_db())
    yield store
    store.close()


@pytest.fixture
def live():
    """A server on a free port, serving in a thread."""
    httpd = CockpitServer(TOKEN, now=lambda: NOW)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join()


def plan(db, name="League 1", moves=MOVES) -> None:
    payload = {"account": "h2h", "league": "1001", "league_name": name, "fdate": FD}
    rows = [
        {"id": m["id"], "name": m["name"], "team": "AAA", "before": m["from"], "after": m["to"]}
        for m in moves
    ]
    db.log("plan_detail", {**payload, "shadow": True, "moves": moves, "rows": rows}, NOW)


def request(httpd, method="GET", path="/", *, host=None, cookie=True, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{httpd.port}", **(headers or {})}
    if cookie:
        h["Cookie"] = f"{COOKIE}={TOKEN}"
    if body is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded"
    conn.request(method, path, body=body, headers=h)
    r = conn.getresponse()
    out = r.status, dict(r.getheaders()), r.read().decode()
    conn.close()
    return out


def verdict(httpd, form, **kw):
    return request(httpd, "POST", "/verdict", body=urlencode(form), **kw)


# -- access --------------------------------------------------------------------------------


def test_a_request_without_the_cookie_is_refused(live):
    status, _, body = request(live, cookie=False)
    assert status == 403 and "Not allowed" in body


def test_a_request_with_a_wrong_cookie_is_refused(live):
    status, _, _ = request(live, cookie=False, headers={"Cookie": f"{COOKIE}=guess"})
    assert status == 403


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1:1", "localhost"])
def test_a_request_with_a_foreign_host_is_refused_even_with_the_cookie(live, host):
    assert request(live, host=host)[0] == 403
    assert request(live, "POST", "/verdict", host=host, body="")[0] == 403


def test_the_token_url_sets_a_strict_http_only_cookie_and_redirects_home(live):
    status, headers, _ = request(live, path=f"/open?token={TOKEN}", cookie=False)
    assert status == 303 and headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    assert cookie.startswith(f"{COOKIE}={TOKEN};")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie


def test_localhost_by_name_opens_too(live):
    path = f"/open?token={TOKEN}"
    assert request(live, path=path, cookie=False, host=f"localhost:{live.port}")[0] == 303


@pytest.mark.parametrize("path", ["/open?token=guess", "/open", "/open?token="])
def test_a_wrong_token_opens_nothing(live, path):
    status, headers, _ = request(live, path=path, cookie=False)
    assert status == 403 and "Set-Cookie" not in headers


def test_the_token_url_from_a_foreign_host_is_refused(live):
    assert request(live, path=f"/open?token={TOKEN}", cookie=False, host="evil.example")[0] == 403


# -- pages ---------------------------------------------------------------------------------


LEAGUE = "/league/h2h/1001"


def test_the_home_page_renders_each_league_as_a_row_with_names_escaped(live, db):
    plan(db, name='<script>alert("x")</script> League 1')
    status, headers, body = request(live)
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert "<script>alert" not in body
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; League 1" in body
    assert f'href="{LEAGUE}"' in body and "<strong>2 changes</strong>" in body
    assert "for Sun 6 Dec · dry run" in body
    csp = headers["Content-Security-Policy"]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert f'<style nonce="{nonce}">' in body and f'<script nonce="{nonce}">' in body
    assert "default-src 'none'" in csp and "form-action 'self'" in csp
    assert headers["Cache-Control"] == "no-store"


def test_a_league_page_shows_its_actions_and_the_droppable_list_of_its_league(live, db, home):
    plan(db)
    DroppableStore(paths.droppable_file()).add("2001", "Player M", date(2026, 12, 4))
    db.cache_answer("2001", date(2026, 12, 4), "settings:3", json.dumps({
        "league_id": "2001", "team_id": "3", "name": "League 7", "account": "roto",
        "scoring": "roto", "num_teams": 12,
    }))  # fmt: skip
    status, _, body = request(live, path=LEAGUE)
    assert status == 200 and "Sun 6 Dec: Player B in for Player A at PG" in body
    assert 'name="back" value="/league/h2h/1001?tab=tonight"' in body
    status, _, body = request(live, path="/league/roto/2001")
    assert status == 200 and "Player M" in body and "<h2>Adds for Fri 4 Dec</h2>" in body


def test_an_unreadable_droppable_file_is_said_on_the_page(live, db, home):
    db.cache_answer("2001", date(2026, 12, 4), "settings:3", json.dumps({
        "league_id": "2001", "team_id": "3", "name": "League 7", "account": "roto",
        "scoring": "roto",
    }))  # fmt: skip
    paths.droppable_file().parent.mkdir(parents=True, exist_ok=True)
    paths.droppable_file().write_text("not json")
    body = request(live, path="/league/roto/2001?tab=droppable")[2]
    assert "The droppable list could not be read." in body


@pytest.mark.parametrize("path", ["/league/h2h/9999", "/league/roto/1001", "/league/x/1001", "/league/h2h/abc", "/league/h2h/1001/x"])  # fmt: skip
def test_an_unknown_league_is_not_found(live, db, path):
    plan(db)
    status, _, body = request(live, path=path)
    assert status == 404 and "Not found" in body


@pytest.mark.parametrize("path", ["/saved", "/leagues"])
def test_the_old_pages_redirect_home(live, path):
    status, headers, _ = request(live, path=path)
    assert status == 303 and headers["Location"] == "/"


def test_the_adds_cap_comes_from_the_config(live, db, home):
    db.cache_answer("2001", date(2026, 12, 4), "settings:3", json.dumps({
        "league_id": "2001", "team_id": "3", "name": "League 7", "account": "roto",
        "scoring": "roto",
    }))  # fmt: skip
    cfg = paths.config_file()
    cfg.parent.mkdir(parents=True)
    cfg.write_text("[adds]\nadds_per_league_day = 1\n")
    assert "<strong>0 of 1</strong>" in request(live, path="/league/roto/2001")[2]


def test_ping_answers_and_an_unknown_path_is_not_found(live):
    assert request(live, path="/ping")[2] == "lineups-cockpit"
    status, headers, body = request(live, path="/nope")
    assert status == 404 and "Not found" in body
    nonce = headers["Content-Security-Policy"].split("'nonce-")[1].split("'")[0]
    assert f'<style nonce="{nonce}">' in body  # a refusal page is styled too


def test_a_broken_config_still_shows_the_page(live, db, home):
    cfg = paths.config_file()
    cfg.parent.mkdir(parents=True)
    cfg.write_text("local_tz = 'Nowhere/Never'\n")
    plan(db)
    status, _, body = request(live)
    assert status == 200 and "Status could not be read" in body
    db.cache_answer("2001", date(2026, 12, 4), "settings:3", json.dumps({
        "league_id": "2001", "team_id": "3", "name": "League 7", "account": "roto",
        "scoring": "roto",
    }))  # fmt: skip
    assert "<strong>0 of 2</strong>" in request(live, path="/league/roto/2001")[2]  # defaults


def who(player: str, team: str) -> WhoGains:
    g = Gain(
        1, "Teammate T", 4, 6, "medium", 6.0, 0.01, 4.0, 2.0, 1.0, 0.2, 0.1, 0.5, 0.3, None, None
    )
    return WhoGains(
        1, player, team, Beneficiaries((player,), "learned", (g,), "n"), 4, 6, 0, 0, "low"
    )


def test_who_gains_shows_the_map_by_team_with_the_owners_hints(live):
    gains = GainsMap()  # in the history store's file
    rosters = {"ORL": {1: "Teammate T"}, "BKN": {2: "Bench Guy", 3: "Wing W"}}
    gains.replace([who("<b>Zed</b> Zulu", "ORL")], rosters, NOW)
    hints, today = HintStore(paths.hints_file()), date(2026, 12, 4)
    hints.add("Bench Guy", "Wing W", today, gains.rosters(), note="hot hand")
    hints.add("Far Away", "Near By", today, gains.rosters())
    status, _, body = request(live, path="/gains")  # the first team by code: BKN
    assert status == 200 and '<h2 id="team-h">BKN</h2>' in body and "0 regulars" in body
    assert "When Bench Guy is out, Wing W gains" in body and "Zed" not in body
    assert "Your other hints" in body and "When Far Away is out, Near By gains" in body
    orl = request(live, path="/gains?team=ORL")[2]
    assert "&lt;b&gt;Zed&lt;/b&gt; Zulu" in orl and "<b>Zed" not in orl and "Bench Guy" not in orl


def test_who_gains_keeps_a_hint_through_its_last_fantasy_date():
    late = datetime(2026, 12, 5, 5, 0, tzinfo=UTC)  # 4 Dec, 21:00 on Yahoo's fantasy day
    HintStore(paths.hints_file()).add(
        "Bench Guy", "Wing W", date(2026, 12, 4), {}, until=date(2026, 12, 4)
    )
    httpd = CockpitServer(TOKEN, now=lambda: late)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        assert "When Bench Guy is out, Wing W gains" in request(httpd, path="/gains")[2]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_who_gains_says_when_the_map_is_not_built_or_unreadable(live, monkeypatch):
    status, _, body = request(live, path="/gains")
    assert status == 200 and render.NOT_BUILT in body
    paths.hints_file().parent.mkdir(parents=True, exist_ok=True)
    paths.hints_file().write_text("not json")

    def broken(self):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(GainsMap, "all", broken)
    body = request(live, path="/gains")[2]
    assert "The who-gains map could not be read" in body and "Your hints could not be read" in body


# -- the pages' choices ----------------------------------------------------------------------


def roto_league(db, league="2001", name="League 7") -> None:
    db.cache_answer(league, date(2026, 12, 4), "settings:3", json.dumps({
        "league_id": league, "team_id": "3", "name": name, "account": "roto",
        "scoring": "roto", "num_teams": 12,
    }))  # fmt: skip


def shown(body: str) -> list[str]:
    rows = body.split('<table class="league-table">')[1].split("<tbody>")[1].split("<tr")[1:]
    return [r.split("</a>")[0].rsplit(">", 1)[1] for r in rows]


@pytest.mark.parametrize(
    ("query", "names"),
    [
        ("", ["League 7", "League 1"]),
        ("?show=roto", ["League 7"]),
        ("?show=h2h", ["League 1"]),
        ("?show=judge", ["League 1"]),
        ("?show=<x>", ["League 7", "League 1"]),
        ("?show=roto&show=h2h", ["League 7"]),  # the first one counts
        ("?show=h2h&auto=1", ["League 1"]),  # the page's own reload keeps its filter
    ],
)
def test_tonights_filter_comes_from_the_query_and_an_unknown_one_shows_every_league(
    live, db, query, names
):
    plan(db)
    roto_league(db)
    status, _, body = request(live, path=f"/{query}")
    assert status == 200 and shown(body) == names


@pytest.mark.parametrize(
    ("query", "tab"),
    [
        ("", "Tonight"),
        ("?tab=history", "History"),
        ("?tab=droppable", "Droppable"),
        ("?tab=nope", "Tonight"),
    ],
)
def test_a_league_pages_tab_comes_from_the_query_and_an_unknown_one_is_tonight(
    live, db, query, tab
):
    roto_league(db)
    body = request(live, path=f"/league/roto/2001{query}")[2]
    current = body.split('<nav class="seg tabs" aria-label="Sections">')[1].split("</nav>")[0]
    assert f' aria-current="page">{tab} <span' in current
    h2h = request(live, path=f"/league/h2h/1001{query}")
    assert h2h[0] == 404  # no such league yet


def map_with(*entries: WhoGains) -> None:
    rosters: dict[str, dict[int, str]] = {}
    for e in entries:
        rosters.setdefault(e.team, {})[e.person_id] = e.player
    GainsMap().replace(list(entries), rosters, NOW)


def regular(person: int, player: str, team: str, mate: str) -> WhoGains:
    g = Gain(person, mate, 4, 6, "medium", 6.0, 0.01, 4.0, 2.0, 1.0, 0.2, 0.1, 0.5, 0.3, None, None)
    return WhoGains(
        person, player, team, Beneficiaries((player,), "learned", (g,), "n"), 4, 6, 0, 0, "low"
    )


def test_who_gains_shows_one_team_and_its_query_picks_the_team_and_the_open_row(live):
    map_with(regular(1, "Ace A", "ATL", "Mate M"), regular(2, "Bob B", "BOS", "Gainer G"))
    body = request(live, path="/gains")[2]
    assert "Ace A" in body and "Bob B" not in body  # one team, not every one
    bos = request(live, path="/gains?team=BOS&open=2")[2]
    assert "Bob B" in bos and "Ace A" not in bos and '<details class="reg" id="r-2" open>' in bos
    assert "Ace A" in request(live, path="/gains?team=%3Cx%3E")[2]  # unknown: the default


def test_who_gains_search_finds_a_gainer_on_another_team(live):
    map_with(regular(1, "Ace A", "ATL", "Mate M"), regular(2, "Bob B", "BOS", "Gainer G"))
    body = request(live, path="/gains?team=ATL&q=gainer")[2]
    assert "Matches for “gainer”" in body and "Bob B" in body and "Ace A" not in body
    long = request(live, path="/gains?q=" + "g" * 300)[2]
    assert "Matches for “" + "g" * server.MAX_QUERY + "”" in long and "g" * 101 not in long


def test_who_gains_shows_tonights_absences_from_the_nights_add_calls(live, db):
    map_with(regular(1, "Ace A", "ATL", "Mate M"), regular(2, "Bob B", "BOS", "Gainer G"))
    events = [
        {"key": "e1", "kind": "starter_out", "player": "Ace A", "team": "ATL", "reason": "out"},
        {"key": "e2", "kind": "rostered_out", "player": "Bob B", "team": "BOS", "reason": "O"},
    ]
    payload = {"league": "2001", "fdate": "2026-12-04", "reason": "x", "inputs": {"events": events}}
    db.log("adds_decision", {"account": "roto", **payload}, NOW)
    body = request(live, path="/gains")[2]
    outs = body.split('<section class="outs"')[1].split("</section>")[0]
    assert outs.index("Bob B") < outs.index("Ace A")  # the owner's first
    assert "your player" in outs.split("Ace A")[0] and outs.count("your player") == 1
    assert 'href="/gains?team=BOS&amp;open=2#r-2"' in outs
    assert '<h2 id="team-h">BOS</h2>' in body  # the first absent player's team


def test_the_judge_card_lands_on_the_tab_holding_last_nights_open_add(live, db):
    """Last night's add is still to judge; tonight's first decision moved it under History."""
    roto_league(db)
    last = {"account": "roto", "league": "2001", "add": {"id": "201", "name": "Player H"}}
    db.log("adds_decision", {**last, "fdate": "2026-12-03", "drop": None, "outcome": "shadow"}, NOW)
    tonight = {"account": "roto", "league": "2001", "fdate": "2026-12-04", "add": None}
    db.log("adds_decision", {**tonight, "reason": "no add: x", "outcome": "shadow"}, NOW)
    home_page = request(live)[2]
    link = home_page.split('class="need need-judge" href="')[1].split('"')[0]
    assert link == "/league/roto/2001?tab=history"
    body = request(live, path="/league/roto/2001")[2]  # the league row's plain link opens there too
    current = body.split('<nav class="seg tabs" aria-label="Sections">')[1].split("</nav>")[0]
    assert ' aria-current="page">History <span' in current and "· 1 to judge" in current
    assert body.count('action="/verdict"') == 1 and "Player H" in body
    assert 'name="back" value="/league/roto/2001?tab=history"' in body
    assert request(live, path="/league/roto/2001?tab=tonight")[2].count('action="/verdict"') == 0


def test_a_league_yahoo_did_not_read_tonight_opens_on_tonight_where_its_card_says_why(live, db):
    """Last night's add is still to judge under History, but tonight's pass could not read
    Yahoo there: the Not read card and the league row open Tonight, the Judge card History."""
    roto_league(db)
    last = {"account": "roto", "league": "2001", "add": {"id": "201", "name": "Player H"}}
    db.log("adds_decision", {**last, "fdate": "2026-12-03", "drop": None, "outcome": "shadow"}, NOW)
    tonight = {"account": "roto", "league": "2001", "fdate": "2026-12-04", "add": None}
    reason = "no add: could not read Yahoo's team page"
    db.log("adds_decision", {**tonight, "reason": reason, "outcome": "shadow"}, NOW)
    home_page = request(live)[2]
    unread = home_page.split('class="need need-unread" href="')[1].split('"')[0]
    judge = home_page.split('class="need need-judge" href="')[1].split('"')[0]
    assert (unread, judge) == ("/league/roto/2001?tab=tonight", "/league/roto/2001?tab=history")
    for path in (unread, "/league/roto/2001"):
        body = request(live, path=path)[2]
        current = body.split('<nav class="seg tabs" aria-label="Sections">')[1].split("</nav>")[0]
        assert ' aria-current="page">Tonight <span' in current and "No add tonight" in body
    assert request(live, path=judge)[2].count('action="/verdict"') == 1


# -- verdicts ------------------------------------------------------------------------------


def test_a_posted_verdict_lands_in_the_db_and_redirects_back_to_its_card(live, db):
    plan(db)
    form = {
        "key": KEY,
        "verdict": "disagree",
        "note": "  I'd start Player C  ",
        "back": f"{LEAGUE}?auto=1",
    }
    status, headers, _ = verdict(live, form, headers={"Origin": f"http://127.0.0.1:{live.port}"})
    assert status == 303 and headers["Location"] == f"{LEAGUE}#{card_id(KEY)}"
    (v,) = db.verdicts()
    assert (v.key, v.kind, v.account, v.league, v.fdate) == (
        KEY,
        "lineup",
        "h2h",
        "1001",
        date(2026, 12, 6),
    )
    assert (v.verdict, v.note, v.at) == ("disagree", "I'd start Player C", NOW)
    # changeable: a second verdict replaces the first, and the card shows it
    verdict(live, {"key": KEY, "verdict": "agree", "back": "/"})
    assert [v.verdict for v in db.verdicts()] == ["agree"]
    assert "You agreed" in request(live, path=LEAGUE)[2]


@pytest.mark.parametrize(
    ("back", "to"),
    [
        (f"{LEAGUE}?tab=history", f"{LEAGUE}?tab=history"),
        (f"{LEAGUE}?tab=droppable", f"{LEAGUE}?tab=droppable"),
        (f"{LEAGUE}?tab=tonight", f"{LEAGUE}?tab=tonight"),
        (f"{LEAGUE}?tab=evil.example", LEAGUE),
        (f"{LEAGUE}?tab=history&x=1", f"{LEAGUE}?tab=history"),
        ("/?tab=history", "/"),
    ],
)
def test_a_verdict_from_a_league_tab_returns_to_that_tab(live, db, back, to):
    plan(db)
    status, headers, _ = verdict(live, {"key": KEY, "verdict": "agree", "back": back})
    assert status == 303 and headers["Location"] == f"{to}#{card_id(KEY)}"


@pytest.mark.parametrize(
    "back",
    [
        "//evil.example/",
        "https://evil.example/",
        "/elsewhere",
        "/saved",
        "/league/h2h/1001/../../x",
        "https://evil.example/league/h2h/1001",
        "/league/h2h/\u0661\u0660\u0660\u0661",  # not ASCII digits
    ],
)
def test_a_verdict_never_redirects_off_the_cockpit(live, db, back):
    plan(db)
    status, headers, _ = verdict(live, {"key": KEY, "verdict": "agree", "back": back})
    assert status == 303 and headers["Location"] == f"/#{card_id(KEY)}"


@pytest.mark.parametrize(
    "form",
    [
        {"key": "lineup|h2h|1001|2026-12-06|nothing", "verdict": "agree"},
        {"key": KEY, "verdict": "maybe"},
        {"key": KEY},
    ],
)
def test_a_verdict_on_no_card_or_of_no_kind_is_not_saved(live, db, form):
    plan(db)
    status, _, body = verdict(live, form)
    assert status == 400 and "Not saved" in body and db.verdicts() == []


def test_a_verdict_from_a_foreign_origin_or_without_the_cookie_is_refused(live, db):
    plan(db)
    form = {"key": KEY, "verdict": "agree"}
    assert verdict(live, form, headers={"Origin": "http://evil.example"})[0] == 403
    assert verdict(live, form, cookie=False)[0] == 403
    assert db.verdicts() == []


def test_a_large_form_or_another_post_path_is_refused(live, db):
    plan(db)
    big = urlencode({"key": KEY, "verdict": "agree", "note": "x" * 5000})
    assert request(live, "POST", "/verdict", body=big)[0] == 400
    assert request(live, "POST", "/other", body="")[0] == 404
    assert db.verdicts() == []


# -- lifecycle -----------------------------------------------------------------------------


def test_the_server_stops_after_its_idle_time_without_a_request():
    httpd = CockpitServer(TOKEN)
    port = httpd.port
    started = time.monotonic()
    server.serve_until_idle(httpd, idle_s=0.3, poll_s=0.05)
    assert 0.3 <= time.monotonic() - started < 3
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
        pass


def test_a_request_resets_the_idle_clock(live):
    before = live.last_request
    time.sleep(0.01)
    request(live, path="/ping")
    assert live.last_request > before
    seen = live.last_request
    request(live, path="/ping", cookie=False)  # a refused request does not keep it alive
    assert live.last_request == seen


def test_the_page_reloading_itself_does_not_keep_the_server_up(live):
    seen = live.last_request
    time.sleep(0.01)
    assert request(live, path="/?auto=1")[0] == 200
    assert request(live, path="/league/h2h/1001?auto=1")[0] == 404  # no league: still quiet
    assert live.last_request == seen


def test_it_listens_on_loopback_only(live):
    assert live.server_address[0] == "127.0.0.1"


def test_main_records_its_state_file_and_removes_it_when_it_stops(home):
    done = threading.Thread(target=server.main, kwargs={"idle_s": 0.6})
    done.start()
    state = _wait_for_state()
    assert state.pid == os.getpid() and launch.answers(state)
    assert oct(paths.dashboard_file().stat().st_mode & 0o777) == "0o600"
    done.join(5)
    assert not paths.dashboard_file().exists()


def test_main_leaves_a_newer_servers_state_file(home):
    done = threading.Thread(target=server.main, kwargs={"idle_s": 0.6})
    done.start()
    _wait_for_state()
    newer = ServerState(1, 2, "newer", "2026-12-04T12:00:00+00:00")
    server.write_state(paths.dashboard_file(), newer)
    done.join(5)
    assert server.read_state(paths.dashboard_file()) == newer


def test_a_missing_or_broken_state_file_reads_as_none(home):
    path = paths.dashboard_file()
    assert server.read_state(path) is None
    path.parent.mkdir(parents=True)
    path.write_text('{"pid": "x"}')
    assert server.read_state(path) is None


def test_the_package_runs_the_server_as_a_module(monkeypatch):
    monkeypatch.setattr(server, "main", lambda: 0)
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("lineups_agent.dashboard", run_name="__main__")
    assert stop.value.code == 0


def _wait_for_state() -> ServerState:
    for _ in range(100):
        state = server.read_state(paths.dashboard_file())
        if state is not None:
            return state
        time.sleep(0.02)
    raise AssertionError("no state file")


# -- start or reuse ------------------------------------------------------------------------


class FakeStart:
    """Stands in for the detached process: serves in a thread and writes the state file."""

    def __init__(self, write: bool = True) -> None:
        self.calls = 0
        self.write = write
        self.servers: list[CockpitServer] = []

    def __call__(self) -> int:
        self.calls += 1
        if self.write:
            httpd = CockpitServer(f"token-{self.calls}")
            threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}).start()
            self.servers.append(httpd)
            state = ServerState(4242, httpd.port, httpd.token, NOW.isoformat())
            server.write_state(paths.dashboard_file(), state)
        return 4242

    def stop(self) -> None:
        for httpd in self.servers:
            httpd.shutdown()
            httpd.server_close()


@pytest.fixture
def fake_start(monkeypatch):
    start = FakeStart()
    monkeypatch.setattr(launch, "start_server", start)
    yield start
    start.stop()


def test_a_server_that_answers_is_reused(fake_start, live):
    state = ServerState(os.getpid(), live.port, TOKEN, NOW.isoformat())
    server.write_state(paths.dashboard_file(), state)
    opened = launch.ensure()
    assert opened == launch.Opened(state.url, reused=True) and fake_start.calls == 0
    assert opened.url == f"http://127.0.0.1:{live.port}/open?token={TOKEN}"


def test_a_dead_state_file_is_replaced_by_a_new_server(fake_start):
    with socket.socket() as s:  # a port nothing listens on any more
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    server.write_state(paths.dashboard_file(), ServerState(999999, dead, "old", NOW.isoformat()))
    opened = launch.ensure()
    assert fake_start.calls == 1 and not opened.reused
    assert opened.url == f"http://127.0.0.1:{fake_start.servers[0].port}/open?token=token-1"
    assert launch.ensure().reused and fake_start.calls == 1  # and is reused next time


def test_a_server_answering_with_another_token_is_not_reused(fake_start, live):
    server.write_state(paths.dashboard_file(), ServerState(1, live.port, "stale", NOW.isoformat()))
    assert not launch.ensure().reused and fake_start.calls == 1


def test_a_stale_state_file_that_answers_late_is_not_taken_for_the_new_server(monkeypatch):
    old = ServerState(1, 1, "old", NOW.isoformat())
    new = ServerState(4242, 2, "new", NOW.isoformat())
    server.write_state(paths.dashboard_file(), old)
    calls = []

    def answers(state):  # the old server misses the first probe, then answers
        calls.append(state)
        return len(calls) > 1

    def start():
        def later():
            time.sleep(0.3)
            server.write_state(paths.dashboard_file(), new)

        threading.Thread(target=later).start()
        return 4242

    monkeypatch.setattr(launch, "answers", answers)
    monkeypatch.setattr(launch, "start_server", start)
    assert launch.ensure() == launch.Opened(new.url, reused=False)


def test_a_server_that_never_comes_up_is_an_error(monkeypatch):
    monkeypatch.setattr(launch, "start_server", FakeStart(write=False))
    with pytest.raises(RuntimeError, match="did not start"):
        launch.ensure(wait_s=0.3)


def test_the_process_starts_detached_in_its_own_session(monkeypatch, home):
    seen = {}

    class Popen:
        pid = 777

        def __init__(self, cmd, **kw):
            seen.update(cmd=cmd, **kw)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    assert launch.start_server() == 777
    assert seen["cmd"][1:] == ["-m", "lineups_agent.dashboard"]
    assert seen["start_new_session"] is True and seen["stdin"] == subprocess.DEVNULL
    assert paths.dashboard_log().exists()


def test_open_dashboard_opens_the_browser_on_the_url(fake_start, monkeypatch):
    opened = []
    monkeypatch.setattr(launch.webbrowser, "open", lambda url: opened.append(url) or True)
    r = launch.open_dashboard()
    assert r["opened"] and not r["reused"] and opened == [r["url"]]
    r = launch.open_dashboard(open_browser=False)
    assert r["reused"] and not r["opened"] and len(opened) == 1


def test_open_dashboard_reports_a_failure_as_an_error(monkeypatch):
    def boom():
        raise RuntimeError("no server")

    monkeypatch.setattr(launch, "ensure", boom)
    assert launch.open_dashboard() == {"error": "no server"}
