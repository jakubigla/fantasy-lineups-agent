"""Adds watch passes (adds_runner.py) end to end on recorded data: NBA.com's recorded Bucks box
score of 28 Nov 2026 (Myles Turner left after 15 minutes; the bench player who scored 30 is
renamed here to Kyle Kuzma, a free agent on the recorded roto free-agent page), the sanitized
team and free-agent pages of one roto league, a recorded Bluesky feed, and Claude faked.

Every request a pass makes goes through the fakes below, which keep the request log the
acceptance rows read: the Yahoo session's page reads and every signal GET."""

import contextlib
import gzip
import inspect
import itertools
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from helpers import make_free_agent, orlando_seasons

from lineups_agent import adds_runner, paths
from lineups_agent import notify as notify_module
from lineups_agent.adds_runner import (
    AddedFor,
    AddsWatcher,
    LeagueRead,
    PassInputs,
    WatchResult,
    decide_pass,
    decision_line,
    load_night,
    replay,
    replay_lines,
    summary_lines,
)
from lineups_agent.adds_writer import LiveWriter, Written
from lineups_agent.adviser import adds as adviser_adds
from lineups_agent.adviser.claude import NoAnswer
from lineups_agent.adviser.packet import STANDINGS_NOTE, standings_view
from lineups_agent.bbm import reader as bbm_reader
from lineups_agent.bbm.parsers import ParseError as BbmParseError
from lineups_agent.browser.guard import AddDrop
from lineups_agent.browser.session import (
    AddDropResult,
    AddDropUnconfirmed,
    BrowserBusy,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
    PageResult,
)
from lineups_agent.config import AddsConfig, Config
from lineups_agent.dashboard import model as dashboard
from lineups_agent.engine.adds import Claim
from lineups_agent.engine.droppable import Droppable, DroppableStore
from lineups_agent.engine.hints import HintStore
from lineups_agent.engine.trends import TrendRule
from lineups_agent.engine.validate import NO_SOURCE, NO_WINDOW_SOURCE
from lineups_agent.gains_map import GainsMap, rebuild
from lineups_agent.models import (
    AddAnswer,
    BbmLine,
    BbmPage,
    BbmProjections,
    BbmRow,
    Beneficiaries,
    Event,
    Gain,
    NbaBoxScore,
    SocialPost,
    Source,
    WebRead,
    WhoGains,
)
from lineups_agent.runner import agent_added
from lineups_agent.scheduler import Slate, fantasy_date
from lineups_agent.signals import health
from lineups_agent.signals.nba_history import BoxScoreStore, PastSeasonResult
from lineups_agent.signals.nba_injuries import report_url
from lineups_agent.signals.nba_live import parse_boxscore
from lineups_agent.state import StateStore, watch_pages
from lineups_agent.yahoo import urls
from lineups_agent.yahoo.parsers import ParseError, parse_settings, parse_standings

FIX = Path(__file__).parent / "fixtures"
ROTO = FIX / "yahoo" / "roto"
WARSAW = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 11, 29, 4, 30, tzinfo=WARSAW)  # the game ended at 03:30 Warsaw
FDATE = date(2026, 11, 28)  # in Los Angeles
LID = "2902"
LEAGUE = parse_settings((ROTO / "live" / "settings_2902.html").read_text(), LID, "5", "roto")
KUZMA, NESMITH = "5840", "6406"

BOX = json.loads(
    (FIX / "nba" / "boxscore_0022600300.json").read_text().replace("Kel'el Ware", "Kyle Kuzma")
)
BOARD = {"scoreboard": {"games": [{k: v for k, v in BOX["game"].items() if k != "players"}]}}
SCOREBOARD = "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json"
BOXSCORE = "https://cdn.nba.com/static/json/liveData/boxscore/boxscore_0022600300.json"
BLUESKY = (FIX / "bluesky" / "author_feed_bbmalerts.json").read_bytes()
# The NBA's injury report, as nba.com published it (a later night's: NBA.com serves it here).
INJURIES = (FIX / "nba" / "Injury-Report_2026-12-06_07_30AM.pdf").read_bytes()
REPORT_URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-11-28_10_30PM.pdf"
SHADOW = Config(
    adds=AddsConfig(mode="shadow", bluesky_accounts=["bbmalerts.bsky.social"], subreddits=[])
)
NEWS = "https://news.example.com/turner-out"
# A page the call fetched, cited: what an add stands on.
SOURCED = {"sources": (Source("web", NEWS, "Turner is out"),), "web": (WebRead("fetch", NEWS),)}
ANSWER = AddAnswer(LID, KUZMA, NESMITH, 7, "medium", "Turner is out; Kuzma starts", **SOURCED)


@pytest.fixture(autouse=True)
def no_real_notifications(monkeypatch):
    """No test here may run osascript: a notification would pop up on the owner's screen."""
    shown: list[tuple[str, str]] = []

    def fake_run(argv, **kw):
        shown.append(tuple(argv))
        raise AssertionError(f"a test tried to run {argv[0]}")

    monkeypatch.setattr(notify_module.notify, "__defaults__", (fake_run,))
    return shown


class Transport:
    """The network, recorded: NBA.com and Bluesky answer from fixtures."""

    def __init__(self, cdn_refuses: bool = False) -> None:
        self.requests: list[urllib.request.Request] = []
        self.cdn_refuses = cdn_refuses
        self.box = BOX  # the box score NBA.com serves
        self.injuries = {REPORT_URL: INJURIES}  # the injury report's slots NBA.com published

    def __call__(self, req: urllib.request.Request, timeout_s: float) -> bytes:
        self.requests.append(req)
        url = req.full_url
        if self.cdn_refuses and "cdn.nba.com" in url:
            raise urllib.error.HTTPError(url, 403, "refused", Message(), BytesIO())
        if url.endswith("todaysScoreboard_00.json"):
            return json.dumps(BOARD).encode()
        if url.endswith("boxscore_0022600300.json"):
            return json.dumps(self.box).encode()
        if "bsky" in url:
            return BLUESKY
        if url.startswith("https://ak-static.cms.nba.com/"):
            if url in self.injuries:
                return self.injuries[url]
            raise urllib.error.HTTPError(url, 403, "not published", Message(), BytesIO())
        raise urllib.error.HTTPError(url, 404, "not recorded", Message(), BytesIO())


class Yahoo:
    """The roto session as a pass may see it, logging every method it is asked for; ``sent``
    is what its request hook would log (each page load as sent, and ``blocks``)."""

    def __init__(self, fail: Exception | None = None, blocks=()) -> None:
        self.log: list[tuple[str, str]] = []
        self.sent: list[tuple[str, str, str]] = []
        self.blocks = list(blocks)
        self.fail = fail
        self.missing = 404  # what a page not recorded answers
        self.pages = {
            urls.team(LID, "5", FDATE): (ROTO / "live" / "team_2902.html").read_text(),
            urls.free_agents(LID): (ROTO / "adds" / "players_2902.html").read_text(),
            urls.trends(): (ROTO / "adds" / "trends.html").read_text(),
            urls.standings(LID): (ROTO / "adds" / "standings_2902.html").read_text(),
        }

    def fetch(self, url: str) -> PageResult:
        self.log.append(("GET", url))
        self.sent.append(("GET", url, "sent"))
        self.sent += self.blocks
        if self.fail is not None:
            raise self.fail
        if url not in self.pages:
            raise FetchFailed("roto", self.missing)
        return PageResult(url, url, self.pages[url], NOW)

    def fetch_add_page(self, league: str, yahoo_id: str) -> PageResult:
        self.log.append(("ADD_PAGE", yahoo_id))
        raise AssertionError("a watch pass never loads the add page")

    def submit_lineup(self, page_url: str, fields: list) -> PageResult:
        self.log.append(("POST", page_url))
        raise AssertionError("a watch pass never posts")


class Opener:
    def __init__(self, yahoo: Yahoo, leagues=(LEAGUE,), enter: Exception | None = None):
        self.yahoo = yahoo
        self.leagues = list(leagues)
        self.enter = enter
        self.opened = 0

    @contextlib.contextmanager
    def __call__(self):
        self.opened += 1
        if self.enter is not None:
            raise self.enter
        yield self.yahoo, self.leagues, self.yahoo.sent


class Adviser:
    def __init__(self, *answers: AddAnswer | NoAnswer) -> None:
        self.answers = list(answers) or [ANSWER]
        self.packets: list[dict] = []
        self.stopped = 0

    def decide(self, league_id, packet, timeout_s, today):
        self.packets.append(packet)
        return self.answers[min(len(self.packets), len(self.answers)) - 1]

    def terminate_running(self) -> None:
        self.stopped += 1


class XStub:
    calls = 0

    def __init__(self, *posts: SocialPost) -> None:
        self.posts = posts

    def latest(self, since):
        XStub.calls += 1
        return tuple(p for p in self.posts if p.posted_at >= since)


def post(minutes_ago: int, text: str = "Kyle Kuzma will start with Myles Turner out") -> SocialPost:
    return SocialPost(
        source="x",
        author="UnderdogNBA",
        post_id=str(minutes_ago),
        text=text,
        url=f"https://x.com/UnderdogNBA/status/{minutes_ago}",
        posted_at=(NOW - timedelta(minutes=minutes_ago)).astimezone(UTC),
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    return tmp_path


class World:
    """A watcher over fakes, with the shared state of several passes."""

    def __init__(self, tmp: Path, adviser: Adviser | None = None, posts=(), **kw) -> None:
        self.tmp = tmp
        self.store = StateStore(tmp / "state.sqlite3")
        self.droppable = DroppableStore(tmp / "droppable.json")
        self.droppable.add(LID, "Aaron Nesmith", FDATE)
        self.history = BoxScoreStore(tmp / "history.sqlite3")
        self.adviser = adviser or Adviser()
        self.transport = Transport(kw.pop("cdn_refuses", False))
        self.alerts: list[tuple] = []
        self.x_posts = posts
        self.sleeps: list[float] = []
        self.watcher = self.make(**kw)

    def make(self, **kw) -> AddsWatcher:
        kw.setdefault(
            "x_sources", {"api": lambda adds, store, transport=None: XStub(*self.x_posts)}
        )
        kw.setdefault("trends", None)  # the trends read has its own tests (# --- trends)
        kw.setdefault("standings", False)  # and the standings read (# --- standings)
        return AddsWatcher(
            self.store,
            droppable=self.droppable,
            history=self.history,
            nights=self.tmp / "nights",
            adviser=lambda cfg: self.adviser,
            transport=self.transport,
            sleep=self.sleeps.append,
            alert=lambda *a: self.alerts.append(a),
            **kw,
        )

    def run(self, yahoo=None, cfg=SHADOW, now=NOW, **kw):
        self.yahoo = yahoo or Yahoo()
        self.opener = kw.pop("opener", None) or Opener(self.yahoo)
        return self.watcher.run(now, cfg, self.opener, **kw)

    def signal_log(self) -> list[tuple[str, str]]:
        return [(r.get_method(), r.full_url) for r in self.transport.requests]


# --- the acceptance rows ---------------------------------------------------------------------


def test_a_shadow_pass_on_recorded_signals_and_pages_would_add_and_never_posts(home):
    w = World(home, posts=(post(30),))
    result = w.run()

    assert result.result == "ok"
    (d,) = result.decisions
    assert (d.decision.add.yahoo_id, d.decision.drop.yahoo_id) == (KUZMA, NESMITH)
    assert d.outcome == "shadow"
    assert [e[:20] for e in d.evidence] == ["Kyle Kuzma: 30 pts, "]  # his breakout
    packet = w.adviser.packets[0]
    assert [c["name"] for c in packet["candidates"]] == ["Kyle Kuzma"]
    assert [p["untrusted_text"] for p in packet["posts"]] == [post(30).text]

    # The request log: Yahoo page reads and signal GETs, never a POST, never the add page.
    assert w.yahoo.log == [("GET", urls.team(LID, "5", FDATE)), ("GET", urls.free_agents(LID))]
    assert {m for m, _ in w.signal_log()} == {"GET"}
    assert [u for _, u in w.signal_log()][:2] == [SCOREBOARD, BOXSCORE]
    assert any("public.api.bsky.app" in u for _, u in w.signal_log())
    logged = list(result.requests)
    assert logged == [*((m, u, "sent") for m, u in w.signal_log()), *w.yahoo.sent]
    assert all(m == "GET" and how == "sent" for m, _, how in logged)
    assert not any("addplayer" in u for _, u, _ in logged)

    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    assert lines[0].startswith("04:30 would add Kyle Kuzma for Aaron Nesmith in League 7 — ")
    assert "Turner is out; Kuzma starts" in lines[0] and "confidence medium" in lines[0]
    assert lines[-1] == "1 watch passes, 0 Yahoo pages"  # this fake session counts none
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert status["mode"] == "shadow" and status["adds"] == 1 and status["posts_sent"] == 0


def test_the_watcher_hands_yahoo_only_a_page_read(home):
    w = World(home)
    seen = []

    class Spy(Yahoo):
        def fetch(self, url):
            return super().fetch(url)

    @contextlib.contextmanager
    def opener():
        yahoo = Spy()
        yield yahoo, [LEAGUE], []
        seen.append(yahoo)

    w.watcher.run(NOW, SHADOW, opener)
    reading = adds_runner._Reading(seen[0], lambda: None)
    assert [n for n in dir(reading) if not n.startswith("_")] == ["fetch"]


def test_adds_off_makes_no_request_of_any_source(home):
    w = World(home)
    XStub.calls = 0
    assert w.run(cfg=Config()) is None
    assert w.transport.requests == [] and w.opener.opened == 0 and XStub.calls == 0
    assert w.store.value(adds_runner.LAST_PASS) is None
    assert not (home / "nights").exists()


def test_live_is_refused_without_a_writer_and_reads_nothing(home):
    w = World(home)
    result = w.run(cfg=replace(SHADOW, adds=replace(SHADOW.adds, mode="live")))
    assert result.result == "refused" and result.slate is None
    assert w.transport.requests == [] and w.opener.opened == 0
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert status["result"] == "refused" and "this watcher has no writer" in status["reason"]


def test_a_writer_gets_each_validated_decision_in_live_and_never_in_shadow(home):
    handed = []

    def writer(session, league, decision, at, fdate):
        handed.append((session, league.league_id, decision.add.yahoo_id, at, fdate))
        return Written("saved", sent=True, saved=True)

    w = World(home, writer=writer)
    assert w.run().decisions[0].outcome == "shadow" and handed == []
    live = replace(SHADOW, adds=replace(SHADOW.adds, mode="live"))
    d = World(home / "b", writer=writer).run(cfg=live).decisions[0]
    assert d.outcome == "saved" and handed[0][1:] == (LID, KUZMA, NOW, FDATE)
    assert (d.sent, d.saved) == (True, True)
    assert decision_line("04:30", adds_runner._decision_json(d)).endswith(" (saved)")
    assert " added Kyle Kuzma" in decision_line("04:30", adds_runner._decision_json(d))


def test_a_recorded_night_replays_to_the_same_decision(home):
    w = World(home, posts=(post(30),))
    night = w.run().decisions
    passes = replay(home / "nights", FDATE, ())
    ((recorded, decided),) = passes
    assert [(d.decision.add, d.decision.drop, d.decision.reason) for d in decided] == [
        (d.decision.add, d.decision.drop, d.decision.reason) for d in night
    ]
    assert [p for p in recorded.inputs.posts if p.source == "x"] == [post(30)]
    assert recorded.inputs.games == (parse_boxscore(BOX),)  # the score by period too
    assert recorded.inputs.games[0].home_periods == (27, 31, 34, 27)
    assert replay_lines(passes) == [
        decision_line("04:30", {**adds_runner._decision_json(decided[0]), "outcome": "shadow"})
        + "  [same as the night]"
    ]


# --- the decision and its replay ------------------------------------------------------------


def test_a_replay_with_claude_asks_it_and_says_where_it_differs(home):
    World(home).run()
    other = Adviser(replace(ANSWER, add_id=None, reason="not worth it"))
    passes = replay(home / "nights", FDATE, (), other, timeout_s=5)
    assert len(other.packets) == 1
    (line,) = replay_lines(passes)
    assert line.startswith("04:30 League 2902: no add: not worth it  [the night: 04:30 would add")


def test_replay_lines_for_a_pass_without_leagues_and_a_league_the_night_left_alone(home):
    w = World(home)
    w.run(opener=Opener(Yahoo(), enter=BrowserBusy()))
    passes = replay(home / "nights", FDATE, ())
    assert replay_lines(passes) == ["04:30 no league read (no event, or Yahoo not read)"]
    (recorded, decided) = replay(home / "nights", FDATE, ())[0]
    World(home / "b").run()
    (_, other) = replay(home / "b" / "nights", FDATE, ())[0]
    assert replay_lines([(recorded, other)])[0].endswith("[the night decided nothing here]")


def test_a_recorded_answer_missing_for_a_league_is_no_add():
    rec = adds_runner._Recorded({})
    answer = rec.decide(LID, {}, 1, FDATE)
    assert isinstance(answer, NoAnswer) and "asked Claude nothing" in answer.detail


def test_a_no_answer_is_recorded_and_replayed_as_it_was(home):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s")))
    night = w.run().decisions[0].decision.reason
    assert "timeout" in night
    (_, decided) = replay(home / "nights", FDATE, ())[0]
    assert decided[0].decision.reason == night


def test_unreadable_pages_give_no_add_and_say_why():
    inputs = PassInputs(
        at=NOW,
        fdate=FDATE,
        games=(parse_boxscore(BOX),),
        posts=(),
        droppable=(),
        leagues=(LeagueRead(LEAGUE, "<html></html>", "<html></html>", 0),),
        adds_tonight=0,
        adds_per_league_day=2,
        adds_per_night=None,
    )
    adviser = Adviser()
    events, (d,) = decide_pass(inputs, (), adviser, timeout_s=1)
    assert events and d.decision.add is None and adviser.packets == []
    assert d.decision.reason.startswith("no add: could not read Yahoo (")


def test_a_shadow_add_counts_for_the_rest_of_the_day_as_a_real_one(home):
    caps = replace(SHADOW, adds=replace(SHADOW.adds, adds_per_league_day=1))
    w = World(home)
    assert w.run(cfg=caps).decisions[0].decision.add.yahoo_id == KUZMA
    later = w.run(cfg=caps, now=NOW + timedelta(minutes=15))
    assert later.decisions[0].decision.reason.startswith("no add: 1 adds in this league today")
    (_, second) = load_night(home / "nights", FDATE)
    (read,) = second.inputs.leagues
    assert (read.adds_today, read.added, read.dropped) == (1, (KUZMA,), ("Aaron Nesmith",))
    assert second.inputs.adds_tonight == 1


def test_after_a_shadow_add_the_player_and_the_drop_are_off_the_table(home):
    w = World(home)
    w.run()
    w.adviser.packets.clear()
    later = w.run(now=NOW + timedelta(minutes=15))
    # Kuzma is no longer a free agent and Nesmith no longer to be dropped: nothing to ask.
    assert w.adviser.packets == []
    assert later.decisions[0].decision.reason.startswith("no add: no free agent stands to gain")


def test_a_player_dropped_earlier_tonight_is_not_offered_again():
    team = (ROTO / "live" / "team_2902.html").read_text()
    players = (ROTO / "adds" / "players_2902.html").read_text()

    def inputs(dropped: tuple[str, ...]) -> PassInputs:
        return PassInputs(
            at=NOW,
            fdate=FDATE,
            games=(parse_boxscore(BOX),),
            posts=(),
            droppable=(Droppable(1, LID, "Aaron Nesmith", "owner", None),),
            leagues=(LeagueRead(LEAGUE, team, players, 0, (), dropped),),
            adds_tonight=0,
            adds_per_league_day=2,
            adds_per_night=None,
        )

    assert decide_pass(inputs(()), (), Adviser(), timeout_s=1)[1][0].decision.add is not None
    adviser = Adviser()
    _, (d,) = decide_pass(inputs(("aaron  NESMITH",)), (), adviser, timeout_s=1)
    assert adviser.packets == []
    assert (
        d.decision.reason == "no add: nobody on the droppable list can be dropped, and no open spot"
    )


def test_the_last_pass_status_counts_any_request_that_is_not_a_read(home):
    w = World(home)
    empty = PassInputs(
        at=NOW,
        fdate=FDATE,
        games=(),
        posts=(),
        droppable=(),
        leagues=(),
        adds_tonight=0,
        adds_per_league_day=2,
        adds_per_night=None,
    )
    sent = (
        ("GET", "https://a.example", "sent"),
        ("POST", "https://b.example", "sent"),
        ("POST", "https://c.example", "blocked: not a lineup save"),
    )
    w.watcher._finish(
        SHADOW, adds_runner._Outcome(empty, []), WatchResult("ok", None, requests=sent)
    )
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["posts_sent"] == 1


def test_an_unchanged_packet_is_not_asked_again(home):
    w = World(home, adviser=Adviser(replace(ANSWER, add_id=None, reason="wait")))
    w.run()
    w.run(now=NOW + timedelta(minutes=15))
    assert len(w.adviser.packets) == 1
    (_, second) = load_night(home / "nights", FDATE)
    assert second.answers[LID].reason == "wait"


def test_no_event_means_no_yahoo_read(home):
    w = World(home)
    quiet = {**BOX, "game": {**BOX["game"], "gameStatus": 1, "gameStatusText": "8:00 pm ET"}}
    for team in ("homeTeam", "awayTeam"):
        quiet["game"][team] = {**quiet["game"][team], "players": []}
    board = {"scoreboard": {"games": [{**BOARD["scoreboard"]["games"][0], "gameStatus": 1}]}}
    w.transport = Transport()
    w.watcher = w.make()
    real = Transport.__call__

    def calm(self, req, timeout_s):
        if req.full_url.endswith("todaysScoreboard_00.json"):
            self.requests.append(req)
            return json.dumps(board).encode()
        if req.full_url.endswith("boxscore_0022600300.json"):
            self.requests.append(req)
            return json.dumps(quiet).encode()
        return real(self, req, timeout_s)

    early = datetime(2026, 11, 28, 23, 0, tzinfo=UTC)  # two hours before the tip
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Transport, "__call__", calm)
        result = w.run(now=early.astimezone(WARSAW))
    assert result.events == () and result.decisions == () and w.opener.opened == 0
    assert not any("boxscore" in r.full_url for r in w.transport.requests)  # not about to tip
    assert result.slate.all_final_at is None
    assert result.slate.first_tip == datetime(2026, 11, 29, 1, 0, tzinfo=UTC)


def test_a_cdn_that_refuses_is_asked_once_per_pass(home):
    w = World(home, cdn_refuses=True)
    w.run()
    cdn = [r.full_url for r in w.transport.requests if "cdn.nba.com" in r.full_url]
    assert cdn == [SCOREBOARD]


# --- Yahoo failures ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("enter", "result"),
    [
        (BrowserBusy(), "browser_busy"),
        (PageBudgetExceeded("roto"), "page_budget"),
        (FetchFailed("roto", 500), "yahoo: "),
    ],
)
def test_a_yahoo_failure_ends_the_pass_quietly(home, enter, result):
    w = World(home)
    out = w.run(opener=Opener(Yahoo(), enter=enter))
    assert out.result.startswith(result) and out.decisions == () and w.alerts == []
    assert out.events  # the events stand: only Yahoo was not read
    assert w.adviser.packets == []


def test_a_needed_login_alerts_the_owner(home):
    w = World(home)
    out = w.run(opener=Opener(Yahoo(), enter=NeedsLogin("roto", "signed out")))
    assert out.result == "needs_login"
    ((key, title, body, at),) = w.alerts
    assert key == "login:roto" and "lineups login roto" in body and at == NOW


def test_a_needed_login_without_an_alert_sink_is_still_a_result(home):
    w = World(home)
    w.watcher = AddsWatcher(
        w.store,
        droppable=w.droppable,
        history=w.history,
        nights=home / "nights",
        adviser=lambda cfg: w.adviser,
        transport=w.transport,
    )
    assert w.run(opener=Opener(Yahoo(), enter=NeedsLogin("roto", "x"))).result == "needs_login"


def test_one_league_that_fails_to_read_is_named_and_the_others_go_on(home):
    w = World(home)
    other = replace(LEAGUE, league_id="777", team_id="9")
    h2h = replace(LEAGUE, league_id="888", scoring="h2h")
    skipped = replace(LEAGUE, league_id="999")
    cfg = replace(SHADOW, skip_leagues={"999"})
    out = w.run(cfg=cfg, opener=Opener(Yahoo(), leagues=[other, h2h, skipped, LEAGUE]))
    assert out.unread == (("777", "could not read Yahoo: roto fetch failed: 404"),)
    assert [d.league.league_id for d in out.decisions] == [LID]
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    assert any(line.startswith("777: could not read Yahoo") for line in lines)


def test_a_failure_of_the_whole_session_after_reads_is_a_result(home):
    w = World(home)
    yahoo = Yahoo(fail=FetchFailed("roto", "navigation blocked by guard"))
    out = w.run(yahoo=yahoo)
    assert out.unread[0][0] == LID and out.decisions == ()


# --- the night's posts, the history, the recording ------------------------------------------


def test_posts_are_kept_across_passes_and_after_a_restart(home):
    w = World(home, posts=(post(30),))
    w.run()
    w.x_posts = ()  # the source's cursor moved on: it gives nothing new
    second = w.run(now=NOW + timedelta(minutes=15))
    assert second.decisions  # decided again on the kept post
    restarted = w.make()
    w.watcher = restarted
    w.run(now=NOW + timedelta(minutes=30))
    last = load_night(home / "nights", FDATE)[-1]
    assert [p for p in last.inputs.posts if p.source == "x"] == [post(30)]


@pytest.mark.parametrize("yield_at", [1, 2])  # before the scoreboard; before a box score
def test_a_pass_that_yields_before_its_posts_still_records_the_nights_posts(home, yield_at):
    w = World(home, posts=(post(30),))
    w.run()
    w.x_posts = ()  # X's cursor moved on: the post is not read again
    asks: list[int] = []
    yielded = w.run(
        now=NOW + timedelta(minutes=15),
        must_yield=lambda: asks.append(1) or len(asks) == yield_at,
    )
    assert yielded.result == "yielded"
    last = load_night(home / "nights", FDATE)[-1]
    assert [p for p in last.inputs.posts if p.source == "x"] == [post(30)]
    w.watcher = w.make()  # the daemon restarts before the next full pass
    w.run(now=NOW + timedelta(minutes=30))
    last = load_night(home / "nights", FDATE)[-1]
    assert [p for p in last.inputs.posts if p.source == "x"] == [post(30)]


def test_posts_older_than_the_window_are_dropped(home):
    w = World(home, posts=(post(30), post(13 * 60)))
    w.run()
    (recorded,) = load_night(home / "nights", FDATE)
    assert [p for p in recorded.inputs.posts if p.source == "x"] == [post(30)]


def test_a_kept_post_is_dropped_once_it_ages_past_the_window(home):
    early = NOW - timedelta(hours=18)  # the same fantasy date, early in it
    old = post(18 * 60 + 30)  # 30 minutes old at the first pass, 18.5 hours at the second
    w = World(home, posts=(old,))
    w.run(now=early)
    (first,) = load_night(home / "nights", FDATE)
    assert [p for p in first.inputs.posts if p.source == "x"] == [old]
    w.x_posts = ()
    w.run()
    (last,) = [r for r in load_night(home / "nights", FDATE) if r.inputs.at == NOW]
    assert [p for p in last.inputs.posts if p.source == "x"] == []


def test_a_source_that_raises_costs_only_its_posts(home):
    w = World(home)

    class Broken:
        def latest(self, since):
            raise RuntimeError("broke its promise")

    w.watcher = AddsWatcher(
        w.store,
        droppable=w.droppable,
        history=w.history,
        nights=home / "nights",
        adviser=lambda cfg: w.adviser,
        transport=w.transport,
        x_sources={"api": lambda adds, store, transport=None: Broken()},
    )
    assert w.run().decisions[0].decision.add is not None
    assert any("public.api.bsky.app" in u for _, u in w.signal_log())  # read after X raised


def test_a_night_recorded_before_the_score_by_period_replays_without_it(home):
    World(home).run()
    [path] = (home / "nights" / FDATE.isoformat()).glob("*/inputs.json.gz")
    raw = json.loads(gzip.decompress(path.read_bytes()))
    for box in raw["games"]:
        del box["home_periods"], box["away_periods"]
    path.write_bytes(gzip.compress(json.dumps(raw).encode()))
    ((recorded, _),) = replay(home / "nights", FDATE, ())
    assert recorded.inputs.games == (
        replace(parse_boxscore(BOX), home_periods=(), away_periods=()),
    )


def _recorded_sources(home, sources: list | None) -> None:
    """The night's recorded answer with ``sources`` as given; None: no key, as recorded
    before Claude was asked for sources."""
    [path] = (home / "nights" / FDATE.isoformat()).glob("*/result.json")
    out = json.loads(path.read_text())
    if sources is None:
        del out["answers"][LID]["sources"]
    else:
        out["answers"][LID]["sources"] = sources
    path.write_text(json.dumps(out))


PREDATES = " (the night's answer predates cited sources: not checked)  [same as the night]"


def test_a_replayed_answer_recorded_before_sources_skips_only_the_source_check(home):
    World(home).run()
    _recorded_sources(home, None)
    passes = replay(home / "nights", FDATE, ())
    ((recorded, (d,)),) = passes
    assert recorded.unsourced == frozenset({LID})
    assert (d.decision.add.yahoo_id, d.decision.drop.yahoo_id) == (KUZMA, NESMITH)
    assert d.decision.problems == () and d.decision.source_unchecked
    (line,) = replay_lines(passes)
    assert " would add Kyle Kuzma " in line and line.endswith(PREDATES)


def test_a_replayed_answer_recorded_before_sources_still_gets_every_other_check(home):
    World(home).run()
    _recorded_sources(home, None)
    [path] = (home / "nights" / FDATE.isoformat()).glob("*/result.json")
    out = json.loads(path.read_text())
    out["answers"][LID]["drop_id"] = "1"  # nobody on the roster
    path.write_text(json.dumps(out))
    passes = replay(home / "nights", FDATE, ())
    ((_, (d,)),) = passes
    assert d.decision.add is None and d.decision.problems == ("drop 1 is not on the roster",)
    (line,) = replay_lines(passes)
    assert "the night's answer predates cited sources: not checked" in line


def test_a_replayed_answer_recorded_with_no_sources_is_still_rejected(home):
    World(home).run()
    _recorded_sources(home, [])
    passes = replay(home / "nights", FDATE, ())
    ((recorded, (d,)),) = passes
    assert recorded.unsourced == frozenset()
    assert d.decision.add is None and d.decision.problems == (NO_SOURCE,)
    assert not d.decision.source_unchecked
    (line,) = replay_lines(passes)
    assert "no source backs it" in line and "predates cited sources" not in line


def test_a_replay_with_claude_checks_the_sources_of_a_night_recorded_before_them(home):
    World(home).run()
    _recorded_sources(home, None)
    unsourced = Adviser(replace(ANSWER, sources=()))
    passes = replay(home / "nights", FDATE, (), unsourced, timeout_s=5)
    ((recorded, (d,)),) = passes
    assert recorded.unsourced == frozenset({LID}) and len(unsourced.packets) == 1
    assert d.decision.problems == (NO_SOURCE,) and not d.decision.source_unchecked
    assert "predates cited sources" not in replay_lines(passes)[0]


def test_a_broken_recording_is_skipped_on_restart(home):
    w = World(home)
    broken = home / "nights" / FDATE.isoformat() / "235959"
    broken.mkdir(parents=True)
    (broken / "inputs.json.gz").write_bytes(b"not gzip")
    assert w.watcher._recorded(FDATE) == ()


def test_the_day_pass_backfills_the_history_with_a_cap(home, monkeypatch):
    w = World(home)
    seen = {}

    def fake_backfill(live, store, **kw):
        seen.update(kw)
        return adds_runner.BackfillResult(fetched=3, remaining=7, error=None)

    monkeypatch.setattr(adds_runner, "backfill", fake_backfill)
    w.run(backfill=True)
    assert seen["max_games"] == adds_runner.BACKFILL_MAX_GAMES
    assert seen["past_max_games"] == adds_runner.PAST_SEASON_MAX_GAMES == 400
    assert json.loads(w.store.value("adds:backfill"))["remaining"] == 7


def test_the_night_record_says_how_far_last_season_has_come(home, monkeypatch):
    w = World(home)
    past = PastSeasonResult("25", held=812, fetched=400, error="could not read x")
    monkeypatch.setattr(
        adds_runner, "backfill", lambda *a, **kw: adds_runner.BackfillResult(0, 0, None, past=past)
    )
    w.run(backfill=True)
    done = json.loads(w.store.value("adds:backfill"))["past"]
    assert (done["season"], done["held"], done["error"]) == ("25", 812, "could not read x")


def test_a_night_the_schedule_or_store_fails_keeps_how_far_last_season_had_come(home, monkeypatch):
    w = World(home)
    past = PastSeasonResult("25", held=812, fetched=400, error=None)
    results = iter([adds_runner.BackfillResult(0, 0, None, past=past)])
    monkeypatch.setattr(adds_runner, "backfill", lambda *a, **kw: next(results))
    w.run(backfill=True)

    def unreadable(*a, **kw):  # the schedule didn't read, so no ``past``
        return adds_runner.BackfillResult(0, 0, "could not read the schedule")

    def broken(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    for failing in (unreadable, broken):
        monkeypatch.setattr(adds_runner, "backfill", failing)
        w.run(backfill=True)
        kept = json.loads(w.store.value("adds:backfill"))
        assert (kept["past"]["season"], kept["past"]["held"]) == ("25", 812)


def test_a_first_night_the_schedule_fails_has_no_last_season_yet(home, monkeypatch):
    w = World(home)
    w.store.set_value("adds:backfill", "not json")
    monkeypatch.setattr(
        adds_runner, "backfill", lambda *a, **kw: adds_runner.BackfillResult(0, 0, "x")
    )
    w.run(backfill=True)
    assert json.loads(w.store.value("adds:backfill"))["past"] is None


def test_a_failing_history_store_falls_back_to_the_position_rule(home, monkeypatch):
    w = World(home)

    def broken(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(adds_runner, "backfill", broken)
    monkeypatch.setattr(w.history, "season", broken)
    out = w.run(backfill=True)
    assert json.loads(w.store.value("adds:backfill"))["error"] == "the history store failed"
    (starter_out,) = [e for e in out.events if e.kind == "starter_out"]
    assert starter_out.gains.basis == "position"
    assert out.decisions[0].decision.add is not None


def test_the_history_is_every_teams_games_of_this_season_and_last(home, monkeypatch):
    # Who gains reads every team's current roster from this season's games (a trade shows),
    # and the season lines the league-size cut ranks among are every player's.
    w = World(home)
    asked = []
    monkeypatch.setattr(w.history, "seasons", lambda n, teams=None: asked.append((n, teams)) or ())
    w.run()
    assert asked == [(2, None)]


def benched(box: dict, name: str, minutes: str, **game: object) -> dict:
    """``box`` (a raw box score) with ``name`` off the court after ``minutes``, and the game's
    fields changed as given."""
    out = json.loads(json.dumps(box))
    out["game"] |= game
    for side in ("homeTeam", "awayTeam"):
        for p in out["game"][side]["players"]:
            if p["name"] == name:
                p["oncourt"] = "0"
                p["statistics"]["minutes"] = minutes
    return out


def test_a_starter_out_in_game_then_at_the_final_is_one_event_and_one_add(home):
    # SYNTHETIC: Nate Ament (PF, usually 18.2 minutes) leaves hurt after 5 minutes. The
    # recorded final box score with his line cut to 5 minutes, then set back to 5:00 of the
    # 3rd. His usual line needs three earlier games: the two recorded ones and a copy of
    # 25 Nov two days before it. Kuzma (the renamed bench forward) is his backup.
    w = World(home)
    nov25, nov27 = (
        parse_boxscore(json.loads((FIX / "nba" / f"boxscore_{g}.json").read_text()))
        for g in ("0022600060", "0022600065")
    )
    copy = replace(
        nov25, game=replace(nov25.game, game_id="0022600001", tip=nov25.game.tip - timedelta(2))
    )
    for box in (copy, nov25, nov27):
        w.history.add(box)
    final_box = benched(BOX, "Nate Ament", "PT05M00.00S")
    q3 = {"gameStatus": 2, "gameStatusText": "Q3 5:00", "period": 3, "gameClock": "PT05M00.00S"}
    w.transport.box = benched(final_box, "Nate Ament", "PT05M00.00S", **q3)
    in_game = w.run(now=NOW - timedelta(hours=1))
    w.transport.box = final_box
    final = w.run()

    ament = [
        [e for e in result.events if e.kind == "starter_out" and e.player == "Nate Ament"]
        for result in (in_game, final)
    ]
    assert [len(a) for a in ament] == [1, 1]
    assert ament[0][0].reason == (
        "may be hurt: off the court with 5 min, 7 min behind his usual by now, Q3 5:00"
    )
    assert ament[1][0].reason == "left early: 5 min (usually 18), Final"
    assert ament[0][0].key == ament[1][0].key
    # The in-game pass would add Kuzma for him; at the final he is no longer a free agent,
    # so the same event adds nobody again and Claude is not asked.
    (d,) = in_game.decisions
    assert d.decision.add.yahoo_id == KUZMA
    assert "Nate Ament: " + ament[0][0].reason in d.evidence
    assert final.decisions[0].decision.add is None
    assert final.decisions[0].decision.reason.startswith("no add: no free agent stands to gain")
    assert len(w.adviser.packets) == 1
    # One key, so the final pass holds the in-game add under it for any packet it builds.
    assert ament[0][0].key in d.decision.events
    (_, at_final) = load_night(home / "nights", FDATE)
    assert AddedFor(ament[0][0].key, "Kyle Kuzma") in at_final.inputs.leagues[0].added_for


def test_a_pass_that_cannot_record_still_decides(home, monkeypatch):
    w = World(home)

    def full(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(adds_runner, "_record", full)
    assert w.run().decisions[0].decision.add is not None
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["result"] == "ok"


def test_the_recording_holds_the_pass_and_old_nights_go(home):
    old = home / "nights" / "2026-10-01"
    keep = home / "nights" / "2026-11-01"
    stray = home / "nights" / "notes"
    for d in (old, keep, stray):
        d.mkdir(parents=True)
    World(home).run()
    assert not old.exists() and keep.exists() and stray.exists()
    folder = home / "nights" / FDATE.isoformat() / "043000"
    assert sorted(p.name for p in folder.iterdir()) == [
        "inputs.json.gz",
        "players_2902.html",
        "requests.json",
        "result.json",
        "team_2902.html",
    ]
    raw = json.loads(gzip.decompress((folder / "inputs.json.gz").read_bytes()))
    assert raw["tz"] == "Europe/Warsaw" and raw["leagues"][0]["league"]["league_id"] == LID
    out = json.loads((folder / "result.json").read_text())
    assert out["decisions"][0]["add"] == {"id": KUZMA, "name": "Kyle Kuzma"}
    assert {e["kind"] for e in out["events"]} == {"starter_out", "breakout"}
    assert all(m == "GET" for m, _, _ in json.loads((folder / "requests.json").read_text()))


SECRETS = ("GUIDSECRET123", "T0KEN", "Real League Name", "Real Team Name", "secret123")
LEAK = (
    '<script>window.YAHOO={"guid":"GUIDSECRET123","tok":"T0KEN"}</script>'
    '<a href="https://basketball.fantasysports.yahoo.com/nba/2902">Real League Name</a>'
    '<a href="https://basketball.fantasysports.yahoo.com/nba/2902/5">Real Team Name</a>'
    '<input name="crumb" value="secret123">owner@mail.example.com</body>'
)


@pytest.mark.parametrize("page", ["team", "players"])
def test_pages_are_recorded_sanitized_like_fixtures(home, page):
    yahoo = Yahoo()
    url = urls.team(LID, "5", FDATE) if page == "team" else urls.free_agents(LID)
    yahoo.pages[url] = yahoo.pages[url].replace("</body>", LEAK)
    result = World(home).run(yahoo=yahoo)
    assert result.decisions[0].decision.add is not None  # still read as before
    folder = home / "nights" / FDATE.isoformat() / "043000"
    saved = (folder / f"{page}_{LID}.html").read_text()
    assert [x for x in SECRETS if x in saved] == []
    assert "owner@mail.example.com" not in saved and "<script" not in saved


# What only ``sanitize`` removes, and only from the page as Yahoo sent it: the account's name,
# cookie text, and a crumb in a single-quoted JSON attribute (which re-serializing would
# escape out of its reach).
ACCOUNT_LEAK = (
    '<div aria-label="Manage your Yahoo accounts: Jan Kowalski (">a</div>'
    '<div data-x="document.cookie">c</div>'
    '<div data-c=\'{"crumb":"SECRETCRUMB4"}\'>d</div></body>'
)


@pytest.mark.parametrize("page", ["team", "players"])
def test_pages_are_recorded_with_no_account_name_cookie_or_crumb(home, page):
    yahoo = Yahoo()
    url = urls.team(LID, "5", FDATE) if page == "team" else urls.free_agents(LID)
    yahoo.pages[url] = yahoo.pages[url].replace("</body>", ACCOUNT_LEAK)
    result = World(home).run(yahoo=yahoo)
    assert result.decisions[0].decision.add is not None
    folder = home / "nights" / FDATE.isoformat() / "043000"
    saved = (folder / f"{page}_{LID}.html").read_text()
    assert [x for x in ("Jan Kowalski", "document.cookie", "SECRETCRUMB4") if x in saved] == []


def test_a_recording_names_no_league(home):
    World(home).run()
    folder = home / "nights" / FDATE.isoformat() / "043000"
    inputs = gzip.decompress((folder / "inputs.json.gz").read_bytes()).decode()
    result = (folder / "result.json").read_text()
    assert LEAGUE.name == "League 7"  # the fixture's own (sanitized) name stands in for one
    assert "League 7" not in inputs and "League 7" not in result
    assert '"League 2902"' in inputs and '"League 2902"' in result


# --- droppable upkeep, the Claude child -----------------------------------------------------


def test_a_watch_pass_retires_a_listed_player_who_left_the_team(home):
    w = World(home)
    w.droppable.add(LID, "Gone Player", FDATE)
    w.droppable.retire(LID, ["Gone Player"], FDATE)  # seen on the roster once
    w.run()
    assert [e.player for e in w.droppable.all(FDATE)] == ["Aaron Nesmith"]
    retired = w.store.events(NOW - timedelta(days=1), ["droppable_retired"])
    assert [e["payload"]["player"] for e in retired] == ["Gone Player"]


def test_a_broken_droppable_file_never_stops_a_pass(home, monkeypatch):
    w = World(home)

    def broken(*a):
        raise ValueError("bad json")

    monkeypatch.setattr(w.droppable, "retire", broken)
    monkeypatch.setattr(w.droppable, "all", broken)
    result = w.run()
    assert result.result == "ok"
    assert result.decisions[0].decision.reason.startswith("no add: nobody on the droppable list")


def test_terminate_running_stops_the_add_call_of_the_pass(home):
    w = World(home)
    w.watcher.terminate_running()  # idle: nothing to stop
    w.run()
    w.watcher.terminate_running()
    assert w.adviser.stopped == 1


def test_the_real_add_adviser_is_built_from_the_config(home):
    store = StateStore(home / "s.sqlite3")
    watcher = AddsWatcher(store, droppable=DroppableStore(home / "d"), history=BoxScoreStore())
    cfg = replace(SHADOW, adds=replace(SHADOW.adds, claude_daily_cap=3))
    adviser = watcher._make_adviser(cfg)
    assert adviser._cap == 3 and adviser._counter == "claude_adds"
    assert watcher._nights == home / ".local/share/fantasy-lineups-agent/nights"


# --- the summary ---------------------------------------------------------------------------------


def ev(kind: str, hhmm: str, **payload) -> dict:
    h, m = map(int, hhmm.split(":"))
    at = datetime(2026, 11, 29, h, m, tzinfo=WARSAW).astimezone(UTC)
    return {"kind": kind, "at": at, "payload": {"fdate": FDATE.isoformat(), **payload}}


def test_summary_lines_list_adds_and_rejections_and_fold_repeated_skips():
    rejected = "no add, Claude's choice rejected: drop 1 is locked"
    events = [
        ev("adds_pass", "01:00", pages=16),
        ev("adds_decision", "01:00", league="1", league_name="League 1", reason="no add: x"),
        ev("adds_pass", "01:15", pages=2),
        ev("adds_decision", "01:15", league="1", league_name="League 1", reason="no add: x"),
        ev("adds_decision", "01:15", league="2", reason=rejected, problems=["drop 1 is locked"]),
        ev(
            "adds_decision",
            "01:30",
            league="2",
            add={"id": "5", "name": "A B"},
            drop=None,
            reason="starts tonight",
            outcome="shadow",
        ),
        {**ev("adds_pass", "01:45"), "payload": {"fdate": "2026-11-27"}},
    ]
    assert summary_lines(events, FDATE, WARSAW) == [
        f"01:15 2: {rejected}",
        "01:30 would add A B into an open spot in 2 — starts tonight",
        "League 1: no add: x (01:00, then 1 more passes)",
        "2 watch passes, 18 Yahoo pages",
    ]


def test_summary_lines_say_once_why_whole_passes_decided_nothing():
    refused = "adds mode 'live' refused: live arrives with #20"
    events = [
        ev("adds_pass", "00:00", result="refused", reason=refused),
        ev("adds_pass", "00:15", result="refused", reason=refused),
        ev("adds_pass", "00:30", result="browser_busy"),
        ev("adds_pass", "00:45", result="needs_login"),
        ev("adds_pass", "01:00", result="page_budget"),
        ev("adds_pass", "01:15", result="yielded"),
        ev("adds_pass", "01:30", result="yahoo: roto fetch failed: 500"),
        ev("adds_pass", "01:45", result="ok"),
    ]
    assert summary_lines(events, FDATE, WARSAW) == [
        f"watch pass: {refused} (00:00, then 1 more passes)",
        "watch pass: the roto browser was busy (00:30)",
        "watch pass: the roto account needs a Yahoo login (00:45)",
        "watch pass: the day's Yahoo page budget was spent (01:00)",
        "watch pass: stopped for a lineup check (01:15)",
        "watch pass: yahoo: roto fetch failed: 500 (01:30)",
        "8 watch passes, 0 Yahoo pages",  # a pass recorded before its pages were counted
    ]


def test_watch_passes_never_raise_a_notification(home):
    w = World(home)
    w.run()
    assert w.alerts == []


def test_the_lock_serialises_the_daemon_and_the_plugin(home):
    # A held lock (the plugin mid-change) makes the daemon's change wait, and both survive.
    path = home / "d.json"
    plugin, daemon = DroppableStore(path), DroppableStore(path)
    plugin.add(LID, "First", FDATE)
    done = threading.Event()
    with plugin._locked():
        t = threading.Thread(
            target=lambda: (daemon.mark_agent_added(LID, "Added", FDATE), done.set())
        )
        t.start()
        assert not done.wait(0.3)
        entries, next_id = plugin._load()
        plugin._save([*entries, replace(entries[0], id=next_id, player="Second")], next_id + 1)
    t.join(5)
    assert done.is_set()
    assert [e.player for e in plugin.all(FDATE)] == ["First", "Second", "Added"]


def test_slate_of_a_finished_night(home):
    out = World(home).run()
    assert out.slate == Slate(
        frozenset({"0022600300"}),
        datetime(2026, 11, 29, 1, 0, tzinfo=UTC),
        datetime(2026, 11, 29, 1, 0, tzinfo=UTC),
        NOW,
    )


def test_only_dates_and_times_are_written_as_text():
    with pytest.raises(TypeError, match="not JSON: object"):
        adds_runner._jsonable(object())


# --- a watch pass yields to a lineup check ---------------------------------------------------


def test_a_check_due_before_a_league_is_read_stops_the_pass_before_yahoo(home):
    w = World(home)
    result = w.run(must_yield=lambda: w.opener.opened > 0)  # due once the session is open
    assert result.result == "yielded" and result.decisions == ()
    assert result.unread == ((LID, adds_runner.YIELDED),)
    assert w.yahoo.log == [] and w.adviser.packets == []
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert status["result"] == "yielded"


def test_a_check_due_before_the_add_call_stops_the_pass_and_replays_the_same(home):
    w = World(home)
    result = w.run(must_yield=lambda: len(w.yahoo.log) == 2)  # due once the league is read
    assert result.result == "yielded" and result.decisions == ()
    assert result.unread == ((LID, adds_runner.YIELDED),)
    assert len(w.yahoo.log) == 2 and w.adviser.packets == []
    ((recorded, decided),) = replay(home / "nights", FDATE, (), Adviser())
    assert recorded.inputs.decide_first == 0 and decided == ()


class Hung(Transport):
    """NBA.com lists ``games`` final games whose box scores hang until their timeout, and
    every post source hangs as well; ``clock`` counts the seconds spent waiting."""

    def __init__(self, games: int) -> None:
        super().__init__()
        self.games, self.clock = games, 0.0

    def __call__(self, req: urllib.request.Request, timeout_s: float) -> bytes:
        url = req.full_url
        if url.endswith("todaysScoreboard_00.json"):
            self.requests.append(req)
            game = BOARD["scoreboard"]["games"][0]
            board = [
                {**game, "gameId": f"00226003{i:02d}", "gameStatus": 3} for i in range(self.games)
            ]
            return json.dumps({"scoreboard": {"games": board}}).encode()
        if "boxscore" in url or "bsky" in url:
            self.requests.append(req)
            self.clock += timeout_s
            raise urllib.error.URLError(TimeoutError("timed out"))
        return super().__call__(req, timeout_s)


class HungX:
    """An X source whose every call hangs: ``calls`` of ``timeout_s`` each."""

    def __init__(self, transport: Hung, calls: int = 5, timeout_s: float = 20) -> None:
        self.transport, self.calls, self.timeout_s = transport, calls, timeout_s

    def latest(self, since):
        self.transport.clock += self.calls * self.timeout_s
        return ()


def asked_at(clock: Hung, due=lambda: False):
    """A ``must_yield`` that notes the time of every ask."""
    asks: list[float] = []

    def must_yield() -> bool:
        asks.append(clock.clock)
        return due()

    return asks, must_yield


def test_hung_box_scores_never_hold_up_a_check_for_more_than_one_read(home):
    w = World(home)
    w.transport = Hung(15)  # late on a 15-game night every game is watched
    w.watcher = w.make()
    asks, must_yield = asked_at(w.transport)
    result = w.run(must_yield=must_yield)
    assert w.transport.clock >= 15 * 20  # each box score: its 10 s timeout and one retry
    marks = [*asks, w.transport.clock]
    assert asks[0] == 0  # before NBA.com's first read
    assert max(b - a for a, b in itertools.pairwise(marks)) <= 20
    assert result.result == "ok"


def test_hung_post_sources_never_hold_up_a_check_for_more_than_one_source(home):
    w = World(home)
    w.transport = hung = Hung(0)
    w.watcher = w.make(x_sources={"api": lambda adds, store, transport=None: HungX(hung)})
    asks, must_yield = asked_at(hung)
    w.run(must_yield=must_yield)
    assert hung.clock == 5 * 20 + 2 * 10  # X's five calls, then Bluesky's read and retry
    marks = [*asks, hung.clock]
    assert max(b - a for a, b in itertools.pairwise(marks)) <= 5 * 20  # one source's calls


def test_a_check_due_during_the_signals_stops_the_pass_there(home):
    w = World(home)
    w.transport = hung = Hung(15)
    w.watcher = w.make(x_sources={"api": lambda adds, store, transport=None: HungX(hung)})
    asks, must_yield = asked_at(hung, due=lambda: hung.clock >= 60)  # after three box scores
    result = w.run(must_yield=must_yield)
    assert result.result == "yielded" and result.slate is not None
    assert hung.clock == 60 and not any("bsky" in u for _, u in w.signal_log())
    assert w.opener.opened == 0 and result.unread == ()
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert status["result"] == "yielded"


def test_a_pass_that_yielded_reads_nothing_more_even_if_asked_again(home):
    w = World(home)
    asks: list[int] = []
    # Due at the ask before the box score only; a later ask would say no.
    result = w.run(must_yield=lambda: asks.append(1) or len(asks) == 2)
    assert result.result == "yielded" and len(asks) == 2
    assert [u for _, u in w.signal_log()] == [SCOREBOARD]  # no box score, no post source


def test_a_check_due_before_a_post_source_stops_the_pass_before_it(home):
    w = World(home)
    w.transport = hung = Hung(0)
    w.watcher = w.make(x_sources={"api": lambda adds, store, transport=None: HungX(hung)})
    asks, must_yield = asked_at(hung, due=lambda: hung.clock > 0)  # due once X has hung
    result = w.run(must_yield=must_yield)
    assert result.result == "yielded" and hung.clock == 100
    assert not any("bsky" in u for _, u in w.signal_log()) and w.opener.opened == 0


def test_a_check_due_before_the_scoreboard_stops_the_pass_before_any_read(home):
    w = World(home)
    result = w.run(must_yield=lambda: True)
    assert result.result == "yielded" and result.slate is None
    assert w.signal_log() == [] and w.opener.opened == 0


def test_a_check_due_before_the_yahoo_session_starts_stops_the_pass_before_it(home):
    w = World(home)
    asks: list[int] = []
    # Asked before the scoreboard, the one watched box score and each of the three post
    # sources; the sixth ask is before the session.
    result = w.run(must_yield=lambda: asks.append(1) or len(asks) >= 6)
    assert result.result == "yielded" and result.events  # Yahoo was needed
    assert any("bsky" in u for _, u in w.signal_log())  # the signals were all read
    assert w.opener.opened == 0 and result.unread == ()
    passes = w.store.events(NOW - timedelta(days=1), ["adds_pass"])
    assert [e["payload"]["result"] for e in passes] == ["yielded"]


def test_a_backfill_stopped_for_a_check_goes_on_with_the_next_pass(home):
    schedule = (FIX / "nba" / "schedule_orl_2026-27.json").read_bytes()
    boxes = json.loads((FIX / "nba" / "boxscores_orl_2026-27.json").read_text())
    by_id = {b["game"]["gameId"]: b for b in boxes}

    class Season(Transport):
        def __call__(self, req, timeout_s):
            url = req.full_url
            if "scheduleLeagueV2" in url:
                self.requests.append(req)
                return schedule
            for game_id, box in by_id.items():
                if url.endswith(f"boxscore_{game_id}.json"):
                    self.requests.append(req)
                    return json.dumps(box).encode()
            return super().__call__(req, timeout_s)

    w = World(home)
    w.transport = Season()
    w.watcher = w.make()
    asks: list[int] = []
    first = w.run(backfill=True, must_yield=lambda: asks.append(1) or len(asks) > 1)
    done = json.loads(w.store.value("adds:backfill"))
    assert (done["fetched"], done["stopped"]) == (1, True) and done["remaining"] > 0
    assert first.backfill_left and first.result == "yielded"

    second = w.run(backfill=True)
    done = json.loads(w.store.value("adds:backfill"))
    assert (done["remaining"], done["stopped"]) == (0, False)
    assert not second.backfill_left and second.result == "ok"
    assert len(w.history.game_ids()) == len(boxes)


class Rebuilds:
    """Counts the map rebuilds a watcher starts, and runs them unless told to fail."""

    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def __call__(self, history, gains_map, at):
        self.calls += 1
        if self.fail:
            raise ZeroDivisionError("a bug in the map")
        return rebuild(history, gains_map, at)


def backfills(monkeypatch, *results) -> None:
    it = iter(results)
    monkeypatch.setattr(adds_runner, "backfill", lambda *a, **kw: next(it))


def test_the_who_gains_map_is_rebuilt_after_a_backfill_that_added_finals(home, monkeypatch):
    w = World(home)
    for games in orlando_seasons():
        for box in games:
            w.history.add(box)
    rebuilds = Rebuilds()
    monkeypatch.setattr(adds_runner, "rebuild", rebuilds)
    past = PastSeasonResult("25", held=10, fetched=4)
    backfills(
        monkeypatch,
        adds_runner.BackfillResult(2, 0, None),  # new finals
        adds_runner.BackfillResult(0, 0, None),  # none: the map stands
        adds_runner.BackfillResult(0, 0, None, past=past),  # last season's
    )
    w.run(backfill=True)
    assert rebuilds.calls == 1
    (row,) = GainsMap(w.history.path).find("Wendell Carter Jr.")
    assert row.computed_at == NOW
    w.run(backfill=True)
    assert rebuilds.calls == 1
    w.run(backfill=True)
    assert rebuilds.calls == 2
    w.run()  # not a day pass: no backfill, no rebuild
    assert rebuilds.calls == 2


def test_an_empty_map_is_built_with_the_next_day_pass(home, monkeypatch):
    w = World(home)
    rebuilds = Rebuilds()
    monkeypatch.setattr(adds_runner, "rebuild", rebuilds)
    backfills(monkeypatch, *[adds_runner.BackfillResult(0, 0, None)] * 3)
    w.run(backfill=True)  # an empty store gives an empty map, so it is tried again
    assert rebuilds.calls == 1
    for games in orlando_seasons():
        for box in games:
            w.history.add(box)
    w.run(backfill=True)
    w.run(backfill=True)
    assert rebuilds.calls == 2
    assert not GainsMap(w.history.path).empty()


def test_a_backfill_stopped_for_a_check_rebuilds_the_map_once_it_finishes(home, monkeypatch):
    w = World(home)
    rebuilds = Rebuilds()
    monkeypatch.setattr(adds_runner, "rebuild", rebuilds)
    GainsMap(w.history.path).replace([], {"ORL": {1: "Someone"}}, NOW)
    monkeypatch.setattr(GainsMap, "empty", lambda self: False)
    backfills(
        monkeypatch,
        adds_runner.BackfillResult(3, 5, None, stopped=True),
        adds_runner.BackfillResult(0, 0, None),
    )
    assert w.run(backfill=True).backfill_left
    assert rebuilds.calls == 0
    w.run(backfill=True)  # finished: the finals of the stopped run are learned now
    assert rebuilds.calls == 1


def test_a_rebuild_that_fails_keeps_the_old_map_and_is_tried_again(home, monkeypatch, caplog):
    w = World(home)
    for games in orlando_seasons():
        for box in games:
            w.history.add(box)
    rebuild(w.history, GainsMap(w.history.path), NOW - timedelta(days=1))
    rebuilds = Rebuilds(fail=True)
    monkeypatch.setattr(adds_runner, "rebuild", rebuilds)
    backfills(
        monkeypatch, adds_runner.BackfillResult(1, 0, None), adds_runner.BackfillResult(0, 0, None)
    )
    result = w.run(backfill=True)
    assert result.result == "ok"
    assert "who-gains map: rebuild failed (a bug in the map)" in caplog.text
    (row,) = GainsMap(w.history.path).find("Wendell Carter Jr.")
    assert row.computed_at == NOW - timedelta(days=1)
    rebuilds.fail = False
    w.run(backfill=True)
    assert rebuilds.calls == 2
    assert GainsMap(w.history.path).find("Wendell Carter Jr.")[0].computed_at == NOW


def test_a_backfill_resumed_across_passes_keeps_to_one_cap(home, monkeypatch):
    w = World(home)
    caps: list[int] = []
    results = iter(
        [
            adds_runner.BackfillResult(30, 70, "x", failed=("a", "b"), stopped=True),
            adds_runner.BackfillResult(20, 50, None, stopped=True),
            adds_runner.BackfillResult(48, 2, None),
            adds_runner.BackfillResult(2, 0, None),
        ]
    )

    def fake_backfill(live, store, **kw):
        caps.append(kw["max_games"])
        return next(results)

    monkeypatch.setattr(adds_runner, "backfill", fake_backfill)
    left = [w.run(backfill=True).backfill_left for _ in range(4)]
    assert left == [True, True, False, False]
    cap = adds_runner.BACKFILL_MAX_GAMES
    assert caps == [cap, cap - 32, cap - 52, cap]  # a new day pass gets the whole cap again


def test_last_seasons_cap_is_kept_across_the_passes_of_one_day_pass(home, monkeypatch):
    w = World(home)
    caps: list[int] = []

    def past(fetched: int, failed=(), stopped=False):
        return PastSeasonResult("25", 0, fetched, None, failed, stopped)

    results = iter(
        [
            adds_runner.BackfillResult(5, 0, None, stopped=True, past=past(150, ("a",), True)),
            adds_runner.BackfillResult(0, 0, None, stopped=True),  # stopped in this season's
            adds_runner.BackfillResult(0, 0, None, past=past(249)),
            adds_runner.BackfillResult(0, 0, None, past=past(400)),
        ]
    )

    def fake_backfill(live, store, **kw):
        caps.append(kw["past_max_games"])
        return next(results)

    monkeypatch.setattr(adds_runner, "backfill", fake_backfill)
    left = [w.run(backfill=True).backfill_left for _ in range(4)]
    assert left == [True, True, False, False]
    cap = adds_runner.PAST_SEASON_MAX_GAMES
    assert caps == [cap, cap - 151, cap - 151, cap]


def test_the_backfill_stops_when_a_check_falls_due(home, monkeypatch):
    w = World(home)
    seen = {}

    def fake_backfill(live, store, **kw):
        seen.update(kw)
        return adds_runner.BackfillResult(fetched=0, remaining=0, error=None)

    monkeypatch.setattr(adds_runner, "backfill", fake_backfill)

    def due() -> bool:
        return False

    w.run(backfill=True, must_yield=due)
    assert seen["stop"] is due


# --- a replay decides with the night's own history -------------------------------------------


def earlier(game_id: str, days: int, raw: dict = BOX):
    box = parse_boxscore(raw)
    return replace(box, game=replace(box.game, game_id=game_id, tip=box.game.tip - timedelta(days)))


def test_a_replay_uses_only_the_earlier_games_the_pass_had(home, monkeypatch, caplog):
    w = World(home)
    w.history.add(earlier("0022600100", 7))
    w.run()
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.history_ids == ("0022600100",)
    assert [g.game_id for g in recorded.inputs.scoreboard] == ["0022600300"]

    w.history.add(earlier("0022600101", 6))  # a later backfill
    seen = []
    decide = adds_runner.decide_pass

    def spy(inputs, history, adviser, **kw):
        seen.append([b.game.game_id for b in history])
        return decide(inputs, history, adviser, **kw)

    monkeypatch.setattr(adds_runner, "decide_pass", spy)
    replay(home / "nights", FDATE, w.history.season())
    assert seen == [["0022600100"]]
    with caplog.at_level("WARNING", logger="lineups_agent.adds_runner"):
        replay(home / "nights", FDATE, ())
    assert "1 of the pass's 1 earlier games are gone from the history" in caplog.text


def test_the_request_log_holds_yahoo_as_the_session_sent_or_blocked_it(home):
    block = ("POST", "https://basketball.fantasysports.yahoo.com/nba/2902/x", "blocked: denied")
    yahoo = Yahoo(blocks=[block])
    result = World(home).run(yahoo=yahoo)
    yahoo_log = [r for r in result.requests if "yahoo.com" in r[1]]
    assert yahoo_log == [
        ("GET", urls.team(LID, "5", FDATE), "sent"),
        block,
        ("GET", urls.free_agents(LID), "sent"),
        block,
    ]
    folder = home / "nights" / FDATE.isoformat() / "043000"
    assert [tuple(r) for r in json.loads((folder / "requests.json").read_text())] == list(
        result.requests
    )
    status = json.loads(World(home).store.value(adds_runner.LAST_PASS))
    assert status["posts_sent"] == 0  # a blocked POST was never sent


def test_a_session_that_fails_mid_pass_still_logs_what_it_sent(home):
    yahoo = Yahoo()
    del yahoo.pages[urls.free_agents(LID)]  # 404: the pass ends with no league read
    result = World(home).run(yahoo=yahoo)
    assert [u for _, u, _ in result.requests if "yahoo.com" in u] == [
        urls.team(LID, "5", FDATE),
        urls.free_agents(LID),
    ]


# --- live: the save (#20) ----------------------------------------------------------------------

LIVE = replace(SHADOW, adds=replace(SHADOW.adds, mode="live"))
ADD_PAGE = urls.add_player(LID, KUZMA)
ADD_POST = f"{urls.BASE}/nba/{LID}/5/addplayer"
KEPT = AddDropResult(True, 1, None, ())


class LiveYahoo(Yahoo):
    """The roto session in adds mode live: the save as ``submit_add_drop`` makes it, its
    requests logged as the session's own hook would (the add page, the POST, the re-read)."""

    def __init__(self, result=KEPT, error: Exception | None = None, **kw) -> None:
        super().__init__(**kw)
        self.result, self.error = result, error
        self.registered: AddDrop | None = None

    def expect_add_drop(self, league, add_id, drop_id):
        self.log.append(("EXPECT", f"{league} {add_id} {drop_id}"))
        self.registered = AddDrop(league, add_id, drop_id)

    def submit_add_drop(self, league, team, verify_date, *, alert):
        self.log.append(("SUBMIT", f"{league}/{team} {verify_date}"))
        assert self.registered is not None and self.registered.league == league
        self.registered = None
        if self.error is not None and not isinstance(self.error, AddDropUnconfirmed):
            raise self.error  # before any POST
        self.sent.append(("GET", ADD_PAGE, "sent"))
        self.sent.append(("POST", ADD_POST, "sent"))
        self.sent.append(("GET", urls.team(league, team, verify_date), "sent"))
        if isinstance(self.error, AddDropUnconfirmed):
            alert(f"roster:{league}", "Add/drop not confirmed", "check")
            raise self.error
        if self.result.saved:
            alert(f"roster:{league}:{KUZMA}", "Roster changed", "League: add Kuzma")
        elif self.result.posts:
            alert(f"roster:{league}", "Add/drop not saved", self.result.problem)
        return self.result


def live_world(tmp: Path, **kw) -> World:
    w = World(tmp, **kw)
    w.watcher = w.make(writer=LiveWriter(w.store, w.droppable, lambda *a: w.alerts.append(a)))
    return w


def test_a_live_pass_saves_the_validated_add_and_counts_lists_and_names_it(home):
    w = live_world(home, posts=(post(30),))
    yahoo = LiveYahoo()
    result = w.run(yahoo, cfg=LIVE)

    (d,) = result.decisions
    assert (d.outcome, d.sent, d.saved) == ("saved", True, True)
    assert result.added == (LID,)  # the daemon runs this league's lineup pass next
    # ...whose roto floor lets him fill an open slot today (#133), and only today.
    assert agent_added(w.store, LEAGUE, FDATE, NOW) == {KUZMA}
    assert agent_added(w.store, LEAGUE, FDATE + timedelta(days=1), NOW) == frozenset()
    # Registered with the validated pair, saved on the own team for the day it shows.
    assert yahoo.log[-2:] == [
        ("EXPECT", f"{LID} {KUZMA} {NESMITH}"),
        ("SUBMIT", f"{LID}/5 {FDATE}"),
    ]
    assert w.store.count(f"adds:{LID}", FDATE) == 1
    listed = [e for e in w.droppable.droppable(LID, FDATE) if e.player == "Kyle Kuzma"]
    assert [e.added_by for e in listed] == ["agent"]
    assert [a[0] for a in w.alerts] == [f"roster:{LID}:{KUZMA}"]

    # The night's recording: the POST as sent, and what it did.
    (night,) = list((home / "nights" / FDATE.isoformat()).iterdir())
    requests = json.loads((night / "requests.json").read_text())
    assert ["POST", ADD_POST, "sent"] in requests
    assert [r for r in requests if r[0] != "GET"] == [["POST", ADD_POST, "sent"]]
    (recorded,) = json.loads((night / "result.json").read_text())["decisions"]
    assert (recorded["outcome"], recorded["sent"], recorded["saved"]) == ("saved", True, True)
    assert (recorded["add"]["name"], recorded["drop"]["name"]) == ("Kyle Kuzma", "Aaron Nesmith")

    # The morning summary: what was added and dropped, and why.
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    assert lines[0].startswith("04:30 added Kyle Kuzma for Aaron Nesmith in League 7 — ")
    assert "Turner is out; Kuzma starts" in lines[0] and lines[0].endswith(" (saved)")
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert (status["mode"], status["posts_sent"], status["saved"]) == ("live", 1, 1)


@pytest.mark.parametrize(
    ("yahoo", "outcome", "sent"),
    [
        (
            LiveYahoo(AddDropResult(False, 2, "Yahoo did not keep the add/drop", ())),
            "not saved: Yahoo did not keep the add/drop",
            True,
        ),
        (
            LiveYahoo(error=AddDropUnconfirmed(LID, AddDrop(LID, KUZMA, NESMITH), 1, "timeout")),
            "unconfirmed: timeout; Yahoo may have kept it: check the team page",
            True,
        ),
        (
            LiveYahoo(AddDropResult(False, 0, "Yahoo won't let Aaron Nesmith be dropped", ())),
            "not sent: Yahoo won't let Aaron Nesmith be dropped",
            False,
        ),
        (
            LiveYahoo(error=FetchFailed("roto", 503)),
            "not sent: roto fetch failed: 503",
            False,
        ),
    ],
    ids=["rejected", "unconfirmed", "refused-on-the-add-page", "failed-before-the-post"],
)
def test_a_live_save_that_did_not_hold_says_why_and_counts_only_if_it_left(
    home, yahoo, outcome, sent
):
    w = live_world(home)
    result = w.run(yahoo, cfg=LIVE)
    (d,) = result.decisions
    assert (d.outcome, d.sent, d.saved) == (outcome, sent, False)
    assert result.added == ()
    assert agent_added(w.store, LEAGUE, FDATE, NOW) == frozenset()  # the floor stands
    assert w.store.count(f"adds:{LID}", FDATE) == int(sent)
    assert not [e for e in w.droppable.droppable(LID, FDATE) if e.player == "Kyle Kuzma"]
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    # One that left but could not be checked may be on Yahoo: the summary says so.
    verb = "may have added" if outcome.startswith("unconfirmed") else "did not add"
    assert lines[0].startswith(f"04:30 {verb} Kyle Kuzma for Aaron Nesmith in League 7")
    assert lines[0].endswith(f" ({outcome})")
    # A save that left counts for the rest of the day, its player and drop off the table;
    # one that never left is decided again.
    again = w.run(LiveYahoo(), cfg=LIVE, now=NOW + timedelta(minutes=15))
    assert (again.decisions[0].decision.add is None) is sent
    assert again.added == (() if sent else (LID,))


def test_the_live_cap_counts_the_saves_of_the_day_and_adds_once(home):
    one = replace(LIVE, adds=replace(LIVE.adds, adds_per_league_day=1))
    w = live_world(home)
    assert w.run(LiveYahoo(), cfg=one).added == (LID,)
    later = w.run(LiveYahoo(), cfg=one, now=NOW + timedelta(minutes=15))
    assert later.decisions[0].decision.reason.startswith("no add: 1 adds in this league today")
    assert ("SUBMIT", f"{LID}/5 {FDATE}") not in w.yahoo.log
    # A supervised adds-once save counts too, by the same counter.
    w2 = live_world(home / "b")
    w2.store.bump(f"adds:{LID}", FDATE)
    first = w2.run(LiveYahoo(), cfg=one)
    assert first.decisions[0].decision.reason.startswith("no add: 1 adds in this league today")


def test_the_night_cap_counts_saves_in_every_roto_league(home):
    night = replace(LIVE, adds=replace(LIVE.adds, adds_per_night=1))
    other = replace(LEAGUE, league_id="9001", team_id="3")
    w = live_world(home)
    w.store.bump("adds:9001", FDATE)
    yahoo = LiveYahoo()
    result = w.run(yahoo, cfg=night, opener=Opener(yahoo, leagues=(LEAGUE, other)))
    (d,) = [x for x in result.decisions if x.league.league_id == LID]
    assert d.decision.reason.startswith("no add: 1 adds tonight, cap 1")
    assert not any(m == "SUBMIT" for m, _ in yahoo.log)


def test_a_save_that_left_counts_once_even_if_the_counter_failed(home):
    w = live_world(home)
    w.run(LiveYahoo(), cfg=LIVE)
    w.store.bump(f"adds:{LID}", FDATE, by=-1)  # as if the writer's bump had failed
    later = w.run(
        LiveYahoo(),
        cfg=replace(LIVE, adds=replace(LIVE.adds, adds_per_league_day=1)),
        now=NOW + timedelta(minutes=15),
    )
    assert later.decisions[0].decision.reason.startswith("no add: 1 adds in this league today")
    (_, second) = load_night(home / "nights", FDATE)
    assert second.inputs.leagues[0].adds_today == 1 and second.inputs.adds_tonight == 1


def test_a_lineup_check_due_before_the_save_comes_first(home):
    w = live_world(home)
    yahoo = LiveYahoo()
    # Due once Claude has answered: after the decision, before the save.
    result = w.run(yahoo, cfg=LIVE, must_yield=lambda: bool(w.adviser.packets))
    (d,) = result.decisions
    assert (d.outcome, d.sent) == (adds_runner.NOT_SENT_YIELDED, False)
    assert result.result == adds_runner.YIELDED_RESULT and result.added == ()
    assert not any(m in ("EXPECT", "SUBMIT") for m, _ in yahoo.log)
    assert w.store.count(f"adds:{LID}", FDATE) == 0
    # The next pass, once the check ran, decides again and saves.
    again = w.run(LiveYahoo(), cfg=LIVE, now=NOW + timedelta(minutes=1))
    assert again.added == (LID,)


def test_a_weekly_league_is_never_saved(home):
    weekly = replace(LEAGUE, deadline="weekly")
    w = live_world(home)
    yahoo = LiveYahoo()
    result = w.run(yahoo, cfg=LIVE, opener=Opener(yahoo, leagues=(weekly,)))
    (d,) = result.decisions
    assert (d.outcome, d.sent) == ("not sent: the league changes rosters weekly", False)
    assert not any(m == "SUBMIT" for m, _ in yahoo.log)


def test_a_kept_add_in_a_tomorrow_league_stays_listed_through_todays_read(home):
    # Roster changes take effect tomorrow: today's team page, read again by the next pass,
    # can't show the added player yet, so it must not retire him (#135).
    tomorrow = replace(LEAGUE, deadline="tomorrow")
    w = live_world(home)
    yahoo = LiveYahoo()
    first = w.run(yahoo, cfg=LIVE, opener=Opener(yahoo, leagues=(tomorrow,)))
    assert first.decisions[0].outcome == "saved"
    assert ("SUBMIT", f"{LID}/5 {FDATE + timedelta(days=1)}") in yahoo.log
    (listed,) = [e for e in w.droppable.all(FDATE) if e.player == "Kyle Kuzma"]
    assert (listed.added_by, listed.shows_from) == ("agent", FDATE + timedelta(days=1))
    # The rank floor lets him start on the day he shows, not today (#140).
    assert agent_added(w.store, tomorrow, FDATE, NOW) == frozenset()
    assert agent_added(w.store, tomorrow, FDATE + timedelta(days=1), NOW) == {KUZMA}
    again = LiveYahoo()
    w.run(again, cfg=LIVE, opener=Opener(again, leagues=(tomorrow,)), now=NOW + timedelta(hours=1))
    assert ("GET", urls.team(LID, "5", FDATE)) in again.log  # today's page, without him
    assert [e.player for e in w.droppable.all(FDATE) if e.player == "Kyle Kuzma"] == ["Kyle Kuzma"]
    last = load_night(home / "nights", FDATE)[-1]  # the recording keeps the day he shows
    (recorded,) = [e for e in last.inputs.droppable if e.player == "Kyle Kuzma"]
    assert recorded.shows_from == FDATE + timedelta(days=1)


def test_a_kept_save_stands_when_the_droppable_list_or_the_counter_fails(home, monkeypatch):
    w = live_world(home)

    def broken(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(w.droppable, "mark_agent_added", broken)
    monkeypatch.setattr(w.store, "bump", broken)
    result = w.run(LiveYahoo(), cfg=LIVE)
    assert (result.decisions[0].outcome, result.added) == ("saved", (LID,))


def test_the_writer_saves_nothing_without_an_add(home):
    w = live_world(home)
    writer = LiveWriter(w.store, w.droppable, lambda *a: None)
    nothing = adds_runner._none(LID, "no add")
    assert writer(LiveYahoo(), LEAGUE, nothing, NOW, FDATE) == Written("not sent: nothing to add")


def test_shadow_never_reaches_the_writer_even_with_one(home):
    w = live_world(home)
    yahoo = LiveYahoo()
    result = w.run(yahoo, cfg=SHADOW)
    assert result.decisions[0].outcome == "shadow" and result.added == ()
    assert not any(m in ("EXPECT", "SUBMIT") for m, _ in yahoo.log)


@pytest.mark.parametrize(
    ("outcome", "sent", "saved", "verb"),
    [
        ("shadow", False, False, "would add"),
        ("saved", True, True, "added"),
        ("not saved: Yahoo did not keep the add/drop", True, False, "did not add"),
        ("not sent: yielded to a lineup check", False, False, "did not add"),
        (
            "unconfirmed: timeout; Yahoo may have kept it: check the team page",
            True,
            False,
            "may have added",
        ),
    ],
)
def test_the_summary_says_what_each_live_save_did(outcome, sent, saved, verb):
    """Verifier V12 (PR #36 pass 3): a save that left but could not be checked is never
    "did not add": Yahoo may have kept it, and the line says to check the team page."""
    d = {
        "league": LID,
        "league_name": "League 7",
        "add": {"id": KUZMA, "name": "Kyle Kuzma"},
        "drop": {"id": NESMITH, "name": "Aaron Nesmith"},
        "reason": "Turner is out",
        "outcome": outcome,
        "sent": sent,
        "saved": saved,
    }
    line = decision_line("02:15", d)
    assert line.startswith(f"02:15 {verb} Kyle Kuzma for Aaron Nesmith in League 7 — ")
    assert line.endswith(")" if outcome != "shadow" else "Turner is out")


# --- an add already made for an event tonight (#46) -----------------------------------------

TURNER_OUT = "starter_out:1626167:0022600300"
ROBINSON = "6047"
# Two of Turner's backups as free agents: the box score's AJ Green and Caris LeVert renamed to
# two centres of the recorded free-agent page, who are moved to the Bucks there.
BACKUPS_BOX = json.loads(
    json.dumps(BOX).replace("AJ Green", "Mitchell Robinson").replace("Caris LeVert", "Noah Clowney")
)
ADD_ROBINSON = AddAnswer(
    LID, ROBINSON, NESMITH, 5, "medium", "Turner is out; Robinson starts", **SOURCED
)
NOBODY = AddAnswer(LID, None, None, 1, "low", "one backup for Turner is enough")


def backups(yahoo: Yahoo) -> Yahoo:
    url = urls.free_agents(LID)
    page = yahoo.pages[url].replace("BOS - C<", "MIL - C<").replace("BKN - PF,C<", "MIL - PF,C<")
    yahoo.pages[url] = page
    return yahoo


def backups_world(tmp: Path, live: bool = False) -> World:
    """Turner out with two free-agent backups: the first pass adds one, the second is asked
    about the other."""
    w = (live_world if live else World)(tmp, adviser=Adviser(ADD_ROBINSON, NOBODY))
    w.transport.box = BACKUPS_BOX
    w.droppable.add(LID, "Reed Sheppard", FDATE)  # a second drop for the second pass
    return w


def turner_in(packet: dict) -> dict:
    return next(e for e in packet["events"] if e["key"] == TURNER_OUT)


def test_after_an_add_for_an_event_the_next_pass_names_it_there_even_after_a_restart(home):
    w = backups_world(home)
    (d,) = w.run(backups(Yahoo())).decisions
    assert (d.decision.add.yahoo_id, d.decision.events) == (ROBINSON, (TURNER_OUT,))
    assert "added_tonight" not in turner_in(w.adviser.packets[0])
    # Stored with the decision, in state and in the night's recording.
    (logged,) = w.store.events(NOW - timedelta(days=1), [adds_runner.DECISION])
    assert logged["payload"]["event_keys"] == [TURNER_OUT]
    first = home / "nights" / FDATE.isoformat() / "043000"
    assert json.loads((first / "result.json").read_text())["decisions"][0]["event_keys"] == [
        TURNER_OUT
    ]

    # The daemon restarts: a new store on the same file and a new watcher, nothing in memory.
    w.store.close()
    w.store = StateStore(home / "state.sqlite3")
    w.watcher = w.make()
    later = w.run(backups(Yahoo()), now=NOW + timedelta(minutes=15))

    packet = w.adviser.packets[1]
    assert [c["name"] for c in packet["candidates"]] == ["Noah Clowney", "Kyle Kuzma"]
    assert turner_in(packet)["added_tonight"] == ["Mitchell Robinson"]
    breakout = next(e for e in packet["events"] if e["kind"] == "breakout")
    assert "added_tonight" not in breakout  # only next to the event the add acted on
    assert LID not in json.dumps(packet) and LEAGUE.name not in json.dumps(packet)
    assert later.decisions[0].decision.reason == "no add: one backup for Turner is enough"
    (_, second) = load_night(home / "nights", FDATE)
    assert second.inputs.leagues[0].added_for == ((TURNER_OUT, "Mitchell Robinson"),)


def test_a_replay_hands_claude_the_adds_made_for_an_event_as_the_night_did(home):
    w = backups_world(home)
    w.run(backups(Yahoo()))
    w.run(backups(Yahoo()), now=NOW + timedelta(minutes=15))
    claude = Adviser(ADD_ROBINSON, NOBODY)
    passes = replay(home / "nights", FDATE, (), claude)
    assert claude.packets == w.adviser.packets  # the same packets, the add named in the second
    assert turner_in(claude.packets[1])["added_tonight"] == ["Mitchell Robinson"]
    recorded = replay(home / "nights", FDATE, ())  # with the answers Claude gave that night
    for lines in (replay_lines(passes), replay_lines(recorded)):
        assert [line.endswith("[same as the night]") for line in lines] == [True, True]


@pytest.mark.parametrize(
    ("yahoo", "named"),
    [
        (LiveYahoo(), ["Mitchell Robinson"]),
        (
            LiveYahoo(error=AddDropUnconfirmed(LID, AddDrop(LID, ROBINSON, NESMITH), 1, "timeout")),
            ["Mitchell Robinson"],
        ),
        (LiveYahoo(AddDropResult(False, 2, "Yahoo did not keep the add/drop", ())), None),
    ],
    ids=["saved", "unconfirmed", "rejected"],
)
def test_a_live_add_is_named_for_its_event_unless_yahoo_refused_it(home, yahoo, named):
    w = backups_world(home, live=True)
    (d,) = w.run(backups(yahoo), cfg=LIVE).decisions
    assert d.sent and d.decision.events == (TURNER_OUT,)
    w.run(backups(LiveYahoo()), cfg=LIVE, now=NOW + timedelta(minutes=15))
    assert turner_in(w.adviser.packets[1]).get("added_tonight") == named


def test_an_add_in_another_league_is_never_named_in_this_leagues_packet(home):
    w = backups_world(home)
    # Another roto league added a backup for the same event earlier tonight.
    w.store.log(
        adds_runner.DECISION,
        {
            "fdate": FDATE.isoformat(),
            "league": "9001",
            "add": {"id": "1", "name": "Their Add"},
            "event_keys": [TURNER_OUT],
            "outcome": "shadow",
        },
        NOW - timedelta(minutes=30),
    )
    w.run(backups(Yahoo()))
    assert "added_tonight" not in turner_in(w.adviser.packets[0])
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.leagues[0].added_for == ()
    # After this pass, each league holds only its own add.
    taken = w.watcher._taken(NOW, FDATE, [LID, "9001"])
    assert taken[LID].added_for == [(TURNER_OUT, "Mitchell Robinson")]
    assert taken["9001"].added_for == [(TURNER_OUT, "Their Add")]


def test_a_decision_claude_was_asked_for_logs_what_it_decided_on(home):
    w = backups_world(home)
    (d,) = w.run(backups(Yahoo())).decisions
    (sent,) = w.adviser.packets
    (logged,) = w.store.events(NOW - timedelta(days=1), [adds_runner.DECISION])
    inputs = logged["payload"]["inputs"]
    assert set(inputs) == {"events", "candidates", "droppable", "open_spot", "posts"}
    assert inputs == json.loads(json.dumps({k: sent[k] for k in inputs}))  # as sent
    chosen = next(c for c in inputs["candidates"] if c["id"] == ROBINSON)
    assert TURNER_OUT in chosen["events"] and "rank_last14" in chosen
    assert {"name", "slot", "status", "game", "rank_current"} <= set(inputs["droppable"][0])


def test_a_decision_claude_was_not_asked_for_logs_no_inputs(home):
    assert adds_runner._inputs(None) is None


def test_a_decision_records_the_tool_logs_first_urls_and_every_cited_one_past_them(home):
    seen = tuple(
        WebRead("search", f"https://news.example.com/{i}", f"title {i}") for i in range(75)
    )
    cited = Source("web", seen[-1].url + "/", "Turner is out")  # normalized as checked
    unseen = Source("web", "https://made.example/up", "invented")
    said = replace(ANSWER, sources=(cited, unseen), web=seen)
    w = World(home, adviser=Adviser(said))
    (d,) = w.run().decisions
    assert d.decision.add is not None and d.decision.sources[0].verified
    (logged,) = w.store.events(NOW - timedelta(days=1), [adds_runner.DECISION])
    kept = [x["url"] for x in logged["payload"]["web"]]
    assert kept == [x.url for x in seen[: adds_runner.WEB_KEPT]] + [seen[-1].url]
    # The answer keeps the whole log, so a replay checks the citation the same way.
    (_, (again,)) = replay(home / "nights", FDATE, ())[0]
    assert again.decision.sources == d.decision.sources
    # On the card: the cited page past the cap, as a verified source with its link.
    status = {
        "mode": "shadow",
        "adds_mode": "shadow",
        "alerts": [],
        "daemon": {"state": "running", "heartbeat_age_s": 1},
        "logins": {"h2h": None, "roto": None},
        "claude": {"used_today": 1, "cap": 20},
        "adds": {"last_watch_pass": None, "pages": {"cap": 600}},
    }
    snap = dashboard.snapshot(w.store, status, NOW, WARSAW, on_ac=lambda: True)
    (card,) = dashboard.build(snap).cards
    first = card.sources[0]
    assert (first.url, first.verified, first.by) == (cited.ref, True, "news.example.com")


def test_a_decision_records_its_checked_sources_drop_reason_and_tool_log(home):
    invented = Source("web", "https://news.example.com/never-read", "out a month")
    said = replace(ANSWER, sources=(*ANSWER.sources, invented), drop_reason="weakest")
    w = World(home, adviser=Adviser(said))
    (d,) = w.run().decisions
    (logged,) = w.store.events(NOW - timedelta(days=1), [adds_runner.DECISION])
    folder = home / "nights" / FDATE.isoformat() / "043000"
    (recorded,) = json.loads((folder / "result.json").read_text())["decisions"]
    for p in (logged["payload"], recorded):
        assert p["sources"] == [
            {"kind": "web", "ref": NEWS, "says": "Turner is out", "verified": True},
            {**vars(invented), "verified": False},
        ]
        assert p["drop_reason"] == "weakest"
        assert p["web"] == [{"kind": "fetch", "url": NEWS, "title": ""}]
    # The answer, sources and tool log included, replays to the same checked sources.
    (_, (again,)) = replay(home / "nights", FDATE, ())[0]
    assert again.decision.sources == d.decision.sources and again.decision.add is not None


def test_a_decision_without_an_answer_records_no_sources(home):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s")))
    w.run()
    (logged,) = w.store.events(NOW - timedelta(days=1), [adds_runner.DECISION])
    p = logged["payload"]
    assert (p["sources"], p["drop_reason"], p["web"]) == ([], None, [])


def test_an_answer_kept_before_sources_were_reads_back_with_none():
    raw = {"add_id": KUZMA, "drop_id": NESMITH, "horizon_days": 7}
    old = adds_runner._answer_from(LID, {**raw, "confidence": "medium", "reason": "r"})
    assert (old.sources, old.web, old.drop_reason) == ((), (), None)


def test_a_recording_or_a_decision_from_before_event_keys_still_reads(home):
    w = backups_world(home)
    # An add logged by the previous version this same night: no event keys.
    w.store.log(
        adds_runner.DECISION,
        {"fdate": FDATE.isoformat(), "league": LID, "add": {"id": "1", "name": "Old Add"}},
        NOW - timedelta(minutes=30),
    )
    w.run(backups(Yahoo()))
    assert "added_tonight" not in turner_in(w.adviser.packets[0])
    folder = home / "nights" / FDATE.isoformat() / "043000"
    raw = json.loads(gzip.decompress((folder / "inputs.json.gz").read_bytes()))
    del raw["leagues"][0]["added_for"]
    (folder / "inputs.json.gz").write_bytes(gzip.compress(json.dumps(raw).encode()))
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.leagues[0].added_for == ()


def test_every_add_made_for_one_event_tonight_is_named_on_it_in_order():
    breakout = "breakout:1642276:0022600300"  # Kuzma's, the event the recorded pages offer
    inputs = PassInputs(
        at=NOW,
        fdate=FDATE,
        games=(parse_boxscore(BOX),),
        posts=(),
        droppable=(Droppable(1, LID, "Aaron Nesmith", "owner", None),),
        leagues=(
            LeagueRead(
                LEAGUE,
                (ROTO / "live" / "team_2902.html").read_text(),
                (ROTO / "adds" / "players_2902.html").read_text(),
                2,
                added_for=((breakout, "First Add"), (TURNER_OUT, "Other"), (breakout, "Second")),
            ),
        ),
        adds_tonight=2,
        adds_per_league_day=3,
        adds_per_night=None,
    )
    adviser = Adviser()
    decide_pass(inputs, (), adviser, timeout_s=1)
    (event,) = [e for e in adviser.packets[0]["events"] if e["key"] == breakout]
    assert event["added_tonight"] == ["First Add", "Second"]


def test_one_leagues_adds_stay_out_of_a_later_leagues_packet_in_the_same_pass():
    """Verifier pass 2 on PR #47 (C2): ``added_tonight`` is built afresh for each league."""
    breakout = "breakout:1642276:0022600300"
    other = replace(LEAGUE, league_id="9001", team_id="3")
    team = (ROTO / "live" / "team_2902.html").read_text()
    players = (ROTO / "adds" / "players_2902.html").read_text()
    inputs = PassInputs(
        at=NOW,
        fdate=FDATE,
        games=(parse_boxscore(BOX),),
        posts=(),
        droppable=(
            Droppable(1, LID, "Aaron Nesmith", "owner", None),
            Droppable(2, "9001", "Aaron Nesmith", "owner", None),
        ),
        leagues=(  # 9001, read first, added for the breakout tonight; 2902 did not
            LeagueRead(other, team, players, 1, added_for=(AddedFor(breakout, "Their Add"),)),
            LeagueRead(LEAGUE, team, players, 0),
        ),
        adds_tonight=1,
        adds_per_league_day=3,
        adds_per_night=None,
    )
    adviser = Adviser()
    decide_pass(inputs, (), adviser, timeout_s=1)
    first, second = (
        {e["key"]: e.get("added_tonight") for e in packet["events"]} for packet in adviser.packets
    )
    assert first[breakout] == ["Their Add"]
    assert second[breakout] is None


# --- trends: Yahoo-wide adds as a candidate source (#29) --------------------------------------

MALUACH, BAILEY = "10447", "10462"  # a free agent in the league; on the team (Ace Bailey)
EARLY = datetime(2026, 11, 28, 23, 0, tzinfo=UTC).astimezone(WARSAW)  # 2 h before the tip
HOUR = timedelta(hours=1)
LOW = TrendRule(min_adds=1000, max_rostered=100)  # Ace Bailey (1,308 adds, 71%) passes too
QUIET = TrendRule(min_adds=100_000, max_rostered=100)  # nobody's adds pass
NO_ADD = replace(ANSWER, add_id=None, drop_id=None, reason="thin evidence")
TODAY_LOCAL = NOW.date()  # the roto page counter's day (local, Warsaw)


@pytest.fixture
def no_event(monkeypatch):
    """Tonight's one game has not started, and its box score lists nobody: no NBA event."""
    board = {"scoreboard": {"games": [{**BOARD["scoreboard"]["games"][0], "gameStatus": 1}]}}
    quiet = {**BOX, "game": {**BOX["game"], "gameStatus": 1}}
    for team in ("homeTeam", "awayTeam"):
        quiet["game"][team] = {**quiet["game"][team], "players": []}
    real = Transport.__call__

    def calm(self, req, timeout_s):
        if req.full_url.endswith("todaysScoreboard_00.json"):
            self.requests.append(req)
            return json.dumps(board).encode()
        if req.full_url.endswith("boxscore_0022600300.json"):
            self.requests.append(req)
            return json.dumps(quiet).encode()
        return real(self, req, timeout_s)

    monkeypatch.setattr(Transport, "__call__", calm)


def trending(home, rule=LOW, *answers, **kw):
    return World(home, adviser=Adviser(*(answers or (NO_ADD,))), trends=rule, **kw)


def edited(yahoo: "Yahoo", url: str, name: str, old: str, new: str) -> "Yahoo":
    """``yahoo`` with ``old`` changed to ``new`` in ``name``'s row of the page at ``url``."""
    html = yahoo.pages[url]
    at = html.index(old, html.index(f">{name}<"))
    yahoo.pages[url] = html[:at] + new + html[at + len(old) :]
    return yahoo


def maluach_adds(adds: int = 1998) -> "Yahoo":
    """The trends page with Khaman Maluach's row alone, at ``adds`` adds today."""
    yahoo = Yahoo()
    html = yahoo.pages[urls.trends()]
    start, end = html.index("<tbody>") + len("<tbody>"), html.index("</tbody>")
    rows = ["<tr" + r for r in html[start:end].split("<tr")[1:]]
    (row,) = [r for r in rows if ">Khaman Maluach<" in r]
    yahoo.pages[urls.trends()] = html[:start] + row + html[end:]
    return edited(yahoo, urls.trends(), "Khaman Maluach", "<div>1998</div>", f"<div>{adds}</div>")


def test_a_trending_free_agent_is_a_candidate_with_no_event_and_a_rostered_one_is_not(
    home, no_event
):
    w = trending(home, LOW, replace(ANSWER, add_id=MALUACH))
    result = w.run(now=EARLY)

    assert result.result == "ok" and result.unread == ()
    assert w.yahoo.log == [
        ("GET", urls.trends()),  # once, first, then the league
        ("GET", urls.team(LID, "5", FDATE)),
        ("GET", urls.free_agents(LID)),
    ]
    (packet,) = w.adviser.packets
    assert {e["kind"] for e in packet["events"]} == {"trending"}
    picked = {c["id"]: c for c in packet["candidates"]}
    assert MALUACH in picked and BAILEY not in picked  # Ace Bailey is on the team
    assert picked[MALUACH]["events"] == [f"trending:{MALUACH}:"]
    maluach = next(e for e in packet["events"] if e["key"] == f"trending:{MALUACH}:")
    assert maluach["reason"] == "+1,998 adds today, 36% rostered"
    text = json.dumps(packet)
    assert LID not in text and LEAGUE.name not in text  # no league id or name
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == MALUACH and d.outcome == "shadow"
    assert d.evidence == ("Khaman Maluach: +1,998 adds today, 36% rostered",)
    assert d.trend_call and (MALUACH, 1998) in d.trends_asked
    assert "trending" in {e.kind for e in result.events}
    assert w.store.count(adds_runner.TREND_CALLS, FDATE) == 1


def test_a_free_agent_lists_daily_rise_counts_on_a_pass_that_reads_the_leagues(home, no_event):
    """Kyle Kuzma's 995 adds are short of the rule; the league's free-agent list says his %
    rostered rose by 12 today, which, with no read before, is the rise (15% → 27%). The
    page's own trends opened the leagues: the list's rise never does by itself."""
    yahoo = edited(
        Yahoo(),
        urls.free_agents(LID),
        "Kyle Kuzma",
        '<div>25% (<span class="F-negative">-1</span>)</div>',
        "<div>25% (+12)</div>",
    )
    w = trending(home)
    w.run(yahoo=yahoo, now=EARLY)
    (packet,) = w.adviser.packets
    kuzma = next(e for e in packet["events"] if e["key"] == f"trending:{KUZMA}:")
    assert kuzma["reason"] == "+995 adds today, 15% → 27% rostered"
    assert KUZMA in {c["id"] for c in packet["candidates"]}


def test_nothing_trending_and_no_event_reads_only_the_trends_page(home, no_event):
    w = trending(home, QUIET)
    result = w.run(now=EARLY)
    assert result.result == "ok" and result.decisions == () and result.events == ()
    assert w.yahoo.log == [("GET", urls.trends())] and w.adviser.packets == []
    assert [r[:2] for r in result.requests if "yahoo.com" in r[1]] == [("GET", urls.trends())]
    (recorded,) = load_night(home / "nights", FDATE)
    assert len(recorded.inputs.trends) == 50 and recorded.inputs.trends_before == ()
    assert recorded.inputs.trend_rule == QUIET


def test_the_trends_page_is_read_at_most_once_an_hour(home, no_event):
    w = trending(home, QUIET)
    reads = []
    for minutes in (0, 15, 30, 45, 60, 75):
        w.run(now=EARLY + timedelta(minutes=minutes))
        reads += [(minutes, url) for _, url in w.yahoo.log]
    assert reads == [(0, urls.trends()), (60, urls.trends())]
    assert w.opener.opened == 0  # the 75-minute pass opened no session either
    last = load_night(home / "nights", FDATE)[-1]
    assert len(last.inputs.trends) == 50 and len(last.inputs.trends_before) == 50


def test_a_pass_with_nba_events_offers_the_last_reads_trends_without_reading_it(home):
    w = trending(home, LOW, ANSWER)
    yahoo = Yahoo()
    del yahoo.pages[urls.team(LID, "5", FDATE)]
    w.run(yahoo=yahoo, now=NOW)  # the page read, the league not: Maluach still to decide on
    w.run(now=NOW + timedelta(minutes=15))  # the read is not due: the events read the league
    assert w.yahoo.log == [("GET", urls.team(LID, "5", FDATE)), ("GET", urls.free_agents(LID))]
    (packet,) = w.adviser.packets
    assert {KUZMA, MALUACH} <= {c["id"] for c in packet["candidates"]}


def test_a_trend_claude_did_not_answer_comes_back_on_the_next_read(home, no_event):
    """r1: Claude fails (cap, timeout, usage limit): no decision, so the league hears about
    the player again once the leagues are read for a trend again."""
    w = trending(home, LOW, NoAnswer("cap", "10/10 calls today"), NO_ADD)
    first = w.run(now=EARLY)
    (d,) = first.decisions
    assert "no answer from Claude" in d.decision.reason and d.trends_asked == ()
    assert w.run(now=EARLY + timedelta(minutes=15)).decisions == ()  # no read due
    again = w.run(now=EARLY + HOUR)
    assert len(w.adviser.packets) == 2
    assert MALUACH in {c["id"] for c in w.adviser.packets[-1]["candidates"]}
    assert again.decisions[0].trends_asked != ()


def test_a_league_that_decided_on_a_trend_hears_again_only_once_his_adds_double(home, no_event):
    w = trending(home)
    w.run(yahoo=maluach_adds(), now=EARLY)  # Claude: nobody
    second = w.run(yahoo=maluach_adds(3995), now=EARLY + HOUR)
    assert w.yahoo.log == [("GET", urls.trends())] and second.decisions == ()
    third = w.run(yahoo=maluach_adds(3996), now=EARLY + 2 * HOUR)  # twice his 1,998
    assert len(w.adviser.packets) == 2
    (d,) = third.decisions
    assert (MALUACH, 3996) in d.trends_asked
    assert "+3,996 adds today" in json.dumps(w.adviser.packets[-1])


def test_a_trend_in_a_league_that_could_not_be_read_comes_back(home, no_event):
    yahoo = Yahoo()
    del yahoo.pages[urls.team(LID, "5", FDATE)]
    w = trending(home)
    first = w.run(yahoo=yahoo, now=EARLY)
    assert first.unread == ((LID, "could not read Yahoo: roto fetch failed: 404"),)
    assert w.adviser.packets == []
    w.run(now=EARLY + HOUR)
    assert len(w.adviser.packets) == 1


def test_a_trending_player_on_waivers_comes_back_once_he_is_a_free_agent(home, no_event):
    on_waivers = edited(
        Yahoo(), urls.free_agents(LID), "Khaman Maluach", 'hidden;">FA<', 'hidden;">W (Dec 3)<'
    )
    w = trending(home, TrendRule(min_adds=1900, max_rostered=100))  # Maluach alone
    first = w.run(yahoo=on_waivers, now=EARLY)
    assert w.adviser.packets == [] and first.decisions[0].trends_asked == ()
    # Not a new trending player: the list is read again once it is 90 minutes old.
    w.run(now=EARLY + HOUR)
    assert w.adviser.packets == [] and w.yahoo.log == [("GET", urls.trends())]
    w.run(now=EARLY + 2 * HOUR)
    assert [c["id"] for c in w.adviser.packets[-1]["candidates"]] == [MALUACH]


def test_a_trend_the_rules_decided_on_is_settled_without_claude(home, no_event):
    capped = replace(SHADOW, adds=replace(SHADOW.adds, adds_per_league_day=0))
    w = trending(home)
    first = w.run(yahoo=maluach_adds(), cfg=capped, now=EARLY)
    (d,) = first.decisions
    assert d.decision.reason.startswith("no add:") and not d.trend_call
    assert w.adviser.packets == [] and d.trends_asked == ((MALUACH, 1998),)
    w.run(yahoo=maluach_adds(), now=EARLY + HOUR)
    assert w.yahoo.log == [("GET", urls.trends())]  # settled: no league read for it


def test_trend_only_add_calls_stop_at_their_cap(home, no_event):
    w = trending(home, trend_calls=2)
    w.store.bump(adds_runner.TREND_CALLS, FDATE, 2)  # spent
    result = w.run(now=EARLY)
    assert w.yahoo.log == [("GET", urls.trends())] and result.decisions == ()
    assert w.adviser.packets == []


def test_a_decision_on_trends_alone_waits_once_their_calls_are_spent(home, no_event):
    w = trending(home)
    w.run(now=EARLY)
    (recorded,) = load_night(home / "nights", FDATE)
    spent = replace(recorded.inputs, trends_asked=(), trend_calls_left=0)
    adviser = Adviser()
    _, (d,) = decide_pass(spent, (), adviser, timeout_s=1)
    assert d.decision.reason == adds_runner.TREND_CALLS_SPENT and adviser.packets == []
    assert d.trends_asked == () and not d.trend_call


def test_an_nba_event_still_gets_its_add_call_after_the_trend_calls_are_spent(home):
    w = trending(home, LOW, ANSWER)
    w.store.bump(adds_runner.TREND_CALLS, FDATE, 2)
    result = w.run()  # the night's events: Turner out, Kuzma's breakout
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA and len(w.adviser.packets) == 1
    assert not d.trend_call and w.store.count(adds_runner.TREND_CALLS, FDATE) == 2
    assert MALUACH in {c["id"] for c in w.adviser.packets[0]["candidates"]}  # offered too


def kuzma_trending() -> "Yahoo":
    """Tonight's NBA events (Turner out, Kuzma's breakout) with Kuzma trending on Yahoo too
    (2,995 adds): his candidate carries a breakout and a trending event."""
    return edited(Yahoo(), urls.trends(), "Kyle Kuzma", "<div>995</div>", "<div>2995</div>")


KUZMA_TRENDS = TrendRule(min_adds=2500, max_rostered=100)  # Kuzma alone


def test_an_nba_events_trending_candidate_is_asked_after_the_trend_calls_are_spent(home):
    """r5: the breakout's beneficiary, also trending, is the event's candidate: the spent
    trend calls never refuse his decision."""
    w = trending(home, KUZMA_TRENDS, ANSWER)
    w.store.bump(adds_runner.TREND_CALLS, FDATE, 2)
    result = w.run(yahoo=kuzma_trending())
    assert {"breakout", "starter_out", "trending"} <= {e.kind for e in result.events}
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA and len(w.adviser.packets) == 1
    assert not d.trend_call


def test_an_nba_events_call_is_not_counted_as_a_trend_call(home):
    """r6: with the trend calls unspent, the same decision leaves them unspent."""
    w = trending(home, KUZMA_TRENDS, ANSWER)
    (d,) = w.run(yahoo=kuzma_trending()).decisions
    assert d.decision.add.yahoo_id == KUZMA and not d.trend_call
    assert w.store.count(adds_runner.TREND_CALLS, FDATE) == 0
    assert (KUZMA, 2995) in d.trends_asked  # Claude saw his trend: settled all the same


def test_one_trend_call_left_is_spent_once_across_two_leagues(home, no_event):
    """r7: two roto leagues with Maluach a trending free agent in both and one trend call
    left: the first league asks Claude, the second waits."""
    w = trending(home)
    w.run(now=EARLY)
    (recorded,) = load_night(home / "nights", FDATE)
    (read,) = recorded.inputs.leagues
    other = replace(read, league=replace(read.league, league_id="9999"))
    inputs = replace(recorded.inputs, leagues=(read, other), trends_asked=(), trend_calls_left=1)
    adviser = Adviser(NO_ADD)
    _, (first, second) = decide_pass(inputs, (), adviser, timeout_s=1)
    assert len(adviser.packets) == 1 and first.trend_call
    assert second.decision.reason == adds_runner.TREND_CALLS_SPENT and not second.trend_call


def test_a_failed_trends_read_reads_no_league_for_a_trend_still_pending(home, no_event):
    """r8: Claude failed on Maluach, so he is still pending; an hour later the trends page
    can't be read and there is no NBA event: the pass reads no league for him."""
    w = trending(home, LOW, NoAnswer("timeout", "120 s"), NO_ADD)
    w.run(now=EARLY)
    broken = Yahoo()
    del broken.pages[urls.trends()]
    result = w.run(yahoo=broken, now=EARLY + HOUR)
    assert broken.log == [("GET", urls.trends())] and result.decisions == ()
    assert len(w.adviser.packets) == 1


class Counting(Yahoo):
    """The session's page counter, as ``state.page_counter`` keeps it: one per load."""

    def __init__(self, store: StateStore) -> None:
        super().__init__()
        self.store = store

    def fetch(self, url: str) -> PageResult:
        self.store.bump("pages:roto", TODAY_LOCAL)
        return super().fetch(url)


@pytest.mark.parametrize(
    ("used", "reads", "outcome"),
    [(280, 0, "page_reserve"), (279, 1, "page_reserve"), (278, 2, "ok")],
)
def test_the_page_reserve_stops_a_pass_at_its_boundary(home, used, reads, outcome):
    """Of 400 pages a day the last 120 are the lineups': a watch pass reads none of them,
    neither before its session opens nor between its reads (here an NBA event pass's team
    page and free-agent list, each a page)."""
    w = World(home)
    w.store.bump("pages:roto", TODAY_LOCAL, used)
    result = w.run(yahoo=Counting(w.store))
    assert w.opener.opened == (reads > 0) and len(w.yahoo.log) == reads
    assert result.result == outcome
    if outcome == "ok":
        assert result.decisions[0].decision.add is not None
        return
    assert result.decisions == ()
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert status["result"] == "page_reserve"
    assert status["reason"] == (
        "page reserve: 280 of 400 Yahoo pages used today, the last 120 are the lineups'"
    )
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    assert lines[0].startswith("watch pass: page reserve: 280 of 400")


def test_the_page_reserve_stops_a_pass_between_its_reads(home, no_event):
    w = trending(home)
    w.store.bump("pages:roto", TODAY_LOCAL, 278)
    result = w.run(yahoo=Counting(w.store), now=EARLY)
    assert w.yahoo.log == [("GET", urls.trends()), ("GET", urls.team(LID, "5", FDATE))]
    assert result.result == adds_runner.PAGE_RESERVE and w.adviser.packets == []
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["reason"].startswith(
        "page reserve: 280 of 400"
    )


def test_the_page_reserve_is_a_config_value(home):
    w = World(home)
    w.store.bump("pages:roto", TODAY_LOCAL, 100)
    cfg = replace(SHADOW, adds=replace(SHADOW.adds, page_reserve=300))
    assert w.run(cfg=cfg).result == adds_runner.PAGE_RESERVE


def test_a_pass_that_yielded_after_the_trends_read_reads_it_again(home, no_event):
    w = trending(home)
    first = w.run(now=EARLY, must_yield=lambda: len(w.yahoo.log) == 1)  # due after it
    assert first.result == "yielded" and first.unread == ((LID, adds_runner.YIELDED),)
    second = w.run(now=EARLY + timedelta(minutes=15))
    assert w.yahoo.log[0] == ("GET", urls.trends())  # not decided on: read again
    assert second.decisions[0].trends_asked != ()


def test_a_check_due_before_the_trends_read_stops_the_pass_there(home, no_event):
    w = trending(home)
    result = w.run(now=EARLY, must_yield=lambda: w.opener.opened > 0)
    assert result.result == "yielded" and w.yahoo.log == [] and result.unread == ()
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.trends == ()


def test_an_unreadable_trends_page_keeps_the_last_read(home, no_event):
    """r4: a failed read neither replaces the last read nor counts as one: the next pass
    reads again, and Maluach's rise is measured against the last good read (36% → 45%)."""
    w = trending(home, QUIET)
    w.run(now=EARLY)
    broken = Yahoo()
    del broken.pages[urls.trends()]
    failed = w.run(yahoo=broken, now=EARLY + HOUR)
    assert failed.unread[0][0] == adds_runner.TRENDS
    risen = edited(Yahoo(), urls.trends(), "Khaman Maluach", "<div>36%</div>", "<div>45%</div>")
    w.run(yahoo=risen, now=EARLY + HOUR + timedelta(minutes=15))
    assert risen.log[0] == ("GET", urls.trends())
    (packet,) = w.adviser.packets
    maluach = next(e for e in packet["events"] if e["key"] == f"trending:{MALUACH}:")
    assert maluach["reason"] == "+1,998 adds today, 36% → 45% rostered"


@pytest.mark.parametrize(
    ("page", "why"),
    [
        (None, "could not read Yahoo: roto fetch failed: 404"),
        ("<html><body>moved</body></html>", "could not read Yahoo: transaction trends: missing"),
    ],
)
def test_a_trends_page_that_cannot_be_read_leaves_the_event_pass_as_it_was(home, page, why):
    yahoo = Yahoo()
    if page is None:
        del yahoo.pages[urls.trends()]
    else:
        yahoo.pages[urls.trends()] = page
    result = World(home, trends=LOW).run(yahoo=yahoo)
    (where, reason) = result.unread[0]
    assert where == adds_runner.TRENDS and reason.startswith(why)
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA  # the NBA events still decide
    assert {e.kind for e in result.events} == {"starter_out", "breakout"}


def test_a_trends_page_that_cannot_be_read_with_no_event_reads_no_league(home, no_event):
    yahoo = Yahoo()
    del yahoo.pages[urls.trends()]
    w = trending(home)
    result = w.run(yahoo=yahoo, now=EARLY)
    assert result.result == "ok" and result.decisions == ()
    assert yahoo.log == [("GET", urls.trends())]


def test_a_restart_keeps_the_nights_reads_and_what_was_decided(home, no_event):
    """r2: the state DB holds the last read and what each league decided on, so a restarted
    watcher neither reads the page early nor asks again about a player already decided on."""
    w = trending(home)
    w.run(yahoo=maluach_adds(), now=EARLY)
    w.watcher = w.make(trends=LOW)  # the daemon restarted
    w.run(now=EARLY + timedelta(minutes=15))
    assert w.opener.opened == 0  # the read is not due yet
    w.watcher = w.make(trends=LOW)
    w.run(yahoo=maluach_adds(2400), now=EARLY + HOUR)
    assert len(w.adviser.packets) == 1 and w.yahoo.log == [("GET", urls.trends())]
    last = load_night(home / "nights", FDATE)[-1]
    assert last.inputs.trends_asked == ((LID, MALUACH, 1998),)
    assert [t.adds for t in last.inputs.trends_before] == [1998]  # the first read, kept


YESTERDAYS = json.dumps(  # the night before, just read and decided on: none of it counts today
    {
        "fdate": "2026-11-27",
        "at": EARLY.isoformat(),
        "rows": [],
        "before": [],
        "asked": [[LID, MALUACH, 1998]],
    }
)


@pytest.mark.parametrize("kept", ["{not json", '{"fdate": "2026-11-28"}', YESTERDAYS, None])
def test_trend_state_of_another_night_or_unreadable_starts_afresh(home, no_event, kept):
    w = trending(home)
    if kept is not None:
        w.store.set_value(adds_runner.TREND_STATE, kept)
    w.run(now=EARLY)
    assert w.yahoo.log[0] == ("GET", urls.trends()) and len(w.adviser.packets) == 1


def test_a_trending_pass_replays_to_the_same_decision(home, no_event):
    w = trending(home, LOW, replace(ANSWER, add_id=MALUACH))
    w.run(yahoo=maluach_adds(), now=EARLY)
    w.run(yahoo=maluach_adds(), now=EARLY + HOUR)
    passes = replay(home / "nights", FDATE, ())
    (first, decided), (second, again) = passes
    assert first.inputs.trend_rule == LOW and [t.yahoo_id for t in first.inputs.trends] == [MALUACH]
    assert first.inputs.trend_calls_left == 2 and second.inputs.trend_calls_left == 1
    assert (LID, MALUACH, 1998) in second.inputs.trends_asked
    assert decided[0].decision.add.yahoo_id == MALUACH and again == ()
    assert replay_lines(passes)[0].endswith("[same as the night]")


def test_the_daemons_watcher_reads_trends_by_default(home):
    watcher = AddsWatcher(
        StateStore(home / "s.sqlite3"),
        droppable=DroppableStore(home / "d.json"),
        history=BoxScoreStore(home / "h.sqlite3"),
    )
    assert (watcher._trends, watcher._trend_calls) == (TrendRule(), 2)


# --- page spend: a league is read again only when something changed (#57) -----------------

MIL_GAME = "0022600300"
TEAM_PAGE, FA_LIST = urls.team(LID, "5", FDATE), urls.free_agents(LID)
WAIT = replace(ANSWER, add_id=None, drop_id=None, reason="wait")
MIN17 = timedelta(minutes=17)  # the night's passes came about this often


def turner_out(reason: str = "left early: 15 min, Q2 5:00", *gains: str) -> Event:
    return Event(
        "starter_out", "Myles Turner", 1626167, "MIL", MIL_GAME, reason, gains or ("Kyle Kuzma",)
    )


@pytest.fixture
def nba(monkeypatch):
    """Tonight's NBA events as the test sets them (``nba["now"]``), for the pass and its
    decision alike."""
    now: dict[str, tuple[Event, ...]] = {"now": (turner_out(),)}
    monkeypatch.setattr(adds_runner, "detect", lambda games, history, **kw: now["now"])
    return now


def counted(w: World) -> Counting:
    """A session whose page loads count as the real one's do (``pages:roto``)."""
    return Counting(w.store)


def test_unchanged_events_decide_on_the_last_read_as_a_fresh_read_would(home):
    w = World(home, adviser=Adviser(WAIT))
    first = w.run(counted(w))
    assert w.yahoo.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    second = w.run(counted(w), now=NOW + MIN17)
    assert w.yahoo.log == [] and w.opener.opened == 1  # no Yahoo page at all
    assert [d.decision for d in second.decisions] == [d.decision for d in first.decisions]
    # The pass is recorded with the pages it decided on, and replays the same.
    (_, again) = replay(home / "nights", FDATE, ())
    assert again[1][0].decision == second.decisions[0].decision
    assert (
        again[0].inputs.leagues[0].team_html
        == load_night(home / "nights", FDATE)[0].inputs.leagues[0].team_html
    )
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert (status["pages"], status["leagues"], status["leagues_read"]) == (0, 1, 0)


def test_a_new_or_changed_event_reads_the_free_agent_list_again_and_its_clock_does_not(home, nba):
    w = World(home, adviser=Adviser(WAIT))
    w.run(counted(w))
    nba["now"] = (turner_out("left early: 15 min, Q3 9:12"),)  # the same event, later
    w.run(counted(w), now=NOW + MIN17)
    assert w.yahoo.log == []
    nba["now"] = (turner_out("left early: 15 min, Q3 2:40", "Kyle Kuzma", "AJ Green"),)
    w.run(counted(w), now=NOW + 2 * MIN17)  # who gains changed
    assert w.yahoo.log == [("GET", FA_LIST)]
    nba["now"] = (turner_out("left early: 15 min, Q3 1:10", "AJ Green", "Kyle Kuzma"),)
    w.run(counted(w), now=NOW + 2 * MIN17 + timedelta(minutes=5))  # only their order did
    assert w.yahoo.log == []
    nba["now"] = (*nba["now"], replace(turner_out(), person_id=1, player="Bobby Portis"))
    w.run(counted(w), now=NOW + 3 * MIN17)  # a new event
    assert w.yahoo.log == [("GET", FA_LIST)]
    nba["now"] = nba["now"][1:]  # an event gone: nothing new to read for
    w.run(counted(w), now=NOW + 4 * MIN17)
    assert w.yahoo.log == []


def test_the_free_agent_list_is_read_again_once_90_minutes_old_and_the_team_page_180(home):
    w = World(home, adviser=Adviser(WAIT))
    w.run(counted(w))
    for minutes, log in [
        (89, []),
        (90, [("GET", FA_LIST)]),
        (179, []),
        (180, [("GET", TEAM_PAGE), ("GET", FA_LIST)]),
    ]:
        w.run(counted(w), now=NOW + timedelta(minutes=minutes))
        assert w.yahoo.log == log, minutes


def test_the_reread_interval_is_a_config_value_and_0_reads_every_pass(home):
    w = World(home, adviser=Adviser(WAIT))
    every = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=0))
    for n in range(3):
        w.run(counted(w), cfg=every, now=NOW + n * MIN17)
        assert w.yahoo.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    w = World(home / "b", adviser=Adviser(WAIT))
    short = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=10))
    w.run(counted(w), cfg=short)
    w.run(counted(w), cfg=short, now=NOW + MIN17)
    assert w.yahoo.log == [("GET", FA_LIST)]


def test_a_new_trending_player_reads_the_free_agent_list_again(home, no_event):
    w = trending(home, LOW, replace(ANSWER, add_id=None, reason="not yet"))
    w.run(yahoo=maluach_adds(), now=EARLY)  # Maluach alone trends
    assert w.yahoo.log == [("GET", urls.trends()), ("GET", TEAM_PAGE), ("GET", FA_LIST)]
    w.run(now=EARLY + HOUR)  # Ace Bailey trends too: rostered here, but new since the read
    assert w.yahoo.log == [("GET", urls.trends()), ("GET", FA_LIST)]
    w.run(now=EARLY + HOUR + MIN17)  # the trends page is not due: nothing changed
    assert w.opener.opened == 0


def test_a_new_fantasy_date_or_a_restart_reads_every_league_again(home):
    w = World(home, adviser=Adviser(WAIT))
    w.run(counted(w))
    w.watcher = w.make()  # the daemon restarted
    w.run(counted(w), now=NOW + MIN17)
    assert w.yahoo.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    w.watcher._night_reads(FDATE + timedelta(days=1))  # the next night
    assert w.watcher._reads == {}


def test_an_add_decided_on_the_last_read_is_decided_again_on_pages_read_now(home):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s"), ANSWER))
    assert w.run(counted(w)).decisions[0].decision.add is None
    second = w.run(counted(w), now=NOW + MIN17)
    # Claude would add on pages read 17 minutes ago: both are read now and it stands, on
    # the same packet, so Claude is not asked again.
    assert w.yahoo.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    (d,) = second.decisions
    assert (d.decision.add.yahoo_id, d.decision.drop.yahoo_id) == (KUZMA, NESMITH)
    assert len(w.adviser.packets) == 2
    status = json.loads(w.store.value(adds_runner.LAST_PASS))
    assert (status["pages"], status["leagues_read"]) == (2, 1)


def test_an_add_whose_player_is_gone_from_the_list_read_now_is_not_made(home):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s"), ANSWER))
    w.run(counted(w))
    taken = edited(counted(w), FA_LIST, "Kyle Kuzma", 'hidden;">FA<', 'hidden;">W (Dec 3)<')
    (d,) = w.run(taken, now=NOW + MIN17).decisions
    assert taken.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    assert d.decision.add is None
    assert d.decision.reason.startswith("no add: no free agent stands to gain")


def test_only_the_pages_not_read_in_the_pass_are_read_again_for_an_add(home, nba):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s"), ANSWER))
    w.run(counted(w))
    nba["now"] = (turner_out("left early", "Kyle Kuzma", "AJ Green"),)  # the list is due
    (d,) = w.run(counted(w), now=NOW + MIN17).decisions
    assert w.yahoo.log == [("GET", FA_LIST), ("GET", TEAM_PAGE)]
    assert d.decision.add.yahoo_id == KUZMA


def test_a_check_due_before_an_adds_fresh_read_stops_the_pass_there(home):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s"), ANSWER))
    w.run(counted(w))
    result = w.run(counted(w), now=NOW + MIN17, must_yield=lambda: len(w.adviser.packets) == 2)
    assert result.result == "yielded" and result.decisions == ()
    assert result.unread == ((LID, adds_runner.YIELDED),) and w.yahoo.log == []
    (_, recorded) = load_night(home / "nights", FDATE)
    assert recorded.inputs.decide_first == 0


@pytest.mark.parametrize(
    ("page", "html", "why"),
    [
        (TEAM_PAGE, None, "roto fetch failed: 404"),
        (FA_LIST, None, "roto fetch failed: 404"),
        (TEAM_PAGE, "<html><body>moved</body></html>", "team 2902/5: missing table#statTable0"),
    ],
)
def test_an_adds_fresh_read_that_fails_leaves_the_league_unread(home, page, html, why):
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s"), ANSWER))
    w.run(counted(w))
    broken = counted(w)
    if html is None:
        del broken.pages[page]
    else:
        broken.pages[page] = html
    result = w.run(broken, now=NOW + MIN17)
    assert result.decisions == () and result.unread == ((LID, f"could not read Yahoo: {why}"),)
    assert result.result == "ok"


@pytest.mark.parametrize("still_due", [True, False])
def test_a_check_due_after_an_add_on_the_last_read_stops_the_pass_at_that_league(home, still_due):
    """A check fell due before the third league's add call: the second league's add, on
    pages read earlier, is not read again; the pass stops there, and the next decides. The
    third league is never decided in this pass, even if the check is no longer due."""
    others = [replace(LEAGUE, league_id=lid, name=f"League {lid}") for lid in ("777", "888")]
    leagues = [others[0], LEAGUE, others[1]]
    adviser = ByLeague(
        L777=[NoAnswer("timeout", "x"), NoAnswer("timeout", "again")],
        L2902=[NoAnswer("timeout", "x"), ANSWER],
        L888=[NoAnswer("timeout", "x"), NoAnswer("timeout", "x")],
    )
    w = World(home)
    w.adviser = adviser
    for lid in ("777", "888"):
        w.droppable.add(lid, "Aaron Nesmith", FDATE)
    yahoo = two_leagues(counted(w), "777", "888")
    w.run(yahoo, opener=Opener(yahoo, leagues=leagues))
    yahoo = two_leagues(counted(w), "777", "888")
    seen: list[int] = []

    def must_yield() -> bool:  # due once the second league was asked: still, or that once
        if len(adviser.asked) != 5:
            return False
        seen.append(1)
        return still_due or len(seen) == 1

    result = w.run(
        yahoo, now=NOW + MIN17, opener=Opener(yahoo, leagues=leagues), must_yield=must_yield
    )
    assert adviser.asked[3:] == ["777", LID]
    assert [d.league.league_id for d in result.decisions] == ["777"]
    assert result.unread == ((LID, adds_runner.YIELDED), ("888", adds_runner.YIELDED))
    assert result.result == "yielded" and yahoo.log == []


def two_leagues(yahoo: Yahoo, *lids: str) -> Yahoo:
    """``yahoo`` with more roto leagues (777 unless named) on the same pages (their
    droppable lists are the test's)."""
    for lid in lids or ("777",):
        yahoo.pages[urls.team(lid, "5", FDATE)] = yahoo.pages[TEAM_PAGE]
        yahoo.pages[urls.free_agents(lid)] = yahoo.pages[FA_LIST]
    return yahoo


class ByLeague:
    """Claude, answering each league from its own list of answers."""

    def __init__(self, **answers: list) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def decide(self, league_id, packet, timeout_s, today):
        self.asked.append(league_id)
        return self.answers[f"L{league_id}"].pop(0)


def test_a_pass_that_decides_again_asks_claude_nothing_twice(home):
    other = replace(LEAGUE, league_id="777", name="League 777")
    adviser = ByLeague(
        L2902=[NoAnswer("timeout", "x"), ANSWER],
        L777=[NoAnswer("timeout", "x"), NoAnswer("timeout", "again")],
    )
    w = World(home)
    w.adviser = adviser
    w.droppable.add("777", "Aaron Nesmith", FDATE)
    leagues = [LEAGUE, other]
    yahoo = two_leagues(counted(w))
    w.run(yahoo, opener=Opener(yahoo, leagues=leagues))
    yahoo = two_leagues(counted(w))
    result = w.run(yahoo, now=NOW + MIN17, opener=Opener(yahoo, leagues=leagues))
    assert adviser.asked == [LID, "777", LID, "777"]  # not a third time in the second pass
    assert [d.decision.reason for d in result.decisions][1].endswith("again)")
    assert result.decisions[0].decision.add.yahoo_id == KUZMA


def test_a_save_that_left_reads_its_league_again_and_a_shadow_add_does_not(home):
    w = live_world(home, adviser=Adviser(ANSWER, WAIT))
    w.run(LiveYahoo(), cfg=LIVE)
    w.run(LiveYahoo(), cfg=LIVE, now=NOW + MIN17)
    assert w.yahoo.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    w = World(home / "b")
    w.run()
    w.run(now=NOW + MIN17)
    assert w.yahoo.log == []  # nothing changed on Yahoo: the "would add" is kept tonight


# --- a league whose team page keeps failing (#57) ----------------------------------------------

BROKEN = "<html><body>a layout this parser can't read</body></html>"


def four_leagues(yahoo: Yahoo, broken: dict[str, str] | None = None) -> tuple[Yahoo, list]:
    """``yahoo`` with leagues 1-3 as well, on LID's pages; ``broken`` replaces a team page."""
    leagues = [LEAGUE]
    for lid in ("1", "2", "3"):
        yahoo.pages[urls.team(lid, "5", FDATE)] = yahoo.pages[TEAM_PAGE]
        yahoo.pages[urls.free_agents(lid)] = yahoo.pages[FA_LIST]
        leagues.append(replace(LEAGUE, league_id=lid, name=f"League {lid}"))
    for lid, html in (broken or {}).items():
        yahoo.pages[urls.team(lid, "5", FDATE)] = html
    return yahoo, leagues


def test_a_league_whose_team_page_fails_the_same_way_twice_is_skipped_for_the_night(home):
    w = World(home, adviser=Adviser(WAIT))
    runs = []
    for n in range(4):
        yahoo, leagues = four_leagues(counted(w), {"2": BROKEN})
        if n == 3:
            w.watcher = w.make()  # a restart keeps the skip
        runs.append(w.run(yahoo, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues)))
        if n == 0:
            assert ("GET", urls.free_agents("2")) not in yahoo.log  # the list is not read
    assert [r.unread for r in runs[:2]] == [
        (("2", "could not read Yahoo: team 2/5: missing table#statTable0"),)
    ] * 2
    assert runs[2].unread == runs[3].unread == ()
    assert [d.league.league_id for d in runs[3].decisions] == [LID, "1", "3"]
    assert not any("/2/" in u for _, u in yahoo.log)
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    assert (
        "League 2: not read again tonight, its team page could not be read in 2 passes in a row: "
        "team 2/5: missing table#statTable0 (04:47)"
    ) in lines
    assert sum("not read again tonight" in line for line in lines) == 1
    # The next night reads it again.
    assert w.watcher._skipped(NOW + timedelta(days=1), FDATE + timedelta(days=1)) == set()


EMPTY = '<html><body><table id="statTable0"><tbody></tbody></table></body></html>'


@pytest.mark.parametrize(
    "second",
    [EMPTY, None],  # could not be read another way (no roster rows), or read fine in between
)
def test_a_team_page_that_fails_another_way_or_reads_in_between_is_not_skipped(home, second):
    w = World(home, adviser=Adviser(WAIT))
    every = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=0))
    for n, page in enumerate([BROKEN, second, BROKEN]):
        yahoo, leagues = four_leagues(counted(w), {"2": page} if page else None)
        w.run(yahoo, cfg=every, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []


ADBLOCK = (FIX / "yahoo" / "roto" / "live" / "error_report_iframe.html").read_text()


class AdblockFirst(Counting):
    """League 2's team page loads as Yahoo's anti-adblock page (docs/discovery.md, "Broken
    page loads") on its first load in a session, and as the real page when loaded again
    (verifier repro r7, PR #60 pass 2)."""

    def fetch(self, url: str) -> PageResult:
        r = super().fetch(url)
        if url == urls.team("2", "5", FDATE) and self.log.count(("GET", url)) == 1:
            return replace(r, html=ADBLOCK)
        return r


def test_the_anti_adblock_page_is_loaded_once_more_and_skips_no_league(home):
    w = World(home, adviser=Adviser(WAIT))
    every = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=0))
    for n in range(2):
        yahoo, leagues = four_leagues(AdblockFirst(w.store))
        out = w.run(yahoo, cfg=every, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
        assert out.unread == () and "2" in [d.league.league_id for d in out.decisions]
        assert yahoo.log.count(("GET", urls.team("2", "5", FDATE))) == 2
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []
    assert w.store.count(watch_pages("roto"), TODAY_LOCAL) == 2 * 9  # the reload is a page


PREDRAFT = (FIX / "yahoo" / "roto" / "live" / "team_60014_predraft.html").read_text()


class Asked(Adviser):
    """Keeps the league of each Claude call."""

    def __init__(self, *answers: AddAnswer | NoAnswer) -> None:
        super().__init__(*answers)
        self.leagues: list[str] = []

    def decide(self, league_id, packet, timeout_s, today):
        self.leagues.append(league_id)
        return super().decide(league_id, packet, timeout_s, today)


def test_a_league_that_hasnt_drafted_is_loaded_once_a_night_and_never_unread(home):
    w = World(home, adviser=(adviser := Asked(WAIT)))
    every = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=0))
    loads = []
    for n in range(2):
        yahoo, leagues = four_leagues(counted(w), {"2": PREDRAFT})
        out = w.run(yahoo, cfg=every, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
        assert out.unread == ()
        assert [d.league.league_id for d in out.decisions] == [LID, "1", "3"]
        assert ("GET", urls.free_agents("2")) not in yahoo.log
        loads.append(yahoo.log.count(("GET", urls.team("2", "5", FDATE))))
    assert loads == [1, 0]  # one load, no reload, and not read again tonight
    assert adviser.leagues and "2" not in adviser.leagues  # no Claude call for it
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []
    assert w.watcher._failures == {}
    w.watcher._night_reads(FDATE + timedelta(days=1))
    assert w.watcher._undrafted == set()  # the next night reads it again


class AdblockThenPredraft(Counting):
    """League 2's team page loads as the anti-adblock page, then as the pre-draft view."""

    def fetch(self, url: str) -> PageResult:
        r = super().fetch(url)
        if url == urls.team("2", "5", FDATE):
            first = self.log.count(("GET", url)) == 1
            return replace(r, html=ADBLOCK if first else PREDRAFT)
        return r


def test_a_broken_load_reloaded_into_the_pre_draft_view_is_not_unread(home):
    w = World(home, adviser=Adviser(WAIT))
    yahoo, leagues = four_leagues(AdblockThenPredraft(w.store))
    out = w.run(yahoo, opener=Opener(yahoo, leagues=leagues))
    assert yahoo.log.count(("GET", urls.team("2", "5", FDATE))) == 2
    assert out.unread == () and w.watcher._undrafted == {"2"}


def test_a_page_broken_on_both_loads_of_a_pass_counts_once(home):
    w = World(home, adviser=Adviser(WAIT))
    yahoo, leagues = four_leagues(counted(w), {"2": ADBLOCK})
    out = w.run(yahoo, opener=Opener(yahoo, leagues=leagues))
    assert yahoo.log.count(("GET", urls.team("2", "5", FDATE))) == 2
    assert out.unread == (("2", "could not read Yahoo: team 2/5: missing table#statTable0"),)
    assert w.watcher._failures == {"2": ("team 2/5: missing table#statTable0", 1)}


def test_a_team_page_read_fine_breaks_the_run_though_its_free_agent_list_fails(home):
    """Broken, then the team page parses and its free-agent list answers 503, then broken
    again: the read in between ends the run (verifier repro r8, PR #60 pass 2)."""
    w = World(home, adviser=Adviser(WAIT))
    every = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=0))
    for n, page in enumerate([BROKEN, None, BROKEN]):
        yahoo, leagues = four_leagues(counted(w), {"2": page} if page else None)
        if page is None:
            del yahoo.pages[urls.free_agents("2")]
            yahoo.missing = 503
        out = w.run(yahoo, cfg=every, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
        assert [lid for lid, _ in out.unread] == ["2"]
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []


@pytest.mark.parametrize("status", [404, 503])
def test_a_team_page_that_did_not_load_neither_counts_nor_breaks_the_run(home, status):
    """Only the league's own page counts: one that did not load says nothing about it."""
    w = World(home, adviser=Adviser(WAIT))
    every = replace(SHADOW, adds=replace(SHADOW.adds, reread_minutes=0))
    for n, page in enumerate([None, None, BROKEN, None, BROKEN]):
        yahoo, leagues = four_leagues(counted(w), {"2": page} if page else None)
        if page is None:
            del yahoo.pages[urls.team("2", "5", FDATE)]
            yahoo.missing = status
        w.run(yahoo, cfg=every, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
        skips = w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP])
        assert [e["payload"]["league"] for e in skips] == (["2"] if n == 4 else []), n


def test_a_failure_of_the_session_on_every_team_page_skips_none(home):
    w = World(home, adviser=Adviser(WAIT))
    for n in range(2):
        yahoo, leagues = four_leagues(Yahoo(fail=FetchFailed("roto", "navigation blocked")))
        w.run(yahoo, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []


class Resetting(Yahoo):
    """Yahoo refusing connections, as the session reports it: Playwright's goto error names
    the URL, so each page's reason differs (verifier repro r6, PR #60 pass 1)."""

    def fetch(self, url: str) -> PageResult:
        self.log.append(("GET", url))
        raise FetchFailed("roto", f"navigation error: net::ERR_CONNECTION_RESET at {url}")


def test_connections_reset_on_every_team_page_for_two_passes_skip_no_league(home):
    w = World(home, adviser=Adviser(WAIT))
    for n in range(2):
        yahoo, leagues = four_leagues(Resetting())
        out = w.run(yahoo, now=NOW + n * MIN17, opener=Opener(yahoo, leagues=leagues))
        assert len(out.unread) == 4 and all("ERR_CONNECTION_RESET" in why for _, why in out.unread)
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []
    yahoo, leagues = four_leagues(counted(w))
    out = w.run(yahoo, now=NOW + 2 * MIN17, opener=Opener(yahoo, leagues=leagues))
    assert [d.league.league_id for d in out.decisions] == [LID, "1", "2", "3"]


def test_a_503_after_a_save_when_its_league_alone_is_due_skips_no_league(home):
    """After a live save in LID its read is dropped, so its team page is the only one due;
    Yahoo answers 503 to everything for two passes (verifier repro r4, PR #60 pass 1)."""
    other = replace(LEAGUE, league_id="777", name="League 777")
    w = live_world(home)
    w.adviser = ByLeague(L2902=[ANSWER] + [WAIT] * 6, L777=[WAIT] * 7)
    w.droppable.add("777", "Aaron Nesmith", FDATE)
    leagues = [LEAGUE, other]
    yahoo = two_leagues(LiveYahoo())
    assert w.run(yahoo, cfg=LIVE, opener=Opener(yahoo, leagues=leagues)).added == (LID,)
    for n in (1, 2):
        down = two_leagues(LiveYahoo(fail=FetchFailed("roto", 503)))
        out = w.run(down, cfg=LIVE, now=NOW + n * MIN17, opener=Opener(down, leagues=leagues))
        assert down.log == [("GET", TEAM_PAGE)]  # the one page due
        assert out.unread == ((LID, "could not read Yahoo: roto fetch failed: 503"),)
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []
    yahoo = two_leagues(LiveYahoo())
    out = w.run(yahoo, cfg=LIVE, now=NOW + 3 * MIN17, opener=Opener(yahoo, leagues=leagues))
    assert ("GET", TEAM_PAGE) in yahoo.log and [d.league.league_id for d in out.decisions] == [
        LID,
        "777",
    ]


def test_a_free_agent_list_that_fails_twice_skips_nothing(home):
    w = World(home, adviser=Adviser(WAIT))
    for n in range(2):
        yahoo = counted(w)
        del yahoo.pages[FA_LIST]
        out = w.run(yahoo, now=NOW + n * timedelta(minutes=91))
        assert out.unread == ((LID, "could not read Yahoo: roto fetch failed: 404"),)
    assert w.store.events(NOW - timedelta(days=1), [adds_runner.SKIP]) == []


def test_a_lone_league_failing_twice_is_skipped(home):
    w = World(home)
    for n in range(3):
        yahoo = counted(w)
        yahoo.pages[TEAM_PAGE] = BROKEN
        w.run(yahoo, now=NOW + n * MIN17)
    assert w.yahoo.log == [] and w.opener.opened == 1  # the third pass: no page


# --- the watch passes' page spend and the lineups' reserve (#57) ------------------------------


def test_the_watch_passes_pages_are_counted_apart_and_shown_in_status_and_summary(home):
    w = World(home, adviser=Adviser(WAIT))
    w.store.bump("pages:roto", TODAY_LOCAL, 40)  # a lineup pass's
    w.run(counted(w))
    w.run(counted(w), now=NOW + timedelta(minutes=95))
    assert w.store.count(watch_pages("roto"), TODAY_LOCAL) == 3
    assert w.store.lineup_pages("roto", TODAY_LOCAL) == 40
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["pages"] == 1
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    assert lines[-1] == "2 watch passes, 3 Yahoo pages"


def test_a_pass_that_fails_counts_the_pages_it_read(home):
    w = World(home)
    yahoo = Counting(w.store)
    yahoo.fail = PageBudgetExceeded("roto")
    assert w.run(yahoo).result == "page_budget"
    assert w.store.count(watch_pages("roto"), TODAY_LOCAL) == 1


def test_the_reserve_follows_the_lineups_second_busiest_day_this_week(home):
    w = World(home)
    yesterday = TODAY_LOCAL - timedelta(days=1)
    w.store.bump("pages:roto", yesterday, 300)
    w.store.bump(watch_pages("roto"), yesterday, 50)  # the lineups' 250
    w.store.bump("pages:roto", TODAY_LOCAL - timedelta(days=2), 250)  # 250 again: + 40 kept
    w.store.bump("pages:roto", TODAY_LOCAL, 110)
    result = w.run(yahoo=Counting(w.store))
    assert result.result == adds_runner.PAGE_RESERVE and w.opener.opened == 0
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["reason"] == (
        "page reserve: 110 of 400 Yahoo pages used today, the last 290 are the lineups'"
    )
    w.store.bump(watch_pages("roto"), yesterday, 50)  # their 200 is now the second: 240 kept
    assert w.run(yahoo=Counting(w.store), now=NOW + MIN17).result == "ok"


def test_one_heavy_day_of_lineup_pages_leaves_the_watch_passes_their_pages(home):
    """#88: 4 Dec 2026's 569 lineup pages put the reserve over the cap for a week."""
    w = World(home)
    w.store.bump("pages:roto", TODAY_LOCAL - timedelta(days=1), 569)
    w.store.bump("pages:roto", TODAY_LOCAL - timedelta(days=2), 100)
    assert w.run(yahoo=Counting(w.store)).result == "ok"


# --- the acceptance: a night shaped like 2026-12-03's (#57) -----------------------------------

ROTO_TEAMS = {  # the recorded roto leagues and their teams (test_parsers.ROTO_LEAGUES)
    "1801": "12",
    "2902": "5",
    "20003": "3",
    "50004": "12",
    "51005": "9",
    "91010": "1",
    "210012": "6",
    "83009": "5",
}
EIGHT = [
    parse_settings((ROTO / "live" / f"settings_{lid}.html").read_text(), lid, team, "roto")
    for lid, team in ROTO_TEAMS.items()
]
START = datetime(2026, 11, 29, 1, 16, tzinfo=WARSAW)
# Events each pass of 22, 17 minutes apart (01:16-07:13): as 2026-12-03's night, flat for long
# stretches: 9 from the second pass for two hours, a climb to 17, flat for two and a half
# hours, then 18.
SHAPE = [5, 9, 9, 9, 9, 9, 9, 9, 11, 13, 15, 17, 17, 17, 17, 17, 17, 17, 17, 18, 18, 18]
GAINERS = [  # free agents on the recorded list, by team, and nobody free
    ("MIL", "Kyle Kuzma"),
    ("BOS", "Mitchell Robinson"),
    ("BKN", "Noah Clowney"),
    ("DEN", "DeMar DeRozan"),
    ("SAS", "Keldon Johnson"),
    ("IND", "Obi Toppin"),
    ("LAL", "Collin Sexton"),
    ("GSW", "Gui Santos"),
    ("PHX", "Nobody Free"),
]
ADD_ON = 9  # the event two leagues add for, when it first shows (the ninth pass)


def night_events(n: int, at: datetime) -> tuple[Event, ...]:
    """The night's first ``n`` events at ``at``: each reason carries the live clock, which
    changes every pass."""
    out = []
    for i in range(n):
        team, gains = GAINERS[i % len(GAINERS)]
        reason = f"left early: 9 min, {at:%H:%M}"
        out.append(Event("starter_out", f"Starter {i}", 1000 + i, team, f"g{i}", reason, (gains,)))
    return tuple(out)


class NightClaude:
    """Adds for event ``ADD_ON`` in two leagues, dropping their weakest droppable; else
    waits. Its answer follows the packet alone, as a cached one does."""

    def decide(self, league_id, packet, timeout_s, today):
        event = f"starter_out:{1000 + ADD_ON}:g{ADD_ON}"
        if league_id in ("2902", "51005") and event in {e["key"] for e in packet["events"]}:
            (c,) = [c for c in packet["candidates"] if event in c["events"]]
            drop = packet["droppable"][0]["id"]
            return AddAnswer(league_id, c["id"], drop, 5, "medium", "he starts", **SOURCED)
        return AddAnswer(league_id, None, None, 1, "low", "thin evidence")


def a_night(home: Path, nba: dict, cfg: Config) -> tuple[list[list[tuple]], int]:
    w = World(home, trends=QUIET)  # the trends page is read too, once an hour
    w.adviser = NightClaude()
    w.droppable.add("51005", "De'Anthony Melton", FDATE)
    yahoo = Counting(w.store)
    for lg in EIGHT:
        lid = lg.league_id
        yahoo.pages[urls.team(lid, lg.team_id, FDATE)] = (
            ROTO / "live" / f"team_{lid}.html"
        ).read_text()
        yahoo.pages[urls.free_agents(lid)] = yahoo.pages[FA_LIST]
    decided = []
    for k, n in enumerate(SHAPE):
        at = START + k * MIN17
        nba["now"] = night_events(n, at)
        result = w.run(yahoo, cfg=cfg, now=at, opener=Opener(yahoo, leagues=EIGHT))
        assert result.result == "ok" and len(result.decisions) == 8
        decided.append(
            [
                (d.league.league_id, d.decision.add, d.decision.drop, d.decision.reason)
                for d in result.decisions
            ]
        )
    return decided, w.store.count(watch_pages("roto"), TODAY_LOCAL)


def test_a_night_shaped_like_2026_12_03_reads_under_120_pages_and_decides_the_same(home, nba):
    budget = replace(SHADOW, limits=replace(SHADOW.limits, yahoo_daily_pages=600))
    every = replace(budget, adds=replace(budget.adds, reread_minutes=0))
    each_pass, pages_each_pass = a_night(home / "each", nba, every)
    night, pages = a_night(home / "night", nba, budget)
    assert pages_each_pass == 22 * 16 + 6  # every league's two pages, and the trends hourly
    assert pages < 120, pages
    assert night == each_pass
    adds = [(lid, add.name) for p in night for lid, add, _, _ in p if add is not None]
    assert adds == [("2902", "Kyle Kuzma"), ("51005", "Kyle Kuzma")]


# --- Basketball Monster's projections (#75) -------------------------------------------------

BBM_LINE = BbmLine(14.2, 1.8, 4.9, 2.2, 0.7, 0.4, 1.5, 0.47, 11.0, 0.8, 2.4)
BBM_DAY = BbmPage(
    rows=(
        BbmRow("Kyle Kuzma", "MIL", "11", ("SF",), 0.42, 95, 1, BBM_LINE, minutes=33.0),
        BbmRow("Aaron Nesmith", "IND", "12", ("SF",), -0.3, 260, 1, BBM_LINE),
    ),
    game_date=FDATE,
    filter_value="AllPlayers",
    league_value="30101",
    league_options={"30101": "League 2"},
)
BBM_ROS = replace(BBM_DAY, game_date=None)
BBM_CFG = replace(SHADOW, adds=replace(SHADOW.adds, bbm_league_id="30101"))
BBM_SENT = ("GET", "https://basketballmonster.com/dailyprojections.aspx", "sent")


class BbmOpener:
    """The bbm session's opener, with ``source.read`` answering from ``BBM_DAY``/``BBM_ROS``."""

    def __init__(self, monkeypatch, fail: Exception | None = None) -> None:
        self.fail = fail
        self.opened = 0
        self.reads: list[tuple[str, str, date | None]] = []
        monkeypatch.setattr(bbm_reader.source, "read", self.read)

    @contextlib.contextmanager
    def __call__(self):
        self.opened += 1
        yield object(), [BBM_SENT]

    def read(self, session, scope, league, day=None):
        self.reads.append((scope, league, day))
        if self.fail is not None:
            raise self.fail
        return BBM_DAY if scope == "day" else BBM_ROS


def test_a_pass_about_to_ask_claude_reads_bbm_once_and_the_packet_carries_it(home, monkeypatch):
    bbm = BbmOpener(monkeypatch)
    w = World(home)
    result = w.run(cfg=BBM_CFG, bbm=bbm)
    assert bbm.opened == 1 and bbm.reads == [("day", "30101", FDATE), ("ros", "30101", None)]
    (packet,) = w.adviser.packets
    (kuzma,) = packet["candidates"]
    assert (kuzma["bbm_today"]["ref"], kuzma["bbm_today"]["minutes"]) == (f"{KUZMA}:today", 33.0)
    assert kuzma["bbm_ros"]["read_at"] == NOW.isoformat()
    nesmith = next(d for d in packet["droppable"] if d["id"] == NESMITH)
    assert nesmith["bbm_today"]["ref"] == f"{NESMITH}:today"
    assert "rank" not in nesmith["bbm_today"] and "value" not in kuzma["bbm_ros"]
    assert BBM_SENT in result.requests  # the bbm session's requests join the pass's log
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["bbm"] == "ok"
    (d,) = result.decisions
    assert d.decision.add is not None
    # The record keeps what was read: a replay decides on it, BBM never read again.
    ((recorded, decided),) = replay(home / "nights", FDATE, ())
    assert recorded.inputs.projections == BbmProjections(BBM_DAY.rows, NOW, BBM_ROS.rows, NOW)
    again = Adviser()
    replay(home / "nights", FDATE, (), again)
    assert again.packets[0]["candidates"][0]["bbm_today"] == kuzma["bbm_today"]
    assert bbm.opened == 1
    assert adds_runner._decision_json(d)["inputs"]["candidates"][0]["bbm_ros"]["minutes"] == 33.0


def test_a_check_due_after_the_bbm_read_stops_the_pass_before_claude(home, monkeypatch):
    bbm = BbmOpener(monkeypatch)
    w = World(home)
    result = w.run(cfg=BBM_CFG, bbm=bbm, must_yield=lambda: bbm.opened == 1)  # due once read
    assert bbm.opened == 1 and w.adviser.packets == []
    assert result.result == "yielded" and result.decisions == ()
    assert result.unread == ((LID, adds_runner.YIELDED),)
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["bbm"] == "ok"
    ((recorded, decided),) = replay(home / "nights", FDATE, (), Adviser())
    assert recorded.inputs.decide_first == 0 and decided == ()
    assert recorded.inputs.projections == BbmProjections(BBM_DAY.rows, NOW, BBM_ROS.rows, NOW)


def test_a_failed_bbm_read_is_not_tried_again_by_the_next_pass_within_the_hour(home, monkeypatch):
    bbm = BbmOpener(monkeypatch, fail=NeedsLogin("bbm", "logged out of Basketball Monster"))
    w = World(home, adviser=Adviser(NoAnswer("timeout", "no answer in 180s"), ANSWER))
    w.run(cfg=BBM_CFG, bbm=bbm)
    assert bbm.opened == 1 and len(w.alerts) == 1
    bbm.fail = None
    w.run(cfg=BBM_CFG, now=NOW + MIN17, bbm=bbm)
    assert len(w.adviser.packets) == 2  # an add call again ...
    assert bbm.opened == 1 and len(w.alerts) == 1  # ... with no Chrome for BBM, no alert
    assert "bbm_today" not in json.dumps(w.adviser.packets[-1])
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["bbm"] == bbm_reader.NEEDS_LOGIN


def test_a_pass_that_asks_claude_nothing_never_reads_bbm(home, monkeypatch):
    bbm = BbmOpener(monkeypatch)
    w = World(home)
    w.run(cfg=BBM_CFG, opener=Opener(Yahoo(), enter=BrowserBusy()), bbm=bbm)
    assert bbm.opened == 0
    assert "bbm" not in json.loads(w.store.value(adds_runner.LAST_PASS))
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.projections is None


def test_a_pass_logged_out_of_bbm_alerts_and_decides_without_projections(home, monkeypatch):
    bbm = BbmOpener(monkeypatch, fail=NeedsLogin("bbm", "logged out of Basketball Monster"))
    w = World(home)
    result = w.run(cfg=BBM_CFG, bbm=bbm)
    assert result.result == "ok" and result.decisions[0].decision.add is not None
    ((key, _, body, _),) = w.alerts
    assert key == "login:bbm" and "lineups login bbm" in body
    assert "bbm_today" not in json.dumps(w.adviser.packets[0])
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["bbm"] == bbm_reader.NEEDS_LOGIN


def test_a_page_bbm_changed_is_a_status_and_the_pass_goes_on(home, monkeypatch):
    bbm = BbmOpener(monkeypatch, fail=BbmParseError("page", "no player table"))
    w = World(home)
    assert w.run(cfg=BBM_CFG, bbm=bbm).decisions[0].decision.add is not None
    status = json.loads(w.store.value(adds_runner.LAST_PASS))["bbm"]
    assert status.startswith("could not read BBM: ") and "no player table" in status


def test_without_a_bbm_league_bbm_is_never_opened(home, monkeypatch):
    bbm = BbmOpener(monkeypatch)
    w = World(home)
    w.run(bbm=bbm)
    assert bbm.opened == 0
    assert json.loads(w.store.value(adds_runner.LAST_PASS))["bbm"] == bbm_reader.NOT_CONFIGURED


# --- source health (#74) -----------------------------------------------------------------


def test_a_key_file_without_the_key_is_recorded_as_reddit_off(home):
    """3 Dec: every pass logged `scrapecreators: no API key in the configured key file`."""
    key_file = home / "scrapecreators.env"
    key_file.write_text("OTHER=1\n")
    adds = replace(SHADOW.adds, subreddits=["fantasybball"], scrapecreators_key_file=str(key_file))
    w = World(home, posts=(post(30),))
    result = w.run(cfg=replace(SHADOW, adds=adds))
    lines = ["Bluesky: 20 posts", "Reddit: off: no API key", "NBA report: 65 players"]
    lines.append("BBM: not configured")
    assert [h.line for h in result.source_health] == lines  # the X stub reports no line
    folder = home / "nights" / FDATE.isoformat() / "043000"
    out = json.loads((folder / "result.json").read_text())
    assert [h["line"] for h in out["source_health"]] == lines
    (event,) = w.store.events(NOW - timedelta(hours=1), [health.EVENT])
    assert event["payload"]["fdate"] == FDATE.isoformat()
    assert event["payload"]["account"] == "roto"
    assert [h["line"] for h in event["payload"]["sources"]] == lines


def test_a_pass_reads_the_injury_report_records_its_rows_and_its_line(home):
    """#87 acceptance 1 (slice A): a saved report gives rows and its source-health line in a
    watch pass, and the night's recording keeps the rows for a replay. Reference: the
    report's own rows (tests/test_nba_injuries.py reads them off the rendered pages)."""
    w = World(home)
    result = w.run()
    assert "NBA report: 65 players" in [h.line for h in result.source_health]
    # One GET on the report's pinned host, after the posts, in the pass's request log.
    reads = [(m, u) for m, u in w.signal_log() if "ak-static" in u]
    assert reads == [("GET", REPORT_URL)]
    assert ("GET", REPORT_URL, "sent") in result.requests
    (night,) = load_night(home / "nights", FDATE)
    report = night.inputs.injuries
    assert report is not None and len(report.rows) == 65 and report.players == 65
    by = {r.player: r for r in report.rows}
    assert (by["Myles Turner"].team, by["Myles Turner"].status) == ("MIL", "Out")
    assert by["Myles Turner"].reason == "Injury/Illness - Right MCL Sprain"
    assert by["Dejounte Murray"].status == "Questionable"
    (event,) = w.store.events(NOW - timedelta(hours=1), [health.EVENT])
    assert "NBA report: 65 players" in [h["line"] for h in event["payload"]["sources"]]
    # The next pass within the hour gets the kept report back with no request.
    again = w.run(now=NOW + timedelta(minutes=15))
    assert [u for _, u in w.signal_log() if "ak-static" in u] == [REPORT_URL]
    assert "NBA report: 65 players" in [h.line for h in again.source_health]
    later = load_night(home / "nights", FDATE)[-1].inputs.injuries
    assert later == report


def test_a_report_that_cannot_be_read_is_a_failed_line_and_the_pass_goes_on(home):
    w = World(home, posts=(post(30),))
    w.transport.injuries = {REPORT_URL: b"<html>down for maintenance</html>"}
    result = w.run()
    assert result.result == "ok" and len(result.decisions) == 1
    (line,) = [h.line for h in result.source_health if h.source == "NBA report"]
    assert line.startswith("NBA report: failed: could not read the injury report: ")
    (night,) = load_night(home / "nights", FDATE)
    assert night.inputs.injuries is None
    # The next pass within the hour asks the report's host nothing and says what it got.
    again = w.run(now=NOW + timedelta(minutes=15))
    assert len([u for _, u in w.signal_log() if "ak-static" in u]) == 1
    assert line in [h.line for h in again.source_health]


def test_a_check_due_after_the_posts_stops_the_pass_before_the_report(home):
    calls = []

    def must_yield() -> bool:
        calls.append(len(calls))
        return len(calls) > 5  # the scoreboard, the box score, the three post sources

    w = World(home)
    result = w.run(must_yield=must_yield)
    assert len(calls) == 6  # asked once more, before the report
    assert result.result == "yielded"
    assert not any("ak-static" in u for _, u in w.signal_log())
    sources = {h.source for h in result.source_health}
    assert "Bluesky" in sources and "NBA report" not in sources


def test_a_source_that_raises_is_recorded_as_failed(home):
    class Broken:
        name = "X"

        def latest(self, since):
            raise RuntimeError("broke its promise")

    w = World(home, x_sources={"api": lambda adds, store, transport=None: Broken()})
    lines = [h.line for h in w.run().source_health]
    assert lines[0] == "X: failed: broke its promise"


def test_a_pass_that_yields_before_its_sources_logs_no_source_line(home):
    w = World(home)
    result = w.run(must_yield=lambda: True)
    assert result.result == "yielded" and result.source_health == ()
    assert w.store.events(NOW - timedelta(hours=1), [health.EVENT]) == []
    out = json.loads(next((home / "nights").glob("*/*/result.json")).read_text())
    assert out["source_health"] == []


@pytest.mark.parametrize(
    ("fail", "line"),
    [
        (None, "BBM: 2 players"),
        (NeedsLogin("bbm", "logged out"), "BBM: off: needs login: run `lineups login bbm`"),
        (BbmParseError("page", "no player table"), "BBM: failed: "),
    ],
)
def test_bbm_gets_its_own_line_in_the_nights_source_health(home, monkeypatch, fail, line):
    bbm = BbmOpener(monkeypatch, fail=fail)
    w = World(home)
    got = w.run(cfg=BBM_CFG, bbm=bbm).source_health[-1].line
    assert got.startswith(line)
    (event,) = w.store.events(NOW - timedelta(hours=1), [health.EVENT])
    assert event["payload"]["sources"][-1]["line"] == got
    if fail is not None and not isinstance(fail, NeedsLogin):
        assert "no player table" in got and "could not read BBM" not in got


def test_bbm_not_asked_by_any_add_call_is_not_read_and_unset_is_not_configured(home, monkeypatch):
    bbm = BbmOpener(monkeypatch)
    w = World(home)
    busy = w.run(cfg=BBM_CFG, opener=Opener(Yahoo(), enter=BrowserBusy()), bbm=bbm)
    assert busy.source_health[-1] == health.SourceHealth("BBM", "not read", reason="no add call")
    unset = World(home / "unset").run(opener=Opener(Yahoo(), enter=BrowserBusy()), bbm=bbm)
    assert unset.source_health[-1].line == "BBM: not configured"
    assert bbm.opened == 0


# --- who gains in the add decision: rostered_out, two seasons, the cut (#93) ----------------

ROLLINS = 1641705  # an NBA person id, made up
ROLLINS_O = (
    '>Ryan Rollins</a><span class="ysf-player-status Nowrap F-injury Fz-xxs">'
    '<span class="Pstart-sm" title="Out" alt="Out">O</span></span>'
)
ROLLINS_ENTRY = WhoGains(
    ROLLINS,
    "Ryan Rollins",
    "MIL",
    Beneficiaries(
        ("Ryan Rollins",),
        "learned",
        (
            Gain(
                1642000,
                "Kyle Kuzma",
                5,
                9,
                "medium",
                9.5,
                0.03,
                6.0,
                2.0,
                1.5,
                0.4,
                0.2,
                1.1,
                0.8,
                0.04,
                None,
                past_without=4,
                past_with=20,
            ),
        ),
        "learned from 5 games without Ryan Rollins (vs 9 with) this season and 4 games "
        "without Ryan Rollins (vs 20 with) last season, at half weight",
    ),
    5,
    9,
    4,
    20,
    "medium",
)


def rollins_out(w: World) -> Yahoo:
    """The recorded team page with Ryan Rollins (MIL) shown out, a regular of the map whose
    backup is Kyle Kuzma; and the owner's hint that Bobby Portis gains too."""
    # Amen Thompson (HOU), on the roster and not out, is a regular too: never read for it.
    thompson = replace(ROLLINS_ENTRY, person_id=1, player="Amen Thompson", team="HOU")
    GainsMap(w.history.path).replace(
        [ROLLINS_ENTRY, thompson], {"MIL": {ROLLINS: "Ryan Rollins"}}, NOW
    )
    HintStore(paths.hints_file()).add("Ryan Rollins", "Bobby Portis", FDATE, {})
    yahoo = Yahoo()
    team = urls.team(LID, "5", FDATE)
    yahoo.pages[team] = yahoo.pages[team].replace(">Ryan Rollins</a>", ROLLINS_O, 1)
    return yahoo


def test_a_regular_yahoo_shows_out_on_the_roto_roster_reaches_the_add_decision(home):
    w = World(home, posts=(post(30),))
    result = w.run(yahoo=rollins_out(w))
    (rollins,) = [e for e in result.events if e.kind == "rostered_out"]
    assert rollins.key == f"rostered_out:{ROLLINS}:2026-11-28"
    assert rollins.beneficiaries == ("Kyle Kuzma", "Bobby Portis")
    packet = w.adviser.packets[0]
    (event,) = [e for e in packet["events"] if e["kind"] == "rostered_out"]
    assert event["reason"] == "out by Yahoo's status (O) on the owner's own roster"
    assert event["owner_hints"] == ["Bobby Portis"]
    assert event["gains"]["samples"][0]["combined"] == 7.0  # 5 + 4 at half weight
    (kuzma,) = packet["candidates"]
    assert rollins.key in kuzma["events"]
    # No season line of his in an empty history: unestimated, so never cut.
    (estimate,) = [e for e in kuzma["while_out"] if e["event"] == rollins.key]
    assert (estimate["basis"], estimate["pool"]) == ("unestimated", 13 * LEAGUE.num_teams)
    assert result.decisions[0].decision.add.yahoo_id == KUZMA


def test_a_replay_of_a_night_with_a_rostered_out_decides_the_same_and_sends_nothing(home):
    w = World(home, posts=(post(30),))
    night = w.run(yahoo=rollins_out(w))
    assert all(m == "GET" for m, _, _ in night.requests)
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.who_gains == (ROLLINS_ENTRY,)
    assert [(h.out, h.gains, h.until) for h in recorded.inputs.hints] == [
        ("Ryan Rollins", "Bobby Portis", None)
    ]
    assert json.loads((recorded.path / "result.json").read_text())["decisions"][0]["cut"] == []
    sent, read = len(w.transport.requests), list(w.yahoo.log)
    # The map and the hints have changed since: the replay decides on the night's own.
    GainsMap(w.history.path).replace([], {}, NOW)
    HintStore(paths.hints_file()).remove(1)
    passes = replay(home / "nights", FDATE, ())
    assert replay_lines(passes)[0].endswith("[same as the night]")
    asked = Adviser()
    replay(home / "nights", FDATE, (), asked)
    assert any(e["kind"] == "rostered_out" for e in asked.packets[0]["events"])
    assert (len(w.transport.requests), w.yahoo.log) == (sent, read)  # nothing sent


TURNER = 1626167


def turner_rostered_out() -> tuple[WhoGains, str]:
    """Myles Turner (MIL) a regular of the map shown out on the recorded team page, whose
    backup is Mitchell Robinson; and that page."""
    found = ROLLINS_ENTRY.found
    entry = replace(
        ROLLINS_ENTRY,
        person_id=TURNER,
        player="Myles Turner",
        found=replace(
            found, out=("Myles Turner",), gains=(replace(found.gains[0], name="Mitchell Robinson"),)
        ),
    )
    team = (ROTO / "live" / "team_2902.html").read_text()
    return entry, team.replace(
        ">Ryan Rollins</a>", ROLLINS_O.replace("Ryan Rollins", "Myles Turner"), 1
    )


def test_an_add_made_for_a_rostered_out_is_named_on_the_starter_out_the_absence_becomes(home):
    """One absence is one event for the night: Yahoo's O raised it before his game's box
    score did, and the add made for it then stays named once the box score shows him out."""
    entry, team = turner_rostered_out()
    players = backups(Yahoo()).pages[urls.free_agents(LID)]
    early = f"rostered_out:{TURNER}:{FDATE.isoformat()}"

    def decide(games, added_for):
        inputs = PassInputs(
            at=NOW,
            fdate=FDATE,
            games=games,
            posts=(),
            droppable=(Droppable(1, LID, "Aaron Nesmith", "owner", None),),
            leagues=(LeagueRead(LEAGUE, team, players, len(added_for), added_for=added_for),),
            adds_tonight=len(added_for),
            adds_per_league_day=2,
            adds_per_night=None,
            who_gains=(entry,),
        )
        adviser = Adviser()
        events, _ = decide_pass(inputs, (), adviser, timeout_s=1)
        (packet,) = adviser.packets
        return [e.key for e in events if e.person_id == TURNER], packet

    keys, packet = decide((), ())
    assert keys == [early] and "added_tonight" not in packet["events"][0]
    keys, packet = decide((parse_boxscore(BACKUPS_BOX),), (AddedFor(early, "Mitchell Robinson"),))
    assert keys == [TURNER_OUT]  # the box score now has him: the same absence, its own key
    assert turner_in(packet)["added_tonight"] == ["Mitchell Robinson"]


def test_the_starter_out_a_rostered_out_becomes_reads_no_free_agent_list_again(home, nba):
    w = World(home, adviser=Adviser(WAIT))  # no add: the league stays open
    w.run(yahoo=rollins_out(w))  # Turner's event opens Yahoo; Rollins is shown out
    assert w.yahoo.log == [("GET", TEAM_PAGE), ("GET", FA_LIST)]
    rollins = rollins_starter_out()
    nba["now"] = (turner_out(), rollins)  # his box score has him now, the same who gains
    later = w.run(counted(w), now=NOW + MIN17)
    assert [e.key for e in later.events if e.person_id == ROLLINS] == [rollins.key]
    assert w.yahoo.log == []  # the same absence: nothing new to read for
    nba["now"] = (turner_out(), replace(rollins, beneficiaries=("AJ Green",)))
    w.run(counted(w), now=NOW + 2 * MIN17)  # who gains changed: read again
    assert w.yahoo.log == [("GET", FA_LIST)]


def test_a_pass_decides_with_both_seasons_and_a_replay_with_the_games_the_pass_had(
    home, monkeypatch
):
    w = World(home)
    w.history.add(earlier("0022600100", 7))
    w.history.add(earlier("0022500100", 365))
    seen = []
    decide = adds_runner.decide_pass

    def spy(inputs, history, adviser, **kw):
        seen.append(([b.game.game_id for b in history], [b.game.game_id for b in kw["previous"]]))
        return decide(inputs, history, adviser, **kw)

    monkeypatch.setattr(adds_runner, "decide_pass", spy)
    w.run()
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.previous_ids == ("0022500100",)
    w.history.add(earlier("0022500101", 364))  # a later backfill
    replay(home / "nights", FDATE, w.history.seasons(2))
    assert seen == [(["0022600100"], ["0022500100"])] * 2


OTHER = replace(LEAGUE, league_id="777", name="League 777")
FA_777 = urls.free_agents("777")


def rollins_starter_out() -> Event:
    """Ryan Rollins inactive in his game's box score, with his rostered_out's who gains."""
    return Event(
        "starter_out", "Ryan Rollins", ROLLINS, "MIL", MIL_GAME, "inactive", ("Kyle Kuzma",)
    )


@pytest.mark.parametrize("o_in_777", [False, True], ids=["not-rostered", "yielded"])
def test_a_league_that_never_decided_the_absence_reads_its_list_for_its_starter_out(
    home, nba, o_in_777
):
    """League 777 never decided Rollins' absence: it does not roster him, or it does and a
    lineup check stopped the pass before its decision. When his box score makes it a
    starter_out, 777 meets it for the first time and reads its list; 2902, which decided
    his rostered_out, does not."""
    w = World(home, adviser=Adviser(WAIT))
    w.droppable.add("777", "Aaron Nesmith", FDATE)
    yahoo = rollins_out(w)
    page = yahoo.pages[TEAM_PAGE] if o_in_777 else Yahoo().pages[TEAM_PAGE]
    yahoo.pages[urls.team("777", "5", FDATE)] = page
    yahoo.pages[FA_777] = yahoo.pages[FA_LIST]
    leagues = (LEAGUE, OTHER)
    stop = (lambda: bool(w.adviser.packets)) if o_in_777 else (lambda: False)
    first = w.run(yahoo, opener=Opener(yahoo, leagues=leagues), must_yield=stop)
    assert [d.league.league_id for d in first.decisions] == [LID, "777"][: 1 + (not o_in_777)]
    nba["now"] = (turner_out(), rollins_starter_out())
    later = two_leagues(counted(w), "777")
    w.run(later, now=NOW + MIN17, opener=Opener(later, leagues=leagues))
    assert later.log == [("GET", FA_777)]


THOMPSON_O = (
    '>Amen Thompson</a><span class="ysf-player-status Nowrap F-injury Fz-xxs">'
    '<span class="Pstart-sm" title="Out" alt="Out">O</span></span>'
)


def test_a_league_keeps_only_its_own_rostered_out_marks_not_another_leagues(home, nba):
    """2902 shows Ryan Rollins out and 777 shows Amen Thompson out: each decides only its
    own rostered_out. When Rollins' box score makes him a starter_out, 777 meets his absence
    for the first time and reads its list; 2902 does not."""
    w = World(home, adviser=Adviser(WAIT))
    w.droppable.add("777", "Aaron Nesmith", FDATE)
    yahoo = rollins_out(w)
    plain = Yahoo().pages[TEAM_PAGE]
    yahoo.pages[urls.team("777", "5", FDATE)] = plain.replace(">Amen Thompson</a>", THOMPSON_O, 1)
    yahoo.pages[FA_777] = yahoo.pages[FA_LIST]
    leagues = (LEAGUE, OTHER)
    first = w.run(yahoo, opener=Opener(yahoo, leagues=leagues))
    own = {d.league.league_id: sorted(e.player for e in d.rostered) for d in first.decisions}
    assert own == {LID: ["Ryan Rollins"], "777": ["Amen Thompson"]}
    nba["now"] = (turner_out(), rollins_starter_out())
    later = two_leagues(counted(w), "777")
    later.pages[urls.team("777", "5", FDATE)] = yahoo.pages[urls.team("777", "5", FDATE)]
    w.run(later, now=NOW + MIN17, opener=Opener(later, leagues=leagues))
    assert later.log == [("GET", FA_777)]


def turner_seasons(box: dict = BOX, gain: tuple[str, ...] = ("Pete Nance",)) -> list:
    """Myles Turner plays 3 games of ``box`` this season; last season he missed 3, in which
    each of ``gain`` scored 10 more, and played 3."""

    def turner(box, **line):
        rows = tuple(replace(p, **line) if p.person_id == TURNER else p for p in box.players)
        return replace(box, players=rows)

    def missed(box):
        box = turner(box, status="INACTIVE", not_playing_reason="INACTIVE_INJURY", played=False)
        box = turner(box, minutes=0.0, points=0)
        rows = tuple(replace(p, points=p.points + 10) if p.name in gain else p for p in box.players)
        return replace(box, players=rows)

    return [
        *(turner(earlier(f"00226001{n:02d}", 7 - n, box), minutes=32.0) for n in range(3)),
        *(missed(earlier(f"00225001{n:02d}", 365 - n, box)) for n in range(3)),
        *(turner(earlier(f"00225002{n:02d}", 360 - n, box), minutes=32.0) for n in range(3)),
    ]


def test_a_pass_that_opens_no_yahoo_page_records_a_starter_out_learned_with_last_season(home):
    w = World(home)
    for box in turner_seasons():
        w.history.add(box)
    w.store.bump("pages:roto", TODAY_LOCAL, 280)  # the lineups' reserve: no Yahoo page
    result = w.run()
    assert result.result == adds_runner.PAGE_RESERVE and w.opener.opened == 0
    (turner,) = [e for e in result.events if e.key == TURNER_OUT]
    assert turner.beneficiaries == ("Pete Nance",)  # learned from last season's 3 games
    assert turner.gains.note == (
        "learned from 3 games without Myles Turner (vs 3 with) last season, at half weight"
    )
    (recorded,) = load_night(home / "nights", FDATE)
    (event,) = [
        e
        for e in json.loads((recorded.path / "result.json").read_text())["events"]
        if e["key"] == TURNER_OUT
    ]
    assert event["beneficiaries"] == ["Pete Nance"]


def test_the_nights_record_says_which_learned_backup_the_league_size_cut_left_out(home):
    w = backups_world(home)
    for box in turner_seasons(BACKUPS_BOX, ("Kyle Kuzma", "Mitchell Robinson")):
        w.history.add(box)
    small = replace(LEAGUE, num_teams=1)  # a pool of 13: Kuzma ranks in it, Robinson not
    yahoo = backups(Yahoo())
    result = w.run(yahoo, opener=Opener(yahoo, leagues=(small,)))
    (turner,) = [e for e in result.events if e.key == TURNER_OUT]
    assert turner.beneficiaries == ("Kyle Kuzma", "Mitchell Robinson")  # both learned
    (kuzma,) = w.adviser.packets[0]["candidates"]
    assert (kuzma["name"], kuzma["while_out"][0]["estimate"]) == (
        "Kyle Kuzma",
        "estimated rank 2 vs pool 13",
    )
    (recorded,) = load_night(home / "nights", FDATE)
    assert json.loads((recorded.path / "result.json").read_text())["decisions"][0]["cut"] == [
        "Mitchell Robinson left out for Myles Turner out: estimated rank 19 while he is out, "
        "outside this league's pool of 13"
    ]


def test_a_history_that_fails_decides_by_position_and_the_pass_goes_on(home, monkeypatch, caplog):
    w = World(home)

    def broken(n, teams=None):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(w.history, "seasons", broken)
    with caplog.at_level("WARNING", logger="lineups_agent.adds_runner"):
        result = w.run()
    assert result.result == "ok"
    assert "could not read the seasons (disk I/O error); by position tonight" in caplog.text
    (recorded,) = load_night(home / "nights", FDATE)
    assert (recorded.inputs.history_ids, recorded.inputs.previous_ids) == ((), ())


def test_an_unreadable_hints_file_or_map_costs_only_the_hints_or_rostered_out(
    home, monkeypatch, caplog
):
    w = World(home, posts=(post(30),))
    yahoo = rollins_out(w)
    paths.hints_file().write_text("{not json")

    def broken(self, player):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(GainsMap, "find", broken)
    with caplog.at_level("WARNING", logger="lineups_agent.adds_runner"):
        result = w.run(yahoo=yahoo)
    assert result.result == "ok" and result.decisions[0].decision.add is not None
    assert not any(e.kind == "rostered_out" for e in result.events)
    assert "who-gains hints unreadable" in caplog.text
    assert "who-gains map unreadable (database is locked); no rostered_out tonight" in caplog.text


def test_the_owners_hint_for_a_starter_out_reaches_the_packet_and_reads_the_list_again(home):
    w = World(home, adviser=Adviser(WAIT))  # no add: the league stays open
    w.run()
    assert not any(e["kind"] == "starter_out" for e in w.adviser.packets[0]["events"])
    hints = HintStore(paths.hints_file())
    hints.add("Myles Turner", "Bobby Portis", FDATE, {})  # a name new to who gains
    hints.add("Myles Turner", "Kyle Kuzma", FDATE, {})  # a free agent, by position no backup
    w.run(now=NOW + timedelta(minutes=17))
    assert ("GET", urls.free_agents(LID)) in w.yahoo.log  # who gains changed: read again
    (turner,) = [e for e in w.adviser.packets[-1]["events"] if e["kind"] == "starter_out"]
    assert turner["owner_hints"] == ["Bobby Portis", "Kyle Kuzma"]


def test_a_pass_takes_the_owners_hints_in_force_on_its_fantasy_date_and_not_an_expired_one(
    home,
):
    hints = HintStore(paths.hints_file())
    hints.add(
        "Myles Turner",
        "Bobby Portis",
        FDATE - timedelta(days=3),
        {},
        until=FDATE - timedelta(days=1),
    )
    hints.add("Myles Turner", "Kyle Kuzma", FDATE, {}, until=FDATE)  # its last day
    w = World(home)
    result = w.run()
    (turner,) = [e for e in result.events if e.key == TURNER_OUT]
    assert "Bobby Portis" not in turner.beneficiaries
    (event,) = [e for e in w.adviser.packets[0]["events"] if e["key"] == TURNER_OUT]
    assert event["owner_hints"] == ["Kyle Kuzma"]
    (recorded,) = load_night(home / "nights", FDATE)
    assert [(h.gains, h.until) for h in recorded.inputs.hints] == [("Kyle Kuzma", FDATE)]


def test_a_pass_detects_with_last_season_and_screens_with_the_season_lines(home, monkeypatch):
    World(home).run()
    (recorded,) = load_night(home / "nights", FDATE)
    this = [earlier(f"002260010{n}", 7 - n) for n in range(3)]  # three played: a line
    last = [earlier("0022500100", 365)]
    seen: dict = {}
    detect, screen = adds_runner.detect, adds_runner.screen

    def detecting(games, history, **kw):
        seen["previous"] = kw["previous"]
        return detect(games, history, **kw)

    def screening(events, agents, games=(), **kw):
        seen["screen"] = kw
        return screen(events, agents, games, **kw)

    monkeypatch.setattr(adds_runner, "detect", detecting)
    monkeypatch.setattr(adds_runner, "screen", screening)
    decide_pass(recorded.inputs, this, Adviser(), timeout_s=5, previous=last)
    assert seen["previous"] == last
    assert seen["screen"]["pool"] == 13 * LEAGUE.num_teams
    assert set(seen["screen"]["lines"]) == {
        p.person_id for p in parse_boxscore(BOX).players if p.played
    }


# --- a waiver player worth a claim (#131) ----------------------------------------------------

PORTIS = "5482"  # "W (Dec 5)" in the recorded free-agent page's availability column
# The box score's AJ Green renamed to Bobby Portis, a waiver player of the recorded page,
# who is moved to the Bucks there: a backup of Turner, who left after 15 minutes.
PORTIS_BOX = json.loads(json.dumps(BOX).replace("AJ Green", "Bobby Portis"))
COCKPIT_STATUS = {
    "mode": "shadow",
    "adds_mode": "shadow",
    "alerts": [],
    "daemon": {"state": "running", "heartbeat_age_s": 1},
    "logins": {"h2h": None, "roto": None},
    "claude": {"used_today": 1, "cap": 20},
    "adds": {"last_watch_pass": None, "pages": {"cap": 600}},
}


def on_waivers(yahoo: Yahoo) -> Yahoo:
    url = urls.free_agents(LID)
    assert yahoo.pages[url].count("MIA - PF,C<") == 1  # Portis's row only
    yahoo.pages[url] = yahoo.pages[url].replace("MIA - PF,C<", "MIL - PF,C<")
    return yahoo


def test_a_waiver_backup_of_an_out_starter_is_worth_a_claim_in_the_summary_and_cockpit(home):
    w = World(home)
    w.transport.box = PORTIS_BOX
    (d,) = w.run(on_waivers(Yahoo())).decisions
    assert [(c.agent.yahoo_id, c.event.key) for c in d.claims] == [(PORTIS, TURNER_OUT)]
    assert d.decision.add.yahoo_id == KUZMA  # the free agent is still the add
    assert "Bobby Portis" not in json.dumps(w.adviser.packets)  # Claude is never offered him

    w.run(on_waivers(Yahoo()), now=NOW + timedelta(minutes=15))  # listed again: shown once
    lines = summary_lines(w.store.events(NOW - timedelta(days=1)), FDATE, WARSAW)
    claim = "League 7: worth a claim: Bobby Portis (clears Dec 5), Myles Turner out (04:30)"
    assert lines.count(claim) == 1
    assert lines[-2:] == [claim, "2 watch passes, 0 Yahoo pages"]
    folder = home / "nights" / FDATE.isoformat() / "043000"
    (recorded,) = json.loads((folder / "result.json").read_text())["decisions"]
    assert recorded["claims"] == [
        {"name": "Bobby Portis", "team": "MIL", "clears": "2026-12-05", "out": "Myles Turner"}
    ]

    snap = dashboard.snapshot(w.store, COCKPIT_STATUS, NOW, WARSAW, on_ac=lambda: True)
    (league,) = dashboard.build(snap).leagues
    (view,) = league.claims
    assert (view.line, view.out, view.at) == (
        "worth a claim: Bobby Portis (clears Dec 5)",
        "Myles Turner",
        NOW,
    )


def test_nothing_about_a_waiver_player_reaches_validate_add_the_registered_pair_or_the_guard(
    home, monkeypatch
):
    checked: list[str] = []
    validate = adviser_adds.validate_add

    def spying(*a, **kw):
        checked.append(repr((a, kw)))
        return validate(*a, **kw)

    monkeypatch.setattr(adviser_adds, "validate_add", spying)
    w = live_world(home, posts=(post(30),))
    w.transport.box = PORTIS_BOX
    yahoo = on_waivers(LiveYahoo())
    result = w.run(yahoo, cfg=LIVE)

    (d,) = result.decisions
    assert [c.agent.yahoo_id for c in d.claims] == [PORTIS]  # listed for the owner
    assert (d.outcome, d.saved) == ("saved", True)
    (args,) = checked  # validate_add ran once, on the free agents only
    assert "Bobby Portis" not in args and f"'{PORTIS}'" not in args
    # The pair the session registered, all the guard lets out, and every request sent.
    assert ("EXPECT", f"{LID} {KUZMA} {NESMITH}") in yahoo.log
    assert not any(PORTIS in entry for _, entry in yahoo.log)
    assert not any(PORTIS in url for _, url, _ in result.requests)


def test_a_decision_waiting_on_spent_trend_calls_still_lists_a_waiver_player_worth_a_claim(
    home, no_event
):
    w = trending(home)
    w.run(now=EARLY)
    (recorded,) = load_night(home / "nights", FDATE)
    (read,) = recorded.inputs.leagues
    players = on_waivers(Yahoo()).pages[urls.free_agents(LID)]
    # Turner out, and the box score's Kuzma renamed off the page: Portis, a claim, is the
    # only player on it his absence helps, so the free agents left are tonight's trends alone.
    box = json.loads(json.dumps(PORTIS_BOX).replace("Kyle Kuzma", "Someone Else"))
    spent = replace(
        recorded.inputs,
        games=(parse_boxscore(box),),
        leagues=(replace(read, players_html=players),),
        trends_asked=(),
        trend_calls_left=0,
    )
    adviser = Adviser()
    _, (d,) = decide_pass(spent, (), adviser, timeout_s=1)
    assert d.decision.reason == adds_runner.TREND_CALLS_SPENT and adviser.packets == []
    assert [c.agent.yahoo_id for c in d.claims] == [PORTIS]


def test_a_player_the_agent_dropped_tonight_is_never_listed_back_as_worth_a_claim(home):
    w = World(home)
    w.transport.box = PORTIS_BOX
    w.run(on_waivers(Yahoo()))
    (recorded,) = load_night(home / "nights", FDATE)
    (read,) = recorded.inputs.leagues
    _, (listed,) = decide_pass(recorded.inputs, (), Adviser(), timeout_s=1)
    assert [c.agent.yahoo_id for c in listed.claims] == [PORTIS]
    # A pass's earlier drop tonight, by the name its decision recorded.
    dropped = replace(recorded.inputs, leagues=(replace(read, dropped=("BOBBY PORTIS",)),))
    _, (d,) = decide_pass(dropped, (), Adviser(), timeout_s=1)
    assert d.claims == ()


def test_a_claim_is_recorded_with_no_date_when_the_page_gave_none():
    out = Event("starter_out", "Myles Turner", 1, "MIL", "g1", "out", ("Someone",))
    agent = replace(make_free_agent("Someone", availability="W"), waiver_date=None)
    assert adds_runner._claim_json(Claim(agent, out)) == {
        "name": "Someone",
        "team": "MIL",
        "clears": None,
        "out": "Myles Turner",
    }


def test_a_pass_lists_claims_with_the_same_league_size_cut_as_the_candidates(home, monkeypatch):
    World(home).run()
    (recorded,) = load_night(home / "nights", FDATE)
    this = [earlier(f"002260010{n}", 7 - n) for n in range(3)]  # three played: a line
    seen: dict = {}
    real = adds_runner.claims

    def listing(events, agents, **kw):
        seen.update(kw)
        return real(events, agents, **kw)

    monkeypatch.setattr(adds_runner, "claims", listing)
    decide_pass(recorded.inputs, this, Adviser(), timeout_s=5)
    assert seen["pool"] == 13 * LEAGUE.num_teams
    assert set(seen["lines"]) == {p.person_id for p in parse_boxscore(BOX).players if p.played}


# --- the may_miss event, standing across nights (#147) ---------------------------------------

# The morning the saved injury report was published (08:00 ET): its 07:30 slot is the latest.
REPORT_AT = datetime(2026, 12, 6, 14, 0, tzinfo=WARSAW)
SAVED_REPORT = report_url(datetime(2026, 12, 6, 7, 30, tzinfo=ZoneInfo("America/New_York")))
TURNER_OUT_REPORT = (
    "may miss his team's next games, {}; NBA injury report of 06 Dec 07:30 ET: "
    "Out: Injury/Illness - Right MCL Sprain"
)


@pytest.fixture
def quiet(monkeypatch):
    """No NBA event tonight: a pass reads no Yahoo page, whatever the box score shows."""
    monkeypatch.setattr(adds_runner, "detect", lambda games, history, **kw: ())


def regular_of(person_id: int, player: str, team: str) -> WhoGains:
    """A regular of the map whose backup is a made-up teammate, Carl Backupson."""
    found = ROLLINS_ENTRY.found
    gains = (replace(found.gains[0], name="Carl Backupson"),)
    return replace(
        ROLLINS_ENTRY,
        person_id=person_id,
        player=player,
        team=team,
        found=replace(found, out=(player,), gains=gains),
    )


def turner_regular(w: World) -> None:
    """Myles Turner (MIL; the saved report lists him Out for 6 Dec, and the stored box scores
    have him a Buck) a regular of the map whose backup is Carl Backupson, and the owner's hint
    that Gus Hinted gains too (both made up)."""
    entry = regular_of(TURNER, "Myles Turner", "MIL")
    GainsMap(w.history.path).replace([entry], {"MIL": {TURNER: "Myles Turner"}}, NOW)
    HintStore(paths.hints_file()).add("Myles Turner", "Gus Hinted", FDATE, {})
    w.transport.injuries = {SAVED_REPORT: INJURIES}


def mil_game(game_id: str, tip: datetime, turner_plays: bool) -> NbaBoxScore:
    """The recorded Bucks box score as a later game, Turner inactive unless he plays."""
    b = parse_boxscore(BOX)
    out = {"played": False, "minutes": 0.0, "status": "INACTIVE"}
    players = tuple(
        p if p.person_id != TURNER or turner_plays else replace(p, **out) for p in b.players
    )
    return replace(
        b, game=replace(b.game, game_id=game_id, tip=tip.astimezone(UTC)), players=players
    )


def test_the_saved_report_listing_a_regular_out_gives_a_may_miss_standing_across_nights(
    home, quiet
):
    """#87 acceptance 1 and 3. Reference: the report's own row (Myles Turner, MIL, Out for 6
    Dec, Injury/Illness - Right MCL Sprain) and the box scores the test adds."""
    w = World(home)
    turner_regular(w)
    first = w.run(now=REPORT_AT)
    assert "NBA report: 65 players" in [h.line for h in first.source_health]
    (e,) = first.may_miss
    assert (e.kind, e.player, e.team) == ("may_miss", "Myles Turner", "MIL")
    assert e.reason == TURNER_OUT_REPORT.format("no game missed yet")
    assert e.beneficiaries == ("Carl Backupson", "Gus Hinted")
    # An event the add decides on (#148): the pass reads the league's team page.
    fdate = fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz)
    assert w.yahoo.log == [("GET", urls.team(LID, "5", fdate))]
    (recorded,) = load_night(home / "nights", fdate)
    out = json.loads((recorded.path / "result.json").read_text())
    assert [m["key"] for m in out["may_miss"]] == [e.key]

    # The next night: the report is not read again (none published since), and his team
    # played without him: it stands, one game missed.
    w.history.add(mil_game("0022600400", datetime(2026, 12, 7, 1, 0, tzinfo=UTC), False))
    second = w.run(now=REPORT_AT + timedelta(days=1))
    (e2,) = second.may_miss
    assert e2.key == e.key and e2.reason == TURNER_OUT_REPORT.format("1 game missed")
    # A night he plays ends it.
    w.history.add(mil_game("0022600401", datetime(2026, 12, 8, 1, 0, tzinfo=UTC), True))
    assert w.run(now=REPORT_AT + timedelta(days=2)).may_miss == ()
    assert json.loads(w.store.value(adds_runner.STANDING)) == []


def test_fourteen_days_with_no_game_and_no_source_end_a_may_miss(home, quiet):
    w = World(home)
    turner_regular(w)
    assert len(w.run(now=REPORT_AT).may_miss) == 1
    assert len(w.run(now=REPORT_AT + timedelta(days=13)).may_miss) == 1
    assert w.run(now=REPORT_AT + timedelta(days=14)).may_miss == ()


IRVING = 202681  # NBA.com's person id; Dallas in the box scores of 5 Dec 2026
IRVING_POST = (
    "May: Kyrie Irving suffered a back contusion after diving into the stands for a loose ball. "
    "Irving had 16 PTS on 6-19 FG in 30 MIN tonight."
)


def test_the_irving_post_read_as_an_underdognba_post_gives_a_may_miss(home, quiet):
    """#87 acceptance 2. Reference: the post's text and the account list (UnderdogNBA is
    one of ``x_filtered_accounts``)."""
    irving = post(60, IRVING_POST)
    w = World(home, posts=(irving,))
    regular = regular_of(IRVING, "Kyrie Irving", "DAL")
    GainsMap(w.history.path).replace([regular], {}, NOW)
    (e,) = w.run().may_miss
    assert (e.player, e.team) == ("Kyrie Irving", "DAL")
    assert e.reason == (
        "may miss his team's next games, no game missed yet; post 60 by UnderdogNBA "
        f'({irving.posted_at:%d %b %H:%M} UTC): "{IRVING_POST}"'
    )
    # The same words from an account the agent does not read raise nothing.
    w2 = World(home / "other", posts=(replace(irving, author="someone"),))
    GainsMap(w2.history.path).replace([regular], {}, NOW)
    assert w2.run().may_miss == ()


def test_the_night_summary_and_the_cockpit_show_a_may_miss_with_its_source(home, quiet):
    w = World(home)
    turner_regular(w)
    w.run(now=REPORT_AT)
    w.run(now=REPORT_AT + timedelta(minutes=17))  # unchanged: logged once
    fdate = fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz)
    logged = w.store.events(REPORT_AT - timedelta(days=1), [adds_runner.MAY_MISS])
    assert len(logged) == 1
    lines = summary_lines(w.store.events(REPORT_AT - timedelta(days=1)), fdate, WARSAW)
    expected = TURNER_OUT_REPORT.format("no game missed yet")
    assert f"Myles Turner (MIL) {expected}; Carl Backupson, Gus Hinted gain" in lines
    snap = dashboard.snapshot(w.store, COCKPIT_STATUS, REPORT_AT, WARSAW, on_ac=lambda: True)
    (absence,) = dashboard.build(snap).out_tonight
    assert (absence.player, absence.team, absence.may_miss, absence.yours) == (
        "Myles Turner",
        "MIL",
        True,
        False,
    )
    assert absence.reason == expected
    # The next fantasy date logs it again, so that night's summary has it too.
    w.run(now=REPORT_AT + timedelta(days=1))
    assert len(w.store.events(REPORT_AT - timedelta(days=1), [adds_runner.MAY_MISS])) == 2


def test_a_starter_out_the_add_calls_saw_takes_the_may_misss_place_that_night(home, nba):
    """Tonight's box score makes Turner a starter_out (he left early, Kyle Kuzma his backup)
    while the report's may_miss for him stands: the night shows the starter_out the add call
    saw, and the may_miss stays."""
    w = World(home)
    turner_regular(w)
    fdate = fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz)
    yahoo = Yahoo()
    yahoo.pages[urls.team(LID, "5", fdate)] = yahoo.pages[TEAM_PAGE]
    result = w.run(yahoo, now=REPORT_AT)
    assert w.adviser.packets  # the add call saw it
    assert any(e.kind == "starter_out" and e.player == "Myles Turner" for e in result.events)
    assert [e.player for e in result.may_miss] == ["Myles Turner"]  # it stands
    lines = summary_lines(w.store.events(REPORT_AT - timedelta(days=1)), fdate, WARSAW)
    assert not any("may miss" in line for line in lines)
    snap = dashboard.snapshot(w.store, COCKPIT_STATUS, REPORT_AT, WARSAW, on_ac=lambda: True)
    (absence,) = dashboard.build(snap).out_tonight
    assert not absence.may_miss and absence.reason.startswith("left early")


def test_with_the_map_empty_or_unreadable_the_may_misses_kept_stay_as_they_are(
    home, quiet, monkeypatch, caplog
):
    w = World(home)
    turner_regular(w)
    w.run(now=REPORT_AT)
    kept = w.store.value(adds_runner.STANDING)

    def locked(self):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(GainsMap, "all", locked)
    assert w.run(now=REPORT_AT + timedelta(days=20)).may_miss == ()
    assert "who-gains map unreadable (database is locked); no may_miss tonight" in caplog.text
    monkeypatch.setattr(GainsMap, "all", lambda self: [])
    assert w.run(now=REPORT_AT + timedelta(days=20)).may_miss == ()
    assert w.store.value(adds_runner.STANDING) == kept


def test_may_misses_kept_in_another_shape_are_dropped_and_the_pass_goes_on(home, quiet, caplog):
    w = World(home)
    turner_regular(w)
    w.store.set_value(adds_runner.STANDING, json.dumps([{"player": "Myles Turner"}]))
    (e,) = w.run(now=REPORT_AT).may_miss
    assert e.player == "Myles Turner"
    assert "may_miss state unreadable" in caplog.text


def test_tonights_box_score_with_him_playing_ends_a_may_miss(home, quiet):
    w = World(home)
    turner_regular(w)
    assert len(w.run(now=REPORT_AT).may_miss) == 1
    later = json.loads(json.dumps(BOX))
    later["game"]["gameTimeUTC"] = "2026-12-07T01:00:00Z"  # tonight's game, after the report
    w.transport.box = later
    assert w.run(now=REPORT_AT + timedelta(days=1)).may_miss == ()


def test_a_pass_with_nothing_standing_logs_no_may_miss_event(home, quiet):
    w = World(home)
    turner_regular(w)
    w.transport.injuries = {}  # no report read
    w.run(now=REPORT_AT)
    w.run(now=REPORT_AT + timedelta(days=1))
    assert w.store.events(REPORT_AT - timedelta(days=1), [adds_runner.MAY_MISS]) == []


def test_the_summary_shows_the_nights_latest_may_misses_each_once():
    def logged(minutes: int, fdate: date, *standing: dict) -> dict:
        payload = {"fdate": fdate.isoformat(), "standing": list(standing)}
        return {
            "kind": adds_runner.MAY_MISS,
            "at": NOW + timedelta(minutes=minutes),
            "payload": payload,
        }

    a = {"player": "Alex Fakename", "team": "MIL", "reason": "may miss A", "beneficiaries": []}
    b = {"player": "Ben Madeup", "team": "DAL", "reason": "may miss B", "beneficiaries": ["Cy"]}
    events = [
        logged(0, FDATE, a, b),
        logged(17, FDATE, a),  # Ben ended
        logged(34, FDATE + timedelta(days=1), b),  # another night's
    ]
    assert summary_lines(events, FDATE, WARSAW) == ["Alex Fakename (MIL) may miss A"]


@pytest.mark.parametrize("kind", ["starter_out", "rostered_out"])
def test_an_absence_an_add_call_saw_takes_the_place_of_his_may_miss_in_the_summary(kind):
    """Matched by name as ``normalize_name`` reads it, and by team."""
    standing = [
        {"player": "Alex Fakename", "team": "MIL", "reason": "may miss A", "beneficiaries": []},
        {"player": "Ben Madeup", "team": "DAL", "reason": "may miss B", "beneficiaries": []},
    ]
    seen = [
        {"kind": kind, "player": "alex  FAKENAME", "team": "MIL"},
        {"kind": kind, "player": "Ben Madeup", "team": "BOS"},  # another team's
        {"kind": "breakout", "player": "Ben Madeup", "team": "DAL"},  # no absence
    ]
    decided = {
        "fdate": FDATE.isoformat(),
        "league": LID,
        "reason": "wait",
        "inputs": {"events": seen},
    }
    events = [
        {
            "kind": adds_runner.MAY_MISS,
            "at": NOW,
            "payload": {"fdate": FDATE.isoformat(), "standing": standing},
        },
        {"kind": adds_runner.DECISION, "at": NOW, "payload": decided},
    ]
    lines = summary_lines(events, FDATE, WARSAW)
    assert [line for line in lines if "may miss" in line] == ["Ben Madeup (DAL) may miss B"]


def test_a_failing_may_miss_step_logs_a_line_and_costs_the_pass_nothing(home, nba, caplog):
    """A corrupt state value fails the display-only step: the night's add decision still runs."""
    w = World(home)
    turner_regular(w)
    w.store.set_value(adds_runner.MAY_MISS_LOGGED, "{not json")
    yahoo = Yahoo()
    yahoo.pages[urls.team(LID, "5", fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz))] = yahoo.pages[
        TEAM_PAGE
    ]
    result = w.run(yahoo, now=REPORT_AT)
    assert result.result == "ok" and result.may_miss == ()
    assert w.adviser.packets and result.decisions[0].decision.add is not None
    assert "may_miss step failed (JSONDecodeError: " in caplog.text
    assert "NBA report: 65 players" in [h.line for h in result.source_health]


def test_the_logged_may_misses_are_the_events_as_the_summary_and_cockpit_read_them(home, quiet):
    w = World(home)
    turner_regular(w)
    (e,) = w.run(now=REPORT_AT).may_miss
    (logged,) = w.store.events(REPORT_AT - timedelta(days=1), [adds_runner.MAY_MISS])
    assert logged["payload"]["standing"] == [adds_runner._event_json(e)]


def test_one_a_report_ended_is_kept_in_state_but_not_shown(home, quiet):
    w = World(home)
    turner_regular(w)
    w.run(now=REPORT_AT)
    (kept,) = json.loads(w.store.value(adds_runner.STANDING))
    ended = {**kept, "ended": (REPORT_AT + timedelta(hours=1)).isoformat()}
    w.store.set_value(adds_runner.STANDING, json.dumps([ended]))
    assert w.run(now=REPORT_AT + timedelta(hours=2)).may_miss == ()
    assert json.loads(w.store.value(adds_runner.STANDING)) == [ended]


# --- the league's standings in the add call (#134) --------------------------------------------

STANDINGS_URL = urls.standings(LID)
STANDINGS_PAGE = (ROTO / "adds" / "standings_2902.html").read_text()
OURS = parse_standings(STANDINGS_PAGE, LID, "5")  # its values: tests/test_parsers.py


def test_an_add_call_reads_its_leagues_standings_and_its_packet_and_record_carry_them(home):
    w = World(home, posts=(post(30),), standings=True)
    result = w.run()

    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA  # the call went on as before
    # One more GET, the classic standings view, at the add call, after the league's pages.
    assert w.yahoo.log == [
        ("GET", urls.team(LID, "5", FDATE)),
        ("GET", urls.free_agents(LID)),
        ("GET", STANDINGS_URL),
    ]
    assert STANDINGS_URL.endswith("/standings?opt_out=1")
    (packet,) = w.adviser.packets
    assert packet["standings"] == standings_view(OURS)
    assert packet["standings_note"] == STANDINGS_NOTE
    assert result.source_health[-1].line == "Yahoo standings: 1 league"
    (logged,) = w.store.events(NOW - timedelta(days=1), [adds_runner.DECISION])
    assert logged["payload"]["inputs"]["standings"] == standings_view(OURS)

    # Recorded, so a replay hands the same standings to the call.
    (recorded,) = load_night(home / "nights", FDATE)
    assert recorded.inputs.standings == (OURS,)
    again = Adviser()
    (_, (redone,)) = replay(home / "nights", FDATE, (), again)[0]
    assert redone.decision.add.yahoo_id == KUZMA
    assert again.packets[0]["standings"] == standings_view(OURS)


def test_a_later_pass_takes_the_nights_standings_with_no_page(home):
    w = World(home, adviser=Adviser(NOBODY), standings=True)
    w.run()
    later = w.run(now=NOW + timedelta(minutes=10))
    assert ("GET", STANDINGS_URL) not in w.yahoo.log  # the second pass's session
    assert len(w.adviser.packets) == 1  # the same packet: Claude is not asked again
    assert later.source_health[-1].line == "Yahoo standings: 1 league"
    assert load_night(home / "nights", FDATE)[-1].inputs.standings == (OURS,)


@pytest.mark.parametrize(
    ("page", "why"),
    [
        (None, "league 2902: roto fetch failed: 404"),
        ("<html><body>Live Standings</body></html>", "missing section#standings-table"),
        (STANDINGS_PAGE.replace("Overall Points</h4>", "Points</h4>"), "no 'Overall Points'"),
    ],
    ids=["not-loaded", "another-page", "changed-layout"],
)
def test_a_standings_page_it_cannot_read_is_a_health_line_and_the_add_still_runs(home, page, why):
    yahoo = Yahoo()
    if page is None:
        del yahoo.pages[STANDINGS_URL]
    else:
        yahoo.pages[STANDINGS_URL] = page
    w = World(home, posts=(post(30),), standings=True)
    result = w.run(yahoo)

    assert result.result == "ok"
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA and d.outcome == "shadow"
    (packet,) = w.adviser.packets
    assert "standings" not in packet and "standings_note" not in packet
    line = result.source_health[-1]
    assert (line.source, line.status) == ("Yahoo standings", "failed")
    assert why in line.reason and line.reason.startswith("league 2902: ")
    (event,) = w.store.events(NOW - timedelta(hours=1), [health.EVENT])
    assert event["payload"]["sources"][-1]["line"] == line.line
    assert load_night(home / "nights", FDATE)[0].inputs.standings == ()
    assert not any(m != "GET" for m, _ in w.yahoo.log)


def test_no_add_call_reads_no_standings(home):
    w = World(home, standings=True)
    w.droppable.remove(w.droppable.all(FDATE)[0].id)  # no drop and no open spot: no call
    result = w.run()
    assert w.adviser.packets == [] and ("GET", STANDINGS_URL) not in w.yahoo.log
    assert result.source_health[-1] == health.SourceHealth(
        "Yahoo standings", "not read", reason="no add call", unit="league"
    )
    busy = World(home / "busy", standings=True)
    out = busy.run(opener=Opener(Yahoo(), enter=BrowserBusy()))
    assert out.source_health[-1].line == "Yahoo standings: not read: no add call"


def test_a_watcher_reads_standings_unless_built_not_to(home):
    assert inspect.signature(AddsWatcher).parameters["standings"].default is True
    off = World(home).run()  # the test World's default: off, and no line
    assert all(h.source != "Yahoo standings" for h in off.source_health)


class Pages:
    """A pass's Yahoo reader: the standings page, or what its fetch raises."""

    def __init__(self, fail: Exception | None = None, page: str = STANDINGS_PAGE) -> None:
        self.fail, self.page, self.urls = fail, page, []

    def fetch(self, url: str) -> PageResult:
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return PageResult(url, url, self.page, NOW)


def test_the_standings_reader_reads_a_league_once_and_keeps_it_for_the_night():
    kept: dict = {}
    pages = Pages()
    first = adds_runner._StandingsReader(pages, kept, NOW)
    assert first(LEAGUE) == OURS and first(LEAGUE) == OURS
    assert pages.urls == [STANDINGS_URL]  # once a pass
    later = adds_runner._StandingsReader(pages, kept, NOW + timedelta(hours=5))
    assert later(LEAGUE) == OURS and pages.urls == [STANDINGS_URL]  # and kept after it
    assert later.health() == health.SourceHealth("Yahoo standings", "ok", 1, unit="league")


@pytest.mark.parametrize(
    ("fail", "status"),
    [
        (FetchFailed("roto", 503), "failed"),
        (ParseError("standings", "missing section#standings-table"), "failed"),
        (PageBudgetExceeded("roto"), "off"),
        (adds_runner.PageReserve("page reserve: 300 of 600"), "off"),
    ],
)
def test_a_failed_standings_read_is_kept_an_hour_then_tried_again(fail, status):
    kept: dict = {}
    pages = Pages(fail)
    reader = adds_runner._StandingsReader(pages, kept, NOW)
    assert reader(LEAGUE) is None and reader(LEAGUE) is None
    line = reader.health()
    assert (line.status, line.count, line.unit) == (status, 0, "league")
    assert line.reason.startswith("league 2902: ")
    soon = adds_runner._StandingsReader(pages, kept, NOW + timedelta(minutes=59))
    assert soon(LEAGUE) is None and len(pages.urls) == 1  # not tried again within the hour
    assert soon.health().status == status
    pages.fail = None
    hour = adds_runner._StandingsReader(pages, kept, NOW + adds_runner.STANDINGS_RETRY)
    assert hour(LEAGUE) == OURS and len(pages.urls) == 2


def test_the_standings_reader_counts_each_league_and_names_the_first_failure():
    other = replace(LEAGUE, league_id="777")
    reader = adds_runner._StandingsReader(Pages(), {}, NOW)
    assert reader(LEAGUE) == OURS
    assert reader(other) is None  # the page holds no team of league 777
    line = reader.health()
    assert (line.status, line.count) == ("failed", 1)
    assert line.reason.startswith("league 777: standings: ")
    assert line.line.startswith("Yahoo standings: 1 league, failed: league 777: ")


def test_a_new_fantasy_date_reads_the_standings_again(home):
    w = World(home, standings=True)
    w.watcher._night_reads(FDATE)
    w.watcher._standings = {LID: adds_runner._KeptStandings(NOW, OURS)}
    w.watcher._night_reads(FDATE)  # the same night: kept
    assert LID in w.watcher._standings
    w.watcher._night_reads(FDATE + timedelta(days=1))
    assert w.watcher._standings == {}


class LoggedOut(Yahoo):
    """A session that loses its login, or its browser, at the standings read."""

    def __init__(self, fail: Exception) -> None:
        super().__init__()
        self.at_standings = fail

    def fetch(self, url: str) -> PageResult:
        if url == STANDINGS_URL:
            self.log.append(("GET", url))
            raise self.at_standings
        return super().fetch(url)


@pytest.mark.parametrize(
    ("fail", "result"),
    [(NeedsLogin("roto", "login page"), "needs_login"), (BrowserBusy(), "browser_busy")],
)
def test_a_login_lost_or_a_busy_browser_at_the_standings_read_ends_the_pass(home, fail, result):
    """Never swallowed: the pass ends on it as on any other page, nothing is handed on, and a
    lost login raises ``login:roto``; the standings line says why, and nothing is kept."""
    w = World(home, standings=True)
    out = w.run(LoggedOut(fail))
    assert out.result == result and out.decisions == ()
    assert w.adviser.packets == []  # the call was not made on a session that failed
    assert [a[0] for a in w.alerts] == (["login:roto"] if result == "needs_login" else [])
    line = out.source_health[-1]
    assert (line.source, line.status) == ("Yahoo standings", "failed")
    assert w.watcher._standings == {}  # the next pass reads them again


def test_after_a_login_lost_at_one_league_the_reader_reads_no_other():
    reader = adds_runner._StandingsReader(Pages(NeedsLogin("roto", "login page")), {}, NOW)
    assert reader(LEAGUE) is None and isinstance(reader.stop, NeedsLogin)
    other = replace(LEAGUE, league_id="777")
    assert reader(other) is None and reader.failed.keys() == {LID}


# --- the add judged over the absence's window (#148) -----------------------------------------

# Made-up Bucks games after the saved report (8:00 ET on 6 Dec), kept as a day pass's schedule
# read keeps them; tonight's 19:30 ET game against Boston has not tipped yet.
MIL_GAMES = (
    ("0022600501", datetime(2026, 12, 7, 0, 30, tzinfo=UTC), "MIL", "BOS"),
    ("0022600502", datetime(2026, 12, 9, 1, 0, tzinfo=UTC), "NYK", "MIL"),
    ("0022600503", datetime(2026, 12, 11, 0, 0, tzinfo=UTC), "MIL", "CHI"),
    ("0022600504", datetime(2026, 12, 12, 0, 30, tzinfo=UTC), "MIA", "MIL"),
    ("0022600505", datetime(2026, 12, 14, 0, 0, tzinfo=UTC), "MIL", "ATL"),
)
WINDOW_DAYS = [
    {"date": "2026-12-06", "opponent": "BOS", "home": True},
    {"date": "2026-12-08", "opponent": "NYK", "home": False},
    {"date": "2026-12-10", "opponent": "CHI", "home": True},
    {"date": "2026-12-11", "opponent": "MIA", "home": False},
]


# The may_miss the saved report raises: Turner's, first raised on 6 Dec (UTC).
TURNER_MAY_MISS = f"may_miss:{TURNER}:2026-12-06"


def keep_schedule(w: World, games=MIL_GAMES) -> None:
    kept = [
        {
            "game_id": gid,
            "status": 1,
            "status_text": "",
            "period": 0,
            "clock": "",
            "tip": tip.isoformat(),
            "home": home,
            "away": away,
        }
        for gid, tip, home, away in games
    ]
    w.store.set_value(adds_runner.SCHEDULE, json.dumps(kept))


def turner_with_kuzma(w: World) -> Yahoo:
    """The saved report's Myles Turner (Out for 6 Dec) a regular whose learned backup is Kyle
    Kuzma, a free agent (MIL) on the recorded free-agent page; the league's pages tonight."""
    found = ROLLINS_ENTRY.found
    entry = replace(
        ROLLINS_ENTRY,
        person_id=TURNER,
        player="Myles Turner",
        found=replace(found, out=("Myles Turner",)),
    )
    GainsMap(w.history.path).replace([entry], {"MIL": {TURNER: "Myles Turner"}}, NOW)
    w.transport.injuries = {SAVED_REPORT: INJURIES}
    yahoo = Yahoo()
    fdate = fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz)
    yahoo.pages[urls.team(LID, "5", fdate)] = yahoo.pages[TEAM_PAGE]
    return yahoo


def window_answer(*sources: Source) -> AddAnswer:
    return replace(ANSWER, reason="Kuzma starts while Turner is out", sources=sources, web=())


def test_a_may_miss_backup_is_judged_over_the_window_citing_the_report_and_replays_alike(
    home, quiet
):
    """#87 acceptance 4. Reference: the saved report's row (Myles Turner, MIL, Out for 6 Dec,
    Injury/Illness - Right MCL Sprain), the Bucks games the test keeps, and the recorded
    free-agent page (Kyle Kuzma, MIL, FA)."""
    said = window_answer(Source("absence", TURNER_MAY_MISS, "Turner out: MCL sprain"))
    w = World(home, adviser=Adviser(said))
    yahoo = turner_with_kuzma(w)
    keep_schedule(w)
    result = w.run(yahoo, now=REPORT_AT)
    (e,) = result.may_miss
    assert e.key == TURNER_MAY_MISS

    (d,) = result.decisions
    assert (d.decision.add.yahoo_id, d.decision.drop.yahoo_id) == (KUZMA, NESMITH)
    assert d.outcome == "shadow" and d.decision.events == (e.key,)
    assert [(s.kind, s.ref, s.verified) for s in d.decision.sources] == [("absence", e.key, True)]
    packet = w.adviser.packets[-1]
    (window,) = packet["windows"]
    assert (window["ref"], window["out"], window["games"]) == (e.key, "Myles Turner", WINDOW_DAYS)
    assert window["source"]["kind"] == "report" and window["source"]["ref"] == SAVED_REPORT
    assert window["source"]["untrusted_text"] == "Out: Injury/Illness - Right MCL Sprain"
    (kuzma,) = packet["candidates"]
    (his,) = kuzma["window"]
    assert (his["ref"], his["games"], his["of"]) == (e.key, 4, 4)
    assert his["dates"] == [g["date"] for g in WINDOW_DAYS]
    assert his["gain"] == ROLLINS_ENTRY.found.lines()[0].replace("Ryan Rollins", "Myles Turner")
    # Kuzma (SF, PF) fills SF, PF, F and Util, each within pace on the recorded team page.
    assert [p["slot"] for p in his["slot_pace"]] == ["SF", "PF", "F", "Util"]
    assert his["games_that_count"] == 4
    assert packet["window_note"]

    # The recorded night, decided again with the answer Claude gave: the same add.
    fdate = fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz)
    ((recorded, (again,)),) = replay(home / "nights", fdate, [])
    assert recorded.inputs.may_miss and recorded.inputs.schedule
    assert again.decision.add.yahoo_id == KUZMA and again.decision.problems == ()
    assert again.decision.packet == d.decision.packet


def test_a_window_add_without_its_absences_source_or_with_no_game_in_it_is_refused(home, quiet):
    """#87 acceptance 4, the refusals: a page the call read is no source of the absence, and
    with no game kept for the Bucks the backup has no game in the window."""
    w = World(home, adviser=Adviser(replace(window_answer(*SOURCED["sources"]), **SOURCED)))
    yahoo = turner_with_kuzma(w)
    keep_schedule(w)
    (d,) = w.run(yahoo, now=REPORT_AT).decisions
    assert d.decision.add is None
    assert d.decision.problems == (NO_WINDOW_SOURCE,)

    said = window_answer(Source("absence", TURNER_MAY_MISS, "Turner out"))
    w2 = World(home / "other", adviser=Adviser(said))
    yahoo = turner_with_kuzma(w2)
    (d,) = w2.run(yahoo, now=REPORT_AT).decisions  # no schedule kept: no game in the window
    assert d.decision.add is None
    assert d.decision.problems == (
        NO_SOURCE,
        f"add {KUZMA} has no game in the window of Myles Turner's absence",
    )


def test_a_day_passs_backfill_keeps_the_games_to_come_for_the_windows(home):
    schedule = (FIX / "nba" / "schedule_orl_2026-27.json").read_bytes()

    class Season(Transport):
        def __call__(self, req, timeout_s):
            if "scheduleLeagueV2" in req.full_url:
                self.requests.append(req)
                return schedule
            return super().__call__(req, timeout_s)

    w = World(home)
    w.transport = Season()
    w.watcher = w.make()
    at = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    w.run(now=at, backfill=True)
    kept = json.loads(w.store.value(adds_runner.SCHEDULE))
    assert kept and all(datetime.fromisoformat(g["tip"]) > at for g in kept)
    # ORL's next game after noon on 3 Jan, as the schedule lists it: v MEM at 23:00 UTC.
    first, *_ = w.watcher._upcoming(at, 2)
    assert (first.game_id, first.home, first.away) == ("0022600504", "ORL", "MEM")
    # A day pass that could not read the schedule keeps the last one.
    w.transport = Transport()
    w.watcher = w.make()
    w.run(now=at, backfill=True)
    assert json.loads(w.store.value(adds_runner.SCHEDULE)) == kept


def test_a_kept_schedule_in_another_shape_gives_no_game(home, caplog):
    w = World(home)
    w.store.set_value(adds_runner.SCHEDULE, '[{"game_id": "1"}]')
    assert w.watcher._upcoming(NOW, 4) == ()
    assert "kept schedule unreadable" in caplog.text


def test_a_starter_out_with_his_may_miss_behind_it_takes_its_place_and_its_window(home, nba):
    """Tonight's box score makes Turner a starter_out while the report's may_miss for him
    stands: the league decides on the starter_out alone, judged over the may_miss's window."""
    starter = turner_out()
    said = window_answer(Source("absence", starter.key, "Turner out: MCL sprain"))
    w = World(home, adviser=Adviser(said))
    yahoo = turner_with_kuzma(w)
    keep_schedule(w)
    result = w.run(yahoo, now=REPORT_AT)
    assert [e.key for e in result.may_miss] == [TURNER_MAY_MISS]  # it stands behind it
    packet = w.adviser.packets[-1]
    assert [e["key"] for e in packet["events"]] == [starter.key]
    (window,) = packet["windows"]
    assert (window["ref"], window["source"]["ref"]) == (starter.key, SAVED_REPORT)
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA and d.decision.events == (starter.key,)


def test_a_rostered_out_with_his_may_miss_behind_it_takes_its_place_and_its_window(home, quiet):
    """Yahoo shows Turner out on the owner's roster while the report's may_miss for him
    stands: the league decides on the rostered_out alone, judged over the may_miss's window."""
    fdate = fantasy_date(REPORT_AT, SHADOW.fantasy_day_tz)
    rostered = f"rostered_out:{TURNER}:{fdate.isoformat()}"
    said = window_answer(Source("absence", rostered, "Turner out: MCL sprain"))
    w = World(home, adviser=Adviser(said))
    yahoo = turner_with_kuzma(w)
    yahoo.pages[urls.team(LID, "5", fdate)] = turner_rostered_out()[1]
    keep_schedule(w)
    result = w.run(yahoo, now=REPORT_AT)
    assert [e.key for e in result.may_miss] == [TURNER_MAY_MISS]  # it stands behind it
    packet = w.adviser.packets[-1]
    assert [e["key"] for e in packet["events"]] == [rostered]
    (window,) = packet["windows"]
    assert (window["ref"], window["source"]["ref"], window["games"]) == (
        rostered,
        SAVED_REPORT,
        WINDOW_DAYS,
    )
    (d,) = result.decisions
    assert d.decision.add.yahoo_id == KUZMA and d.decision.events == (rostered,)


def test_a_team_page_without_its_maximum_games_box_gives_no_pace():
    assert adds_runner._games_played("<html><body></body></html>") == {}
