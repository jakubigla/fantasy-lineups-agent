"""Watch passes for overnight roto adds (ADR 0002): read the night, decide, record, and in
``live`` save.

A pass runs for the roto account while ``[adds] mode`` is not ``off``: NBA.com's scoreboard and
box scores, events (who gains when a player is out is learned from this season's and last
season's box scores in ``signals/nba_history``, plus the owner's hints), then, only when there
is an event, each roto league's team page and free-agent list, the ``rostered_out`` events its
team page shows (a regular of the who-gains map whom Yahoo shows out), candidates less those
the league-size cut leaves out (``engine.adds.screen``), ``decide_add`` (Claude, with the posts
of every post source) and ``validate_add``. With ``off`` nothing is fetched at all. A waiver
player (``W``) is never handed to ``decide_add``: one who stands to gain from an absence is
only listed, worth a claim (``engine.adds.claims``), in the decision's record, the summary and
the cockpit, for the owner to claim.

Yahoo's Transaction Trends (``urls.trends``) is read at most once every ``TRENDS_EVERY``,
first in a pass's Yahoo session. A player trending across Yahoo (``engine.trends``, against the
read before) is a ``trending`` event: a pass that read the page reads the leagues even with no
NBA event when one of them has a trend still to decide on, and he is a candidate wherever he is
a free agent (``FA``). Every pass that reads the leagues offers the last read's trends, and the
free-agent lists' daily rise counts only on such a pass (``engine.trends``). A league that
decided on a trending candidate (Claude answered, or the rules decided) is not offered him
again that night until his adds have grown (``TrendRule.pending``). Decisions on trends
alone (no candidate gains from an NBA event) may ask Claude ``trend_calls`` times a fantasy
day, so the NBA events keep the add calls; any NBA event makes it a normal call. The last read, the one before it and what each league decided on are kept in the
state DB (``TREND_STATE``), so a restart neither re-reads early nor re-asks. A read becomes the
last one only once a pass decided on it (result ``ok``). A watcher built with ``trends=None``
reads no trends.

A league's pages are read again only when due (``_Kept.due``): its free-agent list after a new
or changed event (``_marks``: its ``night_key`` and who gains as a set, never its reason;
a league's own ``rostered_out`` decided on its list counts as read for, so there the
``starter_out`` the same absence becomes is no new event, though in a league that never
decided on it it is; an add made for either is named on the other), a newly
trending player, or once ``[adds] reread_minutes`` old; its team page at ``TEAM_EVERY`` times
that age and after a save that left. Otherwise the pass decides on the last read (kept in memory for the fantasy
date), and records it as read. An add decided on a page not read in its pass has that page read
again and is decided again (``_decide``), so every add stands on pages just read. A league
whose team page loads but can't be parsed, the same way in ``SKIP_AFTER`` passes in a row, is
not read again that night (a ``SKIP`` event, one summary line); a page that did not load never
counts.

A pass reads no Yahoo page once today's roto page count is within the lineups' reserve of
``[limits] yahoo_daily_pages``: their pages on the second busiest of the last days that had
any (with one such day, that day), plus
``[adds] page_reserve_margin``, never under ``[adds] page_reserve``
(``StateStore.lineup_reserve``).
Its result is ``page_reserve``. The pages a pass's session reads count apart as the watch
passes' (``state.watch_pages``), for the reserve, ``lineups status`` and the summary.

``shadow`` records each decision and writes nothing: the Yahoo session a pass gets is wrapped
so it can only read a page (``fetch``), and the add page is never loaded. A shadow "would
add" counts against the caps for the rest of the fantasy day, as a real add would: the player
leaves the free agents and the drop leaves the droppable list. ``live`` hands each validated
decision to the watcher's ``writer`` (``adds_writer.LiveWriter``, the one place one is handed
on), on the session the daemon opened in adds mode ``live``, unless a lineup check fell due
first; without a writer ``live`` is refused. A save that reached Yahoo counts against the
caps (the ``adds:<league>`` counter, as ``lineups adds-once`` keeps it, and the pass's own
record); one that never left does not. A kept save's league is named in the result
(``added``), so the daemon runs its lineup pass and the new player starts if he plays.

Each pass saves its inputs under ``<data>/nights/<fantasy date>/<HHMMSS>/`` (Yahoo pages
sanitized, as fixtures are; kept ``NIGHTS_KEPT_DAYS``) with what it decided and its request
log, so ``replay`` re-runs the decision on a recorded night. What each post source gave the
pass (``signals/health.py``) goes in the recording (``source_health``) and in an
``adds_sources`` state event, for ``lineups status`` and the cockpit. After the posts a pass
reads the NBA's official injury report (``signals/nba_injuries``, at most once an hour, kept in
the state DB): its rows go in the recording (``injuries``) and its line in the source health.
The report and the night's posts raise and end the ``may_miss``es (``engine.may_miss``), kept in
the state DB across nights (``STANDING``): the pass's result and recording carry them, and a
``MAY_MISS`` state event, logged when they change, gives them to the summary and the cockpit.
A standing one is an event of the pass, as an NBA event is (it reads the leagues), unless a
``starter_out`` or ``rostered_out`` for him that night takes its place in a league. An absence
with a may_miss behind it, or a ``starter_out`` the report still lists out, is judged over its
window (``engine.window``, #148): his team's next ``[adds] absence_games`` games, from the
schedule each day pass's backfill reads (kept in the state DB, ``SCHEDULE``), with the league's
games-played pace from its team page's Maximum Games box.

An add call gets its league's category standings (#134, ``_StandingsReader``): the classic
standings view (``urls.standings``, the one ``opt_out`` read the guard lets out) read through
the pass's Yahoo reader, only when the call is about to be made, at most once a pass, and kept
for the fantasy date, so a later pass's call reads no page and its packet stays the same; a
failed read is tried again after ``STANDINGS_RETRY``. The pass records them (``standings``) for
``replay``, and their ``Yahoo standings`` line joins the source health. A page that can't be
read gives the call no standings, never a stop.
"""

import contextlib
import gzip
import hashlib
import json
import logging
import shutil
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, NamedTuple, Protocol
from zoneinfo import ZoneInfo

from lineups_agent import fixture_sanitize, paths
from lineups_agent.adds_once import adds_counter
from lineups_agent.adds_writer import UNCONFIRMED, Written
from lineups_agent.adviser.adds import AddDecision, Yielded, decide_add
from lineups_agent.adviser.claude import AddAdviser, NoAnswer
from lineups_agent.adviser.packet import standings_view
from lineups_agent.bbm import reader as bbm_reader
from lineups_agent.bbm.reader import BbmOpener, BbmReader, projections_from
from lineups_agent.browser.session import (
    BrowserBusy,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
    PageResult,
)
from lineups_agent.config import AddsConfig, Config
from lineups_agent.engine import may_miss
from lineups_agent.engine.adds import (
    Candidate,
    Claim,
    claim_line,
    claims,
    league_pool,
    screen,
    season_lines,
)
from lineups_agent.engine.droppable import Droppable, DroppableStore
from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.events import (
    ABSENCES,
    detect,
    may_miss_events,
    night_key,
    rostered_out,
    with_hints,
)
from lineups_agent.engine.hints import Hint, HintStore
from lineups_agent.engine.impact import ImpactSettings
from lineups_agent.engine.trends import Trend, TrendRule
from lineups_agent.engine.trends import events as trend_events
from lineups_agent.engine.validate import normalize_url
from lineups_agent.engine.window import next_games, slot_paces
from lineups_agent.engine.window import windows as absence_windows
from lineups_agent.gains_map import GainsMap, entry_from, rebuild
from lineups_agent.models import (
    AddAnswer,
    BbmProjections,
    CategoryStanding,
    Event,
    FreeAgent,
    InjuryReport,
    LeagueInfo,
    MayMiss,
    NbaBoxScore,
    NbaGame,
    NbaPlayerLine,
    RotoStandings,
    SocialPost,
    Source,
    TeamPage,
    TrendPlayer,
    WebRead,
    WhoGains,
)
from lineups_agent.names import normalize_name
from lineups_agent.sanitize import sanitize
from lineups_agent.scheduler import WATCH_LEAD, Slate, fantasy_date
from lineups_agent.signals import health
from lineups_agent.signals.health import HealthStatus, SourceHealth
from lineups_agent.signals.http import Transport, recording
from lineups_agent.signals.nba_history import (
    BackfillResult,
    BoxScoreStore,
    backfill,
    this_and_last,
)
from lineups_agent.signals.nba_injuries import NbaInjuries, report_from
from lineups_agent.signals.nba_live import NbaLive
from lineups_agent.signals.posts import X_SOURCES, XFactory, collect, post_sources
from lineups_agent.state import ADDS_DECISION, StateStore, watch_pages
from lineups_agent.yahoo import urls
from lineups_agent.yahoo.parsers import (
    ParseError,
    not_drafted,
    parse_free_agents,
    parse_games_played,
    parse_standings,
    parse_team_page,
    parse_trends,
    roster_missing,
)

__all__ = [
    "AddedFor",
    "AddsWatcher",
    "LeagueDecision",
    "LeagueRead",
    "PassInputs",
    "RecordedPass",
    "WatchResult",
    "decide_pass",
    "load_night",
    "replay",
    "replay_lines",
    "summary_lines",
]

log = logging.getLogger(__name__)

NIGHTS_KEPT_DAYS = 30
POSTS_WINDOW = timedelta(hours=12)  # posts older than this are no longer passed on
# The add call's tool log as a decision records it: its first URLs, and every one a source
# cites. The answer keeps the whole log, which its citations are checked against.
WEB_KEPT = 60
BACKFILL_MAX_GAMES = 100  # per day pass, at one game a second
# The previous season's games, per day pass, once this season has no final left to fetch:
# its 1230 games in about four nights.
PAST_SEASON_MAX_GAMES = 400
LAST_PASS = "adds:last_pass"  # state DB key: the last watch pass, for status
YIELDED = "yielded to a lineup check"  # why a league went undecided: a check was due
NOT_SENT_YIELDED = "not sent: yielded to a lineup check"  # a live save a check came before
YIELDED_RESULT = "yielded"  # a pass's result when it stopped for a lineup check
TRENDS = "trends"  # in ``unread``: the trends page, when it could not be read
TRENDS_EVERY = timedelta(hours=1)  # the trends page is read at most this often
TREND_STATE = "adds:trends"  # state DB key: the night's trend reads and what was decided on
TREND_CALLS = "adds:trend_calls"  # state DB counter: trend-only add calls, per fantasy date
TREND_CALLS_SPENT = "no add: today's add calls for trends alone are spent"
PAGE_RESERVE = "page_reserve"  # a pass's result when the day's last pages are the lineups'
DECISION = ADDS_DECISION  # event kind: one league's decision in one pass
INPUT_KEYS = ("events", "candidates", "droppable", "open_spot", "posts", "standings", "windows")
PASS = "adds_pass"  # event kind: one watch pass
CRASH = "adds_crash"  # event kind: a watch pass that raised
CRASH_ALERT = "adds:crash"  # its alert key: quiet (status), never the lineups' ``crash``
SKIP = "adds_skip"  # event kind: a league not read again tonight, its team page failing
SKIP_AFTER = 2  # the same parse failure of a team page this many passes in a row: skipped
MAY_MISS = "adds_may_miss"  # event kind: the may_misses standing, when they change
# State DB key: what the last pass's ``may_miss.update`` gave, the may_misses standing and
# those a report ended (kept ``DAYS``, marked ``ended``).
STANDING = "adds:may_miss"
MAY_MISS_LOGGED = "adds:may_miss_logged"  # state DB key: the last ``MAY_MISS`` event logged
# State DB key: the season's games still to tip when the day pass's backfill last read the
# schedule, for the windows (#148).
SCHEDULE = "adds:schedule"
TEAM_EVERY = 2  # a kept team page is read again after this many ``[adds] reread_minutes``
STANDINGS = "Yahoo standings"  # the standings reads' source-health line (#134)
STANDINGS_RETRY = timedelta(hours=1)  # a failed standings read is not tried again sooner
_IN = "inputs.json.gz"
# A replay line whose answer was recorded before Claude cited sources (no source check).
UNCHECKED_NOTE = " (the night's answer predates cited sources: not checked)"
_OUT = "result.json"
_REQUESTS = "requests.json"


def _past(record: str | None) -> dict | None:
    """The previous season's progress in an ``adds:backfill`` record, None without one."""
    try:
        past = json.loads(record).get("past") if record else None
    except (ValueError, AttributeError):
        return None
    return past if isinstance(past, dict) else None


class Reader(Protocol):
    def fetch(self, url: str) -> PageResult: ...


# Opens the roto account's Yahoo session: the session and the account's leagues.
Sent = list[tuple[str, str, str]]  # (method, URL, "sent" or "blocked: <reason>")
# The roto session, its leagues and the session's own log of what it sent or blocked.
YahooOpener = Callable[[], AbstractContextManager[tuple[Any, Sequence[LeagueInfo], Sent]]]


class Writer(Protocol):
    """The live add/drop save (``adds_writer.LiveWriter``): gets the open session, one
    validated decision, the pass's time and fantasy date; says what it did. Never raises."""

    def __call__(
        self, session: Any, league: LeagueInfo, decision: AddDecision, at: datetime, fdate: date
    ) -> Written: ...


class _Adviser(Protocol):
    def decide(
        self, league_id: str, packet: dict, timeout_s: int, today: date
    ) -> AddAnswer | NoAnswer: ...


class AddedFor(NamedTuple):
    """An add made tonight in one league, and one event it acted on."""

    event: str  # ``Event.key``
    player: str  # the added player's name, as the free-agent list gives it


@dataclass(frozen=True)
class LeagueRead:
    """One roto league as a pass read it."""

    league: LeagueInfo
    team_html: str  # sanitized as a fixture is
    players_html: str  # the free-agent list, sanitized as a fixture is
    adds_today: int  # adds in this league this fantasy day before the pass
    added: tuple[str, ...] = ()  # Yahoo ids added today: no longer free agents
    dropped: tuple[str, ...] = ()  # names dropped today: no longer to be dropped, nor worth a claim
    added_for: tuple[AddedFor, ...] = ()  # the adds made here tonight, for Claude


@dataclass(frozen=True)
class PassInputs:
    """Everything a pass decides on: what it records and a replay reads back."""

    at: datetime  # aware, in the local zone Yahoo showed tip times in
    fdate: date
    games: tuple[NbaBoxScore, ...]  # tonight's box scores: started, final, or about to tip
    posts: tuple[SocialPost, ...]  # every post of the night so far, newest first
    droppable: tuple[Droppable, ...]  # every league's list, after the pass's roster upkeep
    leagues: tuple[LeagueRead, ...]
    adds_tonight: int  # adds in every league this fantasy day before the pass
    adds_per_league_day: int
    adds_per_night: int | None
    # Leagues decided before the pass yielded to a lineup check; None: all of them.
    decide_first: int | None = None
    # The season's box scores the pass decided with (game ids): a replay uses just these.
    history_ids: tuple[str, ...] = ()
    previous_ids: tuple[str, ...] = ()  # and last season's
    scoreboard: tuple[NbaGame, ...] = ()  # the night's games as NBA.com listed them
    trend_rule: TrendRule | None = None  # None: no trends
    trends: tuple[TrendPlayer, ...] = ()  # the night's last read of the trends page
    trends_before: tuple[TrendPlayer, ...] = ()  # the read before it, if any
    # (league id, Yahoo id, his adds then): the trending candidates each league decided on.
    trends_asked: tuple[tuple[str, str, int], ...] = ()
    trend_calls_left: int = 0  # add calls left today for decisions on trends alone
    # Basketball Monster's projections, as read for the pass's add calls; None: not read.
    projections: BbmProjections | None = None
    # The who-gains map's entries of the players Yahoo shows out on the team pages read, for
    # ``rostered_out``; and the owner's hints in force on ``fdate``.
    who_gains: tuple[WhoGains, ...] = ()
    hints: tuple[Hint, ...] = ()
    # The NBA's official injury report as the pass read it (or kept it from a read within the
    # hour); None: not read, or it could not be.
    injuries: InjuryReport | None = None
    # Each league's category standings its add call read (#134): none for a league with no
    # call, or whose page could not be read.
    standings: tuple[RotoStandings, ...] = ()
    # The may_misses standing (``engine.may_miss``), each with his map entry in ``who_gains``:
    # events the pass decides on (#148).
    may_miss: tuple[MayMiss, ...] = ()
    # Each team's next ``absence_games`` games after ``at``, of the schedule the day passes
    # keep (``SCHEDULE``): the windows' games. None kept: no window has a game.
    schedule: tuple[NbaGame, ...] = ()
    absence_games: int = 4  # ``[adds] absence_games``
    pace_tolerance: float = 0.03  # ``[roto] pace_tolerance``: when a slot type is over pace


@dataclass(frozen=True)
class LeagueDecision:
    league: LeagueInfo
    decision: AddDecision
    evidence: tuple[str, ...] = ()  # the events behind the add
    outcome: str = ""  # what was done with it: "shadow", or the writer's line
    sent: bool = False  # live: a POST may have reached Yahoo (it counts against the caps)
    saved: bool = False  # live: Yahoo kept it (the team page re-read shows it)
    # (Yahoo id, his adds today): the trending candidates this decision settled.
    trends_asked: tuple[tuple[str, int], ...] = ()
    trend_call: bool = False  # Claude was asked about trending candidates alone
    # The league's own rostered_outs (Yahoo's status on its team page) it decided on; none
    # when its pages could not be read or its trend calls were spent first.
    rostered: tuple[Event, ...] = ()
    # The waiver players worth a claim (``engine.adds.claims``): listed for the owner, never
    # handed to the add.
    claims: tuple[Claim, ...] = ()


@dataclass(frozen=True)
class WatchResult:
    result: str  # "ok", "refused", "browser_busy", "needs_login", "page_budget", "yahoo: ..."
    slate: Slate | None
    events: tuple[Event, ...] = ()
    decisions: tuple[LeagueDecision, ...] = ()
    unread: tuple[tuple[str, str], ...] = ()  # (league id, why) for leagues not read
    # (method, URL, "sent" or "blocked: <reason>"): every request of the pass, Yahoo's as
    # its guarded session handed them on or blocked them.
    requests: tuple[tuple[str, str, str], ...] = ()
    # A backfill stopped for a lineup check, with games of its day pass's cap left: the
    # daemon asks the next pass to go on with it.
    backfill_left: bool = False
    # Leagues where a live save was kept: the daemon runs their lineup pass next.
    added: tuple[str, ...] = ()
    source_health: tuple[SourceHealth, ...] = ()  # what each post source read gave the pass
    # The regulars who may miss their team's next games (``engine.may_miss``), standing after
    # the pass: shown, and each league's add decision decides on them.
    may_miss: tuple[Event, ...] = ()


@dataclass(frozen=True)
class RecordedPass:
    path: Path
    inputs: PassInputs
    answers: Mapping[str, AddAnswer | NoAnswer]  # what Claude said, per league asked
    decisions: tuple[dict, ...]  # what the night decided, as recorded
    # Leagues whose answer was recorded with no ``sources`` key: before Claude cited any (a
    # no-answer has none either, and nothing to check).
    unsourced: frozenset[str] = frozenset()


# --- the decision, shared by the night and the replay ------------------------------------


class _Posts:
    """A post source over the posts a pass already holds."""

    def __init__(self, posts: Sequence[SocialPost]) -> None:
        self._posts = tuple(posts)

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        return tuple(p for p in self._posts if p.posted_at >= since)


def _evidence(add: FreeAgent, events: Sequence[Event]) -> tuple[str, ...]:
    name = normalize_name(add.name)
    return tuple(
        f"{e.player}: {e.reason}"
        for e in events
        if e.team.upper() == add.nba_team.upper()
        and name in {normalize_name(b) for b in e.beneficiaries}
    )


def _none(league_id: str, reason: str) -> AddDecision:
    return AddDecision(league_id, None, None, None, reason)


class _Asking:
    """The add call as one league's decision makes it: whether Claude was asked, and
    whether he failed to answer (no decision was made)."""

    def __init__(self, adviser: _Adviser) -> None:
        self._adviser = adviser
        self.asked = False
        self.failed = False

    def decide(
        self, league_id: str, packet: dict, timeout_s: int, today: date
    ) -> AddAnswer | NoAnswer:
        self.asked = True
        answer = self._adviser.decide(league_id, packet, timeout_s, today)
        self.failed = isinstance(answer, NoAnswer)
        return answer


def _trends(inputs: PassInputs, agents: Sequence[FreeAgent]) -> tuple[Trend, ...]:
    rule = inputs.trend_rule
    return rule.trends(inputs.trends, inputs.trends_before, agents) if rule else ()


def decide_pass(
    inputs: PassInputs,
    history: Sequence[NbaBoxScore],
    adviser: _Adviser,
    *,
    timeout_s: int,
    must_yield: Callable[[], bool] | None = None,
    projections: Callable[[], BbmProjections | None] | None = None,
    previous: Sequence[NbaBoxScore] = (),
    unsourced: Collection[str] = (),
    standings: Callable[[LeagueInfo], RotoStandings | None] | None = None,
) -> tuple[tuple[Event, ...], tuple[LeagueDecision, ...]]:
    """Each league's decision on ``inputs``, with ``history`` (the season's earlier box
    scores, every team's) and ``previous`` (last season's) for the events and the league-size
    cut; the events too, each league's ``rostered_out`` among them. Each league also decides on
    ``inputs.may_miss`` (as ``may_miss`` events, but those a ``starter_out`` or ``rostered_out``
    for him takes the place of there), each absence with a window judged over it
    (``engine.window``). Pure but for Claude. A league whose pages can't
    be read gets no add and says why. Before each league, ``must_yield()`` true stops the
    pass there (a lineup check is due): only the leagues before it are decided, as they are
    when ``inputs.decide_first`` says the night stopped there. It is asked again after an
    add call's BBM read, before Claude: true stops the pass there too. ``projections`` gives BBM's
    projections to an add call (the night's reader); a replay gives the recorded ones.
    ``standings`` gives a league's category standings to its add call the same way (the
    night's ``_StandingsReader``); without it, those ``inputs`` recorded.
    ``unsourced``: leagues whose answer is a recorded one kept before Claude cited sources, given
    no source check (a replay's only)."""
    tz = inputs.at.tzinfo
    assert tz is not None
    recorded = {s.league_id: s for s in inputs.standings}
    table = standings or (lambda lg: recorded.get(lg.league_id))
    pages: list[tuple[LeagueRead, TeamPage, list[FreeAgent]] | tuple[LeagueRead, str]] = []
    positions: dict[str, tuple[str, ...]] = {}
    for read in inputs.leagues:
        lg = read.league
        try:
            page = parse_team_page(read.team_html, lg.league_id, lg.team_id, inputs.fdate, tz)
            agents = parse_free_agents(read.players_html, inputs.fdate)
        except ParseError as e:
            pages.append((read, f"no add: could not read Yahoo ({e})"))
            continue
        positions |= {a.name: a.positions for a in agents}
        pages.append((read, page, agents))
    events = with_hints(
        detect(inputs.games, history, positions=positions, previous=previous), inputs.hints
    )
    lines = season_lines(history, ImpactSettings().min_games)
    standing = may_miss_events(inputs.may_miss, inputs.who_gains, inputs.hints)
    rostered: dict[str, Event] = {}  # each league's rostered_out, each once
    trends = _trends(inputs, [a for item in pages if len(item) == 3 for a in item[2]])
    asked = {(lid, yid): adds for lid, yid, adds in inputs.trends_asked}
    calls_left = inputs.trend_calls_left
    offered: dict[str, Event] = {}  # the trending events any league was offered

    caps = AddsConfig(
        mode="shadow",
        adds_per_league_day=inputs.adds_per_league_day,
        adds_per_night=inputs.adds_per_night,
    )
    tonight = inputs.adds_tonight
    decided: list[LeagueDecision] = []
    for i, item in enumerate(pages):
        if inputs.decide_first is not None and i >= inputs.decide_first:
            break
        if must_yield is not None and must_yield():
            break
        if len(item) == 2:
            read, why = item
            decided.append(LeagueDecision(read.league, _none(read.league.league_id, why)))
            continue
        read, page, agents = item
        lid = read.league.league_id
        dropped = {normalize_name(n) for n in read.dropped}
        # By ``night_key``: an add made for a rostered_out is named on the starter_out the
        # same absence becomes once his game's box score shows it, and the other way round.
        added_for: dict[str, list[str]] = {}
        for key, player in read.added_for:
            added_for.setdefault(night_key(key), []).append(player)
        # Free agents only: a waiver player is never offered, validated or registered.
        free = [a for a in agents if a.availability == "FA" and a.yahoo_id not in read.added]
        pending = inputs.trend_rule.pending(trends, lid, asked) if inputs.trend_rule else ()
        own = rostered_out(page, inputs.who_gains, inputs.hints, inputs.fdate, events)
        rostered |= {e.key: e for e in own}
        # A starter_out or rostered_out for him takes his may_miss's place tonight.
        out_tonight = {e.person_id for e in (*events, *own) if e.kind in ABSENCES}
        behind = tuple(e for e in standing if e.person_id not in out_tonight)
        here = events + own + behind + trend_events(pending)
        spans = absence_windows(
            here,
            standing=inputs.may_miss,
            report=inputs.injuries,
            schedule=inputs.schedule,
            now=inputs.at,
            n=inputs.absence_games,
        )
        pace = slot_paces(
            _games_played(read.team_html), read.league, inputs.fdate, inputs.pace_tolerance
        )
        added_tonight = {
            e.key: added_for[night_key(e.key)] for e in here if night_key(e.key) in added_for
        }
        pool = league_pool(read.league)
        found = screen(here, free, inputs.games, lines=lines, pool=pool).candidates
        # Never a player the agent dropped tonight: the owner is not told to undo its drop.
        worth = tuple(
            c
            for c in claims(here, agents, lines=lines, pool=pool)
            if normalize_name(c.agent.name) not in dropped
        )
        on_trends = [c for c in found if any(e.kind == "trending" for e in c.events)]
        # On trends alone: no candidate gains from an NBA event (a trending backup of an out
        # starter is the event's candidate, and his decision is a normal call).
        alone = bool(found) and all(e.kind == "trending" for c in found for e in c.events)
        offered |= {e.key: e for c in on_trends for e in c.events if e.kind == "trending"}
        if alone and calls_left <= 0:
            decided.append(LeagueDecision(read.league, _none(lid, TREND_CALLS_SPENT), claims=worth))
            continue
        asking = _Asking(adviser)
        try:
            decision = decide_add(
                asking,  # type: ignore[arg-type]  # any object with AddAdviser.decide
                read.league,
                page,
                free,
                here,
                [
                    e
                    for e in inputs.droppable
                    if e.league == lid and normalize_name(e.player) not in dropped
                ],
                sources=[_Posts(inputs.posts)],
                since=inputs.at - POSTS_WINDOW,
                adds_today=read.adds_today,
                adds_tonight=tonight,
                caps=caps,
                timeout_s=timeout_s,
                now=inputs.at,
                games=inputs.games,
                added_tonight=added_tonight,
                projections=projections or (lambda: inputs.projections),
                standings=_view(table, read.league),
                must_yield=must_yield,
                lines=lines,
                check_source=lid not in unsourced,
                windows=spans,
                report=inputs.injuries,
                pace=pace,
            )
        except Yielded:  # a check came due during the BBM read: no call
            break
        evidence = _evidence(decision.add, here) if decision.add else ()
        if decision.add is not None:
            tonight += 1
        call = alone and asking.asked
        calls_left -= call
        settled = (
            () if asking.failed else tuple((c.agent.yahoo_id, _adds(c, trends)) for c in on_trends)
        )
        decided.append(
            LeagueDecision(
                read.league,
                decision,
                evidence,
                trends_asked=settled,
                trend_call=call,
                rostered=own,
                claims=worth,
            )
        )
    return events + tuple(rostered.values()) + tuple(offered.values()), tuple(decided)


def _games_played(team_html: str) -> dict[str, tuple[int, int]]:
    """The team page's Maximum Games box (slot type -> (played, max)); none when it can't be
    read: the pace is then not known."""
    try:
        return parse_games_played(team_html)
    except ParseError:
        return {}


def _view(
    table: Callable[[LeagueInfo], RotoStandings | None], league: LeagueInfo
) -> Callable[[], Mapping[str, object] | None]:
    """``league``'s standings as its add call's packet carries them, read when it asks."""

    def view() -> Mapping[str, object] | None:
        got = table(league)
        return standings_view(got) if got is not None else None

    return view


class _StandingsReader:
    """Each roto league's category standings for the pass's add calls (#134): its classic
    standings view (``urls.standings``), read through the pass's Yahoo reader (so the page
    reserve, the session's page cap and its pacing hold), only when an add call in that
    league asks for them, at most once a pass. A login needed or a busy browser is kept in
    ``stop``, for the pass to end on once its decisions are made, with its alert. A read is kept in ``kept`` (the watcher's,
    for the fantasy date): a later pass's call takes it with no page, so its packet stays
    the same and an unchanged call is not asked again; a failed read is kept
    ``STANDINGS_RETRY``. A read that fails gives no standings and the call goes on;
    ``health`` says how the pass's reads went. Never raises."""

    def __init__(self, reader: Reader, kept: "dict[str, _KeptStandings]", now: datetime) -> None:
        self._reader = reader
        self._kept = kept
        self._now = now
        self.read: dict[str, RotoStandings] = {}  # league id: what its call got this pass
        self.failed: dict[str, tuple[HealthStatus, str]] = {}  # league id: (status, why)
        # A login needed or a busy browser: no further read, and the pass ends on it once
        # its decisions are made (``stop``), with its alert, as on any other page.
        self.stop: NeedsLogin | BrowserBusy | None = None

    def __call__(self, league: LeagueInfo) -> RotoStandings | None:
        lid = league.league_id
        if self.stop is None and lid not in self.read and lid not in self.failed:
            kept = self._kept.get(lid)
            if kept is None or (kept.standings is None and self._now - kept.at >= STANDINGS_RETRY):
                try:
                    kept = self._kept[lid] = self._read(league)
                except (NeedsLogin, BrowserBusy) as e:  # not kept: the pass ends on it
                    self.stop = e
                    self.failed[lid] = (health.FAILED, health.first_line(e))
                    return None
            if kept.standings is not None:
                self.read[lid] = kept.standings
            else:
                self.failed[lid] = kept.problem
        return self.read.get(lid)

    def _read(self, league: LeagueInfo) -> "_KeptStandings":
        lid = league.league_id
        try:
            html = self._reader.fetch(urls.standings(lid)).html
            return _KeptStandings(self._now, parse_standings(html, lid, league.team_id))
        except (NeedsLogin, BrowserBusy):
            raise
        except (PageReserve, PageBudgetExceeded) as e:  # read nothing on purpose
            return _KeptStandings(self._now, None, (health.OFF, health.first_line(e)))
        except Exception as e:  # noqa: BLE001 - standings never cost the add call
            log.warning("adds: could not read the standings of league %s: %s", lid, e)
            return _KeptStandings(self._now, None, (health.FAILED, health.first_line(e)))

    def health(self) -> SourceHealth:
        """``ok`` with the leagues whose call got standings, else the first failure
        (``health.report``), with its league's id; ``not read`` when no add call asked."""
        if not self.read and not self.failed:
            return _standings_not_read()
        problems = [(status, f"league {lid}: {why}") for lid, (status, why) in self.failed.items()]
        return replace(health.report(STANDINGS, len(self.read), problems), unit="league")


@dataclass(frozen=True)
class _KeptStandings:
    """A league's standings read: when, what it gave, or why it gave nothing."""

    at: datetime
    standings: RotoStandings | None
    problem: tuple[HealthStatus, str] = (health.FAILED, "")


def _standings_not_read() -> SourceHealth:
    return SourceHealth(STANDINGS, health.NOT_READ, reason="no add call", unit="league")


def _adds(c: Candidate, trends: Sequence[Trend]) -> int:
    """The candidate's adds today on the trend he came from (0: none known)."""
    return next((t.adds or 0 for t in trends if t.yahoo_id == c.agent.yahoo_id), 0)


# --- recording -----------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    raise TypeError(f"not JSON: {type(value).__name__}")


def _dt(text: str, tz: tzinfo) -> datetime:
    return datetime.fromisoformat(text).astimezone(tz)


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def _league_from(raw: dict) -> LeagueInfo:
    return LeagueInfo(
        **{**raw, "season_start": _day(raw["season_start"]), "season_end": _day(raw["season_end"])}
    )


def _game_from(raw: dict) -> NbaGame:
    return NbaGame(**{**raw, "tip": datetime.fromisoformat(raw["tip"])})


def _box_from(raw: dict) -> NbaBoxScore:
    return NbaBoxScore(
        game=_game_from(raw["game"]),
        players=tuple(NbaPlayerLine(**p) for p in raw["players"]),
        home_periods=tuple(raw.get("home_periods", ())),
        away_periods=tuple(raw.get("away_periods", ())),
    )


def _post_from(raw: dict) -> SocialPost:
    return SocialPost(**{**raw, "posted_at": datetime.fromisoformat(raw["posted_at"])})


def _trend_from(raw: dict) -> TrendPlayer:
    return TrendPlayer(**{**raw, "positions": tuple(raw["positions"])})


def _droppable_from(raw: dict) -> Droppable:
    return Droppable(
        **{**raw, "until": _day(raw["until"]), "shows_from": _day(raw.get("shows_from"))}
    )


def _answer_json(answer: AddAnswer | NoAnswer) -> dict:
    if isinstance(answer, NoAnswer):
        return {"no_answer": answer.reason, "detail": answer.detail}
    return {k: v for k, v in asdict(answer).items() if k != "league_id"}


def _answer_from(league_id: str, raw: dict) -> AddAnswer | NoAnswer:
    """An answer as recorded or cached; one kept before sources were has none."""
    if "no_answer" in raw:
        return NoAnswer(raw["no_answer"], raw["detail"])
    return AddAnswer(
        league_id=league_id,
        **{
            **raw,
            "sources": tuple(Source(**s) for s in raw.get("sources", ())),
            "web": tuple(WebRead(**w) for w in raw.get("web", ())),
        },
    )


def _as_fixture(html: str) -> str:
    """A Yahoo page as a fixture is kept: no crumbs, cookies or account name (``sanitize``,
    on the page as sent, before re-serializing can move them out of its patterns' reach),
    then no scripts, tokens, emails, or league, team and manager names
    (``fixture_sanitize``)."""
    return fixture_sanitize.sanitize(sanitize(html), "yahoo")


def _label(league_id: str) -> str:
    """The name a recording gives a league: never its real one."""
    return f"League {league_id}"


def _inputs_json(inputs: PassInputs, tz_name: str) -> dict:
    raw = asdict(inputs)
    raw["tz"] = tz_name
    for league in raw["leagues"]:
        league.pop("team_html")
        league.pop("players_html")
        league["league"]["name"] = _label(league["league"]["league_id"])
    return raw


def _inputs_from(raw: dict, folder: Path) -> PassInputs:
    tz = ZoneInfo(raw["tz"])
    reads = []
    for item in raw["leagues"]:
        league = _league_from(item["league"])
        lid = league.league_id
        reads.append(
            LeagueRead(
                league=league,
                team_html=(folder / f"team_{lid}.html").read_text(encoding="utf-8"),
                players_html=(folder / f"players_{lid}.html").read_text(encoding="utf-8"),
                adds_today=item["adds_today"],
                added=tuple(item["added"]),
                dropped=tuple(item["dropped"]),
                added_for=tuple(AddedFor(*a) for a in item.get("added_for", ())),
            )
        )
    return PassInputs(
        at=_dt(raw["at"], tz),
        fdate=date.fromisoformat(raw["fdate"]),
        games=tuple(_box_from(b) for b in raw["games"]),
        posts=tuple(_post_from(p) for p in raw["posts"]),
        droppable=tuple(_droppable_from(d) for d in raw["droppable"]),
        leagues=tuple(reads),
        adds_tonight=raw["adds_tonight"],
        adds_per_league_day=raw["adds_per_league_day"],
        adds_per_night=raw["adds_per_night"],
        decide_first=raw.get("decide_first"),
        history_ids=tuple(raw.get("history_ids", ())),
        previous_ids=tuple(raw.get("previous_ids", ())),
        scoreboard=tuple(_game_from(g) for g in raw.get("scoreboard", ())),
        trend_rule=TrendRule(**raw["trend_rule"]) if raw.get("trend_rule") else None,
        trends=tuple(_trend_from(t) for t in raw.get("trends", ())),
        trends_before=tuple(_trend_from(t) for t in raw.get("trends_before", ())),
        trends_asked=tuple((lid, yid, n) for lid, yid, n in raw.get("trends_asked", ())),
        trend_calls_left=raw.get("trend_calls_left", 0),
        projections=projections_from(raw.get("projections")),
        who_gains=tuple(entry_from(w) for w in raw.get("who_gains", ())),
        hints=tuple(_hint_from(h) for h in raw.get("hints", ())),
        injuries=report_from(raw.get("injuries")),
        standings=tuple(_standings_from(s) for s in raw.get("standings", ())),
        may_miss=tuple(may_miss.from_json(m) for m in raw.get("may_miss", ())),
        schedule=tuple(_game_from(g) for g in raw.get("schedule", ())),
        absence_games=raw.get("absence_games", 4),
        pace_tolerance=raw.get("pace_tolerance", 0.03),
    )


def _standings_from(raw: dict) -> RotoStandings:
    return RotoStandings(
        **{**raw, "categories": tuple(CategoryStanding(**c) for c in raw["categories"])}
    )


def _hint_from(raw: dict) -> Hint:
    return Hint(**{**raw, "until": _day(raw["until"])})


def _inputs(packet: Mapping | None) -> dict | None:
    """What Claude decided on (``build_add_packet``), for the owner to judge the add against:
    the events, the candidates, the droppable rows, the open spot and the posts, as sent."""
    if packet is None:
        return None
    return {k: packet[k] for k in INPUT_KEYS if k in packet}


def _decision_json(d: LeagueDecision) -> dict:
    x = d.decision
    return {
        "league": x.league_id,
        "league_name": d.league.name,
        "add": {"id": x.add.yahoo_id, "name": x.add.name} if x.add else None,
        "drop": {"id": x.drop.yahoo_id, "name": x.drop.name} if x.drop else None,
        "reason": x.reason,
        "problems": list(x.problems),
        "confidence": x.answer.confidence if x.answer else None,
        "horizon_days": x.answer.horizon_days if x.answer else None,
        "evidence": list(d.evidence),
        # Claude's sources, each checked (``verified``), why the drop goes, and the URLs the
        # call's searches and fetches saw (``_web_kept``). Records before these have none.
        "sources": [asdict(s) for s in x.sources],
        "drop_reason": x.answer.drop_reason if x.answer else None,
        "web": [asdict(w) for w in _web_kept(x.answer.web, x.sources)] if x.answer else [],
        "event_keys": list(x.events),
        "cut": list(x.cut),  # the learned backups the league-size cut left out, and why
        "claims": [_claim_json(c) for c in d.claims],
        "inputs": _inputs(x.packet),
        "outcome": d.outcome,
        "sent": d.sent,
        "saved": d.saved,
    }


def _claim_json(c: Claim) -> dict:
    a = c.agent
    clears = a.waiver_date.isoformat() if a.waiver_date else None
    return {"name": a.name, "team": a.nba_team, "clears": clears, "out": c.event.player}


def _web_kept(web: Sequence[WebRead], sources: Sequence[Source]) -> list[WebRead]:
    cited = {n for s in sources if (n := normalize_url(s.ref))}
    return [w for i, w in enumerate(web) if i < WEB_KEPT or normalize_url(w.url) in cited]


def _event_json(e: Event) -> dict:
    return {
        "key": e.key,
        "kind": e.kind,
        "player": e.player,
        "team": e.team,
        "reason": e.reason,
        "beneficiaries": list(e.beneficiaries),
    }


def _pass_dir(nights: Path, inputs: PassInputs) -> Path:
    return nights / inputs.fdate.isoformat() / inputs.at.strftime("%H%M%S")


def _record(
    nights: Path,
    inputs: PassInputs,
    tz_name: str,
    result: WatchResult,
    answers: Mapping[str, AddAnswer | NoAnswer],
) -> Path:
    folder = _pass_dir(nights, inputs)
    folder.mkdir(parents=True, exist_ok=True)
    for read in inputs.leagues:
        lid = read.league.league_id
        (folder / f"team_{lid}.html").write_text(read.team_html, encoding="utf-8")
        (folder / f"players_{lid}.html").write_text(read.players_html, encoding="utf-8")
    body = json.dumps(_inputs_json(inputs, tz_name), default=_jsonable).encode()
    (folder / _IN).write_bytes(gzip.compress(body))
    out = {
        "result": result.result,
        "events": [_event_json(e) for e in result.events],
        "decisions": [
            {**_decision_json(d), "league_name": _label(d.league.league_id)}
            for d in result.decisions
        ],
        "answers": {lid: _answer_json(a) for lid, a in answers.items()},
        "unread": [list(u) for u in result.unread],
        "source_health": [h.to_json() for h in result.source_health],
        "may_miss": [_event_json(e) for e in result.may_miss],
    }
    (folder / _OUT).write_text(json.dumps(out, indent=1), encoding="utf-8")
    (folder / _REQUESTS).write_text(
        json.dumps([list(r) for r in result.requests], indent=0), encoding="utf-8"
    )
    return folder


def load_night(nights: Path, fdate: date) -> list[RecordedPass]:
    """The recorded passes of fantasy date ``fdate``, oldest first."""
    night = nights / fdate.isoformat()
    passes = []
    for folder in sorted(p for p in night.glob("*") if (p / _IN).exists()):
        inputs = _inputs_from(json.loads(gzip.decompress((folder / _IN).read_bytes())), folder)
        out = json.loads((folder / _OUT).read_text(encoding="utf-8"))
        answers = {lid: _answer_from(lid, raw) for lid, raw in out["answers"].items()}
        unsourced = frozenset(lid for lid, raw in out["answers"].items() if "sources" not in raw)
        passes.append(RecordedPass(folder, inputs, answers, tuple(out["decisions"]), unsourced))
    return passes


def _prune(nights: Path, today: date) -> None:
    """Remove the nights older than ``NIGHTS_KEPT_DAYS``."""
    oldest = today - timedelta(days=NIGHTS_KEPT_DAYS)
    for night in nights.glob("*"):
        with contextlib.suppress(ValueError):
            if night.is_dir() and date.fromisoformat(night.name) < oldest:
                shutil.rmtree(night, ignore_errors=True)


# --- replay -------------------------------------------------------------------------------


class _Recorded:
    """Claude's recorded answers, given back as they were."""

    def __init__(self, answers: Mapping[str, AddAnswer | NoAnswer]) -> None:
        self._answers = answers

    def decide(
        self, league_id: str, packet: dict, timeout_s: int, today: date
    ) -> AddAnswer | NoAnswer:
        return self._answers.get(league_id) or NoAnswer(
            "exit", "replay: the night asked Claude nothing here"
        )


def replay(
    nights: Path,
    fdate: date,
    history: Sequence[NbaBoxScore],
    adviser: _Adviser | None = None,
    *,
    timeout_s: int = 180,
) -> list[tuple[RecordedPass, tuple[LeagueDecision, ...]]]:
    """Each recorded pass of ``fdate`` decided again: with ``adviser`` (the real add call),
    else with the answers Claude gave that night, which gives the night's decisions back; an
    answer of the night's kept before Claude cited sources gets every check but the source one.
    ``history`` is the box scores now, of this season and last; each pass uses only the
    games it had."""
    out = []
    for recorded in load_night(nights, fdate):
        asked = adviser or _Recorded(recorded.answers)
        had = set(recorded.inputs.history_ids) | set(recorded.inputs.previous_ids)
        found = {b.game.game_id: b for b in history if b.game.game_id in had}
        if len(found) < len(had):
            log.warning(
                "replay %s: %d of the pass's %d earlier games are gone from the history",
                recorded.path.name,
                len(had) - len(found),
                len(had),
            )
        then = [found[g] for g in recorded.inputs.history_ids if g in found]
        before = [found[g] for g in recorded.inputs.previous_ids if g in found]
        _, decided = decide_pass(
            recorded.inputs,
            then,
            asked,
            timeout_s=timeout_s,
            previous=before,
            unsourced=() if adviser else recorded.unsourced,
        )
        out.append((recorded, decided))
    return out


# --- the summary -----------------------------------------------------------------------------


def decision_line(at: str, d: Mapping[str, Any]) -> str:
    """One recorded decision as the summary shows it: what was (or would be) added and
    dropped, why, and in live what the save did: "may have added" when it left but could
    not be checked, so Yahoo may have kept it."""
    where = d.get("league_name") or d["league"]
    if d.get("add"):
        drop = f" for {d['drop']['name']}" if d.get("drop") else " into an open spot"
        if d.get("outcome", "shadow") == "shadow":
            verb = "would add"
        else:
            verb = "added" if d.get("saved") else "did not add"
            if str(d.get("outcome")).startswith(UNCONFIRMED):
                verb = "may have added"  # it left, and no re-read said either way
        parts = [d["reason"]]
        if d.get("evidence"):
            parts.append("evidence: " + "; ".join(d["evidence"]))
        if d.get("confidence"):
            parts.append(f"confidence {d['confidence']}, about {d['horizon_days']} days")
        line = f"{at} {verb} {d['add']['name']}{drop} in {where} — " + ", ".join(parts)
        if d.get("outcome") not in (None, "", "shadow"):
            line += f" ({d['outcome']})"
        return line
    return f"{at} {where}: {d['reason']}"


# Why a pass whose result was not "ok" decided nothing, as the summary says it.
_PASS_WHY = {
    "browser_busy": "the roto browser was busy",
    "needs_login": "the roto account needs a Yahoo login",
    "page_budget": "the day's Yahoo page budget was spent",
    YIELDED_RESULT: "stopped for a lineup check",
    PAGE_RESERVE: "the day's last Yahoo pages are kept for lineup checks",
}


def summary_lines(events: Iterable[dict], fdate: date, tz: tzinfo) -> list[str]:
    """The night's adds for the summary, from the state DB's events: every add and every
    rejected choice of Claude's, each with its time; a skip once per league and reason, with
    how many passes gave it; passes that crashed or decided nothing as a whole (refused, Yahoo
    not read, stopped for a lineup check), the same way; each league not read again tonight
    (``SKIP``); each waiver player worth a claim, once per league, as first seen; each
    regular who may miss his team's next games (``MAY_MISS``, the night's latest), unless a
    ``starter_out`` or ``rostered_out`` an add call saw that night takes his place; and how
    many passes ran and the Yahoo pages they read."""
    lines: list[str] = []
    skips: dict[tuple[str, str], list[str]] = {}
    worth: dict[tuple[str, str], str] = {}
    missing: list[dict] = []
    out: set[tuple[str, str]] = set()  # the night's absences an add call saw
    passes = pages = 0
    for e in events:
        p = e["payload"]
        if p.get("fdate") != fdate.isoformat():
            continue
        at = e["at"].astimezone(tz).strftime("%H:%M")
        if e["kind"] == MAY_MISS:
            missing = list(p.get("standing") or ())
            continue
        if e["kind"] == SKIP:
            where = p.get("league_name") or p["league"]
            lines.append(
                f"{where}: not read again tonight, its team page could not be read in "
                f"{SKIP_AFTER} passes in a row: {p['reason']} ({at})"
            )
            continue
        if e["kind"] == PASS:
            passes += 1
            pages += p.get("pages", 0)
            result = p.get("result", "ok")
            if result != "ok":
                why = p.get("reason") or _PASS_WHY.get(result, result)
                skips.setdefault(("watch pass", why), []).append(at)
            continue
        if e["kind"] == CRASH:
            skips.setdefault(("watch pass", f"crashed: {p['error']}"), []).append(at)
            continue
        if e["kind"] != DECISION:  # another kind of the night's (the sources): not a line
            continue
        seen = (p.get("inputs") or {}).get("events") or ()
        out |= {_who(x) for x in seen if x.get("kind") in ABSENCES}
        for c in p.get("claims") or ():
            where = p.get("league_name") or p["league"]
            line = claim_line(c["name"], _day(c.get("clears")))
            worth.setdefault((where, line), f"{where}: {line}, {c['out']} out ({at})")
        if p.get("add") or p.get("problems"):
            lines.append(decision_line(at, p))
        else:
            skips.setdefault((p.get("league_name") or p["league"], p["reason"]), []).append(at)
    for (where, reason), times in skips.items():
        more = f", then {len(times) - 1} more passes" if len(times) > 1 else ""
        lines.append(f"{where}: {reason} ({times[0]}{more})")
    lines += worth.values()
    lines += [_miss_line(m) for m in missing if _who(m) not in out]
    if passes:
        lines.append(f"{passes} watch passes, {pages} Yahoo pages")
    return lines


def _who(event: Mapping[str, Any]) -> tuple[str, str]:
    return normalize_name(str(event.get("player") or "")), str(event.get("team") or "")


def _miss_line(m: Mapping[str, Any]) -> str:
    """A standing ``may_miss`` as the summary shows it: who, his reason (its source and his
    games missed) and who gains."""
    gains = m.get("beneficiaries") or ()
    who = f"; {', '.join(gains)} gain" if gains else ""
    return f"{m['player']} ({m['team']}) {m['reason']}{who}"


# --- the watch pass ---------------------------------------------------------------------------


class _KeptSchedule:
    """The NBA.com client a backfill reads through, keeping the schedule it read."""

    def __init__(self, nba: NbaLive) -> None:
        self._nba = nba
        self.games: tuple[NbaGame, ...] = ()

    def schedule(self) -> tuple[NbaGame, ...]:
        self.games = self._nba.schedule()
        return self.games

    def boxscore(self, game_id: str) -> NbaBoxScore | None:
        return self._nba.boxscore(game_id)


class PageReserve(Exception):
    """The day's last Yahoo pages are the lineup checks' (``[adds] page_reserve``)."""


class _Reading:
    """The only face of the Yahoo session a watch pass uses: a page read, refused once
    ``reserve()`` says why (the lineups' page reserve). What it sends is logged by the session
    itself (the opener's request log)."""

    def __init__(self, session: Reader, reserve: Callable[[], str | None]) -> None:
        self._session = session
        self._reserve = reserve

    def fetch(self, url: str) -> PageResult:
        if (why := self._reserve()) is not None:
            raise PageReserve(why)
        return self._session.fetch(url)


class _Remembering:
    """The add call, asked again only when the packet changed (its time aside)."""

    def __init__(self, adviser: _Adviser, store: StateStore, fdate: date) -> None:
        self._adviser = adviser
        self._store = store
        self._fdate = fdate
        self.answers: dict[str, AddAnswer | NoAnswer] = {}
        self._pass: dict[tuple[str, str], AddAnswer | NoAnswer] = {}  # this pass's, any kind

    def decide(
        self, league_id: str, packet: dict, timeout_s: int, today: date
    ) -> AddAnswer | NoAnswer:
        same = {k: v for k, v in packet.items() if k != "generated_at"}
        digest = hashlib.sha256(json.dumps(same, sort_keys=True).encode()).hexdigest()[:24]
        key = f"add:{digest}"
        cached = self._store.cached_answer(league_id, self._fdate, key)
        if (league_id, key) in self._pass:  # the pass decides again: never ask twice
            answer: AddAnswer | NoAnswer = self._pass[league_id, key]
        elif cached is not None:
            answer = _answer_from(league_id, json.loads(cached))
        else:
            answer = self._adviser.decide(league_id, packet, timeout_s, today)
            if isinstance(answer, AddAnswer):
                self._store.cache_answer(
                    league_id, self._fdate, key, json.dumps(_answer_json(answer))
                )
        self.answers[league_id] = self._pass[league_id, key] = answer
        return answer


def _slate(board: Sequence[NbaGame], now: datetime) -> Slate:
    tips = [g.tip for g in board]
    final = bool(board) and all(g.status == 3 for g in board)
    return Slate(
        game_ids=frozenset(g.game_id for g in board),
        first_tip=min(tips, default=None),
        last_tip=max(tips, default=None),
        all_final_at=now if final else None,
    )


def _watched(game: NbaGame, now: datetime) -> bool:
    """Its box score is worth reading: started, final, or about to tip (the inactive list)."""
    return game.status >= 2 or game.tip - now <= WATCH_LEAD


@dataclass
class _Night:
    """The posts seen so far on one fantasy date, kept across passes."""

    fdate: date | None = None
    posts: dict[tuple[str, str], SocialPost] = field(default_factory=dict)


@dataclass
class _TrendState:
    """One fantasy date's trend reads and what each league decided on (``TREND_STATE``)."""

    fdate: date
    at: datetime | None = None  # when the last read was taken, once a pass decided on it
    rows: tuple[TrendPlayer, ...] = ()  # the last read
    before: tuple[TrendPlayer, ...] = ()  # the read before it
    asked: dict[tuple[str, str], int] = field(default_factory=dict)  # TrendRule.pending's

    def due(self, now: datetime) -> bool:
        return self.at is None or now - self.at >= TRENDS_EVERY

    def to_json(self) -> str:
        return json.dumps(
            {
                "fdate": self.fdate.isoformat(),
                "at": self.at.isoformat() if self.at else None,
                "rows": [asdict(r) for r in self.rows],
                "before": [asdict(r) for r in self.before],
                "asked": [[lid, yid, adds] for (lid, yid), adds in self.asked.items()],
            }
        )

    @classmethod
    def from_json(cls, raw: dict) -> "_TrendState":
        return cls(
            fdate=date.fromisoformat(raw["fdate"]),
            at=datetime.fromisoformat(raw["at"]) if raw["at"] else None,
            rows=tuple(_trend_from(r) for r in raw["rows"]),
            before=tuple(_trend_from(r) for r in raw["before"]),
            asked={(lid, yid): adds for lid, yid, adds in raw["asked"]},
        )


class AddsWatcher:
    """Runs watch passes. Built once by the daemon; each ``run`` takes the config of the
    moment, so a reload applies."""

    def __init__(
        self,
        store: StateStore,
        *,
        droppable: DroppableStore,
        history: BoxScoreStore,
        gains_map: GainsMap | None = None,
        hints: HintStore | None = None,
        nights: Path | None = None,
        adviser: Callable[[Config], _Adviser] | None = None,
        transport: Transport | None = None,
        x_sources: Mapping[str, XFactory] = X_SOURCES,
        writer: Writer | None = None,
        sleep: Callable[[float], None] = time.sleep,
        alert: Callable[[str, str, str, datetime], Any] | None = None,
        trends: TrendRule | None = TrendRule(),  # noqa: B008 - frozen: one shared is safe
        trend_calls: int = 2,  # add calls a fantasy day for decisions on trends alone
        standings: bool = True,  # each add call reads its league's standings (#134)
    ) -> None:
        self._store = store
        self._droppable = droppable
        self._history = history
        self._gains_map = gains_map or GainsMap(history.path)  # in the history's file
        self._hints = hints or HintStore(paths.hints_file())
        self._map_stale = False  # a backfill added finals the map has not learned from
        self._nights = nights or paths.data_dir() / "nights"
        self._make_adviser = adviser or (
            lambda cfg: AddAdviser(cfg.claude, store, cfg.adds.claude_daily_cap)
        )
        self._transport = transport
        self._x_sources = x_sources
        self._writer = writer  # None: nothing is ever written (#20 passes its save)
        self._sleep = sleep
        self._alert = alert
        self._trends = trends
        self._trend_calls = trend_calls
        self._read_standings = standings
        self._adviser: _Adviser | None = None
        self._night = _Night()
        self._backfill_tried = 0  # box scores the unfinished backfill has tried so far
        self._past_tried = 0  # and of them, the previous season's
        self._reads_fdate: date | None = None
        self._reads: dict[str, _Kept] = {}  # league id: its last read, this fantasy date
        self._failures: dict[str, tuple[str, int]] = {}  # league id: (why, passes in a row)
        self._undrafted: set[str] = set()  # leagues not drafted yet, this fantasy date
        self._standings: dict[str, _KeptStandings] = {}  # league id: its read, this fdate

    def terminate_running(self) -> None:
        """Stop a running add call; no-op when idle."""
        stop = getattr(self._adviser, "terminate_running", None)
        if stop is not None:
            stop()

    # -- the pass ----------------------------------------------------------------------------

    def run(
        self,
        now: datetime,
        cfg: Config,
        yahoo: YahooOpener,
        *,
        backfill: bool = False,
        must_yield: Callable[[], bool] = lambda: False,
        bbm: BbmOpener | None = None,
    ) -> WatchResult | None:
        """One watch pass at ``now``. None with adds off: nothing is fetched. ``backfill``
        (with the day passes) first fetches the final box scores the store lacks, this season's
        and then the previous one's.

        A lineup check always comes first: ``must_yield()`` true (one is due soon) stops the
        pass before its next step that could take long (a box score, of the backfill or of
        tonight; NBA.com's scoreboard; a post source; the Yahoo session; a league's read; an
        add call), as result ``yielded``; the daemon runs the check and then the pass again.
        ``bbm`` opens the bbm profile's session, for Basketball Monster's projections: read
        only once an add call is about to be made (``bbm.reader``)."""
        mode = cfg.adds.mode
        if mode == "off":
            return None
        fdate = fantasy_date(now, cfg.fantasy_day_tz)
        writer = self._writer if mode == "live" else None  # shadow never writes
        if mode != "shadow" and writer is None:
            reason = f"adds mode {mode!r} refused: this watcher has no writer"
            self._log(
                PASS, {"fdate": fdate.isoformat(), "result": "refused", "reason": reason}, now
            )
            self._status(now, {"mode": mode, "result": "refused", "reason": reason})
            return WatchResult("refused", None)
        requests: Sent = []
        transport = recording(lambda m, u: requests.append((m, u, "sent")), self._transport)
        nba = NbaLive(transport=transport)
        backfill_left = backfill and self._backfill(nba, now, must_yield)
        signals = self._signals(nba, cfg.adds, now, fdate, transport, must_yield)
        games = signals.games
        history, previous = self._seasons()
        hints = self._hints_now(fdate)
        events = with_hints(detect(games, history, positions={}, previous=previous), hints)
        missing = self._may_miss(cfg.adds, signals, history, hints, now, fdate)

        empty = PassInputs(
            at=now,
            fdate=fdate,
            games=games,
            posts=signals.posts,
            droppable=(),
            leagues=(),
            adds_tonight=0,
            adds_per_league_day=cfg.adds.adds_per_league_day,
            adds_per_night=cfg.adds.adds_per_night,
            history_ids=tuple(b.game.game_id for b in history),
            previous_ids=tuple(b.game.game_id for b in previous),
            scoreboard=signals.board,
            hints=hints,
            injuries=signals.injuries,
            who_gains=missing.entries,
            may_miss=missing.standing,
            schedule=self._upcoming(now, cfg.adds.absence_games),
            absence_games=cfg.adds.absence_games,
            pace_tolerance=cfg.roto.pace_tolerance,
        )
        trend = self._trend_state(fdate) if self._trends is not None else None
        if trend is not None:
            empty = replace(
                empty,
                trend_rule=self._trends,
                trends=trend.rows,
                trends_before=trend.before,
                trends_asked=tuple((lid, yid, n) for (lid, yid), n in trend.asked.items()),
                trend_calls_left=max(0, self._trend_calls - self._store.count(TREND_CALLS, fdate)),
            )
        read_trends = trend is not None and trend.due(now)
        self._adviser = None
        outcome = _Outcome(empty, requests)
        if signals.yielded:
            outcome.result = YIELDED_RESULT
        elif events or missing.events or read_trends:

            def reserve() -> str | None:
                return self._reserve(cfg, now)

            if (why := reserve()) is not None:
                outcome.result, outcome.reason = PAGE_RESERVE, why
            else:
                outcome = self._with_yahoo(
                    empty,
                    cfg,
                    yahoo,
                    (history, previous),
                    requests,
                    writer,
                    must_yield,
                    events=(*events, *missing.events),
                    read_trends=read_trends,
                    reserve=reserve,
                    bbm=bbm,
                )
        if trend is not None:
            self._keep_trends(trend, outcome, now)
        result = WatchResult(
            result=outcome.result,
            slate=signals.slate,
            events=outcome.events or events,
            decisions=outcome.decisions,
            unread=tuple(outcome.unread),
            requests=tuple(requests),
            backfill_left=backfill_left,
            added=tuple(d.league.league_id for d in outcome.decisions if d.saved),
            source_health=_with_bbm(
                signals.health,
                outcome,
                cfg.adds.bbm_league_id,
                outcome.standings or (_standings_not_read() if self._read_standings else None),
            ),
            may_miss=missing.events,
        )
        self._finish(cfg, outcome, result)
        return result

    def _with_yahoo(
        self,
        base: PassInputs,
        cfg: Config,
        yahoo: YahooOpener,
        seasons: tuple[Sequence[NbaBoxScore], Sequence[NbaBoxScore]],
        requests: Sent,
        writer: Writer | None,
        must_yield: Callable[[], bool],
        *,
        events: Sequence[Event],
        read_trends: bool,
        reserve: Callable[[], str | None],
        bbm: BbmOpener | None = None,
    ) -> "_Outcome":
        """Read the trends page (``read_trends``), then, with NBA ``events`` or a trend a
        league has still to decide on, each roto league, and decide, inside one Yahoo
        session, until a lineup check is due (``must_yield``) or the lineups' page reserve
        is reached (``reserve``). The session's pages count as the watch passes'."""
        out = _Outcome(base, requests)
        if must_yield():  # before Chrome starts and the leagues are read
            out.result = YIELDED_RESULT
            return out
        sent: Sent = []
        day = base.at.astimezone(ZoneInfo(cfg.local_tz)).date()
        before = self._store.count("pages:roto", day)
        try:
            with yahoo() as (session, leagues, sent):
                reader = _Reading(session, reserve)
                skipped = self._skipped(base.at, base.fdate)
                ours = [
                    lg
                    for lg in leagues
                    if lg.scoring == "roto"
                    and lg.league_id not in cfg.skip_leagues
                    and lg.league_id not in skipped
                ]
                if read_trends and must_yield():
                    out.result = YIELDED_RESULT
                elif read_trends:
                    try:
                        rows = tuple(parse_trends(reader.fetch(urls.trends()).html))
                    except (FetchFailed, ParseError) as e:
                        out.unread.append((TRENDS, f"could not read Yahoo: {e}"))
                    else:
                        base = replace(base, trends=rows, trends_before=base.trends)
                        out.inputs, out.trends_read = base, True
                if not (events or (out.trends_read and _offers_trends(base, ours))):
                    return out
                taken = self._taken(base.at, base.fdate, [lg.league_id for lg in ours])
                marks = _marks(events) | _trend_marks(base)
                reads, reused = self._read_leagues(
                    reader, ours, base, cfg, taken, marks, must_yield, out
                )
                out.inputs = replace(
                    base,
                    droppable=self._droppable_now(base.fdate),
                    leagues=tuple(reads),
                    adds_tonight=sum(t.count for t in taken.values()),
                    who_gains=_entries(base.who_gains, self._who_gains(reads, base)),
                )
                adviser = _Remembering(self._make_adviser(cfg), self._store, base.fdate)
                self._adviser = adviser._adviser
                projections = BbmReader(
                    self._store,
                    bbm,
                    cfg.adds.bbm_league_id,
                    base.fdate,
                    base.at,
                    requests,
                    self._alert,
                )
                table = (
                    _StandingsReader(reader, self._standings, base.at)
                    if self._read_standings
                    else None
                )

                def stopping() -> bool:
                    """A check is due, or the standings read lost the session: no call."""
                    return must_yield() or (table is not None and table.stop is not None)

                try:
                    decided = self._decide(
                        reader,
                        out,
                        seasons,
                        adviser,
                        cfg,
                        taken,
                        marks,
                        reused,
                        stopping,
                        projections,
                        table,
                    )
                    if table is not None and table.stop is not None:
                        raise table.stop  # ends the pass as the next page would: no hand-off
                finally:
                    out.bbm = projections.status
                    if projections.asked:
                        out.inputs = replace(out.inputs, projections=projections.value)
                    if table is not None:
                        out.standings = table.health()
                        out.inputs = replace(out.inputs, standings=tuple(table.read.values()))
                reads = list(out.inputs.leagues)
                out.read = len(reads) - len(reused)
                self._known(decided)
                if len(decided) < len(reads):
                    out.inputs = replace(out.inputs, decide_first=len(decided))
                    out.unread += [(r.league.league_id, YIELDED) for r in reads[len(decided) :]]
                if any(why == YIELDED for _, why in out.unread):
                    out.result = YIELDED_RESULT
                out.answers = adviser.answers
                out.decisions = tuple(
                    _hand_off(writer, session, d, base.at, base.fdate, must_yield) for d in decided
                )
                for d in out.decisions:
                    if d.sent:  # Yahoo may have changed the roster: read it again
                        self._reads.pop(d.league.league_id, None)
                if any(d.outcome == NOT_SENT_YIELDED for d in out.decisions):
                    out.result = YIELDED_RESULT
        except BrowserBusy:
            out.result = "browser_busy"
        except NeedsLogin as e:
            out.result = "needs_login"
            if self._alert is not None:
                self._alert(
                    "login:roto",
                    "Yahoo login needed",
                    f"The roto account needs a login: run `lineups login roto`. ({e.reason})",
                    base.at,
                )
        except PageBudgetExceeded:
            out.result = "page_budget"
        except PageReserve as e:
            out.result, out.reason = PAGE_RESERVE, str(e)
        except (FetchFailed, ParseError) as e:
            out.result = f"yahoo: {e}"
        finally:
            requests.extend(sent)  # what the session sent, whichever way the pass ended
            out.pages = self._store.count("pages:roto", day) - before
            try:
                self._store.bump(watch_pages("roto"), day, out.pages)
            except Exception as e:  # noqa: BLE001 - the count must not cost a kept save
                log.warning("adds: could not count the watch pass's pages: %s", e)
        return out

    def _read_leagues(
        self,
        reader: _Reading,
        ours: Sequence[LeagueInfo],
        base: PassInputs,
        cfg: Config,
        taken: "dict[str, _Taken]",
        marks: frozenset[tuple[str, ...]],
        must_yield: Callable[[], bool],
        out: "_Outcome",
    ) -> tuple[list[LeagueRead], dict[str, tuple[bool, bool]]]:
        """Each league's pages, read again only when they are due (``_Kept.due``), else as
        last read; and per league with a page not read now, which (team page, free-agent
        list). A league whose team page can't be parsed the same way twice is not read again
        tonight (``_count_failures``). A league that hasn't drafted yet is left out, neither
        read again on this fantasy date nor unread."""
        self._night_reads(base.fdate)
        every = timedelta(minutes=cfg.adds.reread_minutes)
        reads: list[LeagueRead] = []
        reused: dict[str, tuple[bool, bool]] = {}
        failed: dict[str, str] = {}  # league id: why its team page could not be parsed
        for i, lg in enumerate(ours):
            if must_yield():
                out.unread += [(x.league_id, YIELDED) for x in ours[i:]]
                break
            lid = lg.league_id
            if lid in self._undrafted:
                continue
            kept = self._reads.get(lid)
            team, players = (True, True) if kept is None else kept.due(base.at, every, marks)
            try:
                read = self._read(
                    reader, lg, base, taken.get(lid), marks, team=team, players=players
                )
            except _NotDrafted:
                self._undrafted.add(lid)
                continue
            except _TeamUnread as e:
                failed[lid] = e.why
                out.unread.append((lid, f"could not read Yahoo: {e.why}"))
                continue
            except (FetchFailed, ParseError) as e:
                out.unread.append((lid, f"could not read Yahoo: {e}"))
                continue
            reads.append(read)
            if not (team and players):
                reused[lid] = (not team, not players)
        self._count_failures(ours, failed, base.at, base.fdate)
        return reads, reused

    def _known(self, decided: Sequence[LeagueDecision]) -> None:
        """Each league that decided gets the marks of its own ``rostered_out``s on its kept
        read (raised from its team page after the list's marks were taken; a team page is
        never read without its list), so the ``starter_out`` the same absence becomes later
        in the night, with the same who gains, reads no list again there. A league that
        never decided on the absence (it does not roster him, or a lineup check stopped the
        pass first) gets none: there the starter_out is new and reads its list."""
        for d in decided:
            kept = self._reads.get(d.league.league_id)
            if d.rostered and kept is not None:
                self._reads[d.league.league_id] = replace(
                    kept, marks=kept.marks | _marks(d.rostered)
                )

    def _night_reads(self, fdate: date) -> None:
        """A new fantasy date starts with no kept read and no failure."""
        if self._reads_fdate != fdate:
            self._reads_fdate, self._reads, self._failures = fdate, {}, {}
            self._undrafted = set()
            self._standings = {}

    def _skipped(self, now: datetime, fdate: date) -> set[str]:
        """The leagues not read again on fantasy date ``fdate`` (``SKIP`` events), so a
        restart does not read them again either."""
        return {
            e["payload"]["league"]
            for e in self._store.events(now - timedelta(days=2), [SKIP])
            if e["payload"].get("fdate") == fdate.isoformat()
        }

    def _count_failures(
        self,
        ours: Sequence[LeagueInfo],
        failed: Mapping[str, str],
        now: datetime,
        fdate: date,
    ) -> None:
        """Count each team page that loaded and could not be parsed, the same way, pass after
        pass (a pass that could not load it neither counts nor breaks the run): at
        ``SKIP_AFTER`` its league is skipped for the rest of the night (a ``SKIP`` event, one
        quiet summary line). Only a page that loaded counts: Yahoo's or the session's
        failures (a refused connection, a 5xx, a timeout, the page budget, a login, a busy
        browser) never skip a league."""
        names = {lg.league_id: lg.name for lg in ours}
        for lid, why in failed.items():
            was, n = self._failures.get(lid, ("", 0))
            n = n + 1 if was == why else 1
            self._failures[lid] = (why, n)
            if n >= SKIP_AFTER:
                del self._failures[lid]
                payload = {"fdate": fdate.isoformat(), "league": lid, "league_name": names[lid]}
                self._log(SKIP, {**payload, "reason": why}, now)

    def _decide(
        self,
        reader: _Reading,
        out: "_Outcome",
        seasons: tuple[Sequence[NbaBoxScore], Sequence[NbaBoxScore]],
        adviser: "_Remembering",
        cfg: Config,
        taken: "dict[str, _Taken]",
        marks: frozenset[tuple[str, ...]],
        reused: dict[str, tuple[bool, bool]],
        must_yield: Callable[[], bool],
        projections: Callable[[], BbmProjections | None] | None = None,
        standings: Callable[[LeagueInfo], RotoStandings | None] | None = None,
    ) -> tuple[LeagueDecision, ...]:
        """``decide_pass`` on ``out.inputs``; an add decided on a page not read in this pass
        is decided again once that page is read now, so every add stands on pages just read
        (``validate_add``'s promise). A lineup check due before those reads stops the pass at
        the first such league."""
        stop: Callable[[], bool] | None = must_yield
        while True:
            out.events, decided = decide_pass(
                out.inputs,
                seasons[0],
                adviser,
                timeout_s=cfg.claude.day_timeout_s,
                must_yield=stop,
                projections=projections,
                previous=seasons[1],
                standings=standings,
            )
            stale = [
                i
                for i, d in enumerate(decided)
                if d.decision.add is not None and d.league.league_id in reused
            ]
            if not stale:
                return decided
            if len(decided) < len(out.inputs.leagues) or must_yield():  # a check is due
                return decided[: stale[0]]
            stop = None  # every league was decided: decide them all again
            reads = list(out.inputs.leagues)
            gone: list[int] = []
            for i in stale:
                lg = reads[i].league
                team, players = reused.pop(lg.league_id)
                try:
                    reads[i] = self._read(
                        reader,
                        lg,
                        out.inputs,
                        taken.get(lg.league_id),
                        marks,
                        team=team,
                        players=players,
                    )
                except _TeamUnread as e:
                    out.unread.append((lg.league_id, f"could not read Yahoo: {e.why}"))
                    gone.append(i)
                except (FetchFailed, ParseError) as e:
                    out.unread.append((lg.league_id, f"could not read Yahoo: {e}"))
                    gone.append(i)
            out.inputs = replace(
                out.inputs, leagues=tuple(r for i, r in enumerate(reads) if i not in gone)
            )

    def _reserve(self, cfg: Config, now: datetime) -> str | None:
        """Why no Yahoo page may be read now: today's roto pages (the sessions' own
        ``pages:roto`` counter, per local day) reached the lineups' reserve, which follows
        their use over the last days (``StateStore.lineup_reserve``)."""
        today = now.astimezone(ZoneInfo(cfg.local_tz)).date()
        used = self._store.count("pages:roto", today)
        cap = cfg.limits.yahoo_daily_pages
        kept = self._store.lineup_reserve(
            "roto", today, cfg.adds.page_reserve, cfg.adds.page_reserve_margin
        )
        if used < cap - kept:
            return None
        return f"page reserve: {used} of {cap} Yahoo pages used today, the last {kept} are the lineups'"

    def _trend_state(self, fdate: date) -> _TrendState:
        """The fantasy date's trend state from the state DB; a new one for a new date or a
        value that can't be read."""
        raw = self._store.value(TREND_STATE)
        with contextlib.suppress(ValueError, KeyError, TypeError):
            state = _TrendState.from_json(json.loads(raw or "null"))
            if state.fdate == fdate:
                return state
        return _TrendState(fdate)

    def _keep_trends(self, state: _TrendState, outcome: "_Outcome", now: datetime) -> None:
        """Keep what the pass learned: its read, once it decided on it (result ``ok``), what
        each league decided on, and the trend-only add calls it made."""
        if outcome.result == "ok" and outcome.trends_read:
            state.before, state.rows, state.at = state.rows, outcome.inputs.trends, now
        for d in outcome.decisions:
            state.asked |= {(d.league.league_id, yid): adds for yid, adds in d.trends_asked}
        if calls := sum(d.trend_call for d in outcome.decisions):
            self._store.bump(TREND_CALLS, state.fdate, calls)
        self._store.set_value(TREND_STATE, state.to_json())

    def _read(
        self,
        reader: _Reading,
        lg: LeagueInfo,
        base: PassInputs,
        taken: "_Taken | None",
        marks: frozenset[tuple[str, ...]],
        *,
        team: bool = True,
        players: bool = True,
    ) -> LeagueRead:
        """One league's team page and free-agent list: each read now when asked (always
        both with none kept), else as last read; the last read is kept with the ``marks``
        its free-agent list was read under. A team page that loaded but can't be parsed
        raises ``_TeamUnread``: the league's own failure, never Yahoo's or the session's. A
        load without the roster table (Yahoo's anti-adblock page) is loaded once more first,
        as the lineup runner does; a load showing Yahoo's pre-draft view is not, and raises
        ``_NotDrafted``. A team page that parses ends its league's run of
        failures (``_count_failures``), whatever the free-agent list does next."""
        lid = lg.league_id
        kept = self._reads.get(lid)
        if team or kept is None:
            tz = base.at.tzinfo
            assert tz is not None
            url = urls.team(lid, lg.team_id, base.fdate)
            raw = reader.fetch(url).html
            if roster_missing(raw) and not not_drafted(raw):
                raw = reader.fetch(url).html
            if not_drafted(raw):
                raise _NotDrafted(f"team {lid}/{lg.team_id}: not drafted yet")
            team_html = _as_fixture(raw)
            try:
                page = parse_team_page(team_html, lid, lg.team_id, base.fdate, tz)
            except ParseError as e:  # it loaded, and this parser can't read it
                raise _TeamUnread(str(e)) from e
            self._failures.pop(lid, None)
            self.upkeep(lg, page, base.at)
            if kept is None:
                kept = _Kept(team_html, base.at)
            else:
                kept = replace(kept, team_html=team_html, team_at=base.at)
            self._reads[lid] = kept
        if players:
            players_html = _as_fixture(reader.fetch(urls.free_agents(lid)).html)
            kept = replace(kept, players_html=players_html, players_at=base.at, marks=marks)
            self._reads[lid] = kept
        t = taken or _Taken()
        return LeagueRead(
            lg,
            kept.team_html,
            kept.players_html,
            t.count,
            tuple(t.added),
            tuple(t.dropped),
            tuple(t.added_for),
        )

    def upkeep(self, league: LeagueInfo, page: TeamPage, now: datetime) -> None:
        """Droppable upkeep after a whole-roster read: retire who left the team. Never
        raises: a broken droppable file must not stop a pass."""
        try:
            gone = self._droppable.retire(league.league_id, [r.name for r in page.rows], page.date)
        except Exception as e:  # noqa: BLE001 - upkeep is best effort
            log.warning("droppable upkeep failed for %s: %s", league.league_id, e)
            return
        for entry in gone:
            self._log(
                "droppable_retired",
                {"league": league.league_id, "player": entry.player, "id": entry.id},
                now,
            )

    def _droppable_now(self, fdate: date) -> tuple[Droppable, ...]:
        """Every league's droppable list; none when the file can't be read, so a broken
        file means no drop, not a crashed pass."""
        try:
            return tuple(self._droppable.all(fdate))
        except Exception as e:  # noqa: BLE001 - the list is best effort
            log.warning("droppable list unreadable: %s", e)
            return ()

    def _taken(self, now: datetime, fdate: date, leagues: Sequence[str]) -> "dict[str, _Taken]":
        """Per league, the adds of fantasy date ``fdate`` so far: a shadow "would add" and a
        live save that reached Yahoo (a POST left), never one that was not sent. A sent one
        counts once, by the ``adds:<league>`` counter (which ``lineups adds-once`` bumps too)
        or by the pass's record, whichever says more. Each add Yahoo has or may have kept (a
        shadow one too) is kept with the events it acted on, for the next packets."""
        taken: dict[str, _Taken] = {lid: _Taken() for lid in leagues}
        for e in self._store.events(now - timedelta(days=2), [DECISION]):
            p = e["payload"]
            if p.get("fdate") != fdate.isoformat() or not p.get("add"):
                continue
            shadow = p.get("outcome", "shadow") == "shadow"
            if not (shadow or p.get("sent")):
                continue
            t = taken.setdefault(p["league"], _Taken())
            t.added.append(p["add"]["id"])
            if p.get("drop"):
                t.dropped.append(p["drop"]["name"])
            if _made(p):
                t.added_for += [AddedFor(k, p["add"]["name"]) for k in p.get("event_keys", ())]
            if shadow:
                t.shadow += 1
            else:
                t.sent += 1
        for lid, t in taken.items():
            t.counted = self._store.count(adds_counter(lid), fdate)
        return taken

    # -- signals -----------------------------------------------------------------------------

    def _backfill(self, nba: NbaLive, now: datetime, must_yield: Callable[[], bool]) -> bool:
        """Fetch the history's missing box scores, at most ``BACKFILL_MAX_GAMES`` of this
        season and ``PAST_SEASON_MAX_GAMES`` of the previous one tried per day pass across
        the runs it takes; True when a lineup check stopped it with some of them left."""
        source = _KeptSchedule(nba)
        try:
            done: BackfillResult | None = backfill(
                source,
                self._history,
                max_games=BACKFILL_MAX_GAMES - self._backfill_tried,
                past_max_games=PAST_SEASON_MAX_GAMES - self._past_tried,
                sleep=self._sleep,
                stop=must_yield,
            )
        except sqlite3.Error as e:
            log.warning("nba history: backfill failed: %s", e)
            done = None
        if source.games:  # a schedule not read keeps the last one
            games = [asdict(g) for g in source.games if g.tip > now]
            self._store.set_value(SCHEDULE, json.dumps(games, default=_jsonable))
        payload = {"error": "the history store failed"} if done is None else asdict(done)
        if payload.get("past") is None:
            # The schedule or the store failed: keep how far last season had come, so
            # status doesn't say it was never reached.
            payload["past"] = _past(self._store.value("adds:backfill"))
        self._store.set_value("adds:backfill", json.dumps({"at": now.isoformat(), **payload}))
        if done is not None and (done.fetched or (done.past is not None and done.past.fetched)):
            self._map_stale = True
        if done is None or not done.stopped:
            self._backfill_tried = self._past_tried = 0
            self._refresh_map(now)
            return False
        self._backfill_tried += done.fetched + len(done.failed)
        if done.past is not None:
            self._past_tried += done.past.fetched + len(done.past.failed)
        return True

    def _upcoming(self, now: datetime, n: int) -> tuple[NbaGame, ...]:
        """Each team's next ``n`` games after ``now`` of the schedule the day passes keep
        (``SCHEDULE``); none when none is kept or it can't be read, and then no window has
        a game."""
        try:
            kept = [_game_from(g) for g in json.loads(self._store.value(SCHEDULE) or "[]")]
        except (KeyError, TypeError, ValueError) as e:
            log.warning("kept schedule unreadable (%s); no window has a game", e)
            return ()
        return next_games(kept, now, n)

    def _refresh_map(self, now: datetime) -> None:
        """Rebuild the who-gains map once a backfill added finals, or while it is empty. A
        failed rebuild leaves the old map and is tried again with the next day pass."""
        try:
            if not (self._map_stale or self._gains_map.empty()):
                return
            started = time.monotonic()
            regulars = rebuild(self._history, self._gains_map, now)
        except Exception as e:  # noqa: BLE001 - the map only informs: the pass goes on
            log.warning("who-gains map: rebuild failed (%s); the old map stays", e)
            return
        self._map_stale = False
        log.info("who-gains map: %d regulars in %.1f s", regulars, time.monotonic() - started)

    def _seasons(self) -> tuple[tuple[NbaBoxScore, ...], tuple[NbaBoxScore, ...]]:
        """This season's box scores, every team's (the current rosters and the season lines
        need them all), and last season's; none when the store fails, so who gains falls
        back to the position rule."""
        try:
            return this_and_last(self._history.seasons(2))
        except sqlite3.Error as e:
            log.warning("nba history: could not read the seasons (%s); by position tonight", e)
            return (), ()

    def _hints_now(self, fdate: date) -> tuple[Hint, ...]:
        """The owner's hints in force on ``fdate``; none when the file can't be read."""
        try:
            return tuple(self._hints.all(fdate))
        except Exception as e:  # noqa: BLE001 - hints only inform: the pass goes on
            log.warning("who-gains hints unreadable: %s", e)
            return ()

    def _who_gains(self, reads: Sequence[LeagueRead], base: PassInputs) -> tuple[WhoGains, ...]:
        """The map's entries of each player Yahoo shows out on the team pages ``reads`` hold,
        each once (``rostered_out`` matches them by team); none when the map can't be read."""
        tz = base.at.tzinfo
        assert tz is not None
        found: dict[tuple[int, str], WhoGains] = {}
        try:
            for read in reads:
                lg = read.league
                page = parse_team_page(read.team_html, lg.league_id, lg.team_id, base.fdate, tz)
                for row in page.rows:
                    if row.status in OUT_STATUSES:
                        found |= {
                            (r.entry.person_id, r.entry.team): r.entry
                            for r in self._gains_map.find(row.name)
                        }
        except (sqlite3.Error, ParseError) as e:  # the map only informs: the pass goes on
            log.warning("who-gains map unreadable (%s); no rostered_out tonight", e)
            return ()
        return tuple(found.values())

    def _may_miss(
        self,
        adds: AddsConfig,
        signals: "_Signals",
        history: Sequence[NbaBoxScore],
        hints: Sequence[Hint],
        now: datetime,
        fdate: date,
    ) -> "_Missing":
        """The ``may_miss``es standing after this pass (``_may_miss_now``); none, with one log
        line, when that step fails anyhow: it must never cost the night's other adds."""
        try:
            return self._may_miss_now(adds, signals, history, hints, now, fdate)
        except Exception as e:  # noqa: BLE001 - the pass goes on with the other events
            log.warning("may_miss step failed (%s: %s); none this pass", type(e).__name__, e)
            return _Missing()

    def _may_miss_now(
        self,
        adds: AddsConfig,
        signals: "_Signals",
        history: Sequence[NbaBoxScore],
        hints: Sequence[Hint],
        now: datetime,
        fdate: date,
    ) -> "_Missing":
        """The ``may_miss``es standing after this pass (``engine.may_miss``) as events: those
        kept in the state DB, with what the injury report and the night's posts raise and
        less those that end, over the season's box scores and tonight's. They are kept again
        (with those a report ended, for ``may_miss.DAYS``), and logged (``MAY_MISS``) when they
        change, or on a new fantasy date while any stand. None when the who-gains map is empty
        or can't be read: then those kept stay as they are, since without the map no regular
        is known. With them, those standing and their map entries, for the decisions."""
        try:
            regulars = [r.entry for r in self._gains_map.all()]
        except sqlite3.Error as e:  # the map only informs: the pass goes on
            log.warning("who-gains map unreadable (%s); no may_miss tonight", e)
            return _Missing()
        if not regulars:
            return _Missing()
        games = {b.game.game_id: b for b in (*history, *signals.games)}
        found = may_miss.update(
            self._standing(),
            regulars,
            report=signals.injuries,
            posts=signals.posts,
            accounts=(*adds.x_accounts, *adds.x_filtered_accounts),
            games=tuple(games.values()),
            now=now,
        )
        self._store.set_value(STANDING, json.dumps([may_miss.to_json(m) for m in found]))
        standing = may_miss.still_standing(found)
        events = may_miss_events(standing, regulars, hints)
        self._log_may_miss(events, now, fdate)
        who = {(m.person_id, m.team) for m in standing}
        entries = tuple(r for r in regulars if (r.person_id, r.team) in who)
        return _Missing(events, standing, entries)

    def _standing(self) -> tuple[MayMiss, ...]:
        """The ``may_miss``es kept after the last pass; none when they can't be read."""
        try:
            return tuple(
                may_miss.from_json(m) for m in json.loads(self._store.value(STANDING) or "[]")
            )
        except (KeyError, TypeError, ValueError) as e:
            log.warning("may_miss state unreadable (%s); starting over", e)
            return ()

    def _log_may_miss(self, events: Sequence[Event], now: datetime, fdate: date) -> None:
        """The standing ones as the summary and the cockpit read them: each one's reason
        carries its source and his games missed."""
        payload = {"fdate": fdate.isoformat(), "standing": [_event_json(e) for e in events]}
        last = json.loads(self._store.value(MAY_MISS_LOGGED) or "{}")  # only ever ours
        changed = last.get("standing", []) != payload["standing"]
        if changed or (payload["standing"] and last.get("fdate") != payload["fdate"]):
            self._log(MAY_MISS, payload, now)
            self._store.set_value(MAY_MISS_LOGGED, json.dumps(payload))

    def _signals(
        self,
        nba: NbaLive,
        adds: AddsConfig,
        now: datetime,
        fdate: date,
        transport: Transport,
        must_yield: Callable[[], bool],
    ) -> "_Signals":
        """NBA.com's scoreboard, the watched games' box scores, then the night's posts,
        asking ``must_yield`` before each read: no one read (its timeout and retry, or one
        source's calls) is long enough to hold up a check the daemon's horizon did not see.
        A pass that stops before the posts still carries the night's posts so far, so its
        recording keeps them for a restart."""
        out = _Signals()
        if must_yield():
            out.yielded = True
        else:
            out.board = nba.scoreboard()
            out.slate = _slate(out.board, now)
        games: list[NbaBoxScore] = []
        for g in out.board:
            if not _watched(g, now):
                continue
            if must_yield():
                out.yielded = True
                break
            if (box := nba.boxscore(g.game_id)) is not None:
                games.append(box)
        out.games = tuple(games)
        if out.yielded:
            out.posts = self._kept(now, fdate)
        else:
            out.posts, out.yielded, out.health = self._posts(
                adds, now, fdate, transport, must_yield
            )
        if not out.yielded:
            if must_yield():
                out.yielded = True
            else:
                out.injuries, line = NbaInjuries(self._store, transport=transport).read(now)
                out.health = (*out.health, line)
        return out

    def _posts(
        self,
        adds: AddsConfig,
        now: datetime,
        fdate: date,
        transport: Transport,
        must_yield: Callable[[], bool],
    ) -> tuple[tuple[SocialPost, ...], bool, tuple[SourceHealth, ...]]:
        """The night's posts: those kept from earlier passes of ``fdate`` and the new ones,
        within ``POSTS_WINDOW``, whether a check fell due before a source was read, and what
        each source read gave. Sources poll from their own cursors, so a post read once is
        not read again: it is kept here and in the night's recording."""
        self._kept(now, fdate)  # the night's posts so far, after a restart too
        since = now - POSTS_WINDOW
        sources = post_sources(adds, self._store, transport, self._x_sources)
        got = collect(sources, since, must_yield)
        for p in got.posts:
            self._night.posts[(p.source, p.post_id)] = p
        return self._kept(now, fdate), got.stopped, got.health

    def _kept(self, now: datetime, fdate: date) -> tuple[SocialPost, ...]:
        """The posts of ``fdate`` kept so far within ``POSTS_WINDOW``, newest first; after a
        restart, those of the night's last recording."""
        if self._night.fdate != fdate:
            self._night = _Night(fdate, {(p.source, p.post_id): p for p in self._recorded(fdate)})
        since = now - POSTS_WINDOW
        kept = [p for p in self._night.posts.values() if p.posted_at >= since]
        return tuple(sorted(kept, key=lambda p: p.posted_at, reverse=True))

    def _recorded(self, fdate: date) -> tuple[SocialPost, ...]:
        """The posts of the last recorded pass of ``fdate``, after a restart."""
        night = self._nights / fdate.isoformat()
        for folder in sorted(night.glob("*"), reverse=True):
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                raw = json.loads(gzip.decompress((folder / _IN).read_bytes()))
                return tuple(_post_from(p) for p in raw["posts"])
        return ()

    # -- record --------------------------------------------------------------------------------

    def _finish(self, cfg: Config, outcome: "_Outcome", result: WatchResult) -> None:
        inputs, answers, reason = outcome.inputs, outcome.answers, outcome.reason
        now, fdate = inputs.at, inputs.fdate
        for d in result.decisions:
            self._log(DECISION, {"fdate": fdate.isoformat(), **_decision_json(d)}, now)
        for lid, why in result.unread:
            self._log(DECISION, {"fdate": fdate.isoformat(), "league": lid, "reason": why}, now)
        try:
            _prune(self._nights, fdate)
            _record(self._nights, inputs, cfg.local_tz, result, answers)
        except OSError as e:
            log.warning("adds: could not record the pass: %s", e)
        posts = len(inputs.posts)
        would = sum(1 for d in result.decisions if d.decision.add is not None)
        saved = sum(1 for d in result.decisions if d.saved)
        summary = {
            "fdate": fdate.isoformat(),
            "result": result.result,
            "games": len(inputs.games),
            "events": len(result.events),
            "leagues": len(inputs.leagues),
            "leagues_read": outcome.read,  # the others on a page or two as last read
            "pages": outcome.pages,
            "adds": would,
            "saved": saved,
            "posts": posts,
            "requests": len(result.requests),
            "posts_sent": sum(1 for m, _, how in result.requests if m != "GET" and how == "sent"),
            **({"reason": reason} if reason else {}),
            **({"bbm": outcome.bbm} if outcome.bbm else {}),
        }
        self._log(PASS, summary, now)
        self._status(now, {"mode": cfg.adds.mode, **summary})
        self._log_health(fdate, result.source_health, now)

    def _log_health(self, fdate: date, lines: Sequence[SourceHealth], now: datetime) -> None:
        """The pass's source lines as a state event; none when no source was read."""
        if lines:
            payload = {"fdate": fdate.isoformat(), "sources": [h.to_json() for h in lines]}
            self._log(health.EVENT, payload, now)

    def _status(self, now: datetime, payload: dict) -> None:
        self._store.set_value(LAST_PASS, json.dumps({"at": now.isoformat(), **payload}))

    def _log(self, kind: str, payload: dict, now: datetime) -> None:
        self._store.log(kind, {"account": "roto", **payload}, now)


def _with_bbm(
    lines: tuple[SourceHealth, ...],
    outcome: "_Outcome",
    league: str | None,
    standings: SourceHealth | None = None,
) -> tuple[SourceHealth, ...]:
    """The post sources' lines, Basketball Monster's and the Yahoo standings' (None: a
    watcher that reads none); none when no source was read."""
    if not lines:
        return ()
    bbm = bbm_reader.health(outcome.bbm, league, outcome.inputs.projections)
    return (*lines, bbm, *((standings,) if standings is not None else ()))


def _offers_trends(inputs: PassInputs, leagues: Sequence[LeagueInfo]) -> bool:
    """A trend on the trends page one of ``leagues`` has still to decide on, with add calls
    left for it: the leagues are worth reading for it."""
    rule = inputs.trend_rule
    if rule is None or inputs.trend_calls_left <= 0:
        return False
    trends = rule.trends(inputs.trends, inputs.trends_before)
    asked = {(lid, yid): n for lid, yid, n in inputs.trends_asked}
    return any(rule.pending(trends, lg.league_id, asked) for lg in leagues)


def _hand_off(
    writer: Writer | None,
    session: Any,
    d: LeagueDecision,
    at: datetime,
    fdate: date,
    must_yield: Callable[[], bool],
) -> LeagueDecision:
    """The one place a validated decision goes on: to the writer in live; in shadow
    (``writer`` None) it is recorded only. A lineup check due (``must_yield``) comes first:
    the save is not started, and the next pass decides again."""
    if d.decision.add is None:
        return d
    if writer is None:
        return replace(d, outcome="shadow")
    if must_yield():
        return replace(d, outcome=NOT_SENT_YIELDED)
    done = writer(session, d.league, d.decision, at, fdate)
    return replace(d, outcome=done.line, sent=done.sent, saved=done.saved)


def _made(p: Mapping[str, Any]) -> bool:
    """A recorded add that Yahoo has or may have kept: a shadow one (as a real one would
    be), a kept save, or one that left and could not be checked; never one Yahoo refused."""
    outcome = str(p.get("outcome", "shadow"))
    return outcome == "shadow" or bool(p.get("saved")) or outcome.startswith(UNCONFIRMED)


@dataclass
class _Taken:
    """One league's adds so far tonight (``AddsWatcher._taken``)."""

    added: list[str] = field(default_factory=list)  # Yahoo ids: no longer free agents
    dropped: list[str] = field(default_factory=list)  # names: no longer to be dropped
    added_for: list[AddedFor] = field(default_factory=list)
    shadow: int = 0  # shadow "would add"s
    sent: int = 0  # live saves that reached Yahoo, by the pass's record
    counted: int = 0  # the ``adds:<league>`` counter

    @property
    def count(self) -> int:
        return self.shadow + max(self.sent, self.counted)


class _TeamUnread(Exception):
    """A league's team page could not be read (fetched or parsed): ``why``."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class _NotDrafted(_TeamUnread):
    """A league's team page shows Yahoo's pre-draft view: nothing to read until the draft."""


@dataclass(frozen=True)
class _Kept:
    """One league's last read on this fantasy date: each page and when it was read, and
    the ``marks`` (events and trending players) its free-agent list was read under."""

    team_html: str
    team_at: datetime
    players_html: str = ""
    players_at: datetime | None = None
    marks: frozenset[tuple[str, ...]] = frozenset()

    def due(
        self, now: datetime, every: timedelta, marks: frozenset[tuple[str, ...]]
    ) -> tuple[bool, bool]:
        """Which pages to read again (team page, free-agent list). The free-agent list,
        where a candidate comes from: once it is ``every`` old (``every`` 0: each pass), or
        an event is new or changed or a player newly trending since it was read (``marks``).
        The team page, which only a save changes overnight (one of ours drops the read, and
        an add is decided on both pages read in its pass): once it is ``TEAM_EVERY`` times
        ``every`` old."""
        team = now - self.team_at >= TEAM_EVERY * every
        players = (
            self.players_at is None or now - self.players_at >= every or not marks <= self.marks
        )
        return team, players


def _marks(events: Iterable[Event]) -> frozenset[tuple[str, ...]]:
    """What a new or changed event is told by: its ``night_key`` (one absence is one event
    for the night, whichever kind raised it) and who gains, as a set. Neither its reason (a
    live game's clock in it changes every pass) nor the order of who gains (the position
    rule ranks backups by tonight's minutes) is a change."""
    return frozenset((night_key(e.key), *sorted(set(e.beneficiaries))) for e in events)


def _trend_marks(inputs: PassInputs) -> frozenset[tuple[str, ...]]:
    """The players trending on the last read of the trends page."""
    rule = inputs.trend_rule
    if rule is None:
        return frozenset()
    return frozenset(
        ("trending", t.yahoo_id) for t in rule.trends(inputs.trends, inputs.trends_before)
    )


class _Missing(NamedTuple):
    """The ``may_miss``es standing after a pass: as events, as kept, and their map entries."""

    events: tuple[Event, ...] = ()
    standing: tuple[MayMiss, ...] = ()
    entries: tuple[WhoGains, ...] = ()


def _entries(*groups: Iterable[WhoGains]) -> tuple[WhoGains, ...]:
    """The map entries of ``groups``, each player's (person and team) once, the first kept."""
    out: dict[tuple[int, str], WhoGains] = {}
    for group in groups:
        for w in group:
            out.setdefault((w.person_id, w.team), w)
    return tuple(out.values())


@dataclass
class _Signals:
    """What a pass read off NBA.com and the post sources; ``slate`` None when the scoreboard
    was not read."""

    board: tuple[NbaGame, ...] = ()
    slate: Slate | None = None
    games: tuple[NbaBoxScore, ...] = ()
    posts: tuple[SocialPost, ...] = ()
    yielded: bool = False
    health: tuple[SourceHealth, ...] = ()  # what each post source read gave, then the report
    injuries: InjuryReport | None = None  # the NBA's injury report; None: not read, or failed


@dataclass
class _Outcome:
    inputs: PassInputs
    requests: Sent
    result: str = "ok"
    events: tuple[Event, ...] = ()
    decisions: tuple[LeagueDecision, ...] = ()
    unread: list[tuple[str, str]] = field(default_factory=list)
    answers: Mapping[str, AddAnswer | NoAnswer] = field(default_factory=dict)
    trends_read: bool = False  # the trends page was read in this pass
    reason: str = ""  # why a pass read nothing (the page reserve)
    pages: int = 0  # Yahoo pages the pass's session read
    read: int = 0  # leagues decided on pages all read in this pass
    bbm: str | None = None  # how the pass's read of Basketball Monster went; None: not asked
    standings: SourceHealth | None = None  # how its standings reads went; None: no Yahoo


def replay_lines(passes: Sequence[tuple[RecordedPass, Sequence[LeagueDecision]]]) -> list[str]:
    """What a replay decided, pass by pass, each line saying whether the night decided the
    same (the same add and drop), and whether a source check could not be replayed."""
    lines = []
    for recorded, decided in passes:
        at = recorded.inputs.at.strftime("%H:%M")
        if not decided:
            lines.append(f"{at} no league read (no event, or Yahoo not read)")
        night = {d["league"]: d for d in recorded.decisions}
        for d in decided:
            now = {**_decision_json(d), "outcome": "shadow"}
            then = night.get(d.league.league_id)
            if then is not None and (then["add"], then["drop"]) == (now["add"], now["drop"]):
                verdict = "same as the night"
            elif then is None:
                verdict = "the night decided nothing here"
            else:
                verdict = "the night: " + decision_line(at, then)
            note = UNCHECKED_NOTE if d.decision.source_unchecked else ""
            lines.append(f"{decision_line(at, now)}{note}  [{verdict}]")
    return lines
