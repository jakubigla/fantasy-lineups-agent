"""Pass runner: fake session (live fixtures), fake adviser, fake alerts."""

import json
import os
import random
import re
import signal
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from helpers import TZ, make_page, make_row

from lineups_agent import runner
from lineups_agent.adviser.claude import AdviceAnswer
from lineups_agent.browser.session import (
    BrowserBusy,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
    PageResult,
)
from lineups_agent.config import Config
from lineups_agent.dashboard.model import lineup_key
from lineups_agent.engine.h2h import plan_h2h
from lineups_agent.engine.il_swaps import find_swaps
from lineups_agent.engine.manual import user_starters
from lineups_agent.engine.notes import NotesStore
from lineups_agent.models import (
    BENCH,
    IL_SLOTS,
    ChoicePoint,
    Fills,
    FormSnapshot,
    KeptChoices,
    LeagueInfo,
    Plan,
    RosterRow,
    TeamPage,
)
from lineups_agent.notify import Alerts
from lineups_agent.runner import LeagueOutcome, load_leagues, run_pass
from lineups_agent.state import ADD_DROP, ADDS_DECISION, StateStore
from lineups_agent.yahoo import urls
from lineups_agent.yahoo.parsers import lineup_of, parse_settings, parse_team_page

FIX = Path(__file__).parent / "fixtures" / "yahoo"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=TZ)  # before every tip on the fixtures
FDATE = date(2026, 11, 27)  # the fixtures' "tomorrow" pages
NEXT = FDATE + timedelta(days=1)
SINCE = datetime(2026, 1, 1, tzinfo=TZ)

JOHNSON, CARTER = "6562", "6018"  # 51006: Util with a game / BN without one
EDWARDS_IL = "6355"  # 83009: in IL


def fixture(account: str, name: str) -> str:
    return (FIX / account / "live" / name).read_text()


def settings(account: str, league: str, team: str) -> LeagueInfo:
    return parse_settings(fixture(account, f"settings_{league}.html"), league, team, account)


H2H_51006 = settings("h2h", "51006", "9")
H2H_57007 = settings("h2h", "57007", "6")
ROTO_83009 = settings("roto", "83009", "5")


def with_lineup(html: str, lineup: dict[str, str]) -> str:
    """The page with each named player's slot label changed (what Yahoo shows after a save)."""

    def fix(m: re.Match) -> str:
        row = m.group(0)
        pid = re.search(r'data-ys-playerid="(\d+)"', row)
        if pid is None or pid.group(1) not in lineup:
            return row
        slot = lineup[pid.group(1)]
        return re.sub(
            r'(class="pos-label[^"]*" data-pos=")[^"]*("[^>]*>)[^<]*<',
            rf"\g<1>{slot}\g<2>{slot}<",
            row,
            count=1,
        )

    return re.sub(r"<tr\b.*?</tr>", fix, html, flags=re.DOTALL)


def h2h_51006_html() -> str:
    """51006 tomorrow with Johnson (has a game) benched for Carter (no game)."""
    return with_lineup(fixture("h2h", "team_51006_tomorrow.html"), {JOHNSON: "BN", CARTER: "Util"})


WEMBY, SUGGS = "10094", "6516"  # 57007: Util with a game / BN without one


def h2h_57007_html(day: date = FDATE) -> str:
    """57007 with Wembanyama benched for Suggs (no game): five bench players
    with games for four open places, so Claude has a choice."""
    html = with_lineup(fixture("h2h", "team_57007_tomorrow.html"), {WEMBY: "BN", SUGGS: "Util"})
    return html.replace(FDATE.isoformat(), day.isoformat())


def roto_83009_html() -> str:
    """K-view page for 2026-11-27 with ranks and games (the no-op save's response)."""
    return fixture("roto", "team_83009_save_response.html")


def url(league: LeagueInfo, day: date = FDATE) -> str:
    return urls.team(league.league_id, league.team_id, day)


# --- fakes -------------------------------------------------------------------


class FakeSession:
    """Serves HTML per URL; ``respond`` is "apply" (Yahoo saves the fields) or
    "ignore" (Yahoo returns the page unchanged)."""

    def __init__(self, pages=None, respond: str = "apply"):
        self.pages: dict[str, object] = dict(pages or {})
        self.respond = respond
        self.fetched: list[str] = []
        self.submitted: list[tuple[str, list[tuple[str, str]]]] = []
        self.own_teams: frozenset | None = None

    def _serve(self, u: str) -> str:
        value = self.pages[u]
        if isinstance(value, list):  # successive loads
            value = value.pop(0) if len(value) > 1 else value[0]
        if isinstance(value, BaseException):
            raise value
        return value  # type: ignore[return-value]

    def fetch(self, u: str) -> PageResult:
        self.fetched.append(u)
        return PageResult(u, u, self._serve(u), NOW)

    def submit_lineup(self, page_url: str, fields: list[tuple[str, str]]) -> PageResult:
        self.submitted.append((page_url, list(fields)))
        html = self._serve(page_url)
        if self.respond == "apply":
            html = with_lineup(html, {k: v for k, v in fields if k.isdigit()})
            self.pages[page_url] = html
        return PageResult(page_url, page_url, html, NOW)

    def set_own_teams(self, teams: frozenset) -> None:
        self.own_teams = teams


class FakeAlerts:
    def __init__(self):
        self.keys: list[str] = []
        self.bodies: dict[str, str] = {}

    def alert(self, key: str, title: str, body: str, now: datetime) -> bool:
        self.keys.append(key)
        self.bodies[key] = body
        return True


class FakeAdviser:
    """Answers every league by reversing its candidate order (``agree``: keeping the rules'
    order; ``order``: those ids, offered or not), or returns None."""

    def __init__(
        self,
        store: StateStore,
        fail: bool = False,
        agree: bool = False,
        order: tuple[str, ...] | None = None,
    ):
        self.store = store
        self.fail = fail
        self.agree = agree
        self.order = order
        self.calls: list[tuple[dict, int, date]] = []

    def advise(self, packet: dict, timeout_s: int, today: date):
        self.calls.append((packet, timeout_s, today))
        if self.fail:
            self.store.log("claude_fallback", {"reason": "timeout"}, NOW)
            return None
        self.store.log("claude_ok", {}, NOW)
        return {
            part["league_id"]: AdviceAnswer(
                league_id=part["league_id"],
                start_priority=self.order
                if self.order is not None
                else tuple(
                    c["id"]
                    for c in (part["candidates"] if self.agree else reversed(part["candidates"]))
                ),
                bench=(),
                reason="fit",
            )
            for part in packet["leagues"]
        }


class Synthetic:
    """make_page-built pages behind marker HTML, via patched runner parsers."""

    def __init__(self, monkeypatch):
        self.pages: dict[str, tuple[TeamPage, dict | None]] = {}
        real_parse = runner.parse_team_page
        real_broken = runner._roster_missing
        real_gp = runner.parse_games_played

        def parse(html, league_id, team_id, page_date, local_tz):
            if html in self.pages:
                return self.pages[html][0]
            return real_parse(html, league_id, team_id, page_date, local_tz)

        def broken(html):
            return False if html in self.pages else real_broken(html)

        def games_played(html):
            if html in self.pages and self.pages[html][1] is not None:
                return self.pages[html][1]
            return real_gp(html)

        monkeypatch.setattr(runner, "parse_team_page", parse)
        monkeypatch.setattr(runner, "_roster_missing", broken)
        monkeypatch.setattr(runner, "parse_games_played", games_played)

    def add(self, page: TeamPage, gp: dict | None = None) -> str:
        marker = f"<synthetic {len(self.pages)}>"
        self.pages[marker] = (page, gp)
        return marker


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.db")
    yield s
    s.close()


@pytest.fixture
def notes(tmp_path):
    return NotesStore(tmp_path / "notes.json")


@pytest.fixture
def alerts():
    return FakeAlerts()


@pytest.fixture
def synthetic(monkeypatch):
    return Synthetic(monkeypatch)


def form_page(rows, counts, league_id="L1", day=FDATE, **kw) -> TeamPage:
    """make_page with a lineup form, so it validates and can be written."""
    page = make_page(rows, counts, league_id, "1", day=day, **kw)
    form = FormSnapshot(f"/nba/{league_id}/1/editroster", (("date", day.isoformat()),))
    return replace(page, form=form)


def syn_league(league_id: str = "L1") -> LeagueInfo:
    return replace(H2H_51006, league_id=league_id, team_id="1", name=league_id)


def swap_page(a_slot: str, b_slot: str, a_status=None, b_status=None) -> TeamPage:
    """a (rank 10) and b (rank 20) compete for one PG place; both play."""
    rows = [
        make_row("a", ("PG", "BN"), slot=a_slot, status=a_status, tip="20:00", rank=10),
        make_row("b", ("PG", "BN"), slot=b_slot, status=b_status, tip="20:00", rank=20),
    ]
    return form_page(rows, {"PG": 1, "BN": 2})


LIVE = Config(mode="live")
SHADOW = Config(mode="shadow")


def run(session, leagues, store, notes, alerts, cfg=LIVE, adviser=None, **kw):
    account = leagues[0].account if leagues else "h2h"
    return run_pass(
        session,
        account,
        leagues,
        kw.pop("fdates", [FDATE]),
        kw.pop("now", NOW),
        store=store,
        notes=notes,
        adviser=adviser,
        alerts=alerts,
        cfg=cfg,
        **kw,
    )


def only(outcomes: list[LeagueOutcome], league: str, day: date = FDATE):
    (o,) = [o for o in outcomes if o.league_id == league and o.fdate == day]
    return o


def events(store, kind):
    return [e["payload"] for e in store.events(SINCE, kinds=[kind])]


# --- the brief's tests ---------------------------------------------------------


# The 83009 fixture is a 20-team league (floor 150). Charles Bassey (158)
# starts at C with a game, so he keeps his slot; as the agent's own fill he
# would sit while players with no game hold active slots.
BASSEY = "6595"
BASSEY_SAT = (
    "sat below the top-150 floor although a slot was open: Charles Bassey (158). "
    "Add a start note to play one"
)


def test_real_roto_page_reports_floor_sit(store, notes, alerts):
    store.save_fills("83009", FDATE, Fills(frozenset({BASSEY}), frozenset()))
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    o = only(run(session, [ROTO_83009], store, notes, alerts, cfg=SHADOW), "83009")
    assert o.problems == [BASSEY_SAT]
    assert any(m.yahoo_id == BASSEY and m.to_slot == "BN" for m in o.moves)


def test_real_roto_page_keeps_below_floor_starter(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    o = only(run(session, [ROTO_83009], store, notes, alerts, cfg=SHADOW), "83009")
    assert o.problems == []
    assert o.moves and all(m.yahoo_id != BASSEY for m in o.moves)


def test_shadow_mode_never_submits(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    out = run(session, [ROTO_83009], store, notes, alerts, cfg=SHADOW)
    o = only(out, "83009")
    assert session.submitted == []
    assert o.shadow and not o.wrote and o.moves
    assert store.saved_lineup("83009", FDATE) is None


def test_live_writes_and_verifies(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    out = run(session, [ROTO_83009], store, notes, alerts)
    o = only(out, "83009")
    assert len(session.submitted) == 1
    assert o.wrote and not o.shadow and o.problems == [] and o.moves
    saved = store.saved_lineup("83009", FDATE)
    after = lineup_of(parse_team_page(session.pages[url(ROTO_83009)], "83009", "5", FDATE, TZ))
    assert saved == after
    assert store.count("writes:83009", FDATE) == 1
    assert alerts.keys == []


def test_save_mismatch_retries_once_then_alerts(store, notes, alerts):
    session = FakeSession({url(H2H_51006): h2h_51006_html()}, respond="ignore")
    out = run(session, [H2H_51006], store, notes, alerts)
    o = only(out, "51006")
    assert len(session.submitted) == 2
    assert not o.wrote and o.problems
    assert "save_failed:51006" in alerts.keys
    assert store.count("writes:51006", FDATE) == 2  # each submit counts
    assert store.saved_lineup("51006", FDATE) is None


def test_needs_login_alerts_once_and_skips_account(store, notes):
    sent: list[tuple[str, str]] = []
    real = Alerts(store, notifier=lambda title, body: sent.append((title, body)))
    session = FakeSession({url(H2H_51006): NeedsLogin("h2h", "redirected to login")})
    for minutes in (0, 30):
        out = run(
            session,
            [H2H_51006, H2H_57007],
            store,
            notes,
            real,
            now=NOW + timedelta(minutes=minutes),
        )
        assert out == []
    assert len(sent) == 1
    assert [e["key"] for e in events(store, "alert")] == ["login:h2h", "login:h2h"]
    assert [p["result"] for p in events(store, "pass")] == ["needs_login"] * 2
    assert url(H2H_57007) not in session.fetched  # the pass stopped


def test_presets_are_rules_only(store, notes, alerts):
    session = FakeSession(
        {url(H2H_57007): h2h_57007_html(), url(H2H_57007, NEXT): h2h_57007_html(NEXT)}
    )
    adviser = FakeAdviser(store)
    out = run(
        session,
        [H2H_57007],
        store,
        notes,
        alerts,
        cfg=SHADOW,
        adviser=adviser,
        fdates=[FDATE, NEXT],
    )
    assert len(adviser.calls) == 1
    packet, timeout, _ = adviser.calls[0]
    assert [p["league_id"] for p in packet["leagues"]] == ["57007"]
    assert timeout == SHADOW.claude.day_timeout_s
    today, preset = only(out, "57007"), only(out, "57007", NEXT)
    assert today.used_claude and today.fallback_reason is None
    assert not preset.used_claude and preset.fallback_reason == "preset"
    # the pre-set date was planned by the rules only
    page = parse_team_page(h2h_57007_html(NEXT), "57007", "6", NEXT, TZ)
    rules = plan_h2h(page, NOW, notes, NEXT, None)
    assert store.saved_lineup("shadow:57007", NEXT) == rules.lineup


def test_cached_answer_reused_without_claude_call(store, notes, alerts):
    session = FakeSession({url(H2H_57007): h2h_57007_html()})
    adviser = FakeAdviser(store)
    first = run(session, [H2H_57007], store, notes, alerts, SHADOW, adviser)
    second = run(session, [H2H_57007], store, notes, alerts, SHADOW, adviser)
    assert len(adviser.calls) == 1
    assert only(first, "57007").used_claude and only(second, "57007").used_claude
    assert only(first, "57007").moves == only(second, "57007").moves


def test_claude_none_uses_fallback_and_fills_slots(store, notes, alerts):
    session = FakeSession({url(H2H_57007): h2h_57007_html()})
    adviser = FakeAdviser(store, fail=True)
    o = only(run(session, [H2H_57007], store, notes, alerts, SHADOW, adviser), "57007")
    assert not o.used_claude and o.fallback_reason == "timeout"
    page = parse_team_page(h2h_57007_html(), "57007", "6", FDATE, TZ)
    rules = plan_h2h(page, NOW, notes, FDATE, None)
    planned = store.saved_lineup("shadow:57007", FDATE)
    assert planned == rules.lineup
    active = sum(n for s, n in page.slot_counts.items() if s != "BN")
    starters = [p for p, s in planned.items() if s != "BN" and s not in IL_SLOTS]
    assert len(starters) == active  # every active slot filled


def test_write_cap_stops_writes(store, notes, alerts):
    for _ in range(12):
        store.bump("writes:51006", FDATE)
    session = FakeSession({url(H2H_51006): h2h_51006_html()})
    o = only(run(session, [H2H_51006], store, notes, alerts), "51006")
    assert session.submitted == []
    assert not o.wrote and o.problems
    assert "write_cap:51006" in alerts.keys


def test_illegal_roster_alerts_no_write(store, notes, alerts, synthetic):
    rows = [make_row("a", ("PG", "BN"), slot="BN", tip="20:00", rank=5)]
    page = make_page(rows, {"PG": 1, "BN": 1}, "L1", day=FDATE, roster_illegal=True)
    league = replace(H2H_51006, league_id="L1", team_id="1")
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == []
    assert "illegal:L1" in alerts.keys
    assert not o.wrote and o.problems


def test_three_claude_fallbacks_alert(store, notes, alerts):
    session = FakeSession({url(H2H_57007): h2h_57007_html()})
    adviser = FakeAdviser(store, fail=True)
    for n in range(3):
        run(session, [H2H_57007], store, notes, alerts, SHADOW, adviser)
        assert ("claude" in alerts.keys) == (n == 2)
    assert "Claude keeps failing; using rules-only lineups" in alerts.bodies["claude"]


def test_claude_success_resets_fallback_run(store, notes, alerts):
    store.log("claude_fallback", {"reason": "timeout"}, NOW - timedelta(hours=2))
    store.log("claude_ok", {}, NOW - timedelta(hours=1))
    store.log("claude_fallback", {"reason": "timeout"}, NOW - timedelta(minutes=30))
    session = FakeSession({url(H2H_57007): h2h_57007_html()})
    run(session, [H2H_57007], store, notes, alerts, SHADOW, FakeAdviser(store, True))
    assert "claude" not in alerts.keys


def test_no_editable_rows_skipped_silently(store, notes, alerts, synthetic):
    rows = [
        make_row("a", (), slot="PG", tip="20:00", locked=True, rank=5),
        make_row("b", (), slot="BN", tip="20:00", locked=True, rank=6),
    ]
    page = make_page(rows, {"PG": 1, "BN": 1}, "L1", day=FDATE)
    league = replace(H2H_51006, league_id="L1", team_id="1")
    session = FakeSession({url(league): synthetic.add(page)})
    out = run(session, [league], store, notes, alerts)
    assert out == [] and alerts.keys == [] and session.submitted == []


# --- controller rulings -------------------------------------------------------


def home_session() -> FakeSession:
    pages = {urls.home(): fixture("h2h", "home.html")}
    for lid in ("51006", "57007", "59008", "210011", "250013"):
        pages[urls.settings(lid)] = fixture("h2h", f"settings_{lid}.html")
    return FakeSession(pages)


def test_load_leagues_reads_home_and_caches_settings_per_day(store):
    session = home_session()
    leagues = load_leagues(session, "h2h", store, FDATE, now=NOW, skip={"59008"})
    assert [lg.league_id for lg in leagues] == ["51006", "57007", "210011", "250013"]
    assert leagues[0] == H2H_51006
    assert ("51006", "9") in session.own_teams and len(session.own_teams) == 5
    assert urls.settings("59008") not in session.fetched

    session.fetched.clear()
    again = load_leagues(session, "h2h", store, FDATE, now=NOW, skip={"59008"})
    assert again == leagues
    assert session.fetched == [urls.home()]  # settings came from the cache

    session.fetched.clear()
    load_leagues(session, "h2h", store, NEXT, now=NOW)
    assert urls.settings("51006") in session.fetched  # a new day reads them again


def test_run_pass_skips_configured_leagues(store, notes, alerts):
    session = FakeSession({url(H2H_51006): h2h_51006_html()})
    cfg = replace(LIVE, skip_leagues={"51006"})
    assert run(session, [H2H_51006], store, notes, alerts, cfg) == []
    assert session.fetched == []


def test_broken_page_retried_once(store, notes, alerts):
    broken = fixture("roto", "error_report_iframe.html")
    session = FakeSession({url(ROTO_83009): [broken, roto_83009_html()]})
    o = only(run(session, [ROTO_83009], store, notes, alerts, SHADOW), "83009")
    assert session.fetched == [url(ROTO_83009)] * 2
    assert o.problems == [] and o.moves


def test_broken_page_twice_skips_league_and_alerts(store, notes, alerts):
    broken = fixture("roto", "error_report_iframe.html")
    other = replace(ROTO_83009, league_id="L2")
    session = FakeSession({url(ROTO_83009): broken, url(other): roto_83009_html()}, respond="apply")
    out = run(session, [ROTO_83009, other], store, notes, alerts, SHADOW)
    assert session.fetched.count(url(ROTO_83009)) == 2
    assert "fetch:83009" in alerts.keys
    assert only(out, "83009").problems
    assert only(out, "L2").moves  # the next league still ran
    assert any(e["league"] == "83009" for e in events(store, "fetch_failed"))


PREDRAFT = fixture("roto", "team_60014_predraft.html")  # before the league's draft (#175)
ROTO_PREDRAFT = replace(ROTO_83009, league_id="60014", team_id="7", name="League 1")


def test_a_league_that_hasnt_drafted_is_loaded_once_and_skipped_without_a_fetch_alert(
    store, notes, alerts
):
    other = replace(ROTO_83009, league_id="L2")
    session = FakeSession({url(ROTO_PREDRAFT): PREDRAFT, url(other): roto_83009_html()})
    out = run(session, [ROTO_PREDRAFT, other], store, notes, alerts, LIVE)
    assert session.fetched.count(url(ROTO_PREDRAFT)) == 1  # no reload
    assert not any(u == url(ROTO_PREDRAFT) for u, _ in session.submitted)  # nothing written
    assert [o.league_id for o in out] == ["L2"]  # no outcome: no summary line
    assert alerts.keys == ["not_drafted:60014"]  # no fetch: alert, one quiet line
    assert "League 1: not drafted yet" in alerts.bodies["not_drafted:60014"]
    assert events(store, "fetch_failed") == [] and events(store, "broken_page") == []
    skipped = [e for e in events(store, "league_pass") if e["league"] == "60014"]
    assert skipped == [
        {
            "account": "roto",
            "league": "60014",
            "fdate": FDATE.isoformat(),
            "skipped": "not drafted yet",
        }
    ]


def test_a_league_that_hasnt_drafted_is_skipped_for_the_pass_with_one_alert_a_day(
    store, notes, alerts
):
    session = FakeSession({url(ROTO_PREDRAFT): PREDRAFT})
    for now in (NOW, NOW + timedelta(hours=3), NOW + timedelta(days=1)):
        out = run(
            session, [ROTO_PREDRAFT], store, notes, alerts, SHADOW, fdates=[FDATE, NEXT], now=now
        )
        assert out == []
    assert session.fetched == [url(ROTO_PREDRAFT)] * 3  # one load a pass, no pre-set date
    assert alerts.keys == ["not_drafted:60014"] * 2  # the first pass of each local day


def test_a_pre_draft_page_on_the_reread_after_a_save_fails_as_a_broken_page(
    store, notes, alerts, synthetic
):
    """Only a league's first read may be the pre-draft view: after a save, a page without
    the roster table is a broken load, reloaded once, then a fetch failure as before."""
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "BN", "b": "PG"})
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    session = SynSession(url(league), before, [(PREDRAFT, before)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and session.fetched == [url(league)] * 3
    assert not o.wrote and "fetch:L1" in alerts.keys and "not_drafted:L1" not in alerts.keys


def test_fetch_failed_skips_only_that_league(store, notes, alerts):
    session = FakeSession(
        {
            url(H2H_51006): FetchFailed("h2h", 500),
            url(H2H_57007): h2h_57007_html(),
            url(H2H_57007, NEXT): h2h_57007_html(NEXT),
            url(H2H_51006, NEXT): h2h_51006_html(),
        }
    )
    out = run(
        session,
        [H2H_51006, H2H_57007],
        store,
        notes,
        alerts,
        SHADOW,
        fdates=[FDATE, NEXT],
    )
    assert "fetch:51006" in alerts.keys
    assert url(H2H_51006, NEXT) not in session.fetched  # league skipped for the pass
    assert only(out, "57007").problems == []


def test_browser_busy_stops_pass(store, notes, alerts):
    session = FakeSession({url(H2H_51006): BrowserBusy(), url(H2H_57007): h2h_57007_html()})
    out = run(session, [H2H_51006, H2H_57007], store, notes, alerts, SHADOW)
    assert out == []
    assert url(H2H_57007) not in session.fetched
    assert [p["result"] for p in events(store, "pass")] == ["browser_busy"]


def test_page_budget_alerts_and_stops_pass(store, notes, alerts):
    session = FakeSession(
        {url(H2H_51006): PageBudgetExceeded("h2h"), url(H2H_57007): h2h_57007_html()}
    )
    assert run(session, [H2H_51006, H2H_57007], store, notes, alerts) == []
    assert "budget:h2h" in alerts.keys
    assert url(H2H_57007) not in session.fetched


def test_parse_error_alerts_and_skips_league(store, notes, alerts):
    bad = h2h_51006_html().replace("pos-label", "pos-labelx")
    session = FakeSession({url(H2H_51006): bad, url(H2H_57007): h2h_57007_html()})
    out = run(session, [H2H_51006, H2H_57007], store, notes, alerts, SHADOW)
    assert "parse:51006" in alerts.keys
    assert only(out, "51006").problems
    assert only(out, "57007").problems == []


def test_page_for_another_date_is_not_used(store, notes, alerts):
    # Yahoo served the 11-27 page for an 11-28 request: never plan or write on it.
    session = FakeSession({url(H2H_51006, NEXT): h2h_51006_html()})
    out = run(session, [H2H_51006], store, notes, alerts, fdates=[NEXT])
    assert session.submitted == []
    assert "parse:51006" in alerts.keys and only(out, "51006", NEXT).problems


def test_roto_games_played_from_team_page(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    run(session, [ROTO_83009], store, notes, alerts, SHADOW)
    assert session.fetched == [url(ROTO_83009)]  # no extra page
    assert not any(k.startswith("pace:") for k in alerts.keys)


def roto_league(league_id: str = "R1", teams: int = 100) -> LeagueInfo:
    """Synthetic pages have 2 active slots: 100 teams put the floor at 150."""
    return replace(
        ROTO_83009,
        league_id=league_id,
        team_id="1",
        season_start=FDATE - timedelta(days=60),
        season_end=FDATE + timedelta(days=60),
        num_teams=teams,
    )


def margin_page(league_id: str = "R1") -> TeamPage:
    util = ("Util", "BN")
    rows = [
        make_row("a", util, tip="20:00", rank=120),
        make_row("b", util, tip="20:00", rank=130),
        make_row("c", util, tip="20:00", rank=140),
        make_row("pg", ("PG", "BN"), tip="20:00", rank=110),
    ]
    return make_page(rows, {"PG": 1, "Util": 1, "BN": 3}, league_id, "1", day=FDATE)


def test_roto_games_played_parse_error_warns_pace_unknown(store, notes, alerts, synthetic):
    league = roto_league()
    session = FakeSession({url(league): synthetic.add(margin_page())})
    run(session, [league], store, notes, alerts, SHADOW)
    assert "pace:R1" in alerts.keys


def test_floor_sit_reported_with_pace_behind(store, notes, alerts, synthetic):
    league = roto_league()
    util = ("Util", "BN")
    rows = [
        make_row("good", util, tip="20:00", rank=140),
        make_row("trash", util, tip="20:00", rank=266),
    ]
    page = make_page(rows, {"Util": 2, "BN": 2}, "R1", "1", day=FDATE)
    gp = {"Util": (20, 82)}  # 41 expected at fraction 0.5
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    floor_lines = [p for p in o.problems if p.startswith(("sat ", "Util "))]
    assert floor_lines == [
        (
            "sat below the top-150 floor although a slot was open: trash (266). "
            "Add a start note to play one"
        ),
        "Util behind games-played pace: 20 of 82 played, 41 expected by now",
    ]
    assert "pace:R1" in alerts.keys


def test_floor_sit_on_pace_goes_to_summary_only(store, notes, alerts, synthetic):
    league = roto_league()
    rows = [make_row("trash", ("Util", "BN"), tip="20:00", rank=266)]
    page = make_page(rows, {"Util": 2, "BN": 2}, "R1", "1", day=FDATE)
    session = FakeSession({url(league): synthetic.add(page, {"Util": (40, 82)})})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    sat = [p for p in o.problems if p.startswith(("sat ", "Util "))]
    assert sat == [o.problems[0]] and o.problems[0].endswith(
        "trash (266). Add a start note to play one"
    )
    assert not any(k.startswith("pace:") for k in alerts.keys)


def test_missing_ranks_keeps_lineup_and_alerts(store, notes, alerts):
    # The default-view page has no current-rank column.
    session = FakeSession({url(ROTO_83009): fixture("roto", "team_83009_tomorrow.html")})
    o = only(run(session, [ROTO_83009], store, notes, alerts), "83009")
    assert session.submitted == []
    assert "ranks:83009" in alerts.keys
    assert o.problems and not o.wrote and o.moves == []


def test_packet_carries_slot_types_and_pace(store, notes, alerts, synthetic):
    league = roto_league()
    gp = {"PG": (10, 82), "Util": (60, 82)}  # Util ahead at fraction 0.5
    session = FakeSession({url(league): synthetic.add(margin_page(), gp)})
    adviser = FakeAdviser(store)
    o = only(run(session, [league], store, notes, alerts, SHADOW, adviser), "R1")
    (part,) = adviser.calls[0][0]["leagues"]
    assert part["kind"] == "roto_margin"
    assert part["slot_types"] == ["Util"]
    assert part["pace"] == {
        "fraction": 0.5,
        "slots": {"PG": [10, 82, False], "Util": [60, 82, True]},
    }
    assert o.used_claude
    json.dumps(adviser.calls[0][0])


# --- after a live add (#133) ------------------------------------------------------


def log_add(store, league="R1", fdate=FDATE, add="streamer", saved=True):
    """One watch pass's decision for ``league``, as ``adds_runner`` logs it."""
    payload = {
        "account": "roto",
        "fdate": fdate.isoformat(),
        "league": league,
        "add": {"id": add, "name": add},
        "drop": None,
        "outcome": "saved" if saved else "shadow",
        "sent": saved,
        "saved": saved,
    }
    store.log(ADDS_DECISION, payload, NOW - timedelta(hours=1))


def added_page(gp_util: int) -> tuple[TeamPage, dict]:
    """The user's starter holds one of two Util slots; the streamer the agent just
    added (rank 266, below the floor of 150) sits on BN with a game tonight."""
    rows = [
        make_row("star", ("Util", "BN"), slot="Util", tip="20:00", rank=40),
        make_row("streamer", ("Util", "BN"), tip="20:00", rank=266),
    ]
    return form_page(rows, {"Util": 2, "BN": 2}, league_id="R1"), {"Util": (gp_util, 82)}


def moved(o: LeagueOutcome) -> dict[str, str]:
    return {m.yahoo_id: m.to_slot for m in o.moves}


def test_the_lineup_pass_after_a_live_add_starts_the_added_player(store, notes, alerts, synthetic):
    league = roto_league()
    log_add(store)
    page, gp = added_page(40)  # Util on pace: 40 of 82 at fraction 0.5
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW, only_leagues={"R1"}), "R1")
    assert moved(o) == {"streamer": "Util"}  # the starter stays
    assert not any(p.startswith("sat below") for p in o.problems)


def test_the_added_player_waits_when_pace_forbids_the_slot(store, notes, alerts, synthetic):
    league = roto_league()
    log_add(store)
    page, gp = added_page(60)  # Util ahead: 60 of 82 > 0.5 + 0.03
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    assert moved(o) == {}


@pytest.mark.parametrize(
    "logged",
    [
        {"saved": False},  # shadow, or a save Yahoo did not keep
        {"fdate": FDATE - timedelta(days=1)},  # yesterday's add
        {"league": "R2"},  # another league's
        {"add": "someone"},  # another player
    ],
)
def test_only_an_add_kept_today_in_this_league_lifts_the_floor(
    store, notes, alerts, synthetic, logged
):
    league = roto_league()
    log_add(store, **logged)
    page, gp = added_page(40)
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    assert moved(o) == {}
    assert any(p.startswith("sat below the top-150 floor") for p in o.problems)


def log_once(store, league="R1", fdate=FDATE, add="streamer", saved=True):
    """One ``lineups adds-once`` save in ``league``, as ``adds_once`` logs it."""
    payload = {
        "account": "roto",
        "league": league,
        "add": add,
        "drop": None,
        "fdate": fdate.isoformat(),
        "supervised": True,
        "saved": saved,
        "posts": 1,
        "problem": None,
    }
    store.log(ADD_DROP, payload, NOW - timedelta(hours=1))


def test_an_add_in_a_tomorrow_league_starts_him_on_the_day_he_shows(
    store, notes, alerts, synthetic
):
    # Saved yesterday in a "Daily - Tomorrow" league: he shows on the roster today (#140).
    league = replace(roto_league(), deadline="tomorrow")
    log_add(store, fdate=FDATE - timedelta(days=1))
    page, gp = added_page(40)
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    assert moved(o) == {"streamer": "Util"}  # the starter stays
    assert not any(p.startswith("sat below") for p in o.problems)


def test_an_add_in_a_tomorrow_league_is_not_exempt_on_the_day_it_was_made(
    store, notes, alerts, synthetic
):
    league = replace(roto_league(), deadline="tomorrow")
    log_add(store)  # saved today: he shows tomorrow, so today the floor stands
    page, gp = added_page(40)
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    assert moved(o) == {}
    assert any(p.startswith("sat below the top-150 floor") for p in o.problems)


def test_an_adds_once_add_kept_today_starts_him(store, notes, alerts, synthetic):
    league = roto_league()
    log_once(store)
    page, gp = added_page(40)
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    assert moved(o) == {"streamer": "Util"}


@pytest.mark.parametrize(
    "logged",
    [{"saved": False}, {"saved": None}, {"league": "R2"}, {"fdate": FDATE - timedelta(days=1)}],
    ids=["not-kept", "unconfirmed", "other-league", "yesterday"],
)
def test_an_adds_once_save_not_kept_today_here_leaves_the_floor(
    store, notes, alerts, synthetic, logged
):
    league = roto_league()
    log_once(store, **logged)
    page, gp = added_page(40)
    session = FakeSession({url(league): synthetic.add(page, gp)})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "R1")
    assert moved(o) == {}


def test_claudes_packet_marks_the_added_player(store, notes, alerts, synthetic):
    # Two bench players with a game for one open Util slot: an overflow choice point.
    league = roto_league()
    log_add(store)
    rows = [
        make_row("star", ("Util", "BN"), slot="Util", tip="20:00", rank=40),
        make_row("regular", ("Util", "BN"), tip="20:00", rank=120),
        make_row("streamer", ("Util", "BN"), tip="20:00", rank=266),
    ]
    page = form_page(rows, {"Util": 2, "BN": 2}, league_id="R1")
    session = FakeSession({url(league): synthetic.add(page, {"Util": (40, 82)})})
    adviser = FakeAdviser(store)
    o = only(run(session, [league], store, notes, alerts, SHADOW, adviser), "R1")
    (part,) = adviser.calls[0][0]["leagues"]
    marks = {c["id"]: c.get("just_added") for c in part["candidates"]}
    assert marks == {"regular": None, "streamer": True}
    assert moved(o) == {"streamer": "Util"}  # Claude's order (reversed) starts him
    assert o.used_claude


def test_timeout_follows_pregame(store, notes, alerts, synthetic):
    # A starter is now out and two bench players could replace him: late_swap.
    rows = [
        make_row("s1", ("PG", "BN"), slot="PG", status="O", tip="20:00", rank=1),
        make_row("b1", ("PG", "BN"), tip="21:00", rank=10),
        make_row("b2", ("PG", "BN"), tip="21:00", rank=20),
    ]
    page = make_page(rows, {"PG": 1, "BN": 2}, "L1", "1", day=FDATE)
    league = replace(H2H_51006, league_id="L1", team_id="1")
    for pregame, timeout in ((True, 90), (False, 180)):
        session = FakeSession({url(league): synthetic.add(page)})
        adviser = FakeAdviser(store)
        run(session, [league], store, notes, alerts, SHADOW, adviser, pregame=pregame)
        (call,) = adviser.calls
        assert call[1] == timeout
    assert (SHADOW.claude.pregame_timeout_s, SHADOW.claude.day_timeout_s) == (90, 180)


def test_kept_manual_bench_live(store, notes, alerts, synthetic):
    # The agent had a in PG; the user swapped in b, who also plays.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "PG", "b": "BN"})
    session = FakeSession({url(league): synthetic.add(swap_page("BN", "PG"))})
    for _ in range(2):  # and the next pass still keeps the user's choice
        o = only(run(session, [league], store, notes, alerts), "L1")
        assert o.kept.benched == frozenset({"a"})
        assert session.submitted == [] and o.moves == []
    assert store.saved_lineup("L1", FDATE) == {"a": "PG", "b": "BN"}
    assert alerts.keys == []


def test_shadow_keeps_user_choice_from_real_saved_lineup(store, notes, alerts, synthetic):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "PG", "b": "BN"})
    session = FakeSession({url(league): synthetic.add(swap_page("BN", "PG"))})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "L1")
    assert o.shadow and o.kept.benched == frozenset({"a"}) and o.moves == []
    assert store.saved_lineup("L1", FDATE) == {"a": "PG", "b": "BN"}  # real key untouched


def test_shadow_without_saved_lineup_keeps_nothing(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(swap_page("BN", "PG"))})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "L1")
    assert o.shadow and o.kept.benched == frozenset()
    assert store.saved_lineup("L1", FDATE) is None


def test_shadow_logs_moves_and_plans_under_shadow_key(store, notes, alerts):
    session = FakeSession({url(H2H_51006): h2h_51006_html()})
    o = only(run(session, [H2H_51006], store, notes, alerts, SHADOW), "51006")
    assert o.kept.benched == frozenset() and o.shadow
    assert {(m.yahoo_id, m.to_slot) for m in o.moves} == {
        (JOHNSON, "Util"),
        (CARTER, "BN"),
    }
    planned = store.saved_lineup("shadow:51006", FDATE)
    assert planned[JOHNSON] == "Util" and planned[CARTER] == "BN"
    (logged,) = events(store, "shadow_moves")
    assert logged["league"] == "51006"
    assert {m["id"] for m in logged["moves"]} == {JOHNSON, CARTER}


def test_events_logged_per_pass_and_league(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    run(session, [ROTO_83009], store, notes, alerts)
    assert events(store, "pass") == [{"account": "roto", "result": "ok"}]
    (lp,) = events(store, "league_pass")
    assert lp["league"] == "83009" and lp["fdate"] == FDATE.isoformat()
    assert lp["wrote"] is True and lp["shadow"] is False
    assert lp["problems"] == []
    assert lp["used_claude"] is False and lp["moves"]
    assert set(lp) >= {"fallback_reason"}


def test_il_and_locked_rows_never_posted(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    run(session, [ROTO_83009], store, notes, alerts)
    ((_, fields),) = session.submitted
    names = [n for n, _ in fields]
    assert EDWARDS_IL not in names
    assert names[:5] == ["date", "stat1", "stat2", "crumb", "jsubmit"]


def test_mismatch_then_fresh_plan_already_in_place_counts_as_saved(store, notes, alerts):
    # Yahoo's response shows the old lineup, but a fresh read shows the save landed.
    session = FakeSession({url(H2H_51006): h2h_51006_html()})
    stale = h2h_51006_html()
    real_submit = session.submit_lineup

    def submit(page_url, fields):
        real_submit(page_url, fields)
        return PageResult(page_url, page_url, stale, NOW)

    session.submit_lineup = submit  # type: ignore[method-assign]
    o = only(run(session, [H2H_51006], store, notes, alerts), "51006")
    assert len(session.submitted) == 1
    assert o.wrote and o.problems == []
    assert store.saved_lineup("51006", FDATE)[JOHNSON] == "Util"


def test_only_leagues_filters(store, notes, alerts):
    session = FakeSession({url(H2H_51006): h2h_51006_html(), url(H2H_57007): h2h_57007_html()})
    out = run(
        session,
        [H2H_51006, H2H_57007],
        store,
        notes,
        alerts,
        SHADOW,
        only_leagues={"57007"},
    )
    assert [o.league_id for o in out] == ["57007"]
    assert session.fetched == [url(H2H_57007)]


def test_live_lineup_already_right_saves_baseline(store, notes, alerts, synthetic):
    # Nothing to write, but the lineup is remembered: a later manual bench on
    # Yahoo is then seen as the user's choice.
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(swap_page("PG", "BN"))})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == [] and not o.wrote
    assert store.saved_lineup("L1", FDATE) == {"a": "PG", "b": "BN"}

    session.pages[url(league)] = synthetic.add(swap_page("BN", "PG"))
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.kept.benched == frozenset({"a"}) and session.submitted == []


# --- fix-13-1 ---------------------------------------------------------------


class SynSession:
    """Serves one synthetic page URL; each submit moves Yahoo to the next
    scripted state ``(page now served, response marker or exception)``."""

    def __init__(self, url_: str, serve: str, script=()):
        self.url = url_
        self.serve = serve
        self.script = list(script)
        self.fetched: list[str] = []
        self.submitted: list[list[tuple[str, str]]] = []

    def fetch(self, u: str) -> PageResult:
        self.fetched.append(u)
        return PageResult(u, u, self.serve, NOW)

    def submit_lineup(self, u: str, fields) -> PageResult:
        self.submitted.append(list(fields))
        after, response = self.script.pop(0)
        self.serve = after
        if isinstance(response, BaseException):
            raise response
        return PageResult(u, u, response, NOW)

    def set_own_teams(self, teams) -> None:
        pass


def slots_sent(fields) -> dict[str, str]:
    return {k: v for k, v in fields if k != "date"}


def test_landed_save_with_stale_response_stores_the_submitted_lineup(
    store, notes, alerts, synthetic
):
    # Item 1: the response shows the old lineup, but the save landed.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "BN", "b": "PG"})
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    after = synthetic.add(swap_page("PG", "BN", b_status="O"))
    session = SynSession(url(league), before, [(after, before)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1
    assert o.wrote and o.problems == [] and o.kept == runner._NOTHING_KEPT
    assert store.saved_lineup("L1", FDATE) == {"a": "PG", "b": "BN"}

    # Next pass: a is a late scratch; the agent swaps b in, no override alert.
    scratched = synthetic.add(swap_page("PG", "BN", a_status="O"))
    fixed = synthetic.add(swap_page("BN", "PG", a_status="O"))
    session = SynSession(url(league), scratched, [(fixed, fixed)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert slots_sent(session.submitted[0]) == {"a": "BN", "b": "PG"}
    assert o.wrote and o.kept == runner._NOTHING_KEPT
    assert alerts.keys == []


def test_fetch_failed_after_post_that_landed_counts_as_written(store, notes, alerts, synthetic):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "BN", "b": "PG"})
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    after = synthetic.add(swap_page("PG", "BN", b_status="O"))
    session = SynSession(url(league), before, [(after, FetchFailed("h2h", "timeout"))])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.wrote and o.problems == [] and alerts.keys == []
    assert store.saved_lineup("L1", FDATE) == {"a": "PG", "b": "BN"}


def test_fetch_failed_after_post_that_did_not_land(store, notes, alerts, synthetic):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "BN", "b": "PG"})
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    session = SynSession(url(league), before, [(before, FetchFailed("h2h", 500))])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert not o.wrote and o.problems
    assert "fetch:L1" in alerts.keys
    assert store.saved_lineup("L1", FDATE) == {"a": "BN", "b": "PG"}
    # fix-13-2 item 4: the attempted moves are reported
    assert {(m.yahoo_id, m.to_slot) for m in o.moves} == {("a", "PG"), ("b", "BN")}


def test_rejected_save_is_retried_once_across_passes(store, notes, alerts, synthetic):
    # 2026-11-27: a guard-blocked save was sent again at every pre-game check.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "BN", "b": "PG"})
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    sent = []
    for _ in range(3):
        session = SynSession(
            url(league), before, [(before, FetchFailed("h2h", "blocked by guard"))]
        )
        o = only(run(session, [league], store, notes, alerts), "L1")
        sent.append(len(session.submitted))
        assert not o.wrote
    assert sent == [1, 1, 0]  # the first try and one retry, then no more
    assert any("rejected twice" in p for p in o.problems)
    assert "save_failed:L1" in alerts.keys
    assert {(m.yahoo_id, m.to_slot) for m in o.moves} == {("a", "PG"), ("b", "BN")}

    # A different lineup (the user moved a in, then he was ruled out) may still be sent.
    scratched = synthetic.add(swap_page("PG", "BN", a_status="O"))
    session = SynSession(url(league), scratched, [(scratched, scratched)])
    run(session, [league], store, notes, alerts)
    assert slots_sent(session.submitted[0]) == {"a": "BN", "b": "PG"}


def test_ignored_save_counts_both_tries_of_one_pass(store, notes, alerts, synthetic):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "BN", "b": "PG"})
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    session = SynSession(url(league), before, [(before, before), (before, before)])
    run(session, [league], store, notes, alerts)
    assert len(session.submitted) == 2  # the in-pass retry, as before
    session = SynSession(url(league), before, [(before, before)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and not o.wrote


def four_rows(p="BN", q="BN", x="PG", y="SG"):
    """x and y are out, so p and q take their places."""
    return form_page(
        [
            make_row("p", ("PG", "BN"), slot=p, tip="20:00", rank=1),
            make_row("q", ("SG", "BN"), slot=q, tip="20:00", rank=2),
            make_row("x", ("PG", "BN"), slot=x, status="O", tip="20:00", rank=50),
            make_row("y", ("SG", "BN"), slot=y, status="O", tip="20:00", rank=60),
        ],
        {"PG": 1, "SG": 1, "BN": 2},
    )


def test_partial_save_counts_landed_rows_as_the_agents(store, notes, alerts, synthetic):
    # Items 1 and 8: Yahoo kept only p<->x; the retry moves q<->y.
    league = syn_league()
    start = {"p": "BN", "q": "BN", "x": "PG", "y": "SG"}
    store.save_lineup("L1", FDATE, start)
    before = synthetic.add(four_rows())
    partial = synthetic.add(four_rows(p="PG", x="BN"))
    full = synthetic.add(four_rows(p="PG", q="SG", x="BN", y="BN"))
    session = SynSession(url(league), before, [(partial, before), (full, full)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 2
    assert o.wrote and o.kept == runner._NOTHING_KEPT
    # #126: the pass reports the first save's landed p<->x beside the retry's q<->y
    assert {(m.yahoo_id, m.to_slot) for m in o.moves} == {
        ("p", "PG"),
        ("x", "BN"),
        ("q", "SG"),
        ("y", "BN"),
    }
    assert store.saved_lineup("L1", FDATE) == {
        "p": "PG",
        "q": "SG",
        "x": "BN",
        "y": "BN",
    }


def test_illegal_roster_on_retry_alerts(store, notes, alerts, synthetic):
    league = syn_league()
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    illegal = synthetic.add(replace(swap_page("BN", "PG", b_status="O"), roster_illegal=True))
    session = SynSession(url(league), before, [(illegal, before)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and not o.wrote
    assert "illegal:L1" in alerts.keys


def test_bench_memory_survives_status_flicker(store, notes, alerts, synthetic):
    # Item 7: the user benched a for b; a is O for a while, then healthy again.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "PG", "b": "BN"})
    session = FakeSession({url(league): synthetic.add(swap_page("BN", "PG", a_status="O"))})
    run(session, [league], store, notes, alerts)
    assert store.saved_lineup("L1", FDATE) == {"a": "PG", "b": "BN"}
    session.pages[url(league)] = synthetic.add(swap_page("BN", "PG"))
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.kept.benched == frozenset({"a"})
    assert session.submitted == [] and o.moves == []


def test_response_for_another_date_is_not_a_verified_save(store, notes, alerts, synthetic):
    # Item 9: the response shows the lineup, but for 11-28; Yahoo kept nothing.
    league = syn_league()
    before = synthetic.add(swap_page("BN", "PG", b_status="O"))
    other_day = synthetic.add(
        replace(
            swap_page("PG", "BN", b_status="O"),
            form=FormSnapshot("x", (("date", NEXT.isoformat()),)),
        )
    )
    full = synthetic.add(swap_page("PG", "BN", b_status="O"))
    session = SynSession(url(league), before, [(before, other_day), (full, full)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 2 and o.wrote


def test_load_leagues_logs_at_the_pass_now(store):
    session = home_session()
    session.pages[urls.settings("57007")] = fixture("roto", "error_report_iframe.html")
    leagues = load_leagues(session, "h2h", store, FDATE, now=NOW)
    assert "57007" not in [lg.league_id for lg in leagues]
    (event,) = store.events(SINCE, kinds=["settings_failed"])
    assert event["at"] == NOW and event["payload"]["league"] == "57007"


def test_value_error_from_submit_skips_only_that_league(store, notes, alerts):
    # Item 2: e.g. submit_lineup refusing an IL field.
    class Refusing(FakeSession):
        def submit_lineup(self, page_url, fields):
            if "/51006/" in page_url:
                raise ValueError("lineup fields name IL / IL+ players: ['1']")
            return super().submit_lineup(page_url, fields)

    session = Refusing({url(H2H_51006): h2h_51006_html(), url(ROTO_83009): roto_83009_html()})
    out = run(session, [H2H_51006, ROTO_83009], store, notes, alerts)
    assert "error:51006" in alerts.keys
    assert only(out, "51006").problems and not only(out, "51006").wrote
    assert only(out, "83009").wrote
    assert any(e["league"] == "51006" for e in events(store, "league_error"))
    assert events(store, "pass")[-1]["result"] == "ok"


def test_value_error_from_planner_skips_only_that_league(store, notes, alerts, monkeypatch):
    real = runner.plan_h2h

    def plan(page, *args, **kw):
        if page.league_id == "51006":
            raise ValueError("2 fixed players in PG, capacity 1")
        return real(page, *args, **kw)

    monkeypatch.setattr(runner, "plan_h2h", plan)
    session = FakeSession({url(H2H_51006): h2h_51006_html(), url(H2H_57007): h2h_57007_html()})
    out = run(session, [H2H_51006, H2H_57007], store, notes, alerts, SHADOW)
    assert "error:51006" in alerts.keys
    assert only(out, "57007").problems == []


def test_page_without_form_is_skipped_silently_and_presets_run(store, notes, alerts):
    # Item 3: every row locked and no form: a real page, not a broken load.
    locked = re.sub(
        r"<select\b.*?</select>",
        "",
        fixture("h2h", "team_51006_tomorrow.html"),
        flags=re.DOTALL,
    ).replace('id="roster-edit-form"', 'id="something-else"')
    nxt = h2h_51006_html().replace(FDATE.isoformat(), NEXT.isoformat())
    session = FakeSession({url(H2H_51006): locked, url(H2H_51006, NEXT): nxt})
    out = run(session, [H2H_51006], store, notes, alerts, SHADOW, fdates=[FDATE, NEXT])
    assert session.fetched == [url(H2H_51006), url(H2H_51006, NEXT)]
    assert alerts.keys == []
    assert [(o.league_id, o.fdate) for o in out] == [("51006", NEXT)]


def test_kept_override_alerts(store, notes, alerts, synthetic):
    # Item 4: s (agent's swap-in) is Out; only the hand-benched k can fill PG.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"s": "BN", "k": "PG"})

    def page(s_slot, k_slot):
        return form_page(
            [
                make_row("s", ("PG", "BN"), slot=s_slot, status="O", tip="20:00", rank=5),
                make_row("k", ("PG", "BN"), slot=k_slot, tip="20:00", rank=20),
            ],
            {"PG": 1, "BN": 2},
        )

    before, after = synthetic.add(page("PG", "BN")), synthetic.add(page("BN", "PG"))
    session = SynSession(url(league), before, [(after, after)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert "kept_override:L1" in alerts.keys
    assert o.wrote and {(m.yahoo_id, m.to_slot) for m in o.moves} == {
        ("k", "PG"),
        ("s", "BN"),
    }
    # The summary needs to know whom the plan overrode, by name.
    assert o.kept.benched == {"k"} and o.overridden == {"k"} and o.names == {"k": "k"}


def test_no_replacement_is_a_problem(store, notes, alerts, synthetic):
    league = syn_league()
    rows = [make_row("s", ("PG", "BN"), slot="PG", status="O", tip="20:00", rank=5)]
    session = FakeSession({url(league): synthetic.add(form_page(rows, {"PG": 1, "BN": 1}))})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "L1")
    assert o.problems == ["no replacement for s"]
    assert "unfilled:L1" in alerts.keys


def test_page_budget_result(store, notes, alerts):
    session = FakeSession({url(H2H_51006): PageBudgetExceeded("h2h")})
    run(session, [H2H_51006], store, notes, alerts)
    assert [p["result"] for p in events(store, "pass")] == ["page_budget"]


def test_outcome_reports_the_lineup_submitted_last(store, notes, alerts, synthetic):
    # Item 8: the cap stops the retry; the outcome shows the first submission.
    league = syn_league()
    for _ in range(LIVE.limits.writes_per_league_day - 1):
        store.bump("writes:L1", FDATE)
    before = synthetic.add(four_rows())
    partial = synthetic.add(four_rows(p="PG", x="BN"))
    session = SynSession(url(league), before, [(partial, before)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and not o.wrote
    assert "write_cap:L1" in alerts.keys
    # #126: of the first submission, p<->x is on Yahoo and q<->y is not
    assert {m.yahoo_id for m in o.landed} == {"p", "x"}
    assert {m.yahoo_id for m in o.moves} == {"q", "y"}


# --- fix-13-2 ---------------------------------------------------------------


def kxo_page(k: str, x: str, o: str, o_status=None) -> TeamPage:
    return form_page(
        [
            make_row("k", ("PG", "Util", "BN"), slot=k, tip="20:00", rank=100),
            make_row("x", ("PG", "BN"), slot=x, tip="20:00", rank=10),
            make_row("o", ("Util", "BN"), slot=o, status=o_status, tip="20:00", rank=1),
        ],
        {"PG": 1, "Util": 1, "BN": 2},
    )


def test_hand_start_moved_to_another_slot_is_remembered(store, notes, alerts, synthetic):
    # Item 1: the user starts k in PG by hand; o in Util is then ruled Out.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"k": "BN", "x": "BN", "o": "Util"})
    before = synthetic.add(kxo_page("PG", "BN", "Util", o_status="O"))
    after = synthetic.add(kxo_page("Util", "PG", "BN", o_status="O"))
    session = SynSession(url(league), before, [(after, after)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.wrote and o.kept.started == frozenset({"k"})
    assert slots_sent(session.submitted[0])["k"] == "Util"  # moved, still started
    assert store.saved_lineup("L1", FDATE)["k"] == "BN"

    # o is healthy again: k is still the user's start.
    healthy = synthetic.add(kxo_page("Util", "PG", "BN"))
    final = synthetic.add(kxo_page("PG", "BN", "Util"))
    session = SynSession(url(league), healthy, [(final, final)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.kept.started == frozenset({"k"})
    assert slots_sent(session.submitted[0])["k"] != "BN"


def test_row_in_il_takes_its_il_slot_in_the_baseline(store, notes, alerts, synthetic):
    # Item 2: the user moves a from PG to IL, later from IL back to BN.
    league = syn_league()
    store.save_lineup("L1", FDATE, {"a": "PG", "b": "BN"})

    def page(a_slot, a_status):
        return form_page(
            [
                make_row(
                    "a",
                    ("PG", "BN", "IL"),
                    slot=a_slot,
                    status=a_status,
                    tip="20:00",
                    rank=10,
                ),
                make_row("b", ("PG", "BN"), slot="PG", tip="20:00", rank=20),
            ],
            {"PG": 1, "BN": 1, "IL": 1},
        )

    session = FakeSession({url(league): synthetic.add(page("IL", "INJ"))})
    run(session, [league], store, notes, alerts)
    assert store.saved_lineup("L1", FDATE)["a"] == "IL"

    session.pages[url(league)] = synthetic.add(page("BN", None))
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.kept.benched == frozenset()


def test_warnings_come_from_the_plan_submitted_last(store, notes, alerts, synthetic):
    # Item 3: the first save didn't land; on the re-read a is Out in PG and
    # nobody else can play PG.
    league = syn_league()

    def page(a_status, b, c):
        return form_page(
            [
                make_row("a", ("PG", "BN"), slot="PG", status=a_status, tip="20:00", rank=10),
                make_row("b", ("SG", "BN"), slot=b, tip="20:00", rank=20),
                make_row("c", ("SG", "BN"), slot=c, rank=30),  # no game
            ],
            {"PG": 1, "SG": 1, "BN": 1},
        )

    before = synthetic.add(page(None, "BN", "SG"))
    scratched = synthetic.add(page("O", "BN", "SG"))
    final = synthetic.add(page("O", "SG", "BN"))
    session = SynSession(url(league), before, [(scratched, before), (final, final)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 2 and o.wrote
    assert o.problems == ["no replacement for a"]
    assert "unfilled:L1" in alerts.keys


def test_advise_error_falls_back_to_rules(store, notes, alerts, monkeypatch):
    # Item 5: anything going wrong around Claude leaves the rules plans.
    def broken(*args, **kwargs):
        raise RuntimeError("packet bug")

    monkeypatch.setattr(runner, "build_packet", broken)
    session = FakeSession({url(H2H_57007): h2h_57007_html()})
    adviser = FakeAdviser(store)
    o = only(run(session, [H2H_57007], store, notes, alerts, SHADOW, adviser), "57007")
    assert adviser.calls == []
    assert not o.used_claude and o.fallback_reason == "exit" and o.problems == []
    page = parse_team_page(h2h_57007_html(), "57007", "6", FDATE, TZ)
    assert (
        store.saved_lineup("shadow:57007", FDATE) == plan_h2h(page, NOW, notes, FDATE, None).lineup
    )
    (fb,) = events(store, "claude_fallback")
    assert fb["reason"] == "exit" and "packet bug" in fb["detail"]
    assert events(store, "pass")[-1]["result"] == "ok"


def test_outcome_carries_tip_times_from_the_page(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    o = only(run(session, [ROTO_83009], store, notes, alerts, cfg=SHADOW), "83009")
    page = parse_team_page(roto_83009_html(), "83009", "5", FDATE, TZ)
    expected = sorted({r.game.tip for r in page.rows if r.game is not None})
    assert expected and list(o.tips) == expected
    assert all(t.tzinfo is not None for t in o.tips)


def test_failed_league_outcome_has_unknown_tips(store, notes, alerts):
    session = FakeSession({url(ROTO_83009): FetchFailed("roto", 500)})
    o = only(run(session, [ROTO_83009], store, notes, alerts, cfg=SHADOW), "83009")
    assert o.problems and o.tips is None  # not read: the daemon keeps earlier tips


# --- IL swaps: an out starter goes to IL for a healthy player leaving it ----------

IL_COUNTS = {"PG": 1, "Util": 1, "BN": 2, "IL": 1}


def cade_allen_page(
    cade="Util", allen="IL", x="PG", extra=(), counts=IL_COUNTS, allen_tip="20:00", **kw
):
    """cade is out, allen is healthy, x plays; IL eligibility as Yahoo offers it."""
    rows = [
        make_row("cade", ("PG", "Util", "BN", "IL"), slot=cade, status="O", rank=10),
        make_row("x", ("PG", "Util", "BN"), slot=x, tip="20:00", rank=20),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot=allen, tip=allen_tip, rank=5),
        *extra,
    ]
    return form_page(rows, counts, **kw)


def digit_fields(session) -> dict[str, str]:
    ((_, fields),) = session.submitted
    return {n: v for n, v in fields if n != "date"}  # form_page's only hidden field


def test_il_swap_written_and_verified(store, notes, alerts, synthetic):
    league = syn_league()
    before = synthetic.add(cade_allen_page())
    after = synthetic.add(cade_allen_page(cade="IL", allen="Util"))
    session = FakeSession({url(league): [before, after]})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "allen": "Util"}
    assert o.wrote and o.problems == []
    assert "unfilled:L1" not in alerts.keys
    assert store.saved_lineup("L1", FDATE) == {"cade": "IL", "x": "PG", "allen": "Util"}
    assert {(m.name, m.from_slot, m.to_slot) for m in o.moves} == {
        ("cade", "Util", "IL"),
        ("allen", "IL", "Util"),
    }


def test_il_swap_shadow_logs_moves_only(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(cade_allen_page())})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "L1")
    assert session.submitted == []
    assert {(m.name, m.to_slot) for m in o.moves} == {("cade", "IL"), ("allen", "Util")}


def test_illegal_roster_resolved_by_swap_is_saved(store, notes, alerts, synthetic):
    league = syn_league()
    before = synthetic.add(cade_allen_page(roster_illegal=True))
    after = synthetic.add(cade_allen_page(cade="IL", allen="Util"))
    session = FakeSession({url(league): [before, after]})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and o.wrote
    assert "illegal:L1" not in alerts.keys


def test_illegal_roster_not_resolved_still_skipped(store, notes, alerts, synthetic):
    league = syn_league()
    ben = make_row("ben", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=30)
    page = cade_allen_page(extra=[ben], counts=IL_COUNTS | {"IL": 2}, roster_illegal=True)
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == []
    assert "illegal:L1" in alerts.keys and not o.wrote


def test_two_out_one_il_swaps_one(store, notes, alerts, synthetic):
    league = syn_league()
    dee = make_row("dee", ("PG", "Util", "BN", "IL"), slot="BN", status="O", rank=15)
    before = synthetic.add(cade_allen_page(extra=[dee], counts=IL_COUNTS | {"BN": 3}))
    session = FakeSession({url(league): before}, respond="ignore")
    run(session, [league], store, notes, alerts)
    sent = [{n: v for n, v in f if n != "date"} for _, f in session.submitted]
    assert sent and all(s["cade"] == "IL" and s["dee"] != "IL" for s in sent)


def test_swap_landed_on_reread_counts_as_saved(store, notes, alerts, synthetic):
    league = syn_league()
    before = synthetic.add(cade_allen_page())
    after = synthetic.add(cade_allen_page(cade="IL", allen="Util"))
    # Yahoo's response shows the old page; the re-read shows the swap landed.
    session = FakeSession({url(league): [before, before, after]}, respond="ignore")
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and o.wrote


def test_swap_done_by_hand_not_resent(store, notes, alerts, synthetic):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"cade": "Util", "x": "PG", "allen": "IL"})
    done = synthetic.add(cade_allen_page(cade="IL", allen="Util"))
    session = FakeSession({url(league): done})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == []


def test_swap_that_cannot_fit_is_left_out(store, notes, alerts, synthetic):
    # Full bench, and allen can't play C: the swapped roster can't exist.
    league = syn_league()
    rows = [
        make_row("cout", ("C", "Util", "BN", "IL"), slot="C", status="O", rank=10),
        make_row("pg", ("PG", "Util"), slot="PG", tip="20:00", rank=20),
        make_row("ut", ("PG", "Util"), slot="Util", tip="20:00", rank=30),
        make_row("bn1", ("PG", "BN"), slot="BN", rank=40),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=5),
    ]
    page = form_page(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 1, "IL": 1})
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert "error:L1" not in alerts.keys
    assert "no replacement for cout" in o.problems
    assert all(v not in IL_SLOTS for _, f in session.submitted for _, v in f)


def test_rejected_swap_retried_without_it(store, notes, alerts, synthetic):
    league = syn_league()
    b = make_row("b", ("Util", "BN"), slot="BN", tip="20:00", rank=30)  # can take Util
    page = synthetic.add(cade_allen_page(extra=[b]))
    session = FakeSession({url(league): page}, respond="ignore")
    run(session, [league], store, notes, alerts)
    first, second = ({n: v for n, v in f if n != "date"} for _, f in session.submitted)
    assert first["cade"] == "IL"
    assert "allen" not in second and second["cade"] != "IL"
    run(session, [league], store, notes, alerts)  # a later pass: still no swap
    assert all(dict(f).get("cade") != "IL" for _, f in session.submitted[2:])


# --- an IL swap waits for a date the returning player has a game ---------------------

BOTH = pytest.mark.parametrize("scoring", ["h2h", "roto"])


def il_league(scoring: str) -> LeagueInfo:
    return syn_league() if scoring == "h2h" else roto_league("L1")


def held_lines(o: LeagueOutcome) -> list[str]:
    return [p for p in o.problems if p.startswith("IL swap held")]


@BOTH
def test_swap_held_when_the_returning_player_has_no_game(scoring, store, notes, alerts, synthetic):
    # cade is out on BN, allen is healthy in IL but plays only on NEXT.
    league = il_league(scoring)
    today = synthetic.add(cade_allen_page(cade="BN", allen_tip=None))
    nxt = cade_allen_page(cade="BN", day=NEXT)
    nxt_after = cade_allen_page(cade="IL", allen="Util", day=NEXT)
    session = FakeSession(
        {url(league): today, url(league, NEXT): [synthetic.add(nxt), synthetic.add(nxt_after)]}
    )
    outcomes = run(session, [league], store, notes, alerts, fdates=[FDATE, NEXT])
    o = only(outcomes, "L1")
    assert o.moves == [] and not o.wrote
    assert held_lines(o) == [f"IL swap held: allen has no game until {NEXT}"]
    ((posted, fields),) = session.submitted  # NEXT's own plan swaps on NEXT
    assert posted == url(league, NEXT) and dict(fields)["cade"] == "IL"
    assert held_lines(only(outcomes, "L1", NEXT)) == []
    (held,) = events(store, "il_swap_held")
    assert held == {
        "account": league.account,
        "league": "L1",
        "fdate": FDATE.isoformat(),
        "player": "allen",
        "why": f"has no game until {NEXT}",
    }
    assert not any(k.startswith(("illegal:", "invalid:", "unfilled:")) for k in alerts.keys)


@BOTH
def test_swap_made_when_the_returning_player_has_a_game(scoring, store, notes, alerts, synthetic):
    league = il_league(scoring)
    before = synthetic.add(cade_allen_page(cade="BN"))
    after = synthetic.add(cade_allen_page(cade="IL", allen="Util"))
    session = FakeSession({url(league): [before, after]})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "allen": "Util"}
    assert o.wrote and held_lines(o) == []
    assert {(m.name, m.from_slot, m.to_slot) for m in o.moves} == {
        ("cade", "BN", "IL"),
        ("allen", "IL", "Util"),
    }


def test_one_held_line_per_league_date_and_player(store, notes, alerts, synthetic):
    # The day pass reads three dates and a pre-game check one: both write the
    # first pass's line, so the night's summary keeps one.
    later = NEXT + timedelta(days=1)
    league = syn_league()
    session = FakeSession(
        {
            url(league, d): synthetic.add(cade_allen_page(cade="BN", allen_tip=None, day=d))
            for d in (FDATE, NEXT, later)
        }
    )
    day = only(
        run(session, [league], store, notes, alerts, SHADOW, fdates=[FDATE, NEXT, later]), "L1"
    )
    pre = only(run(session, [league], store, notes, alerts, SHADOW, pregame=True), "L1")
    assert (
        held_lines(day) == held_lines(pre) == [f"IL swap held: allen has no game through {later}"]
    )
    # A next game found once is kept the same way.
    other = syn_league("L2")
    session.pages[url(other)] = synthetic.add(
        cade_allen_page(cade="BN", allen_tip=None, league_id="L2")
    )
    session.pages[url(other, NEXT)] = synthetic.add(
        cade_allen_page(cade="BN", league_id="L2", day=NEXT)
    )
    day = only(run(session, [other], store, notes, alerts, SHADOW, fdates=[FDATE, NEXT]), "L2")
    pre = only(run(session, [other], store, notes, alerts, SHADOW, pregame=True), "L2")
    assert held_lines(day) == held_lines(pre) == [f"IL swap held: allen has no game until {NEXT}"]
    assert session.submitted == []


def test_held_line_survives_a_pass_that_stops(store, notes, alerts, synthetic):
    league = syn_league()
    today = synthetic.add(cade_allen_page(cade="BN", allen_tip=None))
    session = FakeSession({url(league): today, url(league, NEXT): BrowserBusy()})
    o = only(run(session, [league], store, notes, alerts, fdates=[FDATE, NEXT]), "L1")
    assert held_lines(o) == [f"IL swap held: allen has no game through {FDATE}"]


def test_held_line_never_names_an_earlier_date(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession(
        {
            url(league): synthetic.add(cade_allen_page(cade="BN")),
            url(league, NEXT): synthetic.add(cade_allen_page(cade="BN", allen_tip=None, day=NEXT)),
        }
    )
    outcomes = run(session, [league], store, notes, alerts, SHADOW, fdates=[NEXT, FDATE])
    assert held_lines(only(outcomes, "L1", NEXT)) == [
        f"IL swap held: allen has no game through {NEXT}"
    ]


def test_held_swap_on_a_legal_page_never_stops_another_move(
    store, notes, alerts, synthetic, monkeypatch
):
    # Even a plan whose only move is the held swap's out player saves.
    league = syn_league()
    page = cade_allen_page(allen_tip=None)
    lineup = {"cade": "BN", "x": "PG", "allen": "IL"}
    nothing = KeptChoices(frozenset(), frozenset())
    monkeypatch.setattr(runner, "plan_h2h", lambda *a, **k: Plan("L1", lineup, None, nothing, ()))
    after = cade_allen_page(cade="BN", allen_tip=None)
    session = FakeSession({url(league): [synthetic.add(page), synthetic.add(after)]})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert digit_fields(session) == {"cade": "BN", "x": "PG"}
    assert o.wrote and held_lines(o) == [f"IL swap held: allen has no game through {FDATE}"]


def starter(pid: str = "y", slot: str = "Util", tip: str | None = "20:00") -> object:
    """A player of the user's lineup in ``slot``; plays when ``tip`` is set."""
    return make_row(pid, ("PG", "Util", "BN"), slot=slot, tip=tip, rank=40)


@BOTH
def test_swap_held_when_the_returning_player_would_sit(scoring, store, notes, alerts, synthetic):
    # allen plays, but x and y, who play too, hold every slot he can play.
    league = il_league(scoring)
    page = synthetic.add(cade_allen_page(cade="BN", extra=[starter()]))
    session = FakeSession({url(league): page})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == [] and not o.wrote
    assert held_lines(o) == ["IL swap held: allen would sit on the bench"]
    assert not any(k.startswith(("illegal:", "invalid:", "unfilled:")) for k in alerts.keys)


@pytest.mark.parametrize("starts", [True, False])
def test_three_days_swap_only_once_he_starts(starts, store, notes, alerts, synthetic):
    # One day pass. Day 1: allen has no game. Day 2: he plays but would sit.
    # Day 3: he plays, and y in Util has no game (starts) or plays (sits).
    d3 = NEXT + timedelta(days=1)
    league = syn_league()
    pages = {
        url(league): synthetic.add(cade_allen_page(cade="BN", allen_tip=None, extra=[starter()])),
        url(league, NEXT): synthetic.add(cade_allen_page(cade="BN", extra=[starter()], day=NEXT)),
        url(league, d3): synthetic.add(
            cade_allen_page(cade="BN", extra=[starter(tip="20:00" if not starts else None)], day=d3)
        ),
    }
    session = FakeSession(pages)
    outcomes = run(session, [league], store, notes, alerts, fdates=[FDATE, NEXT, d3])
    assert held_lines(only(outcomes, "L1")) == [f"IL swap held: allen has no game until {NEXT}"]
    assert held_lines(only(outcomes, "L1", NEXT)) == ["IL swap held: allen would sit on the bench"]
    assert all(u == url(league, d3) for u, _ in session.submitted)
    if starts:
        ((_, fields),) = session.submitted
        assert {k: v for k, v in fields if k in ("cade", "allen", "y")} == {
            "cade": "IL",
            "allen": "Util",
            "y": "BN",
        }
        assert held_lines(only(outcomes, "L1", d3)) == []
    else:
        assert session.submitted == []
        assert held_lines(only(outcomes, "L1", d3)) == [
            "IL swap held: allen would sit on the bench"
        ]


def test_out_player_goes_to_il_for_the_player_who_starts(store, notes, alerts, synthetic):
    # cade can take either IL slot. ann (first on the page) would sit; bo starts at C.
    league = syn_league()
    rows = [
        make_row("cade", ("PG", "BN", "IL"), slot="BN", status="O", rank=10),
        make_row("x", ("PG", "BN"), slot="PG", tip="20:00", rank=20),
        make_row("ann", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=5),
        make_row("bo", ("C", "BN", "IL"), slot="IL", tip="20:00", rank=6),
    ]
    page = form_page(rows, {"PG": 1, "C": 1, "BN": 2, "IL": 2})
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "bo": "C"}
    assert o.wrote and held_lines(o) == []  # cade's one swap is made: none is held


@pytest.fixture
def deadline():
    """Fail a test that runs past 10 s (a planning loop that never ends)."""

    def stop(*_):
        raise TimeoutError("still planning after 10 s")

    old = signal.signal(signal.SIGALRM, stop)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


def test_holds_add_up_until_a_player_starts(store, notes, alerts, synthetic, deadline):
    # cade can take any IL slot. ann and bea would sit; cy starts at C.
    league = syn_league()
    rows = [
        make_row("cade", ("PG", "BN", "IL"), slot="BN", status="O", rank=10),
        make_row("x", ("PG", "BN"), slot="PG", tip="20:00", rank=20),
        make_row("ann", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=5),
        make_row("bea", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=6),
        make_row("cy", ("C", "BN", "IL"), slot="IL", tip="20:00", rank=7),
    ]
    page = form_page(rows, {"PG": 1, "C": 1, "BN": 2, "IL": 3})
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "cy": "C"}
    assert held_lines(o) == []  # cade's one swap is made: none is held


def test_one_out_player_gives_one_held_line(store, notes, alerts, synthetic):
    # Only cade is out: allen would sit and bea has no game, but one swap was possible.
    league = syn_league()
    bea = make_row("bea", ("PG", "Util", "BN", "IL"), slot="IL", tip=None, rank=6)
    page = cade_allen_page(cade="BN", extra=[starter(), bea], counts=IL_COUNTS | {"IL": 2})
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == []
    assert held_lines(o) == ["IL swap held: allen would sit on the bench"]
    assert [e["player"] for e in events(store, "il_swap_held")] == ["allen"]


def test_claudes_answer_decides_the_hold_again(store, notes, alerts, synthetic, monkeypatch):
    # The rules plan sits allen; the plan with Claude's answer starts him.
    league = syn_league()
    nothing = KeptChoices(frozenset(), frozenset())
    choice = ChoicePoint("overflow", "L1", ("x",), 1)

    def plan(page, *a, priority=None, **k):
        lineup = {r.yahoo_id: r.slot for r in page.rows}
        if lineup["allen"] == "BN" and priority is not None:
            lineup["allen"] = "Util"
        return Plan("L1", lineup, choice, nothing, ())

    monkeypatch.setattr(runner, "plan_h2h", plan)
    page = synthetic.add(cade_allen_page(cade="BN"))
    after = synthetic.add(cade_allen_page(cade="IL", allen="Util"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store)
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert adviser.calls and o.used_claude
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "allen": "Util"}
    assert o.wrote and held_lines(o) == []


def back_from_il_page(allen="IL", cade="Util", b="BN") -> TeamPage:
    """cade is out in Util; b (rank 30) and allen, back from IL (rank 60), both play,
    and x holds PG: the rules fill Util with b, so allen would sit."""
    rows = [
        make_row("cade", ("PG", "Util", "BN", "IL"), slot=cade, status="O", rank=10),
        make_row("x", ("PG", "Util", "BN"), slot="PG", tip="20:00", rank=20),
        make_row("b", ("PG", "Util", "BN"), slot=b, tip="20:00", rank=30),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot=allen, tip="20:00", rank=60),
    ]
    return form_page(rows, IL_COUNTS)


@BOTH
def test_claude_may_start_a_returning_player_the_rules_would_sit(
    scoring, store, notes, alerts, synthetic
):
    # Claude is offered allen on BN, starts him (FakeAdviser reverses the candidates),
    # and the swap his start makes goes ahead.
    league = il_league(scoring)
    page = synthetic.add(back_from_il_page())
    after = synthetic.add(back_from_il_page(allen="Util", cade="IL"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store)
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    ((packet, _, _),) = adviser.calls
    (part,) = packet["leagues"]
    assert [c["id"] for c in part["candidates"]] == ["b", "allen"]
    assert part["open_slots"] == 1
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "allen": "Util"}
    assert o.used_claude and o.wrote and held_lines(o) == []


def test_a_returning_player_claude_would_sit_stays_held(store, notes, alerts, synthetic):
    # Claude keeps the rules' order: allen still sits, so his swap is held.
    league = syn_league()
    page = synthetic.add(back_from_il_page())
    after = synthetic.add(back_from_il_page(b="Util", cade="BN"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, agree=True)
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert adviser.calls and o.used_claude
    assert digit_fields(session) == {"cade": "BN", "x": "PG", "b": "Util"}
    assert o.wrote and held_lines(o) == ["IL swap held: allen would sit on the bench"]


@pytest.mark.parametrize("fail", [False, True])
def test_without_claude_the_hold_stands(fail, store, notes, alerts, synthetic):
    # No adviser, or one that fails: the rules plan, with allen's swap held.
    league = syn_league()
    page = synthetic.add(back_from_il_page())
    after = synthetic.add(back_from_il_page(b="Util", cade="BN"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, fail=True) if fail else None
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert digit_fields(session) == {"cade": "BN", "x": "PG", "b": "Util"}
    assert o.wrote and held_lines(o) == ["IL swap held: allen would sit on the bench"]
    assert not o.used_claude
    assert o.fallback_reason == ("timeout" if fail else "no_adviser")


def test_an_error_around_claude_keeps_the_hold(store, notes, alerts, synthetic, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("packet bug")

    monkeypatch.setattr(runner, "build_packet", broken)
    league = syn_league()
    page = synthetic.add(back_from_il_page())
    after = synthetic.add(back_from_il_page(b="Util", cade="BN"))
    session = FakeSession({url(league): [page, after]})
    o = only(run(session, [league], store, notes, alerts, adviser=FakeAdviser(store)), "L1")
    assert digit_fields(session) == {"cade": "BN", "x": "PG", "b": "Util"}
    assert held_lines(o) == ["IL swap held: allen would sit on the bench"]
    assert o.fallback_reason == "exit"  # a choice was open: allen's


def test_claude_is_asked_about_the_held_plan_when_only_it_has_a_choice(
    store, notes, alerts, synthetic, monkeypatch
):
    # The plan before the hold sits allen and leaves nothing to choose; the held one does.
    league = syn_league()
    nothing = KeptChoices(frozenset(), frozenset())

    def plan(page, *a, **k):
        lineup = {r.yahoo_id: r.slot for r in page.rows}
        held = lineup["allen"] == "IL"
        choice = ChoicePoint("overflow", "L1", ("x",), 1) if held else None
        return Plan("L1", lineup, choice, nothing, ())

    monkeypatch.setattr(runner, "plan_h2h", plan)
    session = FakeSession({url(league): synthetic.add(cade_allen_page(cade="BN"))})
    adviser = FakeAdviser(store)
    o = only(run(session, [league], store, notes, alerts, SHADOW, adviser), "L1")
    ((packet, _, _),) = adviser.calls
    assert [c["id"] for c in packet["leagues"][0]["candidates"]] == ["x"]
    assert o.used_claude and held_lines(o) == ["IL swap held: allen would sit on the bench"]


def two_back_page(
    allen="IL", bea="IL", cade="Util", b="BN", allen_rank=60, bea_rank=40, extra=()
) -> TeamPage:
    """cade is out in Util; x holds PG; b (rank 30) on BN; allen (rank 60, first in
    page order) and bea (rank 40) are both back from IL with a game, and so is each
    ``extra`` row. One out player, so only one swap is possible: ``find_swaps`` pairs
    allen."""
    rows = [
        make_row("cade", ("PG", "Util", "BN", "IL"), slot=cade, status="O", rank=10),
        make_row("x", ("PG", "Util", "BN"), slot="PG", tip="20:00", rank=20),
        make_row("b", ("PG", "Util", "BN"), slot=b, tip="20:00", rank=30),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot=allen, tip="20:00", rank=allen_rank),
        make_row("bea", ("PG", "Util", "BN", "IL"), slot=bea, tip="20:00", rank=bea_rank),
        *extra,
    ]
    return form_page(rows, IL_COUNTS | {"IL": 2 + len(extra)})


@BOTH
def test_claude_is_offered_every_returning_player_and_its_pick_takes_the_swap(
    scoring, store, notes, alerts, synthetic
):
    # The rules sit allen and bea in turn; Claude is offered both and ranks bea first
    # (FakeAdviser reverses the candidates), so cade's one swap is bea's: allen is held.
    league = il_league(scoring)
    page = synthetic.add(two_back_page())
    after = synthetic.add(two_back_page(bea="Util", cade="IL"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store)
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    ((packet, _, _),) = adviser.calls
    (part,) = packet["leagues"]
    assert [c["id"] for c in part["candidates"]] == ["b", "allen", "bea"]
    assert part["open_slots"] == 1
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "bea": "Util"}
    assert o.used_claude and o.wrote and held_lines(o) == []


def test_claudes_first_returning_pick_keeps_the_swap(store, notes, alerts, synthetic):
    # Claude ranks allen above bea: the swap find_swaps pairs first stands.
    league = syn_league()
    page = synthetic.add(two_back_page())
    after = synthetic.add(two_back_page(allen="Util", cade="IL"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=("allen", "bea", "b"))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "allen": "Util"}
    assert o.used_claude and o.wrote and held_lines(o) == []


def test_a_returning_player_claude_ranks_alone_takes_the_swap(store, notes, alerts, synthetic):
    # The rules start allen (rank 25, above b); Claude ranks bea and not him, so she
    # ranks above him and takes the swap.
    league = syn_league()
    page = synthetic.add(two_back_page(allen_rank=25))
    after = synthetic.add(two_back_page(bea="Util", cade="IL", allen_rank=25))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=("bea",))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "bea": "Util"}
    assert o.used_claude and held_lines(o) == []


def test_claude_ranking_no_returning_player_keeps_the_rules_swap(store, notes, alerts, synthetic):
    # The rules start allen (rank 25); Claude ranks nobody, so bea (rank 22, unranked
    # too) never takes his swap, though she would start in his place.
    league = syn_league()
    page = synthetic.add(two_back_page(allen_rank=25, bea_rank=22))
    after = synthetic.add(two_back_page(allen="Util", cade="IL", allen_rank=25, bea_rank=22))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=())
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "allen": "Util"}
    assert o.wrote and held_lines(o) == []


def test_claudes_pick_after_a_held_swap_takes_it(store, notes, alerts, synthetic):
    # Three are back: the plan sits allen (Claude ranks b above him), then starts bea;
    # Claude ranks carl above her, so with allen still held carl takes cade's swap.
    league = syn_league()

    def carl(slot="IL"):
        return make_row("carl", ("PG", "Util", "BN", "IL"), slot=slot, tip="20:00", rank=50)

    page = synthetic.add(two_back_page(extra=[carl()]))
    after = synthetic.add(two_back_page(cade="IL", extra=[carl("Util")]))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=("carl", "bea", "b", "allen"))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "carl": "Util"}
    assert o.used_claude and o.wrote and held_lines(o) == []


def offered_ids(adviser: FakeAdviser) -> list[str]:
    ((packet, _, _),) = adviser.calls
    return [c["id"] for c in packet["leagues"][0]["candidates"]]


def test_a_returning_player_below_the_roto_floor_is_not_offered(store, notes, alerts, synthetic):
    # bea (rank 900) is below the floor: her plan has a choice (b or c), but she isn't in it.
    league = roto_league("L1")
    c = make_row("c", ("PG", "Util", "BN"), slot="BN", tip="20:00", rank=50)
    page = two_back_page(bea_rank=900, extra=[c])
    page = replace(page, slot_counts=page.slot_counts | {"IL": 2, "BN": 3})
    session = FakeSession({url(league): synthetic.add(page)})
    adviser = FakeAdviser(store)
    run(session, [league], store, notes, alerts, SHADOW, adviser)
    assert offered_ids(adviser) == ["b", "c", "allen"]


def test_a_returning_player_is_offered_once(store, notes, alerts, synthetic):
    # cade and cy are out: allen and bea both swap in the first plan, which sits allen;
    # bea is a candidate again in the next one, and offered once.
    league = syn_league()
    rows = [
        make_row("cade", ("PG", "Util", "BN", "IL"), slot="Util", status="O", rank=10),
        make_row("cy", ("PG", "Util", "BN", "IL"), slot="PG", status="O", rank=12),
        make_row("b", ("PG", "Util", "BN"), slot="BN", tip="20:00", rank=30),
        make_row("c", ("PG", "Util", "BN"), slot="BN", tip="20:00", rank=50),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=60),
        make_row("bea", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=40),
    ]
    page = synthetic.add(form_page(rows, IL_COUNTS | {"IL": 2, "BN": 3}))
    session = FakeSession({url(league): page})
    adviser = FakeAdviser(store)
    run(session, [league], store, notes, alerts, SHADOW, adviser)
    assert offered_ids(adviser) == ["b", "bea", "c", "allen"]


def test_claudes_returning_pick_who_cant_start_leaves_the_swap(store, notes, alerts, synthetic):
    # cade's C place opens; Claude ranks bea first, but she plays only PG, which x holds:
    # holding allen for her would sit her and lose the swap, so allen keeps it.
    league = syn_league()

    def rows_page(allen="IL", cade="C"):
        rows = [
            make_row("cade", ("C", "BN", "IL"), slot=cade, status="O", rank=10),
            make_row("x", ("PG", "BN"), slot="PG", tip="20:00", rank=20),
            make_row("b", ("C", "PG", "BN"), slot="BN", tip="20:00", rank=30),
            make_row("allen", ("C", "BN", "IL"), slot=allen, tip="20:00", rank=60),
            make_row("bea", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=40),
        ]
        return form_page(rows, {"PG": 1, "C": 1, "BN": 2, "IL": 2})

    page = synthetic.add(rows_page())
    after = synthetic.add(rows_page(allen="C", cade="IL"))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=("bea", "allen", "b"))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "allen": "C"}
    assert o.used_claude and o.wrote


def test_claudes_order_never_holds_a_swap_no_other_takes(store, notes, alerts, synthetic):
    # cade and cy are out; allen and bea return and both swap in. Claude ranks bea
    # above allen, but holding allen would free cy's swap for nobody: both stand.
    league = syn_league()

    def rows_page(after=False):
        def slot(before, then):
            return then if after else before

        rows = [
            make_row(
                "cade", ("PG", "Util", "BN", "IL"), slot=slot("PG", "IL"), status="O", rank=10
            ),
            make_row(
                "cy", ("PG", "Util", "BN", "IL"), slot=slot("Util", "IL"), status="O", rank=15
            ),
            make_row(
                "allen", ("PG", "Util", "BN", "IL"), slot=slot("IL", "PG"), tip="20:00", rank=60
            ),
            make_row(
                "bea", ("PG", "Util", "BN", "IL"), slot=slot("IL", "Util"), tip="20:00", rank=40
            ),
            make_row("b", ("PG", "Util", "BN"), slot="BN", tip="20:00", rank=30),
        ]
        return form_page(rows, {"PG": 1, "Util": 1, "BN": 2, "IL": 2})

    page = synthetic.add(rows_page())
    after = synthetic.add(rows_page(after=True))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=("bea", "allen", "b"))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    fields = digit_fields(session)
    assert (fields["cade"], fields["cy"]) == ("IL", "IL")
    assert {fields["allen"], fields["bea"]} == {"PG", "Util"} and fields["b"] == "BN"
    assert o.used_claude and o.wrote and held_lines(o) == []


def carl_row(slot: str = "IL") -> RosterRow:
    return make_row("carl", ("PG", "Util", "BN", "IL"), slot=slot, tip="20:00", rank=50)


def test_claudes_top_returning_pick_behind_a_lower_ranked_one_takes_the_swap(
    store, notes, alerts, synthetic
):
    # Three are back, in page order allen, bea, carl: the rules sit each in turn, so
    # carl reaches BN only in the third plan, and is offered from it. Claude ranks
    # carl, allen, bea: allen is held with bea, whom Claude ranks below him, so carl
    # takes cade's swap rather than bea, the next in page order.
    league = syn_league()
    page = synthetic.add(two_back_page(extra=[carl_row()]))
    after = synthetic.add(two_back_page(cade="IL", extra=[carl_row("Util")]))
    session = FakeSession({url(league): [page, after]})
    adviser = FakeAdviser(store, order=("carl", "allen", "bea", "b"))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert offered_ids(adviser) == ["b", "allen", "bea", "carl"]
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "b": "BN", "carl": "Util"}
    assert o.used_claude and o.wrote and held_lines(o) == []


def two_out_page(after: bool = False) -> TeamPage:
    """xo is out in PG, yo out on BN; cc holds C; h (C/Util) is on BN. Three are
    back with a game, in page order: ana (PG only, IL+), ben and cal (C/Util, IL).
    ``find_swaps`` pairs ana with xo and ben with yo. ``after``: ana in PG and cal
    in Util, xo and yo in ana's and cal's IL places."""
    rows = [
        make_row(
            "xo",
            ("PG", "Util", "BN", "IL", "IL+"),
            slot="IL+" if after else "PG",
            status="O",
            rank=100,
        ),
        make_row(
            "yo", ("PG", "Util", "BN", "IL"), slot="IL" if after else "BN", status="O", rank=110
        ),
        make_row("cc", ("C", "Util", "BN"), slot="C", tip="20:00", rank=90),
        make_row("h", ("C", "Util", "BN"), slot="BN", tip="20:00", rank=70),
        make_row("ana", ("PG", "BN", "IL+"), slot="PG" if after else "IL+", tip="20:00", rank=150),
        make_row("ben", ("C", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=80),
        make_row(
            "cal", ("C", "Util", "BN", "IL"), slot="Util" if after else "IL", tip="20:00", rank=60
        ),
    ]
    return form_page(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 3, "IL": 2, "IL+": 1})


@pytest.mark.parametrize("order", [("cal", "ben", "h", "ana"), ("cal", "ben", "h")])
def test_claudes_pick_never_takes_the_swap_of_the_one_player_who_fills_a_place(
    order, store, notes, alerts, synthetic
):
    # Claude ranks cal above ana and ben, but only ana plays PG: holding ana would
    # leave PG empty and sit ben, so ben is held instead and cal takes his swap.
    league = syn_league()
    session = FakeSession(
        {url(league): [synthetic.add(two_out_page()), synthetic.add(two_out_page(after=True))]}
    )
    adviser = FakeAdviser(store, order=order)
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert offered_ids(adviser) == ["h", "ben", "ana", "cal"]
    assert digit_fields(session) == {
        "xo": "IL+",
        "yo": "IL",
        "cc": "C",
        "h": "BN",
        "ana": "PG",
        "cal": "Util",
    }
    assert o.used_claude and o.wrote and held_lines(o) == []


def test_the_returning_player_claude_ranks_lowest_gives_up_his_swap(
    store, notes, alerts, synthetic
):
    # cade and cy are out; allen and bea swap in, carl waits. Claude ranks carl,
    # allen, bea: bea, the lowest, is held, so allen and carl start.
    league = syn_league()

    def rows_page(after=False):
        def slot(before, then):
            return then if after else before

        rows = [
            make_row(
                "cade", ("PG", "Util", "BN", "IL"), slot=slot("PG", "IL"), status="O", rank=10
            ),
            make_row(
                "cy", ("PG", "Util", "BN", "IL"), slot=slot("Util", "IL"), status="O", rank=15
            ),
            make_row("b", ("PG", "Util", "BN"), slot="BN", tip="20:00", rank=30),
            make_row(
                "allen", ("PG", "Util", "BN", "IL"), slot=slot("IL", "PG"), tip="20:00", rank=80
            ),
            make_row("bea", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=40),
            make_row(
                "carl", ("PG", "Util", "BN", "IL"), slot=slot("IL", "Util"), tip="20:00", rank=50
            ),
        ]
        return form_page(rows, {"PG": 1, "Util": 1, "BN": 2, "IL": 3})

    session = FakeSession(
        {url(league): [synthetic.add(rows_page()), synthetic.add(rows_page(after=True))]}
    )
    adviser = FakeAdviser(store, order=("carl", "allen", "bea", "b"))
    o = only(run(session, [league], store, notes, alerts, adviser=adviser), "L1")
    assert "carl" in offered_ids(adviser)
    assert digit_fields(session) == {
        "cade": "IL",
        "cy": "IL",
        "b": "BN",
        "allen": "PG",
        "carl": "Util",
    }
    assert o.used_claude and o.wrote and held_lines(o) == []


def plan_pass(league: LeagueInfo, store, notes) -> tuple[runner._Pass, runner._Target]:
    """A day pass and its target for ``league`` on FDATE, to call ``_plans`` on."""
    p = runner._Pass(
        None,
        league.account,
        NOW,
        store=store,
        notes=notes,
        adviser=None,
        alerts=FakeAlerts(),
        cfg=LIVE,
        pregame=False,
    )
    return p, runner._Target(league, FDATE, url(league), {}, False)


def final_plan(league: LeagueInfo, page: TeamPage, answer: AdviceAnswer, store, notes):
    p, t = plan_pass(league, store, notes)
    starters = user_starters(lineup_of(page), None)
    return p._plans(t, page, None, answer, starters)[-1]


def test_claudes_pick_never_empties_a_place_only_the_held_player_fills(store, notes):
    # cade is out in PG (IL+ only), cy out in Util; ann (IL+) is held, the rules sit
    # her; dex and eli are back. Claude ranks eli above dex, but dex alone plays PG:
    # holding dex for eli would bring cade back to PG, out, so dex keeps cy's swap.
    rows = [
        make_row("ann", ("PG", "Util", "BN", "IL+"), slot="IL+", tip="20:00", rank=118),
        make_row("h", ("C", "Util", "BN"), slot="BN", tip="20:00", rank=87),
        make_row("dex", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=136),
        make_row("cade", ("PG", "BN", "IL+"), slot="PG", status="O", tip="20:00", rank=5),
        make_row("cc", ("C", "Util", "BN"), slot="C", tip="20:00", rank=27),
        make_row("eli", ("C", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=53),
        make_row("cy", ("PG", "BN", "IL", "IL+"), slot="Util", status="O", tip="20:00", rank=91),
    ]
    page = form_page(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 3, "IL": 2, "IL+": 1})
    answer = AdviceAnswer("L1", ("eli", "dex", "h", "ann"), (), "r")
    plan, held = final_plan(syn_league(), page, answer, store, notes)
    assert (plan.lineup["dex"], plan.lineup["cy"], plan.lineup["eli"]) == ("PG", "IL", "IL")
    assert plan.lineup["cade"] == "BN" and held.held_il == {"ann"}


def test_claudes_pick_never_starts_a_player_claude_benched(store, notes):
    # cade is out in PG; dex (PG only, IL) and ann (C/Util, IL+) are back, dan (IL)
    # has no game. Claude ranks ann above dex and benches b: holding dex for ann
    # would start b in PG, so dex keeps the swap.
    rows = [
        make_row("dan", ("PG", "Util", "BN", "IL"), slot="IL", rank=65),
        make_row("h", ("C", "Util", "BN"), slot="BN", tip="20:00", rank=87),
        make_row("dex", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=112),
        make_row(
            "cade", ("PG", "Util", "BN", "IL", "IL+"), slot="PG", status="O", tip="20:00", rank=81
        ),
        make_row("cc", ("C", "BN"), slot="C", tip="20:00", rank=93),
        make_row("ann", ("C", "Util", "BN", "IL+"), slot="IL+", tip="20:00", rank=54),
        make_row("b", ("PG", "Util", "BN"), slot="BN", tip="20:00", rank=6),
    ]
    page = form_page(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 3, "IL": 2, "IL+": 1})
    answer = AdviceAnswer("L1", ("ann", "dex", "h"), ("b",), "r")
    plan, held = final_plan(syn_league(), page, answer, store, notes)
    assert (plan.lineup["dex"], plan.lineup["cade"], plan.lineup["b"]) == ("PG", "IL", "BN")
    assert plan.lineup["ann"] == "IL+" and not held.held_il


def test_claudes_pick_takes_the_swap_though_a_player_claude_benched_starts_anyway(store, notes):
    # cade is out in Util; allen and bea are back, find_swaps pairs allen. Claude
    # ranks bea first and benches z, but z alone plays C, so the plan starts him
    # either way: that doesn't stop bea taking the swap.
    rows = [
        make_row("cade", ("PG", "Util", "BN", "IL"), slot="Util", status="O", rank=10),
        make_row("x", ("PG", "Util", "BN"), slot="PG", tip="20:00", rank=20),
        make_row("z", ("C", "BN"), slot="BN", tip="20:00", rank=90),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=60),
        make_row("bea", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=40),
    ]
    page = form_page(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 2, "IL": 2})
    answer = AdviceAnswer("L1", ("bea", "allen"), ("z",), "r")
    plan, held = final_plan(syn_league(), page, answer, store, notes)
    assert (plan.lineup["bea"], plan.lineup["cade"], plan.lineup["z"]) == ("Util", "IL", "C")
    assert plan.lineup["allen"] == "IL" and held.held_il == {"allen"}


def no_worse_page(held: frozenset[str] = frozenset()) -> TeamPage:
    """cade is out in PG; allen and bea are back, find_swaps pairs allen; b plays,
    nog has no game."""
    rows = [
        make_row("cade", ("PG", "Util", "BN", "IL"), slot="PG", status="O", tip="20:00"),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00"),
        make_row("bea", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00"),
        make_row("b", ("PG", "Util", "BN"), slot="BN", tip="20:00"),
        make_row("nog", ("PG", "Util", "BN"), slot="BN"),
    ]
    page = form_page(rows, {"PG": 1, "Util": 1, "BN": 2, "IL": 2})
    return replace(page, held_il=held)


@pytest.mark.parametrize(
    ("then", "bench", "ok"),
    [
        ({"bea": "PG", "b": "Util", "cade": "IL", "allen": "IL", "nog": "BN"}, (), True),
        # bea, swapped in, stays in IL: her swap is not made
        ({"bea": "IL", "b": "PG", "nog": "Util", "cade": "BN", "allen": "IL"}, (), False),
        # PG held by a player with no game, or by cade, out: not filled
        ({"bea": "Util", "nog": "PG", "b": "BN", "cade": "IL", "allen": "IL"}, (), False),
        ({"bea": "Util", "cade": "PG", "b": "BN", "nog": "BN", "allen": "IL"}, (), False),
        # b, whom Claude benched, starts only with the hold
        ({"bea": "PG", "b": "Util", "cade": "IL", "allen": "IL", "nog": "BN"}, ("b",), False),
        # nog, whom Claude benched, is active with the hold and without it
        ({"bea": "PG", "nog": "Util", "b": "BN", "cade": "IL", "allen": "IL"}, ("nog",), True),
    ],
)
def test_a_held_plan_is_no_worse_only_when_it_keeps_every_swap_place_and_bench(then, bench, ok):
    page = no_worse_page()
    before = {"allen": "PG", "b": "BN", "nog": "Util", "cade": "IL", "bea": "IL"}
    plan = Plan("L1", before, None, KeptChoices(frozenset(), frozenset()), ())
    later = replace(plan, lineup=then)
    assert runner._no_worse(no_worse_page(frozenset({"allen"})), later, page, plan, bench) is ok


FUZZ_PAGES = int(os.environ.get("FUZZ_PAGES", "100"))  # fixed seed: the same pages each run


def _fuzz_page(rng: random.Random) -> TeamPage:
    """A random page with players out and more players back from IL than out, most
    ranked below the healthy players on BN, so the rules sit them in turn: positions
    PG and C, out players eligible for IL, IL+ or both, a few locked or without a
    game."""
    counts = {"PG": 1, "C": 1, "Util": 1, "BN": rng.randint(2, 3), "IL": 2, "IL+": 1}
    ranks = iter(rng.sample(range(1, 100), 8))
    back = iter(rng.sample(range(40, 150), 3))  # above the roto floor (150)
    ids = (f"p{n}" for n in range(1, 13))

    def row(slot: str, status: str | None, il: tuple[str, ...] = ()) -> RosterRow:
        pos = slot if slot in ("PG", "C") else rng.choice(("PG", "C"))
        allowed = (pos, *(("Util",) if rng.random() < 0.8 else ()), "BN", *il)
        return make_row(
            next(ids),
            allowed,
            slot=slot,
            status=status,
            tip="20:00" if rng.random() < 0.9 else None,
            locked=rng.random() < 0.05,
            rank=next(back if slot in IL_SLOTS else ranks),
        )

    def out_il() -> tuple[str, ...]:
        return rng.choice((("IL",), ("IL+",), ("IL", "IL+")))

    rows = [
        row(slot, "O", out_il()) if rng.random() < 0.6 else row(slot, None)
        for slot in ("PG", "C", "Util")
        if rng.random() < 0.9
    ]
    rows += [
        row("BN", "O", out_il()) if rng.random() < 0.2 else row("BN", None)
        for _ in range(rng.randint(1, counts["BN"] - 1))
    ]
    rows += [row(slot, None, (slot,)) for slot in ("IL", "IL", "IL+") if rng.random() < 0.85]
    rng.shuffle(rows)
    return form_page(rows, counts)


def _swaps_made(page: TeamPage, plan: Plan) -> int:
    return sum(1 for s in find_swaps(page) if plan.lineup[s.out_id] == s.slot)


def _filled(page: TeamPage, plan: Plan) -> Counter[str]:
    """Active places by slot holding a player who plays."""
    return Counter(
        plan.lineup[r.yahoo_id]
        for r in page.rows
        if r.game is not None
        and r.status != "O"
        and plan.lineup[r.yahoo_id] not in (BENCH, *IL_SLOTS)
    )


@pytest.mark.parametrize("scoring", ["h2h", "roto"])
def test_claudes_pick_among_returning_players_never_makes_the_plan_worse(
    scoring, store, notes, monkeypatch
):
    # Random pages with more players back from IL than out, each offered to Claude,
    # and answers as ClaudeAdviser hands them over (offered ids only, some benched).
    # Against the same answer without _preferred, the plan fills every active place,
    # makes as many IL swaps and starts no player Claude benched whom it would not;
    # IL stays one for one, no locked player moves, and a player leaves IL only in a
    # swap of the final page.
    rng = random.Random(144)
    league = il_league(scoring)
    p, t = plan_pass(league, store, notes)
    preferred = runner._Pass._preferred
    pages = changed = 0
    while pages < FUZZ_PAGES:
        page = _fuzz_page(rng)
        starters = user_starters(lineup_of(page), None)
        choice = runner._offered(p._plans(t, page, None, None, starters)).choice
        il = {r.yahoo_id for r in page.rows if r.slot in IL_SLOTS}
        if choice is None or len(il & set(choice.candidates)) <= len(find_swaps(page)):
            continue
        pages += 1
        for _ in range(3):
            ids = list(choice.candidates)
            rng.shuffle(ids)
            cut = rng.randint(1, len(ids))
            bench = tuple(i for i in ids[cut:] if rng.random() < 0.5)
            answer = AdviceAnswer("L1", tuple(ids[:cut]), bench, "r")
            monkeypatch.setattr(runner._Pass, "_preferred", lambda *a, **k: None)
            base, base_page = p._plans(t, page, None, answer, starters)[-1]
            monkeypatch.setattr(runner._Pass, "_preferred", preferred)
            plan, held = p._plans(t, page, None, answer, starters)[-1]
            changed += held.held_il != base_page.held_il
            case = (pages, answer)
            assert _swaps_made(held, plan) >= _swaps_made(base_page, base), case
            fills, base_fills = _filled(page, plan), _filled(page, base)
            assert all(fills[slot] >= n for slot, n in base_fills.items()), case
            started = {pid for pid in bench if plan.lineup[pid] not in (BENCH, *IL_SLOTS)}
            assert all(base.lineup[pid] not in (BENCH, *IL_SLOTS) for pid in started), case
            assert Counter(s for s in plan.lineup.values() if s in IL_SLOTS) == Counter(
                r.slot for r in page.rows if r.slot in IL_SLOTS
            ), case
            swapped = {s.il_id for s in find_swaps(held)}
            for r in page.rows:
                assert not r.locked or plan.lineup[r.yahoo_id] == r.slot, case
                leaves = r.slot in IL_SLOTS and plan.lineup[r.yahoo_id] not in IL_SLOTS
                assert not leaves or r.yahoo_id in swapped, case
    assert changed > FUZZ_PAGES // 10, "too few answers where _preferred holds a swap"


def test_illegal_roster_swap_that_sits_goes_out_with_another_change(
    store, notes, alerts, synthetic
):
    # allen would sit, but z is out at C and b can take it: the swap goes with that.
    league = syn_league()
    z = make_row("z", ("C", "BN"), slot="C", status="O", rank=50)
    b = make_row("b", ("C", "BN"), slot="BN", tip="20:00", rank=60)
    counts = IL_COUNTS | {"C": 1, "BN": 3}
    page = cade_allen_page(cade="BN", extra=[starter(), z, b], counts=counts, roster_illegal=True)
    after = cade_allen_page(
        cade="IL",
        allen="BN",
        extra=[starter(), replace(z, slot="BN"), replace(b, slot="C")],
        counts=counts,
    )
    session = FakeSession({url(league): [synthetic.add(page), synthetic.add(after)]})
    o = only(run(session, [league], store, notes, alerts), "L1")
    sent = digit_fields(session)
    assert (sent["cade"], sent["allen"], sent["z"], sent["b"]) == ("IL", "BN", "BN", "C")
    assert o.wrote and held_lines(o) == [] and o.problems == []


def test_rejected_save_beside_a_held_swap_is_not_sent_a_third_time(store, notes, alerts, synthetic):
    # allen would sit (held); z is out at C and b can take it. Yahoo keeps nothing.
    league = syn_league()
    z = make_row("z", ("C", "BN"), slot="C", status="O", rank=50)
    b = make_row("b", ("C", "BN"), slot="BN", tip="20:00", rank=60)
    page = cade_allen_page(cade="BN", extra=[starter(), z, b], counts=IL_COUNTS | {"C": 1})
    session = FakeSession({url(league): synthetic.add(page)}, respond="ignore")
    run(session, [league], store, notes, alerts)
    assert len(session.submitted) == 2
    assert all("allen" not in dict(f) for _, f in session.submitted)
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 2
    assert f"same lineup rejected twice for {FDATE}; not sent again" in o.problems


def test_illegal_roster_holds_a_swap_whose_player_would_sit(store, notes, alerts, synthetic):
    league = syn_league()
    page = cade_allen_page(cade="BN", extra=[starter()], roster_illegal=True)
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == []
    assert o.problems == [
        "roster flagged illegal by Yahoo; IL swap held: allen would sit on the bench"
    ]
    assert alerts.keys == []


def test_illegal_roster_holds_a_swap_that_is_the_only_change(store, notes, alerts, synthetic):
    league = syn_league()
    page = cade_allen_page(cade="BN", allen_tip=None, roster_illegal=True)
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == [] and not o.wrote
    assert o.problems == [
        f"roster flagged illegal by Yahoo; IL swap held: allen has no game through {FDATE}"
    ]
    assert alerts.keys == []
    assert store.saved_lineup("L1", FDATE) is None


def test_illegal_roster_swaps_when_another_change_is_needed(store, notes, alerts, synthetic):
    # cade is out in Util and b can take it: nothing saves on the illegal page
    # without the swap, so it goes out with b's move.
    league = syn_league()
    b = make_row("b", ("Util", "BN"), slot="BN", tip="20:00", rank=30)
    page = cade_allen_page(extra=[b], allen_tip=None, roster_illegal=True)
    after = cade_allen_page(cade="IL", allen="BN", extra=[replace(b, slot="Util")])
    session = FakeSession({url(league): [synthetic.add(page), synthetic.add(after)]})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert digit_fields(session) == {"cade": "IL", "x": "PG", "allen": "BN", "b": "Util"}
    assert o.wrote and held_lines(o) == []
    assert "illegal:L1" not in alerts.keys


def test_illegal_roster_with_its_swap_left_out_is_not_held(store, notes, alerts, synthetic):
    # The swap was rejected earlier today: the plan leaves it out, and the
    # illegal page still saves nothing.
    league = syn_league()
    store.bump(f"{runner.SWAP_REJECTED}:L1", FDATE)
    page = cade_allen_page(cade="BN", allen_tip=None, roster_illegal=True)
    session = FakeSession({url(league): synthetic.add(page)})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == []
    assert o.problems == ["roster is illegal on Yahoo"] and "invalid:L1" in alerts.keys


# --- keep the user's starters ---------------------------------------------------


def fill_page(r_slot: str, f_slot: str, r_tip, day: date = FDATE) -> TeamPage:
    """r (the user's PG, rank 90) and f (BN, rank 10) compete for one PG place."""
    rows = [
        make_row("r", ("PG", "BN"), slot=r_slot, tip=r_tip, rank=90),
        make_row("f", ("PG", "BN"), slot=f_slot, tip="20:00", rank=10),
    ]
    return form_page(rows, {"PG": 1, "BN": 2}, day=day)


def test_better_ranked_bench_player_never_replaces_a_starter(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(fill_page("PG", "BN", "20:00"))})
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == []


def test_agent_fill_undone_when_the_starter_plays_again(store, notes, alerts, synthetic):
    # FDATE: r has no game, so the agent starts f. NEXT: Yahoo carried that
    # lineup forward, and r plays: r is the user's starter, so he comes back.
    league = syn_league()
    before = synthetic.add(fill_page("PG", "BN", None))
    after = synthetic.add(fill_page("BN", "PG", None))
    session = SynSession(url(league), before, [(after, after)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert o.wrote
    assert {(m.yahoo_id, m.to_slot) for m in o.moves} == {("r", "BN"), ("f", "PG")}
    assert store.latest_fills("L1", FDATE) == Fills(
        started=frozenset({"f"}), benched=frozenset({"r"})
    )

    carried = synthetic.add(fill_page("BN", "PG", "20:00", NEXT))
    back = synthetic.add(fill_page("PG", "BN", "20:00", NEXT))
    session = SynSession(url(league, NEXT), carried, [(back, back)])
    o = only(run(session, [league], store, notes, alerts, fdates=[NEXT]), "L1", NEXT)
    assert o.wrote
    assert {(m.yahoo_id, m.to_slot) for m in o.moves} == {("r", "PG"), ("f", "BN")}
    assert store.latest_fills("L1", NEXT) == Fills(frozenset(), frozenset())
    assert store.latest_fills("L1", FDATE).started == frozenset({"f"})  # its own date


def test_without_fills_the_carried_lineup_is_the_users(store, notes, alerts, synthetic):
    # No record: the agent can't tell f was its fill, so it leaves the lineup.
    league = syn_league()
    session = SynSession(url(league), synthetic.add(fill_page("BN", "PG", "20:00")))
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert session.submitted == [] and o.moves == []


def test_lineup_left_as_it_is_is_recorded_as_the_users(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(fill_page("PG", "BN", "20:00"))})
    run(session, [league], store, notes, alerts)
    assert store.latest_fills("L1", FDATE) == Fills(frozenset(), frozenset())


def test_shadow_records_no_fills(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(fill_page("PG", "BN", None))})
    o = only(run(session, [league], store, notes, alerts, SHADOW), "L1")
    assert o.moves and store.latest_fills("L1", FDATE) is None


# --- the roster hook (droppable upkeep) ------------------------------------------------------


def test_each_team_page_read_is_shown_to_the_roster_hook(store, notes, alerts):
    seen = []
    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    run(
        session,
        [ROTO_83009],
        store,
        notes,
        alerts,
        cfg=SHADOW,
        on_roster=lambda lg, page: seen.append((lg.league_id, len(page.rows))),
    )
    assert seen and seen[0][0] == "83009" and seen[0][1] > 0


def test_a_failing_roster_hook_costs_no_lineup(store, notes, alerts):
    def broken(lg, page):
        raise ValueError("droppable file is broken")

    session = FakeSession({url(ROTO_83009): roto_83009_html()})
    o = only(
        run(session, [ROTO_83009], store, notes, alerts, cfg=SHADOW, on_roster=broken), "83009"
    )
    assert o.moves and o.problems == []
    (failed,) = events(store, "roster_hook_failed")
    assert failed["league"] == "83009" and "droppable file is broken" in failed["error"]


# --- plan_detail: the why, recorded ----------------------------------------------


def out_sub_page(og: str = "PG", sg: str = "BN", **kw) -> TeamPage:
    """Out Guard (O) holds the one PG place; Sub Guard plays from BN; Spare has no game."""
    rows = [
        replace(make_row("og", ("PG", "BN"), slot=og, status="O", rank=10), name="Out Guard"),
        replace(make_row("sg", ("PG", "BN"), slot=sg, tip="20:30", rank=30), name="Sub Guard"),
        replace(make_row("sp", ("PG", "BN"), rank=40), name="Spare"),
    ]
    return form_page(rows, {"PG": 1, "BN": 3}, **kw)


def detail_of(store) -> dict:
    (detail,) = events(store, "plan_detail")
    return detail


def test_shadow_pass_logs_why_it_benches_the_out_player_and_starts_the_sub(
    store, notes, alerts, synthetic
):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(out_sub_page())})
    run(session, [league], store, notes, alerts, SHADOW)
    assert session.submitted == []  # shadow still writes nothing
    detail = detail_of(store)
    assert detail["reasons"] == {
        "og": "out: O",
        "sg": "plays vs SAC 20:30 (rank 30); fills in for Out Guard (out: O)",
    }
    rows = {r["id"]: r for r in detail["rows"]}
    assert (rows["og"]["before"], rows["og"]["after"]) == ("PG", "BN")
    assert (rows["sg"]["before"], rows["sg"]["after"]) == ("BN", "PG")
    assert (rows["sp"]["before"], rows["sp"]["after"]) == ("BN", "BN")
    assert rows["sg"] == {
        "id": "sg",
        "name": "Sub Guard",
        "team": "LAL",
        "status": None,
        "opponent": "SAC",
        "tip": datetime(2026, 11, 26, 20, 30, tzinfo=TZ).isoformat(),
        "locked": False,
        "rank": 30,
        "allowed": ["PG", "BN"],
        "before": "BN",
        "after": "PG",
    }
    assert {k: v for k, v in detail.items() if k not in ("reasons", "rows")} == {
        "account": "h2h",
        "league": "L1",
        "league_name": "L1",
        "fdate": FDATE.isoformat(),
        "shadow": True,
        "moves": [
            {"id": "og", "name": "Out Guard", "from": "PG", "to": "BN"},
            {"id": "sg", "name": "Sub Guard", "from": "BN", "to": "PG"},
        ],
        "advice": None,
        "notes_applied": [],
        "kept": {"benched": [], "started": []},
    }


def live_out_sub(store, notes, alerts, synthetic) -> FakeSession:
    league = syn_league()
    before = synthetic.add(out_sub_page())
    after = synthetic.add(out_sub_page(og="BN", sg="PG"))
    session = FakeSession({url(league): [before, after]})
    run(session, [league], store, notes, alerts)
    return session


def test_live_pass_logs_plan_detail_and_writes_as_before(
    tmp_path, store, notes, alerts, synthetic, monkeypatch
):
    session = live_out_sub(store, notes, alerts, synthetic)
    detail = detail_of(store)
    assert detail["shadow"] is False and set(detail["reasons"]) == {"og", "sg"}
    # The same pass with the log call taken out sends, saves and re-reads the same.
    monkeypatch.setattr(runner._Pass, "_detail", lambda self, work, moves: None)
    bare_store = StateStore(tmp_path / "bare.db")
    try:
        bare = live_out_sub(bare_store, notes, FakeAlerts(), synthetic)
        assert bare.submitted == session.submitted
        assert bare.fetched == session.fetched
        assert bare_store.saved_lineup("L1", FDATE) == store.saved_lineup("L1", FDATE)
        assert events(bare_store, "lineup_write") == events(store, "lineup_write")
        assert events(bare_store, "plan_detail") == []
    finally:
        bare_store.close()
    assert digit_fields(session) == {"og": "BN", "sg": "PG", "sp": "BN"}


@pytest.mark.parametrize(
    ("served", "respond", "kinds"),
    [
        ("verified", "apply", ["plan_detail", "lineup_write"]),
        ("confirmed", "ignore", ["plan_detail", "lineup_write", "lineup_write_confirmed"]),
        ("rejected", "ignore", ["plan_detail", "lineup_write", "lineup_write"]),
    ],
)
def test_a_live_pass_logs_its_plan_and_its_writes_at_one_time_with_the_same_moves(
    store, notes, alerts, synthetic, served, respond, kinds
):
    # The cockpit ties a lineup card to its pass's saves by this `at` and these moves (#66, #71).
    league = syn_league()
    before = synthetic.add(out_sub_page())
    after = synthetic.add(out_sub_page(og="BN", sg="PG"))
    pages = {"verified": [before, after], "confirmed": [before, before, after]}
    session = FakeSession({url(league): pages.get(served, [before])}, respond=respond)
    later = NOW + timedelta(minutes=7)
    run(session, [league], store, notes, alerts, now=later)
    logged = store.events(SINCE, kinds=["plan_detail", "lineup_write", "lineup_write_confirmed"])
    assert [e["kind"] for e in logged] == kinds
    assert {e["at"] for e in logged} == {later}
    plan, first = logged[0]["payload"], logged[1]["payload"]
    assert first["attempt"] == 1
    assert lineup_key("h2h", "L1", plan["fdate"], plan["moves"]) == lineup_key(
        "h2h", "L1", first["fdate"], first["moves"]
    )


def test_detail_carries_the_notes_applied_and_the_kept_choices(store, notes, alerts, synthetic):
    # k: the user's hand start (BN when the agent saved); n: benched by a note; s: plays.
    league = syn_league()
    rows = [
        make_row("k", ("PG", "BN"), slot="PG", tip="20:00", rank=50),
        make_row("n", ("Util", "BN"), slot="Util", tip="20:00", rank=10),
        make_row("s", ("Util", "BN"), tip="20:00", rank=30),
    ]
    store.save_lineup("L1", FDATE, {"k": "BN", "n": "Util", "s": "BN"})
    notes.add("bench", "n", None, "rest him", FDATE)
    session = FakeSession(
        {url(league): synthetic.add(form_page(rows, {"PG": 1, "Util": 1, "BN": 2}))}
    )
    run(session, [league], store, notes, alerts, SHADOW)
    detail = detail_of(store)
    assert detail["notes_applied"] == ["rest him"]  # the note, not its id
    assert detail["kept"] == {"benched": [], "started": ["k"]}
    assert detail["reasons"]["n"] == "your bench note: rest him"


def test_detail_knows_the_users_starters_from_the_fills(store, notes, alerts, synthetic):
    # f was the agent's fill; r, the user's starter, plays again.
    league = syn_league()
    store.save_fills("L1", FDATE, Fills(frozenset({"f"}), frozenset({"r"})))
    session = FakeSession({url(league): synthetic.add(fill_page("BN", "PG", "20:00"))})
    run(session, [league], store, notes, alerts, SHADOW)
    assert detail_of(store)["reasons"] == {
        "f": "your starter r plays again",
        "r": "your starter, back in; plays vs SAC 20:00 (rank 90)",
    }


def test_plan_with_problems_logs_no_detail(store, notes, alerts, synthetic):
    league = syn_league()
    page = replace(out_sub_page(), form=None)  # validate: "page has no lineup form"
    session = FakeSession({url(league): synthetic.add(page)})
    run(session, [league], store, notes, alerts, SHADOW)
    assert events(store, "lineup_invalid") and events(store, "plan_detail") == []


def test_plan_without_moves_logs_no_detail(store, notes, alerts, synthetic):
    league = syn_league()
    session = FakeSession({url(league): synthetic.add(swap_page("PG", "BN"))})
    run(session, [league], store, notes, alerts, SHADOW)
    assert events(store, "plan_detail") == []


def test_held_alone_swap_logs_no_detail(store, notes, alerts, synthetic):
    league = syn_league()
    page = cade_allen_page(cade="BN", allen_tip=None, roster_illegal=True)
    session = FakeSession({url(league): synthetic.add(page)})
    run(session, [league], store, notes, alerts)
    assert events(store, "plan_detail") == []


def test_claude_reason_rides_along_with_the_detail(store, notes, alerts):
    session = FakeSession({url(H2H_57007): h2h_57007_html()})
    run(session, [H2H_57007], store, notes, alerts, SHADOW, FakeAdviser(store))
    detail = detail_of(store)
    assert detail["advice"] == "fit" and detail["league_name"] == H2H_57007.name
    assert any(r.startswith("Claude: ") for r in detail["reasons"].values())


def test_roto_detail_reads_pace_from_the_page(store, notes, alerts, synthetic):
    # The agent's own fill holds Util, which is ahead of games-played pace.
    league = roto_league()
    store.save_fills("R1", FDATE, Fills(frozenset({"f"}), frozenset()))
    rows = [make_row("f", ("Util", "BN"), slot="Util", tip="20:00", rank=120)]
    page = form_page(rows, {"PG": 1, "Util": 1, "BN": 2}, league_id="R1")  # floor 150
    session = FakeSession({url(league): synthetic.add(page, {"Util": (60, 82)})})
    run(session, [league], store, notes, alerts, SHADOW)
    assert detail_of(store)["reasons"] == {"f": "Util is ahead of games-played pace"}


def test_detail_credits_claude_only_with_the_rules_plan_to_compare(
    store, notes, alerts, monkeypatch
):
    seen = []
    real = runner.reasons

    def spy(page, plan, moves, answer, ctx):
        seen.append(ctx.by_claude)
        return real(page, plan, moves, answer, ctx)

    monkeypatch.setattr(runner, "reasons", spy)
    run(FakeSession({url(H2H_57007): h2h_57007_html()}), [H2H_57007], store, notes, alerts, SHADOW)
    assert seen == [frozenset()]  # no answer: nothing is Claude's
    seen.clear()
    run(
        FakeSession({url(H2H_57007): h2h_57007_html()}),
        [H2H_57007],
        store,
        notes,
        alerts,
        SHADOW,
        FakeAdviser(store),
    )
    (by_claude,) = seen
    rules, advised = events(store, "plan_detail")
    before = {r["id"]: r["after"] for r in rules["rows"]}
    after = {r["id"]: r["after"] for r in advised["rows"]}
    active = runner._is_active
    # the oracle: the two passes' own logged lineups, in or out of the lineup
    assert by_claude == {p for p in after if active(after[p]) != active(before.get(p))}
    assert by_claude
    claude = {p for p, r in advised["reasons"].items() if r.startswith("Claude: ")}
    assert claude and claude <= by_claude  # each Claude reason is a player the answer moved


def test_a_move_between_active_slots_is_never_claudes():
    rules = {"a": "Util", "b": "BN", "c": "PG", "d": "IL"}
    lineup = {"a": "PG", "b": "Util", "c": "BN", "d": "IL"}
    assert runner._by_claude(lineup, rules) == {"b", "c"}
    assert runner._by_claude(lineup, None) == frozenset()


def test_a_failing_detail_costs_no_lineup(store, notes, alerts, synthetic, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("no reasons")

    monkeypatch.setattr(runner, "reasons", boom)
    session = live_out_sub(store, notes, alerts, synthetic)
    assert digit_fields(session) == {"og": "BN", "sg": "PG", "sp": "BN"}
    (failed,) = events(store, "plan_detail_failed")
    assert failed["error"] == "RuntimeError('no reasons')"
    assert events(store, "plan_detail") == []


def test_a_store_that_cannot_log_the_detail_costs_no_lineup(
    store, notes, alerts, synthetic, monkeypatch
):
    real = store.log

    def log(kind, payload, now):
        if kind.startswith("plan_detail"):
            raise RuntimeError("database is locked")
        real(kind, payload, now)

    monkeypatch.setattr(store, "log", log)
    session = live_out_sub(store, notes, alerts, synthetic)
    assert digit_fields(session) == {"og": "BN", "sg": "PG", "sp": "BN"}
    assert store.saved_lineup("L1", FDATE) == {"og": "BN", "sg": "PG", "sp": "BN"}


# --- retry_detail: a re-planned retry's own why (#120) -----------------------------


def partial_retry(store, notes, alerts, synthetic) -> tuple[SynSession, LeagueOutcome]:
    """Yahoo keeps only p<->x of the first save; the re-planned retry moves q<->y."""
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    before = synthetic.add(four_rows())
    partial = synthetic.add(four_rows(p="PG", x="BN"))
    full = synthetic.add(four_rows(p="PG", q="SG", x="BN", y="BN"))
    session = SynSession(url(league), before, [(partial, before), (full, full)])
    return session, only(run(session, [league], store, notes, alerts), "L1")


def test_a_replanned_retry_logs_its_own_rows_and_reasons_beside_its_save(
    store, notes, alerts, synthetic
):
    # The cockpit folds the roster as the retry saved it, p's landed move included.
    partial_retry(store, notes, alerts, synthetic)
    logged = store.events(SINCE, kinds=["plan_detail", "lineup_write", "retry_detail"])
    kinds = [e["kind"] for e in logged]
    assert kinds == ["plan_detail", "lineup_write", "retry_detail", "lineup_write"]
    assert len({e["at"] for e in logged}) == 1  # one pass
    retry, second = logged[2]["payload"], logged[3]["payload"]
    assert second["attempt"] == 2 and second["verified"]
    assert retry["moves"] == second["moves"]  # the moves its save sent
    assert {(m["id"], m["to"]) for m in retry["moves"]} == {("q", "SG"), ("y", "BN")}
    rows = {r["id"]: (r["before"], r["after"]) for r in retry["rows"]}
    assert rows == {"p": ("PG", "PG"), "x": ("BN", "BN"), "q": ("BN", "SG"), "y": ("SG", "BN")}
    assert set(retry["reasons"]) == {"q", "y"}
    assert retry["shadow"] is False and retry["league_name"] == "L1"


def _sends_saves_and_reads(store, alerts, session, o) -> tuple:
    return (
        session.submitted,
        session.fetched,
        store.saved_lineup("L1", FDATE),
        store.latest_fills("L1", FDATE),
        store.count("writes:L1", FDATE),
        events(store, "lineup_write"),
        (o.wrote, o.moves, o.problems),
        alerts.keys,
    )


@pytest.mark.parametrize("logging", ["raises", "cannot_store", "absent"])
def test_a_retrys_detail_never_changes_what_is_sent_saved_or_re_read(
    tmp_path, store, notes, alerts, synthetic, monkeypatch, logging
):
    session, o = partial_retry(store, notes, alerts, synthetic)
    logged = _sends_saves_and_reads(store, alerts, session, o)
    assert len(events(store, "retry_detail")) == 1 and len(session.submitted) == 2
    other = StateStore(tmp_path / f"{logging}.db")
    try:
        if logging == "raises":  # the first plan's detail reads fine; the retry's raises
            real, calls = runner.reasons, []

            def reasons(*args, **kwargs):
                calls.append(1)
                if len(calls) > 1:
                    raise RuntimeError("no reasons")
                return real(*args, **kwargs)

            monkeypatch.setattr(runner, "reasons", reasons)
        elif logging == "cannot_store":
            real_log = other.log

            def log(kind, payload, now):
                if kind.startswith("retry_detail"):
                    raise RuntimeError("database is locked")
                real_log(kind, payload, now)

            monkeypatch.setattr(other, "log", log)
        else:  # the same pass with the retry's log call taken out
            real_detail = runner._Pass._detail

            def detail(self, work, moves, kind="plan_detail", **kw):
                if kind != "retry_detail":
                    real_detail(self, work, moves, kind, **kw)

            monkeypatch.setattr(runner._Pass, "_detail", detail)
        other_alerts = FakeAlerts()
        session, o = partial_retry(other, notes, other_alerts, synthetic)
        assert _sends_saves_and_reads(other, other_alerts, session, o) == logged
        assert events(other, "retry_detail") == [] and len(events(other, "plan_detail")) == 1
        failed = events(other, "retry_detail_failed")
        if logging == "raises":
            assert [f["error"] for f in failed] == ["RuntimeError('no reasons')"]
        else:
            assert failed == []
    finally:
        other.close()


def landed_enough(store, notes, alerts, synthetic) -> tuple[SynSession, LeagueOutcome]:
    """Yahoo keeps only p<->x of the first save, and y is healthy again on the re-read:
    the starter plays, so nothing is left to send."""
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    landed = four_rows(p="PG", x="BN")
    *rest, y = landed.rows
    fresh = synthetic.add(replace(landed, rows=(*rest, replace(y, status=None))))
    session = SynSession(url(league), synthetic.add(four_rows()), [(fresh, "")])
    return session, only(run(session, [league], store, notes, alerts), "L1")


def test_what_landed_being_enough_sends_no_retry_and_logs_no_retry_detail(
    store, notes, alerts, synthetic
):
    session, o = landed_enough(store, notes, alerts, synthetic)
    assert len(session.submitted) == 1 and o.wrote
    assert events(store, "retry_detail") == [] and events(store, "retry_detail_failed") == []


def test_what_landed_being_enough_logs_the_moves_yahoo_kept_beside_its_return(
    store, notes, alerts, synthetic
):
    # The cockpit shows the card as partly on Yahoo: p<->x kept, q<->y not needed (#122).
    landed_enough(store, notes, alerts, synthetic)
    logged = store.events(SINCE, kinds=["plan_detail", "lineup_write", "landed_detail"])
    assert [e["kind"] for e in logged] == ["plan_detail", "lineup_write", "landed_detail"]
    assert len({e["at"] for e in logged}) == 1  # one pass
    plan, first, kept = (e["payload"] for e in logged)
    assert first["attempt"] == 1 and not first["verified"]
    assert {(m["id"], m["to"]) for m in plan["moves"]} == {
        ("p", "PG"),
        ("x", "BN"),
        ("q", "SG"),
        ("y", "BN"),
    }
    assert {(m["id"], m["from"], m["to"]) for m in kept["moves"]} == {
        ("p", "BN", "PG"),
        ("x", "PG", "BN"),
    }
    rows = {r["id"]: (r["before"], r["after"], r["status"]) for r in kept["rows"]}
    assert rows == {  # as the re-read shows them: y is healthy again
        "p": ("BN", "PG", None),
        "x": ("PG", "BN", "O"),
        "q": ("BN", "BN", None),
        "y": ("SG", "SG", None),
    }
    assert set(kept["reasons"]) == {"p", "x"}
    assert kept["shadow"] is False and kept["league_name"] == "L1"
    assert events(store, "landed_detail_failed") == []


@pytest.mark.parametrize("logging", ["raises", "cannot_store", "absent"])
def test_a_landed_detail_never_changes_what_is_sent_saved_or_re_read(
    tmp_path, store, notes, alerts, synthetic, monkeypatch, logging
):
    session, o = landed_enough(store, notes, alerts, synthetic)
    logged = _sends_saves_and_reads(store, alerts, session, o)
    assert len(events(store, "landed_detail")) == 1 and len(session.submitted) == 1
    other = StateStore(tmp_path / f"{logging}.db")
    try:
        if logging == "raises":  # the first plan's detail reads fine; the landed part's raises
            real, calls = runner.reasons, []

            def reasons(*args, **kwargs):
                calls.append(1)
                if len(calls) > 1:
                    raise RuntimeError("no reasons")
                return real(*args, **kwargs)

            monkeypatch.setattr(runner, "reasons", reasons)
        elif logging == "cannot_store":
            real_log = other.log

            def log(kind, payload, now):
                if kind.startswith("landed_detail"):
                    raise RuntimeError("database is locked")
                real_log(kind, payload, now)

            monkeypatch.setattr(other, "log", log)
        else:  # the same pass with the landed part's log call taken out
            real_detail = runner._Pass._detail

            def detail(self, work, moves, kind="plan_detail", **kw):
                if kind != "landed_detail":
                    real_detail(self, work, moves, kind, **kw)

            monkeypatch.setattr(runner._Pass, "_detail", detail)
        other_alerts = FakeAlerts()
        session, o = landed_enough(other, notes, other_alerts, synthetic)
        assert _sends_saves_and_reads(other, other_alerts, session, o) == logged
        assert events(other, "landed_detail") == [] and len(events(other, "plan_detail")) == 1
        failed = events(other, "landed_detail_failed")
        if logging == "raises":
            assert [f["error"] for f in failed] == ["RuntimeError('no reasons')"]
        else:
            assert failed == []
    finally:
        other.close()


def test_a_landed_detail_credits_no_move_to_claude_as_a_retrys_does(
    store, notes, alerts, synthetic
):
    # Claude picked r over p; Yahoo kept r<->x only, and y is healthy again on the re-read
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "r": "BN", "x": "PG", "y": "SG"})

    def page(r="BN", x="PG", y_status="O"):
        return form_page(
            [
                make_row("p", ("PG", "BN"), slot="BN", tip="20:00", rank=1),
                make_row("q", ("SG", "BN"), slot="BN", tip="20:00", rank=2),
                make_row("r", ("PG", "BN"), slot=r, tip="20:00", rank=3),
                make_row("x", ("PG", "BN"), slot=x, status="O", tip="20:00", rank=50),
                make_row("y", ("SG", "BN"), slot="SG", status=y_status, tip="20:00", rank=60),
            ],
            {"PG": 1, "SG": 1, "BN": 3},
        )

    fresh = synthetic.add(page(r="PG", x="BN", y_status=None))
    session = SynSession(url(league), synthetic.add(page()), [(fresh, "")])
    run(session, [league], store, notes, alerts, adviser=FakeAdviser(store))
    (plan,), (kept,) = events(store, "plan_detail"), events(store, "landed_detail")
    assert len(session.submitted) == 1
    assert plan["reasons"]["r"].startswith("Claude: picked him")
    assert kept["reasons"] == {
        "r": "plays vs SAC 20:00 (rank 3); fills in for x (out: O)",
        "x": "out: O",
    }


def test_a_landed_details_rows_carry_the_re_reads_locks(store, notes, alerts, synthetic):
    # y's game started between the read and the save: Yahoo kept p<->x, and y is locked in
    # SG, so the re-plan can change nothing more (#124 C2)
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    landed = four_rows(p="PG", x="BN")
    *rest, y = landed.rows
    fresh = synthetic.add(replace(landed, rows=(*rest, replace(y, locked=True))))
    session = SynSession(url(league), synthetic.add(four_rows()), [(fresh, "")])
    run(session, [league], store, notes, alerts)
    (plan,), (kept,) = events(store, "plan_detail"), events(store, "landed_detail")
    assert len(session.submitted) == 1
    assert {r["id"]: r["locked"] for r in plan["rows"]}["y"] is False
    rows = {r["id"]: (r["before"], r["after"], r["locked"]) for r in kept["rows"]}
    assert rows == {
        "p": ("BN", "PG", False),
        "x": ("PG", "BN", False),
        "q": ("BN", "BN", False),
        "y": ("SG", "SG", True),
    }


def landed_page(p="BN", q="BN", r="BN", x="PG", y="SG"):
    return form_page(
        [
            make_row("p", ("PG", "BN"), slot=p, tip="20:00", rank=1),
            make_row("q", ("SG", "BN"), slot=q, tip="20:00", rank=2),
            make_row("r", ("PG", "BN"), slot=r, tip="20:00", rank=3),
            make_row("x", ("PG", "BN"), slot=x, status="O", tip="20:00", rank=50),
            make_row("y", ("SG", "BN"), slot=y, status="O", tip="20:00", rank=60),
        ],
        {"PG": 1, "SG": 1, "BN": 3},
    )


def test_an_owners_own_move_is_never_logged_as_a_kept_move_of_the_save(
    store, notes, alerts, synthetic
):
    # the save sent p in for x and was rejected; the re-read shows the owner's own lineup,
    # r in for x, which is enough (#124 C1)
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "r": "BN", "x": "PG", "y": "SG"})
    fresh = synthetic.add(landed_page(q="SG", r="PG", x="BN", y="BN"))
    session = SynSession(url(league), synthetic.add(landed_page()), [(fresh, "")])
    o = only(run(session, [league], store, notes, alerts), "L1")
    (plan,), (kept,) = events(store, "plan_detail"), events(store, "landed_detail")
    assert len(session.submitted) == 1
    # the pass reports the save's kept moves, not the owner's r BN->PG
    assert o.wrote and _moved(o.moves) == {("q", "BN", "SG"), ("x", "PG", "BN"), ("y", "SG", "BN")}
    assert ("p", "BN", "PG") in {(m["id"], m["from"], m["to"]) for m in plan["moves"]}
    assert {(m["id"], m["from"], m["to"]) for m in kept["moves"]} == {
        ("q", "BN", "SG"),
        ("x", "PG", "BN"),
        ("y", "SG", "BN"),
    }
    assert set(kept["reasons"]) == {"q", "x", "y"}
    assert {r["id"]: r["after"] for r in kept["rows"]}["r"] == "PG"  # the roster as re-read


def test_an_owners_move_of_a_row_the_save_asked_to_move_is_not_the_agents(
    store, notes, alerts, synthetic
):
    # the save asks p and q into the two open slots; Yahoo keeps the owner's lineup instead,
    # p and q each in the slot the save did not ask for, which is enough: a row counts as
    # the agent's only where Yahoo holds it in a slot a save asked for
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    session = SynSession(url(league), synthetic.add(two_way_rows()), [(None, "")])
    real_submit = session.submit_lineup

    def submit(u, fields):
        sent = slots_sent(fields)
        other = {"PG": "SG", "SG": "PG"}
        owners = two_way_rows(p=other[sent["p"]], q=other[sent["q"]], x="BN", y="BN")
        session.script[0] = (synthetic.add(owners), "")
        return real_submit(u, fields)

    session.submit_lineup = submit
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and o.wrote
    reported = {m[0] for m in _moved(o.moves) | _moved(o.landed)}
    assert "p" not in reported and "q" not in reported


def test_a_landed_moves_reasons_come_from_the_plan_that_was_sent(
    store, notes, alerts, synthetic, monkeypatch
):
    # the kept moves are the sent plan's, on the page it was made on: that plan explains them
    real, calls = runner.reasons, []

    def reasons(page, plan, moves, answer, ctx):
        calls.append((page, plan, moves))
        return real(page, plan, moves, answer, ctx)

    monkeypatch.setattr(runner, "reasons", reasons)
    session, _ = landed_enough(store, notes, alerts, synthetic)
    (first, landed) = calls
    assert landed[0] is first[0] and landed[1] is first[1]  # the page read, the plan sent
    assert slots_sent(session.submitted[0]) == dict(landed[1].lineup)
    assert {(m.yahoo_id, m.to_slot) for m in landed[2]} == {("p", "PG"), ("x", "BN")}


def test_a_retried_save_logs_no_landed_detail(store, notes, alerts, synthetic):
    partial_retry(store, notes, alerts, synthetic)
    assert events(store, "landed_detail") == [] and events(store, "landed_detail_failed") == []


def test_a_pass_whose_landed_part_was_enough_reports_only_the_moves_yahoo_kept(
    store, notes, alerts, synthetic
):
    # #123: the first plan was p<->x and q<->y; Yahoo kept p<->x and nothing more was
    # needed, so the outcome (the summary, run-once) and league_pass name p<->x only
    _, o = landed_enough(store, notes, alerts, synthetic)
    kept = {("p", "BN", "PG"), ("x", "PG", "BN")}
    assert o.wrote and {(m.yahoo_id, m.from_slot, m.to_slot) for m in o.moves} == kept
    (lp,) = events(store, "league_pass")
    assert lp["wrote"] is True
    assert {(m["id"], m["from"], m["to"]) for m in lp["moves"]} == kept


def test_a_pass_whose_save_kept_nothing_and_needed_nothing_reports_no_move(
    store, notes, alerts, synthetic
):
    # Yahoo kept none of the save, and x and y are healthy again on the re-read
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    healthy = four_rows()
    healthy = replace(healthy, rows=tuple(replace(r, status=None) for r in healthy.rows))
    session = SynSession(url(league), synthetic.add(four_rows()), [(synthetic.add(healthy), "")])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and o.wrote and o.moves == []
    (lp,) = events(store, "league_pass")
    assert lp["wrote"] is True and lp["moves"] == []


def test_reporting_what_yahoo_kept_changes_nothing_sent_saved_counted_or_read(
    store, notes, alerts, synthetic
):
    # #123 changes only what the pass reports: these are the records main kept at 8669261
    session, _ = landed_enough(store, notes, alerts, synthetic)
    assert session.submitted == [
        [("date", "2026-11-27"), ("p", "PG"), ("q", "SG"), ("x", "BN"), ("y", "BN")]
    ]
    page = "https://basketball.fantasysports.yahoo.com/nba/L1/1?date=2026-11-27&stat1=K"
    assert session.fetched == [page, page]  # the read, the re-read
    db = store._db
    assert db.execute("SELECT * FROM lineups").fetchall() == [
        ("L1", "2026-11-27", '{"p": "PG", "q": "BN", "x": "BN", "y": "SG"}')
    ]
    assert db.execute("SELECT * FROM fills").fetchall() == [
        ("L1", "2026-11-27", '{"started": ["p"], "benched": ["x"]}')
    ]
    assert sorted(db.execute("SELECT * FROM counters").fetchall()) == [
        ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 1),
        ("writes:L1", "2026-11-27", 1),
    ]
    (write,) = events(store, "lineup_write")
    assert (write["attempt"], write["verified"], len(write["moves"])) == (1, False, 4)
    assert alerts.keys == []


def test_an_invalid_replan_sends_no_retry_and_logs_no_retry_detail(store, notes, alerts, synthetic):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    formless = synthetic.add(replace(four_rows(p="PG", x="BN"), form=None))
    session = SynSession(url(league), synthetic.add(four_rows()), [(formless, "")])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and not o.wrote
    assert events(store, "lineup_invalid")
    assert events(store, "retry_detail") == [] and events(store, "retry_detail_failed") == []


# --- what a pass reports after a partly landed save (#126) ------------------------

PX = {("p", "BN", "PG"), ("x", "PG", "BN")}  # what Yahoo keeps of the first save
QY = {("q", "BN", "SG"), ("y", "SG", "BN")}  # the rest, which the retry sends

SAVED = ["retry verified", "retry confirmed on the re-read"]
FAILED = ["retry rejected", "retry failed", "save failed", "write cap", "invalid re-plan"]


def _moved(moves) -> set:
    return {(m.yahoo_id, m.from_slot, m.to_slot) for m in moves}


def _logged(moves) -> set:
    return {(m["id"], m["from"], m["to"]) for m in moves}


def partly_landed(store, notes, alerts, synthetic, case) -> tuple[SynSession, LeagueOutcome]:
    """The first save asks p<->x and q<->y and Yahoo keeps p<->x; ``case`` says how the
    rest goes."""
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    before = synthetic.add(four_rows())
    partial = synthetic.add(four_rows(p="PG", x="BN"))
    full = synthetic.add(four_rows(p="PG", q="SG", x="BN", y="BN"))
    formless = synthetic.add(replace(four_rows(p="PG", x="BN"), form=None))
    first = (partial, before)
    script = {
        "retry verified": [first, (full, full)],
        "retry confirmed on the re-read": [first, (full, "")],
        "retry rejected": [first, (partial, partial)],
        "retry failed": [first, (partial, FetchFailed("h2h", "timeout"))],
        "save failed": [(partial, FetchFailed("h2h", "timeout"))],
        "write cap": [first],
        "invalid re-plan": [(formless, "")],
    }[case]
    if case == "write cap":
        for _ in range(LIVE.limits.writes_per_league_day - 1):
            store.bump("writes:L1", FDATE)
    session = SynSession(url(league), before, script)
    return session, only(run(session, [league], store, notes, alerts), "L1")


@pytest.mark.parametrize("case", SAVED)
def test_a_pass_whose_retry_yahoo_keeps_reports_the_first_saves_landed_part_too(
    store, notes, alerts, synthetic, case
):
    # the pass reports the first save's landed p<->x beside the retry's q<->y
    session, o = partly_landed(store, notes, alerts, synthetic, case)
    assert len(session.submitted) == 2 and o.wrote
    assert _moved(o.moves) == PX | QY and o.landed == []
    (lp,) = events(store, "league_pass")
    assert lp["wrote"] is True and _logged(lp["moves"]) == PX | QY and lp["landed"] == []


@pytest.mark.parametrize("case", FAILED)
def test_a_failed_save_after_a_partial_land_reports_the_landed_part_apart_from_the_rest(
    store, notes, alerts, synthetic, case
):
    # the first save's p<->x is on Yahoo, so only the rest, q<->y, is not saved
    _, o = partly_landed(store, notes, alerts, synthetic, case)
    assert not o.wrote and o.problems
    assert _moved(o.landed) == PX and _moved(o.moves) == QY
    (lp,) = events(store, "league_pass")
    assert lp["wrote"] is False
    assert _logged(lp["landed"]) == PX and _logged(lp["moves"]) == QY


def test_a_failed_save_that_kept_nothing_reports_every_move_as_not_saved(
    store, notes, alerts, synthetic
):
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    before = synthetic.add(four_rows())
    session = SynSession(url(league), before, [(before, before), (before, before)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 2 and not o.wrote
    assert o.landed == [] and _moved(o.moves) == PX | QY


def _locked(page: TeamPage, *ids: str) -> TeamPage:
    return replace(page, rows=tuple(replace(r, locked=r.yahoo_id in ids) for r in page.rows))


@pytest.mark.parametrize(
    ("case", "locked"),
    [
        ("verified", ("q", "y")),
        ("confirmed on the re-read", ("q", "y")),
        ("what landed is enough", ("y",)),
    ],
)
def test_a_kept_save_reports_no_move_of_a_row_that_locked_before_it_moved(
    store, notes, alerts, synthetic, case, locked
):
    # q and y tip between the read and the save: Yahoo keeps p<->x and shows q and y
    # locked where they were, so the pass reports only the moves Yahoo shows (#128 M1)
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    shown = synthetic.add(_locked(four_rows(p="PG", x="BN"), *locked))
    response = shown if case == "verified" else ""
    session = SynSession(url(league), synthetic.add(four_rows()), [(shown, response)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 1 and o.wrote
    assert _moved(o.moves) == PX and o.landed == []


def two_way_rows(p="BN", q="BN", x="PG", y="SG"):
    """four_rows, but p and q may each play PG or SG."""
    return form_page(
        [
            make_row("p", ("PG", "SG", "BN"), slot=p, tip="20:00", rank=1),
            make_row("q", ("PG", "SG", "BN"), slot=q, tip="20:00", rank=2),
            make_row("x", ("PG", "BN"), slot=x, status="O", tip="20:00", rank=50),
            make_row("y", ("SG", "BN"), slot=y, status="O", tip="20:00", rank=60),
        ],
        {"PG": 1, "SG": 1, "BN": 2},
    )


@pytest.mark.parametrize(
    ("p_retry", "retry_fails", "not_saved"),
    [
        ("SG", False, {("p", "PG", "SG"), ("q", "BN", "PG"), ("y", "SG", "BN")}),
        ("SG", True, {("p", "PG", "SG"), ("q", "BN", "PG"), ("y", "SG", "BN")}),
        ("BN", False, {("p", "PG", "BN"), ("q", "BN", "PG")}),
    ],
)
def test_a_landed_move_of_a_row_the_failed_retry_moves_again_is_reported_as_landed(
    store, notes, alerts, synthetic, monkeypatch, p_retry, retry_fails, not_saved
):
    # Yahoo keeps the first save's p BN->PG and x PG->BN; the re-plan moves p on, or
    # back, and Yahoo doesn't keep that retry: p's BN->PG is still on Yahoo (#128 C2)
    league = syn_league()
    store.save_lineup("L1", FDATE, {"p": "BN", "q": "BN", "x": "PG", "y": "SG"})
    before = synthetic.add(two_way_rows())
    partial = synthetic.add(two_way_rows(p="PG", x="BN"))
    real, calls = runner._Pass._plans, []
    retry = {"p": p_retry, "q": "PG", "x": "BN", "y": "BN" if p_retry == "SG" else "SG"}

    def plans(self, t, page, saved, answer, starters):
        # every plan of the pass goes through _plans: the first read's, then the re-plan's
        out = real(self, t, page, saved, answer, starters)
        calls.append(out)
        if len(calls) != 2:
            return out
        # the rules re-plan of these rows converges, so the retry's plan is forced
        (last, read) = out[-1]
        return [*out[:-1], (replace(last, lineup=retry), read)]

    monkeypatch.setattr(runner._Pass, "_plans", plans)
    second = FetchFailed("h2h", "timeout") if retry_fails else partial
    session = SynSession(url(league), before, [(partial, before), (partial, second)])
    o = only(run(session, [league], store, notes, alerts), "L1")
    assert len(session.submitted) == 2 and not o.wrote
    assert slots_sent(session.submitted[0])["p"] == "PG"
    assert slots_sent(session.submitted[1])["p"] == p_retry
    assert _moved(o.landed) == PX and _moved(o.moves) == not_saved


def _records(store, alerts, session, o) -> dict:
    db = store._db
    return {
        "submitted": session.submitted,
        "fetched": len(session.fetched),
        "lineups": db.execute("SELECT * FROM lineups").fetchall(),
        "fills": db.execute("SELECT * FROM fills").fetchall(),
        "counters": sorted(db.execute("SELECT * FROM counters").fetchall()),
        "writes": [
            (w["attempt"], w["verified"], len(w["moves"])) for w in events(store, "lineup_write")
        ],
        "alerts": alerts.keys,
        "outcome": (o.wrote, o.problems),
    }


# Each case's records as main kept them at 38dff57: one form, sent once or twice
FORM = [("date", "2026-11-27"), ("p", "PG"), ("q", "SG"), ("x", "BN"), ("y", "BN")]
KEPT_PX = [("L1", "2026-11-27", '{"p": "PG", "q": "BN", "x": "BN", "y": "SG"}')]
FILLS_PX = [("L1", "2026-11-27", '{"started": ["p"], "benched": ["x"]}')]
MAIN_RECORDS = {
    "retry verified": {
        "submitted": 2,
        "fetched": 2,
        "lineups": [("L1", "2026-11-27", '{"p": "PG", "q": "SG", "x": "BN", "y": "BN"}')],
        "fills": [("L1", "2026-11-27", '{"started": ["p", "q"], "benched": ["x", "y"]}')],
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 1),
            ("writes:L1", "2026-11-27", 2),
        ],
        "writes": [(1, False, 4), (2, True, 2)],
        "alerts": [],
        "outcome": (True, []),
    },
    "retry confirmed on the re-read": {
        "submitted": 2,
        "fetched": 3,
        "lineups": [("L1", "2026-11-27", '{"p": "PG", "q": "SG", "x": "BN", "y": "BN"}')],
        "fills": [("L1", "2026-11-27", '{"started": ["p", "q"], "benched": ["x", "y"]}')],
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 1),
            ("writes:L1", "2026-11-27", 2),
        ],
        "writes": [(1, False, 4), (2, False, 2)],
        "alerts": [],
        "outcome": (True, []),
    },
    "retry rejected": {
        "submitted": 2,
        "fetched": 3,
        "lineups": KEPT_PX,
        "fills": FILLS_PX,
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 2),
            ("writes:L1", "2026-11-27", 2),
        ],
        "writes": [(1, False, 4), (2, False, 2)],
        "alerts": ["save_failed:L1"],
        "outcome": (False, ["save not confirmed for 2026-11-27 after 2 tries"]),
    },
    "retry failed": {
        "submitted": 2,
        "fetched": 3,
        "lineups": KEPT_PX,
        "fills": FILLS_PX,
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 2),
            ("writes:L1", "2026-11-27", 2),
        ],
        "writes": [(1, False, 4), (2, False, 2)],
        "alerts": ["fetch:L1"],
        "outcome": (False, ["fetch failed: h2h fetch failed: timeout"]),
    },
    "save failed": {
        "submitted": 1,
        "fetched": 2,
        "lineups": KEPT_PX,
        "fills": FILLS_PX,
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 1),
            ("writes:L1", "2026-11-27", 1),
        ],
        "writes": [(1, False, 4)],
        "alerts": ["fetch:L1"],
        "outcome": (False, ["fetch failed: h2h fetch failed: timeout"]),
    },
    "write cap": {
        "submitted": 1,
        "fetched": 2,
        "lineups": KEPT_PX,
        "fills": FILLS_PX,
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 1),
            ("writes:L1", "2026-11-27", 12),
        ],
        "writes": [(1, False, 4)],
        "alerts": ["write_cap:L1"],
        "outcome": (False, ["write cap reached (12/12) for 2026-11-27"]),
    },
    "invalid re-plan": {
        "submitted": 1,
        "fetched": 2,
        "lineups": KEPT_PX,
        "fills": FILLS_PX,
        "counters": [
            ("rejected:L1:b7fb60c73d6ecfd5", "2026-11-27", 1),
            ("writes:L1", "2026-11-27", 1),
        ],
        "writes": [(1, False, 4)],
        "alerts": ["invalid:L1"],
        "outcome": (False, ["page has no lineup form"]),
    },
}


@pytest.mark.parametrize("case", SAVED + FAILED)
def test_reporting_a_partial_land_changes_nothing_sent_saved_counted_or_read(
    store, notes, alerts, synthetic, case
):
    # #126 changes only what the pass reports
    session, o = partly_landed(store, notes, alerts, synthetic, case)
    assert all(fields == FORM for fields in session.submitted)
    records = _records(store, alerts, session, o)
    assert {**records, "submitted": len(session.submitted)} == MAIN_RECORDS[case]


def rejected_swap(store, notes, alerts, synthetic, adviser=None) -> dict:
    """Yahoo ignores the IL swap save, so the retry re-plans without the swap and b fills
    cade's Util slot: a plan unlike the first. Returns the retry's detail."""
    league = syn_league()
    b = make_row("b", ("Util", "BN"), slot="BN", tip="20:00", rank=30)
    page = synthetic.add(cade_allen_page(extra=[b]))
    run(
        FakeSession({url(league): page}, respond="ignore"),
        [league],
        store,
        notes,
        alerts,
        adviser=adviser,
    )
    (retry,) = events(store, "retry_detail")
    return retry


def test_a_replan_that_differs_logs_its_own_rows(store, notes, alerts, synthetic):
    # the first plan swapped cade into IL for allen; the re-plan has no swap
    retry = rejected_swap(store, notes, alerts, synthetic)
    after = {r["id"]: r["after"] for r in retry["rows"]}
    assert after == {"cade": "BN", "x": "PG", "allen": "IL", "b": "Util"}
    assert {(m["id"], m["to"]) for m in retry["moves"]} == {("cade", "BN"), ("b", "Util")}


def test_a_retry_move_is_never_credited_to_claude(store, notes, alerts, synthetic):
    # Claude agreed with the rules' swap; the re-plan's fill b is the rules' own (#121 C1)
    adviser = FakeAdviser(store, agree=True)
    retry = rejected_swap(store, notes, alerts, synthetic, adviser)
    (first,) = events(store, "plan_detail")
    assert len(adviser.calls) == 1
    assert not any(r.startswith("Claude: ") for r in first["reasons"].values())
    assert retry["reasons"]["b"] == "plays vs SAC 20:00 (rank 30); fills in for cade (out: O)"
    assert not any(r.startswith("Claude: ") for r in retry["reasons"].values())
