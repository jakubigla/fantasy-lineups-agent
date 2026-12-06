"""Shared data models."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from lineups_agent.paths import Account

__all__ = [
    "BENCH",
    "IL_SLOTS",
    "Account",
    "AddAnswer",
    "AddForm",
    "AnalystTag",
    "Availability",
    "BbmLine",
    "BbmPage",
    "BbmProjections",
    "BbmRow",
    "BbmScope",
    "CategoryStanding",
    "Backup",
    "Beneficiaries",
    "Confidence",
    "DropOption",
    "FreeAgent",
    "Gain",
    "GainBasis",
    "PAST_WEIGHT",
    "ChoiceKind",
    "ChoicePoint",
    "Event",
    "EventKind",
    "Fills",
    "FormSnapshot",
    "Game",
    "ILSwap",
    "InjuryReport",
    "InjuryRow",
    "InjuryStatus",
    "KeptChoices",
    "LeagueInfo",
    "Lineup",
    "LinkedPost",
    "MayMiss",
    "MissSource",
    "MissSourceKind",
    "Move",
    "NbaBoxScore",
    "NbaGame",
    "NbaPlayerLine",
    "Plan",
    "RosterRow",
    "RotoStandings",
    "ScoringKind",
    "Source",
    "SourceKind",
    "SocialPost",
    "TeamPage",
    "TrendPlayer",
    "Verdict",
    "VerdictKind",
    "VerdictValue",
    "WebRead",
    "WebReadKind",
    "WhoGains",
]

ScoringKind = Literal["h2h", "roto"]
ChoiceKind = Literal["overflow", "late_swap", "roto_margin"]
EventKind = Literal[
    "starter_out",
    "rostered_out",
    "may_miss",
    "returning",
    "lineup_change",
    "breakout",
    "trending",
]
# What raised a ``may_miss`` (``engine.may_miss``): the NBA's injury report, or a post.
MissSourceKind = Literal["report", "post"]
Availability = Literal["FA", "W"]
# A player's status on the NBA's official injury report (``signals/nba_injuries``).
InjuryStatus = Literal["Out", "Doubtful", "Questionable", "Probable", "Available"]
VerdictKind = Literal["lineup", "add"]
VerdictValue = Literal["agree", "disagree"]
# Basketball Monster's two projection pages: one date ("day") and the rest of the season.
BbmScope = Literal["day", "ros"]

IL_SLOTS = frozenset({"IL", "IL+"})
BENCH = "BN"

Lineup = dict[str, str]  # yahoo_id -> slot


@dataclass(frozen=True)
class Game:
    tip: datetime  # timezone-aware, local time
    opponent: str


@dataclass(frozen=True)
class RosterRow:
    yahoo_id: str
    name: str
    nba_team: str
    slot: str
    allowed_slots: tuple[str, ...]
    status: str | None
    game: Game | None
    locked: bool
    rank_current: int | None
    rank_preseason: int | None
    rank_l14: int | None = None  # per-game rank over the last 14 days (Ranks view)


@dataclass(frozen=True)
class FormSnapshot:
    action: str
    hidden: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class TeamPage:
    league_id: str
    team_id: str
    date: date
    rows: tuple[RosterRow, ...]
    slot_counts: dict[str, int]
    form: FormSnapshot | None
    roster_illegal: bool
    # IL rows kept in IL on this date though a swap could free them: the runner's
    # choice (the plan, Claude's answer included, would sit the returning player on
    # BN, or Claude ranks him no higher than a returning player the hold swaps in,
    # with a plan no worse), never the parser's. A held row never leaves, so its out
    # player may pair with another IL row instead, a swap checked like any other:
    # validate, the form and the baseline read it with the plan. A row may be held
    # while out or with no game (``_preferred`` holds with a swap every unswapped IL
    # row Claude ranks no higher), one ``find_swaps`` never pairs on a legal page.
    held_il: frozenset[str] = frozenset()


@dataclass(frozen=True)
class LeagueInfo:
    league_id: str
    team_id: str
    name: str
    account: Account
    scoring: ScoringKind
    deadline: Literal["today", "tomorrow", "weekly"]
    slot_counts: dict[str, int]
    season_start: date | None
    season_end: date | None
    week: int | None
    max_games_played: int | None = None  # roto "Max Games Played" per slot; None in H2H
    num_teams: int | None = None  # settings "Max Teams"; sizes the roto rank floor


@dataclass(frozen=True)
class Move:
    yahoo_id: str
    name: str
    from_slot: str
    to_slot: str


@dataclass(frozen=True)
class ILSwap:
    """An out player takes ``slot`` (IL or IL+) from the player leaving it."""

    out_id: str
    il_id: str
    slot: str


@dataclass(frozen=True)
class KeptChoices:
    """Lineup changes the user made on Yahoo that the agent must not undo."""

    benched: frozenset[str]  # yahoo ids the user benched though they can play
    started: frozenset[str]  # yahoo ids the user started over the agent's bench


@dataclass(frozen=True)
class Fills:
    """The agent's own changes to the user's lineup, as last saved for a date."""

    started: frozenset[str]  # yahoo ids it moved into an active slot
    benched: frozenset[str]  # yahoo ids of the user's starters it moved to BN


@dataclass(frozen=True)
class ChoicePoint:
    """A decision the rules leave open (Claude decides, else the fallback)."""

    kind: ChoiceKind
    league_id: str
    candidates: tuple[str, ...]  # yahoo ids, best fallback priority first
    open_slots: int  # active places the candidates compete for
    slot_types: tuple[str, ...] = ()  # roto_margin: the slot types ahead of pace


@dataclass(frozen=True)
class Plan:
    league_id: str
    lineup: Lineup
    choice: ChoicePoint | None
    kept: KeptChoices
    notes_applied: tuple[str, ...]  # note ids (as str) that changed the lineup
    # roto: "pace_unknown", "pace_relaxed", "floor_relaxed", "floor_sat:<id>:<floor>",
    # "pace_behind:<slot>:<played>:<expected>:<limit>"
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class NbaGame:
    """One game on the NBA.com live scoreboard or atop a box score."""

    game_id: str
    status: int  # 1 scheduled, 2 in progress, 3 final
    status_text: str
    period: int
    clock: str  # ISO 8601 duration left in the period ("PT05M12.00S"), "" when not running
    tip: datetime  # UTC
    home: str  # team tricode
    away: str


@dataclass(frozen=True)
class NbaPlayerLine:
    """One player's row in an NBA.com live box score."""

    person_id: int
    name: str
    team: str  # tricode
    starter: bool
    position: str | None  # NBA.com gives it for starters only
    status: str  # "ACTIVE" or "INACTIVE"
    not_playing_reason: str | None  # "INACTIVE_INJURY", "DNP_COACH", ...
    not_playing_description: str | None  # "Right MCL Sprain"
    on_court: bool
    played: bool
    minutes: float
    points: int
    rebounds: int
    assists: int
    steals: int
    blocks: int
    threes: int
    turnovers: int
    fouls: int  # personal; 6 fouls him out
    technicals: int  # 2 eject him
    fgm: int
    fga: int
    ftm: int
    fta: int


@dataclass(frozen=True)
class NbaBoxScore:
    game: NbaGame
    players: tuple[NbaPlayerLine, ...]
    # Each team's points by period, the 1st first, overtimes after the 4th (a period still
    # to play is 0): their sum is its score. () when not given, as in the history store,
    # whose layout leaves them out.
    home_periods: tuple[int, ...] = ()
    away_periods: tuple[int, ...] = ()


@dataclass(frozen=True)
class SocialPost:
    """A post from any post source (``signals/posts.py``)."""

    source: str  # "x", "bluesky" or "reddit"
    # The X or Bluesky handle; "r/<subreddit>" for Reddit, whose posters are not kept.
    author: str
    post_id: str
    text: str  # Reddit: title, blank line, body
    url: str
    posted_at: datetime  # UTC


@dataclass(frozen=True)
class InjuryRow:
    """One player on the NBA's official injury report, for one game."""

    player: str  # "First Last", as the report names him ("Last, First" there)
    team: str  # NBA.com's tricode
    game_date: date  # the game's date, Eastern time
    status: InjuryStatus
    reason: str  # "Injury/Illness - Left Ankle Sprain", "G League - Two-Way"


@dataclass(frozen=True)
class InjuryReport:
    """The NBA's official injury report as published at ``published`` (its own time,
    Eastern), read from ``url``."""

    published: datetime  # aware, America/New_York
    url: str
    rows: tuple[InjuryRow, ...]

    @property
    def players(self) -> int:
        """The players it lists, each once however many of his games it names."""
        return len({(r.player, r.team) for r in self.rows})


@dataclass(frozen=True)
class Event:
    """Something on the NBA side that can make a free agent worth adding; ``trending``:
    Yahoo-wide add activity (``engine.trends``), where ``person_id`` is the Yahoo player id,
    ``team`` Yahoo's tricode and ``game_id`` empty; ``rostered_out``: a regular on the owner's
    roto roster whom Yahoo shows out (``engine.events.rostered_out``), where ``game_id`` is the
    fantasy date, so it is one event a night; ``may_miss``: a regular who may miss his team's
    next games (``engine.may_miss``), where ``game_id`` is the date it was first raised (UTC),
    so it is one event for as long as it stands."""

    kind: EventKind
    player: str  # the NBA player the event is about
    person_id: int
    team: str  # tricode
    game_id: str
    reason: str  # one line for Claude and the summary
    # Who stands to gain: his backups for ``starter_out``, ``rostered_out`` and ``may_miss``,
    # the player himself for the other kinds. NBA names, best first, the owner's hints last.
    beneficiaries: tuple[str, ...]
    # ``starter_out``, ``rostered_out`` and ``may_miss``: how the backups were found, with
    # what they did when he was out.
    gains: "Beneficiaries | None" = None
    # Of ``beneficiaries``, those the owner's hints name (``engine.hints``): never cut.
    hinted: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """Stable across passes, so a later pass can tell it has seen this event."""
        return f"{self.kind}:{self.person_id}:{self.game_id}"


@dataclass(frozen=True)
class MissSource:
    """What raised a ``may_miss``: the NBA's injury report (``ref`` its URL, ``text`` his
    status and reason there) or a post (``ref`` its id, ``text`` its text, ``author`` its
    handle)."""

    kind: MissSourceKind
    at: datetime  # aware: when the report was published, or the post posted
    ref: str
    text: str
    author: str = ""


@dataclass(frozen=True)
class MayMiss:
    """A regular of the who-gains map who may miss his team's next games
    (``engine.may_miss``), as it stands across nights."""

    person_id: int
    player: str
    team: str  # NBA.com's tricode, his team in the map
    since: datetime  # aware: the time of the first source that raised it
    source: MissSource  # the latest source that raised it
    listed: bool  # a report has listed him Out or Doubtful since it was raised
    missed: tuple[str, ...]  # the game ids of his team's final games he has missed since
    # When a report ended it (its publication time); None while it stands. Kept ``DAYS``, so a
    # source no later than that report (a post the night still holds) raises it no more.
    ended: datetime | None = None


@dataclass(frozen=True)
class LinkedPost:
    """A post passed on as text, with the players it names."""

    post: SocialPost
    players: tuple[str, ...]


@dataclass(frozen=True)
class FreeAgent:
    """One row of a league's available-players list (``/nba/{L}/players?status=A``)."""

    yahoo_id: str
    name: str
    nba_team: str
    positions: tuple[str, ...]
    status: str | None  # "O", "GTD", "INJ", "NA", ...; None when healthy
    availability: Availability  # "FA": added at once; "W": on waivers, a claim only
    waiver_date: date | None  # W only: the day he clears waivers
    news: bool  # Yahoo's "New Player Note" icon
    percent_rostered: int | None  # None when the view has no "% Ros" column
    percent_rostered_change: int | None  # Research view only; 0 for Yahoo's "(–)"
    rank_season: int | None  # per-game season rank (Ranks view only)
    rank_l14: int | None  # per-game last-14-days rank (Ranks view only)


@dataclass(frozen=True)
class TrendPlayer:
    """One row of Yahoo's transaction trends (``/nba/buzzindex``): Yahoo-wide, today."""

    yahoo_id: str
    name: str
    nba_team: str
    positions: tuple[str, ...]
    status: str | None
    percent_rostered: int
    adds: int
    drops: int


@dataclass(frozen=True)
class DropOption:
    """A player of the add page's drop list."""

    yahoo_id: str
    name: str
    nba_team: str
    positions: tuple[str, ...]
    status: str | None
    droppable: bool  # the row has an enabled ``dpid`` checkbox


@dataclass(frozen=True)
class AddForm:
    """The add/drop confirmation page (``GET /nba/{L}/addplayer?apid={id}``)."""

    action: str  # "/nba/{L}/{T}/addplayer"
    method: str  # "post"
    hidden: tuple[tuple[str, str], ...]  # stage, crumb, stat1, stat2, apid, in page order
    add_id: str  # the "apid" field: the player to add
    add_name: str
    drop_field: str  # the checkbox name that carries the drop's id ("dpid")
    drop_options: tuple[DropOption, ...]
    # The page's heading inside the form: "Add Free Agent" for an instant add. A waiver
    # claim's page says something else; the agent never claims (ADR 0002).
    heading: str


Confidence = Literal["low", "medium", "high"]
# A post handed to Claude in the packet, a web page, an outside party's projection, or what
# says a player is out for an absence's window (the injury report or a post, #148).
SourceKind = Literal["post", "web", "projection", "absence"]
WebReadKind = Literal["search", "fetch"]


@dataclass(frozen=True)
class Source:
    """One source Claude cites for an add decision."""

    kind: SourceKind
    # post: its URL as the packet gave it; web: the page's URL; projection: the packet's
    # player id and scope for it; absence: the ref of a window in the packet.
    ref: str
    says: str  # one short line: what the source says
    # Set by ``engine.validate.check_sources`` against the packet and the call's own tool
    # log; never Claude's to set.
    verified: bool = False


@dataclass(frozen=True)
class WebRead:
    """One page the add call saw: a URL a search returned, or a page it fetched."""

    kind: WebReadKind
    url: str
    title: str = ""  # a search result's title; empty for a fetch


@dataclass(frozen=True)
class AddAnswer:
    """Claude's add decision for one roto league; rules validate it before anything else."""

    league_id: str
    add_id: str | None  # None: add nobody
    drop_id: str | None  # None: no drop, which needs an open roster spot
    horizon_days: int  # how long the value should last
    confidence: Confidence
    reason: str
    sources: tuple[Source, ...] = ()  # as Claude cited them; none in answers kept before
    drop_reason: str | None = None  # why that player goes; None with no drop
    web: tuple[WebRead, ...] = ()  # the call's tool log: what its searches and fetches saw


# "learned": from the games the out players missed (all of them together when several are
# out); "summed": each out player's split added up; "position": no usable split, so backups
# by position and minutes.
GainBasis = Literal["learned", "summed", "position"]
PAST_WEIGHT = 0.5  # last season's games, against this season's


@dataclass(frozen=True)
class Gain:
    """What one teammate did in the games the out players missed, against the games they
    played: per-game deltas, recency-weighted, and the samples behind them."""

    person_id: int
    name: str
    games_without: int
    games_with: int
    confidence: Confidence
    minutes: float
    usage: float | None  # (FGA + 0.44 FTA + TOV) per minute; None with no minutes in a set
    points: float
    rebounds: float
    assists: float
    steals: float
    blocks: float
    threes: float
    turnovers: float
    fg_pct: float | None  # of the share made: 0.05 is 5 points; None with no attempt in a set
    ft_pct: float | None
    # Last season's games for the same team, at half weight (``games_without`` and
    # ``games_with`` are then this season's alone); 0 when only this season counted.
    past_without: int = 0
    past_with: int = 0
    # Shots attempted, per-game deltas like the categories above: the value counts FG% and
    # FT% by this volume, at his own make rate this season (``engine.impact.fantasy_value``).
    fga: float = 0.0
    fta: float = 0.0
    # The 9-cat value of the deltas (each category over its spread across the league's
    # regulars), and that value shrunk by the sample (``engine.impact``), which ranks the
    # gains. None when ranked by minutes (``engine.impact.beneficiaries`` without spreads).
    value: float | None = None
    shrunk: float | None = None

    def sample(self) -> float:
        """The games behind it: the smaller side this season, plus last season's at half
        weight. What its confidence and the value's shrink count."""
        this = min(self.games_without, self.games_with)
        return this + PAST_WEIGHT * min(self.past_without, self.past_with)


@dataclass(frozen=True)
class Backup:
    """A teammate on the team now at the out player's position with no learned gain, off the
    bench (under a regular's minutes this season, and lately, in games the out player played, no
    more than a start and under 25 minutes a game): no games without him yet, or not enough on
    each side of him to learn from. Ranked by his minutes this season."""

    person_id: int
    name: str
    # The position NBA.com lists most often over his starts in either season ("PG", "C", ...);
    # None with no start, which ranks him after every one whose position matches.
    position: str | None
    minutes: float  # per game played for the team this season
    games_without: int  # games the out player missed that he was there for, this season
    past_without: int  # and last season, for this team


@dataclass(frozen=True)
class Beneficiaries:
    """Who gains when ``out`` are out, and how that was found."""

    # By NBA name: the out players the split is over, or for "position" all those asked about.
    out: tuple[str, ...]
    basis: GainBasis
    gains: tuple[Gain, ...]  # best first; empty for "position"
    note: str  # one line: the games it was learned from, or why it fell back
    # The map's teammates at his position with no learned gain, after the learned ones.
    backups: tuple[Backup, ...] = ()
    # The backups at his position come before the learned gains: the map's choice when every
    # learned gain listed is of low confidence. One of no known position stays after them.
    backups_first: bool = False

    def ordered(self) -> tuple[Gain | Backup, ...]:
        """Every teammate listed, best first: the learned gains, then the position backups;
        with ``backups_first``, those of a known position first."""
        first = tuple(b for b in self.backups if self.backups_first and b.position)
        after = tuple(b for b in self.backups if b not in first)
        return first + self.gains + after

    def line(self, teammate: Gain | Backup) -> str:
        """One teammate's line, for Claude, the summary and the cockpit."""
        joined = " and ".join(self.out)
        if isinstance(teammate, Backup):
            return _backup_line(teammate, joined)
        without = f"{joined}, each one's added up" if self.basis == "summed" else joined
        return _gain_line(teammate, without)

    def lines(self) -> tuple[str, ...]:
        """One line per teammate, in ``ordered``'s order."""
        return tuple(self.line(x) for x in self.ordered())


@dataclass(frozen=True)
class WhoGains:
    """One regular's entry in the who-gains map: the teammates who gained most when he was
    out, this season and last (``engine.impact.standing_map``)."""

    person_id: int
    player: str
    team: str  # his team now
    found: Beneficiaries  # his top teammates, best first; basis "position" with no sample
    missed: int  # his games this season: missed and played, as the split counts them
    played: int
    past_missed: int  # last season's, for this team
    past_played: int
    confidence: Confidence  # from the seasons that counted, last season's games at half
    # The position NBA.com lists most often over his starts in either season; None with none.
    position: str | None = None


def _signed(value: float | None, unit: str, digits: int = 1) -> str | None:
    return None if value is None else f"{value:+.{digits}f} {unit}"


def _gain_line(g: Gain, without: str) -> str:
    parts = [
        _signed(g.minutes, "min"),
        _signed(g.points, "pts"),
        _signed(g.rebounds, "reb"),
        _signed(g.assists, "ast"),
        _signed(g.threes, "3pm"),
        _signed(g.steals, "stl"),
        _signed(g.blocks, "blk"),
        _signed(g.turnovers, "to"),
        _signed(None if g.fg_pct is None else g.fg_pct * 100, "fg%"),
        _signed(None if g.ft_pct is None else g.ft_pct * 100, "ft%"),
        _signed(g.usage, "usage/min", 2),
    ]
    stats = ", ".join(p for p in parts if p is not None)
    head = g.name
    if g.value is not None and g.shrunk is not None:
        sample = g.sample()
        head = (
            f"{g.name} (learned): value {g.shrunk:+.2f} (9-cat {g.value:+.2f}, shooting by "
            f"volume, shrunk for {sample:g} {'game' if sample == 1 else 'games'})"
        )
    if not (g.past_without or g.past_with):
        return (
            f"{head}: {stats} per game over {g.games_without} games without {without} "
            f"(vs {g.games_with} with), {g.confidence} confidence"
        )
    seasons = [f"{g.past_without} (vs {g.past_with} with) last season, at half weight"]
    if g.games_without or g.games_with:
        seasons.insert(0, f"{g.games_without} (vs {g.games_with} with) this season")
    return (
        f"{head}: {stats} per game over games without {without}: {' and '.join(seasons)}, "
        f"{g.confidence} confidence"
    )


def _backup_line(b: Backup, without: str) -> str:
    position = b.position or "no start in either season"
    if not (b.games_without or b.past_without):
        games = f"no games without {without} yet"
    else:
        games = (
            f"no split to learn from: {b.games_without} games without {without} this season, "
            f"{b.past_without} last season"
        )
    return f"{b.name} (position, {position}): {b.minutes:.1f} min per game this season, {games}"


@dataclass(frozen=True)
class Verdict:
    """The owner's judgment of one decision in the cockpit. ``key`` is the decision's
    identity (``dashboard.model``'s ``lineup_key``, ``add_key``): a changed plan is a new key."""

    key: str
    kind: VerdictKind
    account: Account
    league: str
    fdate: date
    verdict: VerdictValue
    note: str
    at: datetime


@dataclass(frozen=True)
class AnalystTag:
    """A Basketball Monster analyst's badge on a player: ``Josh`` / ``Buy Low`` and the
    tooltip note that explains it, which ends with its age (``(23.6h)``, ``(2.1d)``)."""

    analyst: str
    # Must Add, Maybe Add, Droppable, Watch, Stream, Buy Low, Sell High, Hold, some with a
    # league size ("Droppable 12 teams"); None for a badge that is only a note.
    tag: str | None
    note: str | None = None


@dataclass(frozen=True)
class BbmLine:
    """A projected stat line: that day's numbers on the daily page, per game on the
    rest-of-season page. Percentages as fractions (0.513)."""

    pts: float
    tpm: float
    reb: float
    ast: float
    stl: float
    blk: float
    to: float
    fg_pct: float
    fga: float
    ft_pct: float
    fta: float


@dataclass(frozen=True)
class BbmRow:
    """One player on a Basketball Monster projections page."""

    name: str
    nba_team: str  # canonical tricode (``PHO`` read as ``PHX``)
    bbm_id: str
    positions: tuple[str, ...]
    value: float | None  # BBM's value in the selected league's view; None when blank
    rank: int | None  # BBM's ``Rank`` column; None where the page has none
    # The ``g`` column: 1 or 0 for a game that day (daily), games remaining (rest of season).
    games: float
    line: BbmLine
    minutes: float | None = None  # projected minutes per game (``m/g``), where shown
    # The ``Inj`` label (``Q``, ``OUT``, ``INJ``, ...) without its games-missed suffix.
    status: str | None = None
    tags: tuple[AnalystTag, ...] = ()


@dataclass(frozen=True)
class BbmPage:
    rows: tuple[BbmRow, ...]
    game_date: date | None  # the daily page's date; None on the rest-of-season page
    filter_value: str  # the selected row filter (``PlayerFilterControl``)
    league_value: str | None  # the selected league (``pageTitleRowLeague``)
    league_options: dict[str, str]  # option value -> visible text


@dataclass(frozen=True)
class BbmProjections:
    """What a watch pass read of Basketball Monster for the add decision: every player on
    the daily page of the fantasy date (``today``) and on the rest-of-season page
    (``ros``), in the owner's BBM league, each with when it was read. A page not read has
    no rows and no time."""

    today: tuple[BbmRow, ...] = ()
    today_at: datetime | None = None
    ros: tuple[BbmRow, ...] = ()
    ros_at: datetime | None = None


@dataclass(frozen=True)
class CategoryStanding:
    """The owner's team in one roto category of a league's standings (#134)."""

    category: str  # as the standings name it: "FG%", "3PTM", "TO", ...
    value: float  # the team's total (a percentage as a fraction, .463)
    points: float  # its roto points in the category (a tie shares them: 5.5)
    rank: int  # 1 + the teams with more points in it
    # How far the team is from the next team up (more points) and the next team down, in
    # the category's own unit and as the page shows it; None when there is none.
    gap_above: float | None
    gap_below: float | None


@dataclass(frozen=True)
class RotoStandings:
    """A roto league's category standings for the owner's team (``parse_standings``), as
    an add call sees them: no team's name, only the numbers."""

    league_id: str
    team_id: str
    teams: int
    rank: int  # overall, as the page ranks it (a tie shares it)
    points: float  # total roto points
    categories: tuple[CategoryStanding, ...]
