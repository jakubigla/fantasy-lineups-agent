"""The cockpit's read model: events, verdicts, league settings, the droppable list and status
in, view models out, one per league.

Pure apart from ``snapshot``, which reads the state DB. No HTTP and no HTML here.

- The leagues are the cached league settings in the window (``settings:<team>`` answers), so a
  quiet league still shows, plus any league an event names.
- A lineup card is the latest plan per account, league and fantasy date (``plan_detail``,
  or an older ``shadow_moves`` with the moves only); older different plans for that key
  count as replaced.
- An add card is an ``adds_decision`` that adds a player, with what Claude decided it on
  (``inputs``) and the sources it cited, each as the watch checked it (``sources``), when
  logged. The night is the latest fantasy date the adds watch decided on; its passes without
  an add are grouped by reason.
- Every card is an action the agent took: a dry run when it was logged in shadow, else on
  Yahoo, rejected by Yahoo, unconfirmed (an add Yahoo may have kept) or not sent, as the
  writer logged it. A lineup card is on Yahoo only by a verified save of its own pass (one
  ``at``); when that save is a re-planned retry with other moves, the card shows the moves
  Yahoo kept beside the plan it rejected, and its whole roster as saved: from the pass's
  ``retry_detail``, each player where the retry's own rows put him, with its reasons; a retry
  logged before #120 (or whose detail failed) has neither, so the roster is the one the pass
  read with the retry's moves applied, and its moves show without reasons, since a plan's
  reason often names the other half of a pair the retry changed. A rejected save whose landed
  part was enough (no second save sent) is partly on Yahoo: from the pass's ``landed_detail``,
  the moves of the save Yahoo kept with their reasons, the roster as the re-read showed it, and
  the rest of the plan as not kept; one logged before #122 (or whose detail failed) reads
  rejected. A verified lineup save
  no plan card covers (``lineup_write`` before ``plan_detail`` existed, or one whose detail
  failed) and the owner's supervised add/drops (``add_drop``) show beside them.
- The night's sources (``adds_sources``, ``signals/health.py``): each source as it stands
  (``health.standing``, as in ``lineups status``), with its failures earlier that night; a
  line from an earlier night is marked carried.
- Worth a claim: the waiver players the night's watch passes listed in a league
  (``engine.adds.claims``), each once, as first seen. The agent never claims one.
- Out tonight: the regulars the night's add calls saw out (``starter_out``, and
  ``rostered_out`` on the owner's roto rosters, marked his), from each decision's ``inputs``;
  then those who may miss their team's next games (``may_miss``, ``engine.may_miss``) as the
  watch's latest ``adds_may_miss`` event left them standing, each with its source and games
  missed, unless the add calls saw him out that night.
- Who gains (``who_gains``): the who-gains map (``gains_map``) by NBA team, each regular with
  his top teammates by value and his position backups, and the owner's hints
  (``engine.hints``) beside them, read only; the night's absences paired with their entries.
- The pages' choices (``show``, ``tab``, ``team``, ``q``) are picked here: anything unknown is
  the default.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from lineups_agent import power
from lineups_agent.engine.adds import claim_line
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.hints import Hint
from lineups_agent.gains_map import MapRow
from lineups_agent.models import BENCH, IL_SLOTS, Verdict, WhoGains
from lineups_agent.names import normalize_name
from lineups_agent.notify import NOTIFY_KEYS
from lineups_agent.signals import health
from lineups_agent.signals.health import SourceHealth
from lineups_agent.state import StateStore

# ponytail: two weeks of events per page view; a date picker over older nights if wanted
WINDOW = timedelta(days=14)
FANTASY_TZ = ZoneInfo("America/Los_Angeles")  # Yahoo's fantasy day, as config's default
ADDS_CAP = 2  # [adds] adds_per_league_day's default
KINDS = (
    "plan_detail",
    "retry_detail",
    "landed_detail",
    "shadow_moves",
    "adds_decision",
    "adds_pass",
    "league_pass",
    "lineup_write",
    "lineup_write_confirmed",
    "add_drop",
    health.EVENT,
    "adds_may_miss",
)
ACCOUNTS = ("h2h", "roto")
# Alerts shown in full: the ones the owner must act on (design.md, Quiet by default).
MUST_ACT_PREFIXES = ("login:", "guard:")
SLOT_ORDER = ("PG", "SG", "G", "SF", "PF", "F", "C", "Util", BENCH, "IL", "IL+")
# A no-add reason in plain words, by a phrase of the watch's own text (adds_runner, validate).
UNREAD = "could not read Yahoo"
PLAIN_REASONS = (
    ("could not read", UNREAD),
    ("nobody on the droppable list", "no droppable player"),
    ("no free agent stands to gain", "no free agent gained"),
    ("adds in this league today, cap", "cap reached"),
    ("no source backs it", "no verified source"),
)
# Tonight's league filters, and a league page's tabs (droppable: roto only); the first is the
# default.
SHOWS = ("all", "roto", "h2h", "judge")
TABS = ("tonight", "history", "droppable")
ABSENCES = ("starter_out", "rostered_out")  # the event kinds of a regular out tonight
Direction = Literal["sit", "start", "shift", "il"]
# What became of an action: shadow only skipped the Yahoo step.
Outcome = Literal["dry_run", "on_yahoo", "rejected", "unconfirmed", "not_sent"]
UNCONFIRMED = "unconfirmed"  # adds_writer.UNCONFIRMED: sent, and Yahoo may have kept it


def lineup_key(account: str, league: str, fdate: str, moves: Iterable[dict]) -> str:
    """A lineup decision's identity: account, league, fantasy date and the sorted moves."""
    parts = sorted(f"{m['id']}:{m['from']}>{m['to']}" for m in moves)
    return f"lineup|{account}|{league}|{fdate}|{';'.join(parts)}"


def add_key(account: str, league: str, fdate: str, add: str, drop: str | None) -> str:
    """An add decision's identity: account, league, fantasy date, the add and the drop."""
    return f"add|{account}|{league}|{fdate}|{add}|{drop or ''}"


def plain_reason(reason: str) -> str:
    """A no-add reason in a few plain words, for a tile."""
    low = reason.lower()
    for phrase, words in PLAIN_REASONS:
        if phrase in low:
            return words
    return reason.removeprefix("no add: ")


@dataclass(frozen=True)
class Judged:
    verdict: str  # agree | disagree
    note: str
    at: datetime


@dataclass(frozen=True)
class MoveView:
    id: str
    name: str
    from_slot: str
    to_slot: str
    direction: Direction
    reason: str | None


@dataclass(frozen=True)
class RowView:
    id: str
    name: str
    team: str
    status: str | None
    opponent: str | None
    tip: datetime | None
    locked: bool
    rank: int | None
    before: str
    after: str

    @property
    def changed(self) -> bool:
        return self.before != self.after


@dataclass(frozen=True)
class LineupCard:
    key: str
    account: str
    league: str
    league_name: str
    fdate: date
    at: datetime
    live: bool
    saved: bool  # live only: a verified save of its pass
    rejected: bool  # live only: its pass sent a save and none was verified
    moves: tuple[MoveView, ...]
    rows: tuple[RowView, ...]  # after a re-planned retry, as saved (``retried``)
    detailed: bool  # False: recorded before reasons were logged (moves only)
    advice: str | None
    notes_applied: tuple[str, ...]
    kept_benched: tuple[str, ...]
    kept_started: tuple[str, ...]
    replaced: int  # older different plans for this league and date
    replaced_judged: Judged | None  # the owner's verdict on a plan this one replaced
    verdict: Judged | None
    # the moves Yahoo kept, when other than ``moves`` (the plan Yahoo rejected): a re-planned
    # retry's save, or (``partial``) the part of the first save that landed and was enough
    retried: tuple[MoveView, ...] = ()
    partial: bool = False  # saved as the landed part, no second save; ``rows`` as re-read
    kind: Literal["lineup"] = "lineup"

    @property
    def shown_moves(self) -> tuple[MoveView, ...]:
        """What the card stands for: the moves on Yahoo after a retry, else the plan's."""
        return self.retried or self.moves

    @property
    def outcome(self) -> Outcome:
        if not self.live:
            return "dry_run"
        if self.saved:
            return "on_yahoo"
        return "rejected" if self.rejected else "not_sent"


@dataclass(frozen=True)
class PlayerRef:
    id: str
    name: str


@dataclass(frozen=True)
class BbmView:
    """One Basketball Monster projection of a side, as the packet gave it to Claude."""

    scope: str  # today (the fantasy date's game) or ros (rest of season, per game)
    minutes: float | None
    line: str
    read_at: datetime | None  # when the pass read BBM's page
    tags: tuple[str, ...] = ()  # analysts' tags


@dataclass(frozen=True)
class Side:
    """One side of an add as Claude saw it: the free agent, or the player to drop."""

    name: str
    team: str | None
    where: str | None  # the add's positions, the drop's slot
    status: str | None
    news: str | None
    rostered: float | None  # % rostered across Yahoo (the add)
    rostered_change: float | None
    rank_season: int | None
    rank_l14: int | None
    opponent: str | None  # the drop's next game
    tip: datetime | None
    tonight: str | None  # the add's box line tonight
    bbm: tuple[BbmView, ...] = ()  # BBM's today and rest-of-season lines, when read


@dataclass(frozen=True)
class EventView:
    kind: str
    player: str
    team: str
    reason: str
    # The minutes history for the add, our own data: its line (the sample in it) and how it
    # was learned. None when the event has none for him.
    history: str | None = None
    basis: str | None = None


@dataclass(frozen=True)
class PostView:
    source: str
    author: str
    at: datetime | None
    text: str
    url: str | None  # http or https only


@dataclass(frozen=True)
class SourceView:
    """One source Claude cited for an add, as the daemon checked it."""

    kind: str  # post, web or projection
    verified: bool
    by: str  # a post's author, a page's site, a projection's ref
    at: datetime | None  # a post's time, when known
    says: str
    url: str | None  # http or https only
    title: str = ""  # a search result's title, when known


@dataclass(frozen=True)
class AddInputs:
    """What Claude decided an add on: the add and the drop, the events the add acted on and
    the posts about them, the open spot and how many free agents it was offered."""

    add: Side | None
    drop: Side | None
    events: tuple[EventView, ...]
    posts: tuple[PostView, ...]
    open_spot: bool
    offered: int

    @property
    def trending(self) -> bool:
        """Yahoo's Transaction Trends flagged the add."""
        return any(e.kind == "trending" for e in self.events)


@dataclass(frozen=True)
class AddCard:
    key: str
    account: str
    league: str
    league_name: str
    fdate: date
    at: datetime
    live: bool
    add: PlayerRef
    drop: PlayerRef | None
    reason: str
    evidence: tuple[str, ...]
    confidence: str | None
    horizon_days: int | None
    sent: bool
    saved: bool
    verdict: Judged | None
    inputs: AddInputs | None = None  # None: logged before inputs were
    result: str | None = None  # the writer's line in live: "not sent: …", "not saved: …", …
    sources: tuple[SourceView, ...] | None = None  # None: recorded before sources were kept
    drop_reason: str | None = None
    kind: Literal["add"] = "add"

    @property
    def outcome(self) -> Outcome:
        """Shadow is a dry run; in live, what the writer logged: kept, maybe kept (it counts
        as made), sent and not kept, or never sent."""
        if not self.live:
            return "dry_run"
        if self.saved:
            return "on_yahoo"
        if (self.result or "").startswith(UNCONFIRMED):
            return "unconfirmed"
        return "rejected" if self.sent else "not_sent"


Card = LineupCard | AddCard


@dataclass(frozen=True)
class LineupSave:
    """A verified lineup save on Yahoo that no plan card covers."""

    at: datetime
    account: str
    league: str
    fdate: date
    moves: tuple[MoveView, ...]


@dataclass(frozen=True)
class Supervised:
    """An add/drop the owner made with ``lineups adds-once`` that Yahoo kept."""

    at: datetime
    account: str
    league: str
    fdate: date
    add: PlayerRef
    drop: PlayerRef | None


@dataclass(frozen=True)
class Rate:
    account: str
    league: str
    league_name: str
    judged: int
    agreed: int
    to_judge: int

    @property
    def pct(self) -> int | None:
        return round(100 * self.agreed / self.judged) if self.judged else None


@dataclass(frozen=True)
class ReasonGroup:
    """The night's watch passes that added nobody in one league for one reason."""

    reason: str  # the watch's full text
    count: int
    first: datetime
    last: datetime

    @property
    def plain(self) -> str:
        return plain_reason(self.reason)

    @property
    def detail(self) -> str | None:
        """The full text, when it says more than ``plain`` and its "no add: " prefix."""
        return None if self.reason.removeprefix("no add: ") == self.plain else self.reason


@dataclass(frozen=True)
class ClaimView:
    """A waiver player worth a claim in one league tonight, as a watch pass first listed him."""

    player: str
    team: str
    clears: date | None  # the day he clears waivers
    out: str  # the player out he gains from
    at: datetime

    @property
    def line(self) -> str:
        return claim_line(self.player, self.clears)


@dataclass(frozen=True)
class LinePass:
    """A league's latest lineup pass: the problems it raised (rank floor, games-played pace)."""

    fdate: date
    at: datetime
    problems: tuple[str, ...]


@dataclass(frozen=True)
class LeagueView:
    account: str
    league: str
    name: str
    scoring: str  # roto | h2h
    teams: int | None
    rate: Rate
    adds: tuple[AddCard, ...]  # the night's would-adds, latest first
    no_adds: tuple[ReasonGroup, ...]  # the night's passes without an add, latest reason first
    adds_used: int  # the night's adds against the cap, counted as the watch counts them
    lineup: tuple[LineupCard, ...]  # plans from today on, earliest date first
    last_pass: LinePass | None
    history: tuple[Card, ...]  # earlier nights' adds and past plans, newest date first
    supervised: tuple[Supervised, ...]  # newest first
    saves: tuple[LineupSave, ...]  # newest first
    droppable: tuple[Droppable, ...] | None  # None: the droppable file could not be read
    claims: tuple[ClaimView, ...] = ()  # the night's waiver players worth a claim

    @property
    def roto(self) -> bool:
        return self.scoring == "roto"

    @property
    def unread(self) -> bool:
        """The night's latest watch decision here could not read Yahoo, and none added."""
        return not self.adds and bool(self.no_adds) and self.no_adds[0].plain == UNREAD

    @property
    def cards(self) -> tuple[Card, ...]:
        return (*self.adds, *self.lineup, *self.history)

    @property
    def quiet(self) -> bool:
        """Nothing tonight: no add, no unread Yahoo page, no lineup change and nothing to
        judge. Tonight's table dims its row."""
        return not (self.adds or self.unread or self.lineup or self.rate.to_judge)

    @property
    def tabs(self) -> tuple[str, ...]:
        return TABS if self.roto else TABS[:2]

    def to_judge_on(self, tab: str, today: date) -> int:
        """How many cards left to judge ``tab`` holds: Tonight its adds and lineups, History
        the earlier ones (a night's add stays to judge the next day, under History)."""
        cards = {TABS[0]: (*self.adds, *self.lineup), TABS[1]: self.history}.get(tab, ())
        return sum(1 for c in cards if is_open(c, today))

    def judge_tab(self, today: date) -> str:
        """The tab holding the first card left to judge: History when only it holds one,
        else Tonight."""
        if self.to_judge_on(TABS[1], today) and not self.to_judge_on(TABS[0], today):
            return TABS[1]
        return TABS[0]

    def tab(self, raw: str | None, today: date) -> str:
        """The tab ``?tab=`` names, when this league has it; else Tonight while tonight's
        Yahoo page could not be read (its card says why), else ``judge_tab``."""
        if raw in self.tabs:
            return raw
        return TABS[0] if self.unread else self.judge_tab(today)


@dataclass(frozen=True)
class Night:
    """The adds watch's latest night: the fantasy date it last decided on and its passes."""

    fdate: date | None
    passes: int
    last_at: datetime | None
    last_result: str | None
    last_reason: str | None


@dataclass(frozen=True)
class SourceFailure:
    """One failing line a source gave earlier in the night, and how often."""

    line: str
    passes: int
    last: datetime


@dataclass(frozen=True)
class SourceHealthView:
    """One source on the night: the line it stands at, and the failures before it."""

    health: SourceHealth
    at: datetime  # the pass the line is from
    earlier: tuple[SourceFailure, ...]  # latest first; never the latest line itself
    # Not read yet tonight (no pass reached it, or BBM had no add call): an earlier night's line.
    carried: bool = False
    # Failing: the pass it began failing at, on any night (``health.Standing.since``).
    since: datetime | None = None


@dataclass(frozen=True)
class Login:
    account: str
    result: str | None  # the last pass's result: ok, needs_login, …; None: no pass yet
    at: datetime | None


@dataclass(frozen=True)
class AlertView:
    key: str
    title: str
    body: str
    at: datetime


@dataclass(frozen=True)
class Header:
    error: str | None  # status could not be read
    mode: str
    adds_mode: str
    daemon: str  # running | busy | not running
    daemon_detail: str | None  # busy with / hung in
    heartbeat_age_s: int | None
    logins: tuple[Login, ...]
    claude_used: int
    claude_cap: int
    pages: tuple[tuple[str, int], ...]  # account, Yahoo pages today
    page_cap: int
    last_watch_at: datetime | None
    last_watch_result: str | None
    must_act: tuple[AlertView, ...]
    other_alerts: int


@dataclass(frozen=True)
class Absence:
    """A player the night's add calls saw out: a ``starter_out``, or a ``rostered_out`` on
    the owner's own roto roster (``yours``); or one who may miss his team's next games
    (``may_miss``), whose reason gives its source and his games missed."""

    player: str
    team: str  # NBA.com's tricode
    yours: bool
    reason: str
    may_miss: bool = False


@dataclass(frozen=True)
class Cockpit:
    header: Header
    cards: tuple[Card, ...]  # newest fantasy date first
    leagues: tuple[LeagueView, ...]  # roto first, then H2H, each by name
    night: Night
    adds_cap: int
    now: datetime  # local
    today: date  # the fantasy date now: older plans can no longer happen
    fantasy_tz: ZoneInfo = FANTASY_TZ
    source_health: tuple[
        SourceHealthView, ...
    ] = ()  # the night's post sources, as the last pass read them
    out_tonight: tuple[Absence, ...] = ()  # the owner's players first, then by team and name

    def card(self, key: str) -> Card | None:
        return next((c for c in self.cards if c.key == key), None)

    def shown(self, show: str) -> tuple[LeagueView, ...]:
        """The leagues a Tonight filter shows: every one, roto, H2H, or those with something
        to judge."""
        if show == "judge":
            return tuple(v for v in self.leagues if v.rate.to_judge)
        if show in ("roto", "h2h"):
            return tuple(v for v in self.leagues if v.roto == (show == "roto"))
        return self.leagues

    def judge_split(self) -> tuple[int, int, int]:
        """What is left to judge: adds, lineups, and in how many leagues."""
        left = [c for c in self.cards if is_open(c, self.today)]
        adds = sum(1 for c in left if c.kind == "add")
        return adds, len(left) - adds, len({(c.account, c.league) for c in left})

    def first_to_judge(self) -> LeagueView | None:
        """The first league, in the page's order, with something left to judge."""
        return next((v for v in self.leagues if v.rate.to_judge), None)

    def league(self, account: str, league: str) -> LeagueView | None:
        return next((v for v in self.leagues if (v.account, v.league) == (account, league)), None)

    def to_judge(self) -> int:
        return sum(1 for c in self.cards if is_open(c, self.today))


@dataclass(frozen=True)
class Snapshot:
    """What one page view reads: the window's events, every verdict, ``status()``, the Yahoo
    pages of today per account, the leagues' cached settings (league id to ``LeagueInfo``
    JSON), the droppable list (None: unreadable) and the adds cap per league and night."""

    events: Sequence[dict]
    verdicts: Sequence[Verdict]
    status: dict
    pages: dict[str, int]
    now: datetime
    tz: ZoneInfo
    fantasy_tz: ZoneInfo = FANTASY_TZ
    settings: Mapping[str, str] | None = None
    droppable: Sequence[Droppable] | None = ()
    adds_cap: int = ADDS_CAP
    on_ac: bool = True  # the Mac is on AC power now: a battery alert is over
    started: datetime | None = None  # the daemon's latest start; None: never recorded


def pick_show(raw: str | None) -> str:
    """Tonight's filter ``?show=``; anything unknown shows every league."""
    return raw if raw in SHOWS else SHOWS[0]


def snapshot(
    store: StateStore,
    status: dict,
    now: datetime,
    tz: ZoneInfo,
    fantasy_tz: ZoneInfo = FANTASY_TZ,
    *,
    droppable: Sequence[Droppable] | None = (),
    adds_cap: int = ADDS_CAP,
    on_ac: Callable[[], bool] = lambda: power.on_ac_power(),
) -> Snapshot:
    """Read the cockpit's inputs from the state DB, the daemon's latest start among them, and
    whether the Mac is on AC (``on_ac``, ``pmset``)."""
    day = now.astimezone(tz).date()  # the page counters' day
    return Snapshot(
        events=store.events(now - WINDOW, KINDS),
        verdicts=store.verdicts(),
        status=status,
        pages={a: store.count(f"pages:{a}", day) for a in ACCOUNTS},
        now=now,
        tz=tz,
        fantasy_tz=fantasy_tz,
        settings=store.latest_settings((now - WINDOW).date()),
        droppable=droppable,
        adds_cap=adds_cap,
        on_ac=on_ac(),
        started=health.started_at(store.value(health.STARTED)),
    )


def is_open(card: Card, today: date) -> bool:
    """Still to judge: no verdict, and its fantasy date has not passed. A night's adds stay
    to judge through the next fantasy date: the owner judges them the morning after."""
    since = today - timedelta(days=1) if card.kind == "add" else today
    return card.verdict is None and card.fdate >= since


def build(snap: Snapshot) -> Cockpit:
    tz = snap.tz
    events = [{**e, "at": e["at"].astimezone(tz)} for e in snap.events]
    registry = _registry(snap.settings or {}, events)
    names = {k: v[0] for k, v in registry.items()}
    players = _player_names(events)
    judged = {v.key: Judged(v.verdict, v.note, v.at.astimezone(tz)) for v in snap.verdicts}
    cards: list[Card] = [
        *_lineup_cards(events, names, judged, tz),
        *_add_cards(events, names, judged, tz),
    ]
    cards.sort(key=lambda c: (-c.fdate.toordinal(), c.account, c.league_name.lower(), c.kind))
    today = snap.now.astimezone(snap.fantasy_tz).date()
    supervised = _supervised(events, players)
    saves = _saves(events, cards)
    rates = _rates(snap.verdicts, cards, names, today)
    night = _night(events)
    leagues = tuple(
        _league_view(
            account,
            league,
            info,
            rates,
            cards,
            events,
            supervised,
            saves,
            snap.droppable,
            night,
            today,
        )
        for (account, league), info in registry.items()
    )
    return Cockpit(
        header=_header(snap, tz),
        cards=tuple(cards),
        leagues=tuple(sorted(leagues, key=lambda v: (not v.roto, v.name.lower(), v.league))),
        night=night,
        adds_cap=snap.adds_cap,
        now=snap.now.astimezone(tz),
        today=today,
        fantasy_tz=snap.fantasy_tz,
        source_health=_source_health(events, night.fdate, snap),
        out_tonight=_out_tonight(events, night.fdate),
    )


def _out_tonight(events: Sequence[dict], night: date | None) -> tuple[Absence, ...]:
    """Each player out on ``night`` as the night's add calls saw him (the events in each
    decision's ``inputs``), once: his, when any of them is a ``rostered_out``; then each
    ``may_miss`` the latest ``adds_may_miss`` event left standing, but one the add calls saw
    out."""
    tonight = night.isoformat() if night else None
    found: dict[tuple[str, str], Absence] = {}
    standing: list = []
    for e in events:
        p = e["payload"]
        if e["kind"] == "adds_may_miss":
            standing = p.get("standing") if isinstance(p.get("standing"), list) else []
        if e["kind"] != "adds_decision" or p.get("fdate") != tonight:
            continue
        raw = p.get("inputs") if isinstance(p.get("inputs"), dict) else {}
        for x in raw.get("events") or ():
            if not isinstance(x, dict) or x.get("kind") not in ABSENCES or not x.get("player"):
                continue
            player, team = str(x["player"]), str(x.get("team") or "")
            key = (normalize_name(player), team)
            yours = x["kind"] == "rostered_out" or (key in found and found[key].yours)
            found[key] = Absence(player, team, yours, str(x.get("reason") or ""))
    seen = sorted(found.values(), key=lambda a: (not a.yours, a.team, a.player))
    more: dict[tuple[str, str], Absence] = {}
    for x in standing:
        if not isinstance(x, dict) or not x.get("player"):
            continue
        player, team = str(x["player"]), str(x.get("team") or "")
        key = (normalize_name(player), team)
        if key not in found:
            more[key] = Absence(player, team, False, str(x.get("reason") or ""), may_miss=True)
    return (*seen, *sorted(more.values(), key=lambda a: (a.team, a.player)))


# -- leagues -------------------------------------------------------------------------------

Info = tuple[str, str, int | None]  # name, scoring, teams


def _registry(settings: Mapping[str, str], events: Iterable[dict]) -> dict[tuple[str, str], Info]:
    """Every league: the cached settings first, then any other league an event names, by
    the name the events give it."""
    found: dict[tuple[str, str], Info] = {}
    for e in events:
        p = e["payload"]
        account, league = p.get("account"), p.get("league")
        if account in ACCOUNTS and league:
            old = found.get((account, league))
            name = p.get("league_name") or (old[0] if old else f"League {league}")
            found[(account, league)] = (name, account, None)
    for raw in settings.values():
        try:
            info = json.loads(raw)
            key = (info["account"], info["league_id"])
            found[key] = (info["name"], info["scoring"], info.get("num_teams"))
        except (ValueError, KeyError, TypeError):  # a settings row of another shape
            continue
    return found


def _night(events: Sequence[dict]) -> Night:
    fdates = [e["payload"].get("fdate") for e in events if e["kind"] == "adds_decision"]
    fdate = max((f for f in fdates if f), default=None)
    passes = [e for e in events if e["kind"] == "adds_pass" and e["payload"].get("fdate") == fdate]
    last = passes[-1] if passes else None
    return Night(
        fdate=date.fromisoformat(fdate) if fdate else None,
        passes=len(passes),
        last_at=last["at"] if last else None,
        last_result=last["payload"].get("result") if last else None,
        last_reason=last["payload"].get("reason") if last else None,
    )


def _source_health(
    events: Sequence[dict], night: date | None, snap: Snapshot
) -> tuple[SourceHealthView, ...]:
    """Each source as it stands (``health.standing``, the rule ``lineups status`` and the chat
    use), the most recently read first. Tonight is the later of ``night`` and the newest night
    a pass read them (tonight's passes read the sources before tonight's first decision): a
    line tonight comes with tonight's failing lines before it, and one from an earlier night,
    standing over tonight's ``not read`` lines or read on no pass tonight, is marked
    ``carried``. A failing one is failing since its run began, on any night."""
    passes = [e for e in events if e["kind"] == health.EVENT]
    newest = max((e["payload"].get("fdate") or "" for e in passes), default="")
    fdate = max(night.isoformat() if night else "", newest)
    tonight = _health_lines(passes, fdate)
    lines = (
        (e["at"], h, e["payload"].get("fdate") or "")
        for e in passes
        for raw in e["payload"].get("sources") or ()
        if (h := SourceHealth.from_json(raw)) is not None
    )
    views = []
    for s in health.standing(lines, snap.started, snap.now, snap.fantasy_tz):
        carried = s.tag != fdate
        failed: dict[str, list[datetime]] = defaultdict(list)
        for when, h in () if carried else tonight[s.read.source]:
            if h.failing and h.line != s.read.line:
                failed[h.line].append(when)
        earlier = sorted(
            (SourceFailure(line, len(ats), max(ats)) for line, ats in failed.items()),
            key=lambda f: f.last,
            reverse=True,
        )
        views.append(SourceHealthView(s.health, s.at, tuple(earlier), carried, s.since))
    return tuple(views)


def _health_lines(
    passes: Sequence[dict], fdate: str
) -> dict[str, list[tuple[datetime, SourceHealth]]]:
    """Each source's lines on ``fdate``, oldest first, in the order the passes read them."""
    lines: dict[str, list[tuple[datetime, SourceHealth]]] = defaultdict(list)
    for e in passes:
        if e["payload"].get("fdate") != fdate:
            continue
        for raw in e["payload"].get("sources") or ():
            if (h := SourceHealth.from_json(raw)) is not None:
                lines[h.source].append((e["at"], h))
    return lines


def _groups(decisions: Sequence[dict]) -> tuple[ReasonGroup, ...]:
    by: dict[str, list[datetime]] = defaultdict(list)
    for e in decisions:
        by[e["payload"].get("reason") or "no reason given"].append(e["at"])
    groups = [ReasonGroup(r, len(ats), min(ats), max(ats)) for r, ats in by.items()]
    return tuple(sorted(groups, key=lambda g: g.last, reverse=True))


def _claims(decisions: Sequence[dict]) -> tuple[ClaimView, ...]:
    """Each waiver player the night's decisions listed worth a claim, once, as first seen."""
    found: dict[str, ClaimView] = {}
    for e in decisions:
        for c in e["payload"].get("claims") or ():
            clears = date.fromisoformat(c["clears"]) if c.get("clears") else None
            view = ClaimView(c["name"], c.get("team") or "", clears, c.get("out") or "", e["at"])
            found.setdefault(normalize_name(view.player), view)
    return tuple(found.values())


def _used(decisions: Sequence[dict], supervised: Sequence[dict]) -> int:
    """The night's adds as the watch counts them against the cap (``AddsWatcher._taken``):
    each shadow "would add" and each add sent to Yahoo, plus the owner's supervised add/drops
    that reached Yahoo."""
    watch = sum(
        1
        for e in decisions
        if e["payload"].get("add")
        and (e["payload"].get("outcome", "shadow") == "shadow" or e["payload"].get("sent"))
    )
    return watch + sum(1 for e in supervised if e["payload"].get("posts"))


def _league_view(
    account: str,
    league: str,
    info: Info,
    rates: Mapping[tuple[str, str], Rate],
    cards: Sequence[Card],
    events: Sequence[dict],
    supervised: Sequence[Supervised],
    saves: Sequence[LineupSave],
    droppable: Sequence[Droppable] | None,
    night: Night,
    today: date,
) -> LeagueView:
    name, scoring, teams = info
    mine = [c for c in cards if (c.account, c.league) == (account, league)]
    here = [
        e
        for e in events
        if e["payload"].get("league") == league and e["payload"].get("account", account) == account
    ]
    tonight = night.fdate.isoformat() if night.fdate else None
    decisions = [
        e for e in here if e["kind"] == "adds_decision" and e["payload"].get("fdate") == tonight
    ]
    owner_adds = [
        e for e in here if e["kind"] == "add_drop" and e["payload"].get("fdate") == tonight
    ]
    adds = [c for c in mine if isinstance(c, AddCard) and c.fdate == night.fdate]
    lineup = [c for c in mine if isinstance(c, LineupCard) and c.fdate >= today]
    passes = [e for e in here if e["kind"] == "league_pass" and "skipped" not in e["payload"]]
    last = passes[-1] if passes else None
    return LeagueView(
        account=account,
        league=league,
        name=name,
        scoring=scoring,
        teams=teams,
        rate=rates.get((account, league), Rate(account, league, name, 0, 0, 0)),
        adds=tuple(sorted(adds, key=lambda c: c.at, reverse=True)),
        no_adds=_groups([e for e in decisions if not e["payload"].get("add")]),
        adds_used=_used(decisions, owner_adds),
        lineup=tuple(sorted(lineup, key=lambda c: c.fdate)),
        last_pass=LinePass(
            date.fromisoformat(last["payload"]["fdate"]),
            last["at"],
            tuple(last["payload"].get("problems") or ()),
        )
        if last
        else None,
        history=tuple(c for c in mine if c not in adds and c not in lineup),
        supervised=tuple(s for s in supervised if (s.account, s.league) == (account, league)),
        saves=tuple(s for s in saves if (s.account, s.league) == (account, league)),
        droppable=None
        if droppable is None
        else tuple(d for d in droppable if d.league == league and account == "roto"),
        claims=_claims(decisions),
    )


# -- lineups -------------------------------------------------------------------------------


def _name(names: dict[tuple[str, str], str], account: str, league: str) -> str:
    return names.get((account, league), f"League {league}")


def _player_names(events: Iterable[dict]) -> dict[str, str]:
    players: dict[str, str] = {}
    for e in events:
        p = e["payload"]
        for m in p.get("moves") or ():
            players[m["id"]] = m["name"]
        for side in ("add", "drop"):
            if isinstance(p.get(side), dict):
                players[p[side]["id"]] = p[side]["name"]
    return players


def _benchish(slot: str) -> bool:
    return slot == BENCH or slot in IL_SLOTS


def _direction(m: dict) -> Direction:
    off, on = _benchish(m["from"]), _benchish(m["to"])
    if off and on:
        return "il"
    if on:
        return "sit"
    return "start" if off else "shift"


def _paired(moves: Sequence[dict]) -> list[dict]:
    """The moves as pairs: each player who sits, then who takes his slot; the rest after."""
    sits = [m for m in moves if _direction(m) == "sit"]
    starts = [m for m in moves if _direction(m) == "start"]
    rest = [m for m in moves if _direction(m) in ("shift", "il")]
    out: list[dict] = []
    for s in sits:
        out.append(s)
        taker = next((m for m in starts if m["to"] == s["from"]), None)
        if taker is not None:
            starts.remove(taker)
            out.append(taker)
    return [*out, *starts, *rest]


def _moves(moves: Sequence[dict], reasons: dict[str, str]) -> tuple[MoveView, ...]:
    return tuple(
        MoveView(m["id"], m["name"], m["from"], m["to"], _direction(m), reasons.get(m["id"]))
        for m in _paired(moves)
    )


def _slot_rank(slot: str) -> float:
    """Where a slot sits in a lineup: active slots in Yahoo's order, an unknown active slot
    just before the bench, then the bench and IL."""
    return SLOT_ORDER.index(slot) if slot in SLOT_ORDER else SLOT_ORDER.index(BENCH) - 0.5


def _rows(
    raw: Sequence[dict], tz: ZoneInfo, saved: Mapping[str, str] | None = None
) -> tuple[RowView, ...]:
    """The plan's roster rows, or after a re-planned retry the roster as it ``saved`` it:
    each player in his saved slot, else where the pass read him."""
    rows = [
        RowView(
            id=r["id"],
            name=r["name"],
            team=r.get("team") or "",
            status=r.get("status"),
            opponent=r.get("opponent"),
            tip=datetime.fromisoformat(r["tip"]).astimezone(tz) if r.get("tip") else None,
            locked=bool(r.get("locked")),
            rank=r.get("rank"),
            before=r["before"],
            after=r["after"] if saved is None else saved.get(r["id"], r["before"]),
        )
        for r in raw
    ]
    return tuple(sorted(rows, key=lambda r: _slot_rank(r.after)))


def _lineup_cards(
    events: Sequence[dict],
    names: dict[tuple[str, str], str],
    judged: dict[str, Judged],
    tz: ZoneInfo,
) -> list[LineupCard]:
    plans: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    tried: set[tuple[str, str, str, datetime]] = set()  # any save sent, by pass
    retries: dict[tuple[str, str, str, datetime], dict] = {}  # a re-plan's detail, by pass
    for e in events:
        p = e["payload"]
        where = (p.get("account", ""), p.get("league", ""), p.get("fdate", ""))
        if e["kind"] in ("plan_detail", "shadow_moves") and p.get("moves"):
            plans[where].append(e)
        elif e["kind"] == "lineup_write":
            tried.add((*where, e["at"]))
        elif e["kind"] in ("retry_detail", "landed_detail"):
            retries[(*where, e["at"])] = p
    verified = {_save_key(e): (e["kind"], moves) for e, moves in _kept(events)}  # by pass
    cards = []
    for (account, league, fdate), group in plans.items():
        keys = [lineup_key(account, league, fdate, e["payload"]["moves"]) for e in group]
        key, latest = keys[-1], group[-1]
        same = [e for e, k in zip(group, keys, strict=True) if k == key]
        detail = next((e for e in reversed(same) if e["kind"] == "plan_detail"), None)
        chosen = detail or latest
        p = chosen["payload"]
        older = [k for k in dict.fromkeys(keys) if k != key]
        older_judged = [judged[k] for k in older if k in judged]
        live = detail is not None and p.get("shadow") is False
        at = latest["at"]  # its pass: runner._log stamps one ``now`` per pass
        kind, kept_moves = (
            verified.get((account, league, fdate, at), ("", None)) if live else ("", None)
        )
        saved = kept_moves is not None
        sent = live and (account, league, fdate, at) in tried
        moves = _moves(p["moves"], p.get("reasons") or {})
        redo = (  # a re-planned retry's moves, when Yahoo kept other moves than the plan's
            kept_moves
            if kept_moves is not None and lineup_key(account, league, fdate, kept_moves) != key
            else None
        )
        retry = retries.get((account, league, fdate, at)) if redo is not None else None
        retried = () if redo is None else _moves(redo, (retry or {}).get("reasons") or {})
        if retry is not None:  # where the retry's own rows put each player
            saved_slots = {r["id"]: r["after"] for r in retry.get("rows") or ()}
        elif redo is not None:
            saved_slots = {m["id"]: m["to"] for m in redo}
        else:
            saved_slots = None
        partial = kind == "landed_detail"
        if partial:  # the re-read's own rows: each player as Yahoo holds him, lock included
            rows = _rows(retries[(account, league, fdate, at)].get("rows") or (), tz)
        else:
            rows = _rows(p.get("rows") or (), tz, saved_slots) if detail else ()
        by_id = {r.id: r.name for r in rows}
        kept = p.get("kept") or {}
        cards.append(
            LineupCard(
                key=key,
                account=account,
                league=league,
                league_name=_name(names, account, league),
                fdate=date.fromisoformat(fdate),
                at=at,
                live=live,
                saved=saved,
                rejected=sent and not saved,
                moves=moves,
                rows=rows,
                detailed=detail is not None,
                advice=p.get("advice"),
                notes_applied=tuple(p.get("notes_applied") or ()),
                kept_benched=tuple(by_id.get(i, i) for i in kept.get("benched") or ()),
                kept_started=tuple(by_id.get(i, i) for i in kept.get("started") or ()),
                replaced=len(older),
                replaced_judged=max(older_judged, key=lambda j: j.at) if older_judged else None,
                verdict=judged.get(key),
                retried=retried,
                partial=partial,
            )
        )
    return cards


# -- adds ----------------------------------------------------------------------------------


def _ref(raw: Any) -> PlayerRef | None:
    return PlayerRef(raw["id"], raw["name"]) if isinstance(raw, dict) else None


def _safe_url(raw: Any) -> str | None:
    """A link, only when it is an http or https URL with a host; None for anything
    ``urlsplit`` refuses (a cited ref is Claude's, untrusted)."""
    if not isinstance(raw, str):
        return None
    try:
        url = urlsplit(raw)
    except ValueError:
        return None
    return raw if url.scheme in ("http", "https") and url.netloc else None


def _posted(raw: Any, tz: ZoneInfo) -> datetime | None:
    try:
        return datetime.fromisoformat(raw).astimezone(tz)
    except (TypeError, ValueError):
        return None


def _side(raw: dict, where: str | None, tz: ZoneInfo) -> Side:
    game = raw.get("game") if isinstance(raw.get("game"), dict) else {}
    return Side(
        name=str(raw.get("name") or ""),
        team=raw.get("team"),
        where=where,
        status=raw.get("status"),
        news=raw.get("news"),
        rostered=raw.get("percent_rostered"),
        rostered_change=raw.get("percent_rostered_change"),
        rank_season=raw.get("rank_season", raw.get("rank_current")),
        rank_l14=raw.get("rank_last14"),
        opponent=game.get("opponent"),
        tip=_posted(game.get("tip"), tz),
        tonight=raw.get("tonight"),
        bbm=tuple(
            _bbm(scope, raw[key], tz)
            for scope, key in (("today", "bbm_today"), ("ros", "bbm_ros"))
            if isinstance(raw.get(key), dict)
        ),
    )


def _number(raw: Any) -> float | None:
    return raw if isinstance(raw, int | float) and not isinstance(raw, bool) else None


def _bbm(scope: str, raw: dict, tz: ZoneInfo) -> BbmView:
    tags = raw.get("tags")
    return BbmView(
        scope=scope,
        minutes=_number(raw.get("minutes")),
        line=str(raw.get("line") or ""),
        read_at=_posted(raw.get("read_at"), tz),
        tags=tuple(str(t) for t in tags) if isinstance(tags, list) else (),
    )


_BASIS = {
    "learned": "from the games they missed",
    "summed": "each out player's games added up",
}


def _history(event: dict, name: str) -> tuple[str | None, str | None]:
    """The minutes-history line naming ``name`` in ``event``'s gains, and its basis."""
    gains = event.get("gains")
    if not isinstance(gains, dict) or not name:
        return None, None
    key = normalize_name(name)
    line = next(
        (
            x
            for x in gains.get("lines") or ()
            if isinstance(x, str) and normalize_name(x.split(": ", 1)[0]) == key
        ),
        None,
    )
    if line is None:
        return None, None
    return line.split(": ", 1)[1], _BASIS.get(str(gains.get("basis")))


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _sources(p: dict, tz: ZoneInfo) -> tuple[SourceView, ...] | None:
    """The decision's checked sources, read leniently; None when it was logged before
    sources were kept."""
    raw = p.get("sources")
    if not isinstance(raw, list):
        return None
    inputs = p.get("inputs") if isinstance(p.get("inputs"), dict) else {}
    posts = {x.get("url"): x for x in inputs.get("posts") or () if isinstance(x, dict)}
    windows = {x.get("ref"): x for x in inputs.get("windows") or () if isinstance(x, dict)}
    titles = {
        w.get("url"): w.get("title")
        for w in p.get("web") or ()
        if isinstance(w, dict) and w.get("title")
    }
    out = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        kind, ref = str(s.get("kind") or ""), s.get("ref")
        url = _safe_url(ref) if kind in ("post", "web") else None
        post = posts.get(ref) if kind == "post" else None
        window = windows.get(ref) if kind == "absence" else None
        said = window.get("source") if window is not None else None
        if post is not None:
            by, at = str(post.get("author") or ""), _posted(post.get("posted_at"), tz)
        elif isinstance(said, dict):  # the report or the post that says he is out (#148)
            report = said.get("kind") == "report"
            by = "NBA injury report" if report else str(said.get("author") or "")
            at, url = _posted(said.get("at"), tz), _safe_url(said.get("ref")) if report else None
        else:
            by, at = (_host(url) if url else str(ref or "")), None
        out.append(
            SourceView(
                kind=kind,
                verified=s.get("verified") is True,
                by=by,
                at=at,
                says=str(s.get("says") or ""),
                url=url,
                title=str(titles.get(ref) or "") if kind == "web" else "",
            )
        )
    return tuple(out)


def _event_view(e: dict, name: str) -> EventView:
    history, basis = _history(e, name)
    return EventView(
        str(e.get("kind") or ""),
        str(e.get("player") or ""),
        str(e.get("team") or ""),
        str(e.get("reason") or ""),
        history,
        basis,
    )


def _inputs(raw: Any, add: str, drop: str | None, tz: ZoneInfo) -> AddInputs | None:
    """The add's ``inputs``, read leniently: a field the event lacks is left out."""
    if not isinstance(raw, dict):
        return None
    offered = [c for c in raw.get("candidates") or () if isinstance(c, dict)]
    chosen = next((c for c in offered if c.get("id") == add), None)
    gone = next(
        (d for d in raw.get("droppable") or () if isinstance(d, dict) and d.get("id") == drop),
        None,
    )
    keys = set(chosen.get("events") or ()) if chosen else set()
    acted = [e for e in raw.get("events") or () if isinstance(e, dict) and e.get("key") in keys]
    names = {e.get("player") for e in acted} | ({chosen.get("name")} if chosen else set())
    posts = [
        p
        for p in raw.get("posts") or ()
        if isinstance(p, dict) and names & set(p.get("players") or ())
    ]
    return AddInputs(
        add=_side(chosen, ", ".join(chosen.get("positions") or ()) or None, tz) if chosen else None,
        drop=_side(gone, gone.get("slot"), tz) if gone else None,
        events=tuple(_event_view(e, str((chosen or {}).get("name") or "")) for e in acted),
        posts=tuple(
            PostView(
                str(p.get("source") or ""),
                str(p.get("author") or ""),
                _posted(p.get("posted_at"), tz),
                str(p.get("untrusted_text") or ""),
                _safe_url(p.get("url")),
            )
            for p in posts
        ),
        open_spot=bool(raw.get("open_spot")),
        offered=len(offered),
    )


def _add_cards(
    events: Sequence[dict],
    names: dict[tuple[str, str], str],
    judged: dict[str, Judged],
    tz: ZoneInfo,
) -> list[AddCard]:
    latest: dict[str, dict] = {}
    for e in events:
        p = e["payload"]
        if e["kind"] == "adds_decision" and p.get("add"):
            drop = p["drop"]["id"] if isinstance(p.get("drop"), dict) else None
            latest[
                add_key(p.get("account", "roto"), p["league"], p["fdate"], p["add"]["id"], drop)
            ] = e
    cards = []
    for key, e in latest.items():
        p = e["payload"]
        account = p.get("account", "roto")
        cards.append(
            AddCard(
                key=key,
                account=account,
                league=p["league"],
                league_name=_name(names, account, p["league"]),
                fdate=date.fromisoformat(p["fdate"]),
                at=e["at"],
                live=p.get("outcome") not in (None, "shadow"),
                add=PlayerRef(p["add"]["id"], p["add"]["name"]),
                drop=_ref(p.get("drop")),
                reason=p.get("reason") or "",
                evidence=tuple(p.get("evidence") or ()),
                confidence=p.get("confidence"),
                horizon_days=p.get("horizon_days"),
                sent=bool(p.get("sent")),
                saved=bool(p.get("saved")),
                result=p.get("outcome"),
                sources=_sources(p, tz),
                drop_reason=p.get("drop_reason"),
                verdict=judged.get(key),
                inputs=_inputs(
                    p.get("inputs"),
                    p["add"]["id"],
                    p["drop"]["id"] if isinstance(p.get("drop"), dict) else None,
                    tz,
                ),
            )
        )
    return cards


# -- the owner's add/drops --------------------------------------------------------------------


def _kept(events: Sequence[dict]) -> list[tuple[dict, list[dict]]]:
    """Each verified lineup save, with the moves Yahoo kept: a ``lineup_write`` Yahoo kept, the
    write a ``lineup_write_confirmed`` later found kept, or the part of a rejected write a
    ``landed_detail`` found kept and enough (none kept: no save)."""
    out = []
    sent: dict[tuple, dict] = {}  # the last write per league, date and attempt
    for e in events:
        p, kind = e["payload"], e["kind"]
        where = (p.get("account", ""), p.get("league", ""), p.get("fdate", ""), p.get("attempt"))
        if kind == "lineup_write":
            sent[where] = p
            if p.get("verified"):
                out.append((e, p.get("moves") or []))
        elif kind == "lineup_write_confirmed" and where in sent:
            out.append((e, sent[where].get("moves") or []))
        elif kind == "landed_detail" and p.get("moves"):
            out.append((e, p["moves"]))
    return out


def _save_key(e: dict) -> tuple[str, str, str, datetime]:
    """A save's pass: what a plan card must match to be saved by it."""
    p = e["payload"]
    return (p.get("account", ""), p.get("league", ""), p.get("fdate", ""), e["at"])


def _saves(events: Sequence[dict], cards: Sequence[Card]) -> list[LineupSave]:
    """The verified lineup saves no plan card covers, newest first. A live card tagged saved
    covers only the save of its own pass (a re-planned retry's included): a later pass's save
    (one whose plan detail failed) is its own entry."""
    covered = {
        (c.account, c.league, c.fdate.isoformat(), c.at)
        for c in cards
        if isinstance(c, LineupCard) and c.saved
    }
    out = [
        LineupSave(
            at=e["at"],
            account=key[0],
            league=key[1],
            fdate=date.fromisoformat(key[2]),
            moves=_moves(moves, {}),
        )
        for e, moves in _kept(events)
        if (key := _save_key(e)) not in covered
    ]
    return sorted(out, key=lambda s: s.at, reverse=True)


def _supervised(events: Sequence[dict], players: dict[str, str]) -> list[Supervised]:
    """The owner's ``lineups adds-once`` add/drops that Yahoo kept, newest first."""
    out = []
    for e in events:
        p = e["payload"]
        if e["kind"] != "add_drop" or not p.get("saved"):
            continue
        drop = p.get("drop")
        out.append(
            Supervised(
                at=e["at"],
                account=p.get("account", "roto"),
                league=p.get("league", ""),
                fdate=date.fromisoformat(p["fdate"]),
                add=PlayerRef(p["add"], players.get(p["add"], f"player {p['add']}")),
                drop=PlayerRef(drop, players.get(drop, f"player {drop}")) if drop else None,
            )
        )
    return sorted(out, key=lambda s: s.at, reverse=True)


# -- agreement -----------------------------------------------------------------------------


def _rates(
    verdicts: Sequence[Verdict],
    cards: Sequence[Card],
    names: dict[tuple[str, str], str],
    today: date,
) -> dict[tuple[str, str], Rate]:
    judged: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for v in verdicts:
        tally = judged[(v.account, v.league)]
        tally[0] += 1
        tally[1] += v.verdict == "agree"
    for c in cards:
        if is_open(c, today):
            judged[(c.account, c.league)][2] += 1
    return {(a, lg): Rate(a, lg, _name(names, a, lg), *t) for (a, lg), t in judged.items()}


# -- header --------------------------------------------------------------------------------


def _at(raw: str | None, tz: ZoneInfo) -> datetime | None:
    return datetime.fromisoformat(raw).astimezone(tz) if raw else None


def _must_act(key: str) -> bool:
    return key in NOTIFY_KEYS or key.startswith(MUST_ACT_PREFIXES)


def _resolved(key: str, at: datetime, ok_since: dict[str, datetime], on_ac: bool) -> bool:
    """A login alert is over once a later pass of that account went through; the battery
    alert once the Mac is on AC power."""
    if key == "battery":
        return on_ac
    account = key.removeprefix("login:")
    return key.startswith("login:") and account in ok_since and ok_since[account] > at


def _header(snap: Snapshot, tz: ZoneInfo) -> Header:
    s = snap.status
    if "error" in s:
        return Header(
            s["error"], "?", "?", "unknown", None, None, (), 0, 0, (), 0, None, None, (), 0
        )
    d = s["daemon"]
    state = d if isinstance(d, str) else d["state"]
    detail = None if isinstance(d, str) else d.get("busy") or d.get("hung")
    age = None if isinstance(d, str) else d.get("heartbeat_age_s")
    logins = tuple(
        Login(a, (v or {}).get("result"), _at((v or {}).get("at"), tz))
        for a, v in s["logins"].items()
    )
    ok_since = {lg.account: lg.at for lg in logins if lg.result == "ok" and lg.at}
    latest: dict[str, dict] = {}
    others = 0
    for a in s["alerts"]:
        key = a["key"] or ""
        if not _must_act(key):
            others += 1
        elif not _resolved(key, _at(a["at"], tz), ok_since, snap.on_ac):  # type: ignore[arg-type]
            latest[key] = a
    must = tuple(
        AlertView(a["key"], a["title"] or "", a.get("body") or "", _at(a["at"], tz))  # type: ignore[arg-type]
        for a in sorted(latest.values(), key=lambda a: a["at"], reverse=True)
    )
    watch = s["adds"]["last_watch_pass"] or {}
    return Header(
        error=None,
        mode=s["mode"],
        adds_mode=s["adds_mode"],
        daemon=state,
        daemon_detail=detail,
        heartbeat_age_s=age,
        logins=logins,
        claude_used=s["claude"]["used_today"],
        claude_cap=s["claude"]["cap"],
        pages=tuple((a, snap.pages.get(a, 0)) for a in ACCOUNTS),
        page_cap=s["adds"]["pages"]["cap"],
        last_watch_at=_at(watch.get("at"), tz),
        last_watch_result=watch.get("result"),
        must_act=must,
        other_alerts=others,
    )


# -- who gains -----------------------------------------------------------------------------


@dataclass(frozen=True)
class RegularView:
    entry: WhoGains  # his top teammates, best first, and his own sample
    hints: tuple[Hint, ...]  # the owner's, for him out

    @property
    def names(self) -> tuple[str, ...]:
        """His name, then each teammate's the map lists for him: what a search matches."""
        return (self.entry.player, *(x.name for x in self.entry.found.ordered()))


@dataclass(frozen=True)
class TeamGains:
    team: str
    regulars: tuple[RegularView, ...]  # most games missed first; none for a team without one
    hints: tuple[Hint, ...]  # the owner's, for an out player who is no regular here


@dataclass(frozen=True)
class OutCard:
    """A player out tonight, with his entry in the map; None when the map has none."""

    absence: Absence
    regular: RegularView | None


@dataclass(frozen=True)
class GainsView:
    """The who-gains page: the map by NBA team, with the owner's hints."""

    built: bool  # False: the map is not built yet, or could not be read
    unreadable: bool  # the map could not be read
    computed_at: datetime | None  # the latest build, local
    teams: tuple[TeamGains, ...]  # by team code
    unplaced: tuple[Hint, ...]  # hints the box scores don't place on a team yet
    hints_unreadable: bool  # the hints file could not be read
    out_tonight: tuple[OutCard, ...] = ()

    def team(self, raw: str | None) -> TeamGains | None:
        """The team ``?team=`` names; else the first out-tonight player's, else the first."""
        by = {t.team: t for t in self.teams}
        if raw in by:
            return by[raw]
        out = next((o.absence.team for o in self.out_tonight if o.absence.team in by), None)
        return by[out] if out else next(iter(by.values()), None)

    def search(self, q: str) -> tuple[tuple[str, RegularView], ...]:
        """Each regular, in every team, whose name or a listed teammate's holds ``q``."""
        key = normalize_name(q)
        if not key:
            return ()
        return tuple(
            (t.team, r)
            for t in self.teams
            for r in t.regulars
            if any(key in normalize_name(n) for n in r.names)
        )


def _missed_first(r: RegularView) -> tuple:
    e = r.entry
    return (-e.missed, -e.past_missed, normalize_name(e.player))


def who_gains(
    rows: Sequence[MapRow] | None,
    rosters: Mapping[str, Iterable[str]],
    hints: Sequence[Hint] | None,
    tz: ZoneInfo,
    absences: Sequence[Absence] = (),
) -> GainsView:
    """The map's ``rows`` (None: unreadable) by team, every team the ``rosters`` (each
    player's teams now) or a hint names, and the ``hints`` in force (None: unreadable), each
    under the regular it is for, else under its team, else unplaced. Each of the night's
    ``absences`` comes with his entry, matched by name and team."""
    owner = list(hints or ())
    teams: dict[str, list[RegularView]] = {t: [] for ts in rosters.values() for t in ts}
    for h in owner:
        if h.team is not None:
            teams.setdefault(h.team, [])
    placed: set[int] = set()
    for row in rows or ():
        e = row.entry
        mine = tuple(
            h
            for h in owner
            if h.team == e.team and normalize_name(h.out) == normalize_name(e.player)
        )
        placed.update(h.id for h in mine)
        teams.setdefault(e.team, []).append(RegularView(e, mine))
    latest = max((r.computed_at for r in rows or ()), default=None)
    entries = {
        (normalize_name(r.entry.player), team): r for team, regs in teams.items() for r in regs
    }
    return GainsView(
        built=bool(rows),
        unreadable=rows is None,
        computed_at=latest.astimezone(tz) if latest else None,
        teams=tuple(
            TeamGains(
                team,
                tuple(sorted(regs, key=_missed_first)),
                tuple(h for h in owner if h.team == team and h.id not in placed),
            )
            for team, regs in sorted(teams.items())
        ),
        unplaced=tuple(h for h in owner if h.team is None),
        hints_unreadable=hints is None,
        out_tonight=tuple(
            OutCard(a, entries.get((normalize_name(a.player), a.team))) for a in absences
        ),
    )
