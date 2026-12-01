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
    "Fills",
    "FormSnapshot",
    "Game",
    "ILSwap",
    "KeptChoices",
    "LeagueInfo",
    "Lineup",
    "Move",
    "Plan",
    "RosterRow",
    "ScoringKind",
    "TeamPage",
]

ScoringKind = Literal["h2h", "roto"]
ChoiceKind = Literal["overflow", "late_swap", "roto_margin"]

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
