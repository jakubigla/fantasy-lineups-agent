"""The window an absence's add is judged over (#87, slice C). Pure.

An absence (``events.MISSES``) has a window when a ``may_miss`` stands for him (its source is
the window's: the injury report or the post), or, for a ``starter_out``, when the NBA's injury
report lists him ``Out`` or ``Doubtful`` for one of the window's games (the report is its
source). A ``rostered_out`` (Yahoo's status) has none of its own. The window is his team's next
``n`` games that tip after the pass (``[adds] absence_games``), cut before the first game date
on or after its first game the report lists him ``Available`` or ``Probable`` for: the report
names his return. Game dates are Eastern, as the report's are. A candidate's games in it
(``his_games``) are those the report does not list him ``Out`` or ``Doubtful`` for.

A window is ``listed`` when the NBA's injury report lists him ``Out`` or ``Doubtful``: its
source is the report, a report has listed him since his ``may_miss`` was raised
(``MayMiss.listed``), or the report the pass read lists him so for one of its games. One raised
only by a post is not: an add over it needs a second source that says he is out (#148, the
owner's rule; ``validate.validate_add``).

``slot_paces`` gives the league's games-played pace per slot type against its Max Games Played
(the team page's Maximum Games box), as the roto planner reads it (``roto.slot_pace``); a slot
type over pace counts a candidate's games there at none (``counted``).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from lineups_agent.engine.events import MISSES
from lineups_agent.engine.roto import season_fraction, slot_pace
from lineups_agent.models import (
    Event,
    InjuryReport,
    InjuryRow,
    LeagueInfo,
    MayMiss,
    MissSource,
    NbaGame,
)
from lineups_agent.names import normalize_name

__all__ = [
    "CandidateWindow",
    "SlotPace",
    "Window",
    "WindowGame",
    "counted",
    "fills",
    "his_games",
    "next_games",
    "slot_paces",
    "windows",
]

EASTERN = ZoneInfo("America/New_York")
MISSES_GAME = frozenset({"Out", "Doubtful"})  # the report's statuses: he misses that game
RETURNS = frozenset({"Available", "Probable"})  # and those that name his return
# Slot types a position fills besides its own.
_FILLS = {"G": frozenset({"PG", "SG"}), "F": frozenset({"SF", "PF"})}
_ANY = frozenset({"Util", "UTIL"})


@dataclass(frozen=True)
class WindowGame:
    game_id: str
    day: date  # Eastern, as the injury report dates games
    opponent: str
    home: bool


@dataclass(frozen=True)
class Window:
    """The games an absence's add is judged over."""

    event: str  # the absence's ``Event.key``: the ref an add cites (source kind ``absence``)
    out: str  # the player out
    team: str  # NBA.com's tricode
    games: tuple[WindowGame, ...]  # his team's next games, by tip
    source: MissSource  # what says he is out: the report or the post
    returns: date | None = None  # the game date the report lists him back for, if any
    listed: bool = False  # the injury report lists him Out or Doubtful, not only a post


@dataclass(frozen=True)
class CandidateWindow:
    """One window a candidate gains in, with his own games in it."""

    window: Window
    games: tuple[WindowGame, ...]


@dataclass(frozen=True)
class SlotPace:
    """One slot type's games played against its Max Games Played."""

    slot: str
    played: int
    limit: int
    expected: int  # by the season's share elapsed
    over: bool  # ahead of pace (``roto.slot_pace``): games there count at none


def _day(g: NbaGame) -> date:
    return g.tip.astimezone(EASTERN).date()


def _team_games(schedule: Iterable[NbaGame], team: str, after: datetime, n: int) -> list[NbaGame]:
    games = sorted(
        (g for g in schedule if team in (g.home, g.away) and g.tip > after),
        key=lambda g: (g.tip, g.game_id),
    )
    return games[:n]


def next_games(schedule: Iterable[NbaGame], after: datetime, n: int) -> tuple[NbaGame, ...]:
    """Each team's next ``n`` games of ``schedule`` that tip after ``after``, each once, by
    tip: all a pass needs of the schedule for its windows."""
    games = tuple(schedule)
    teams = {t for g in games for t in (g.home, g.away)}
    kept = {g.game_id: g for t in teams for g in _team_games(games, t, after, n)}
    return tuple(sorted(kept.values(), key=lambda g: (g.tip, g.game_id)))


def _rows(report: InjuryReport | None, name: str, team: str) -> list[InjuryRow]:
    if report is None:
        return []
    key = normalize_name(name)
    return [r for r in report.rows if r.team == team and normalize_name(r.player) == key]


def _game(g: NbaGame, team: str) -> WindowGame:
    home = g.home == team
    return WindowGame(g.game_id, _day(g), g.away if home else g.home, home)


def windows(
    events: Iterable[Event],
    *,
    standing: Sequence[MayMiss],
    report: InjuryReport | None,
    schedule: Iterable[NbaGame],
    now: datetime,
    n: int,
) -> dict[str, Window]:
    """The window of each absence among ``events`` that has one, by its event's key:
    ``standing`` the ``may_miss``es standing, ``report`` the injury report the pass read
    (None: none), ``schedule`` the games to come."""
    games_of = tuple(schedule)
    behind = {(m.person_id, m.team): m for m in standing}
    found: dict[str, Window] = {}
    for e in events:
        if e.kind not in MISSES:
            continue
        games = _team_games(games_of, e.team, now, n)
        days = [_day(g) for g in games]
        rows = _rows(report, e.player, e.team)
        miss = behind.get((e.person_id, e.team))
        listed = next((r for r in rows if r.status in MISSES_GAME and r.game_date in days), None)
        if miss is not None:
            source = miss.source
            on_report = miss.listed or source.kind == "report" or listed is not None
        elif e.kind == "starter_out" and listed is not None and report is not None:
            text = f"{listed.status}: {listed.reason}"
            source = MissSource("report", report.published, report.url, text)
            on_report = True
        else:
            continue
        back = min(
            (r.game_date for r in rows if r.status in RETURNS and days and r.game_date >= days[0]),
            default=None,
        )
        kept = tuple(
            _game(g, e.team) for g, d in zip(games, days, strict=True) if not back or d < back
        )
        found[e.key] = Window(e.key, e.player, e.team, kept, source, back, on_report)
    return found


def his_games(window: Window, name: str, report: InjuryReport | None) -> tuple[WindowGame, ...]:
    """The games of ``window`` the candidate ``name`` (of its team) may play: those the
    report does not list him ``Out`` or ``Doubtful`` for."""
    out = {r.game_date for r in _rows(report, name, window.team) if r.status in MISSES_GAME}
    return tuple(g for g in window.games if g.day not in out)


def slot_paces(
    gp: Mapping[str, tuple[int, int]], league: LeagueInfo, today: date, tolerance: float
) -> tuple[SlotPace, ...]:
    """Each slot type of ``gp`` (slot type -> (games played, max), the Maximum Games box)
    against the pace on ``today``; none when the pace can't be computed (no box, or the
    season's dates unknown)."""
    if not gp or league.season_start is None or league.season_end is None:
        return ()
    fraction = season_fraction(today, league.season_start, league.season_end)
    ahead = slot_pace(gp, fraction, tolerance)
    return tuple(
        SlotPace(slot, played, limit, round(fraction * limit), ahead[slot])
        for slot, (played, limit) in gp.items()
    )


def fills(positions: Iterable[str], slot: str) -> bool:
    """Whether a player of ``positions`` can fill a ``slot``-type slot."""
    mine = set(positions)
    return slot in _ANY or slot in mine or bool(mine & _FILLS.get(slot, frozenset()))


def counted(games: int, paces: Sequence[SlotPace], positions: Iterable[str]) -> int | None:
    """His ``games`` that count: all of them while a slot type he fills is within pace, none
    when every one is over; None when the pace is not known."""
    mine = [p for p in paces if fills(positions, p.slot)]
    if not mine:
        return None
    return games if any(not p.over for p in mine) else 0
