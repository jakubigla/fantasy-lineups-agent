"""Shared data models."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from lineups_agent.paths import Account

__all__ = [
    "BENCH",
    "IL_SLOTS",
    "Account",
    "ChoiceKind",
    "ChoicePoint",
    "Event",
    "EventKind",
    "Fills",
    "FormSnapshot",
    "Game",
    "ILSwap",
    "KeptChoices",
    "LeagueInfo",
    "Lineup",
    "LinkedPost",
    "Move",
    "NbaBoxScore",
    "NbaGame",
    "NbaPlayerLine",
    "Plan",
    "RosterRow",
    "ScoringKind",
    "SocialPost",
    "TeamPage",
]

ScoringKind = Literal["h2h", "roto"]
ChoiceKind = Literal["overflow", "late_swap", "roto_margin"]
EventKind = Literal["starter_out", "returning", "lineup_change", "breakout"]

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


@dataclass(frozen=True)
class NbaBoxScore:
    game: NbaGame
    players: tuple[NbaPlayerLine, ...]


@dataclass(frozen=True)
class SocialPost:
    """A post read through ScrapeCreators: an X post or a Reddit post."""

    source: Literal["x", "reddit"]
    author: str  # X handle, or the subreddit as "r/<name>"
    post_id: str
    text: str  # X: the post; Reddit: title, blank line, body
    url: str
    posted_at: datetime  # UTC


@dataclass(frozen=True)
class Event:
    """Something on the NBA side that can make a free agent worth adding."""

    kind: EventKind
    player: str  # the NBA player the event is about
    person_id: int
    team: str  # tricode
    game_id: str
    reason: str  # one line for Claude and the summary
    # Who stands to gain: his backups for ``starter_out``, the player himself for the
    # other kinds. NBA names, best first.
    beneficiaries: tuple[str, ...]

    @property
    def key(self) -> str:
        """Stable across passes, so a later pass can tell it has seen this event."""
        return f"{self.kind}:{self.person_id}:{self.game_id}"


@dataclass(frozen=True)
class LinkedPost:
    """A post passed on as text, with the players it names."""

    post: SocialPost
    players: tuple[str, ...]
