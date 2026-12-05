"""Who an overnight roto add may bring in and who it may drop (ADR 0002). Pure.

``candidates`` turns events into free agents: for each event, the players who stand to gain
(``Event.beneficiaries``: his backups, learned from the box scores, from the who-gains map or
by position as ``Event.gains`` says, and the owner's hints, for an absence; the player
himself for the other kinds) who are on that league's free-agent page as ``FA``, on the
event's team, and not out. A ``W`` player is a waiver claim, which the agent never makes.
Names are matched after ``normalize_name``; a name that matches two free agents matches
neither.

``screen`` also applies the league-size cut: for each learned backup of an absence, his
estimated rank while the player is out (``estimated_rank``: his line this season plus the
gain, valued the standard 9-cat way). A league's pool is its teams times its roster spots
outside IL (``league_pool``); a learned backup ranked outside it is no candidate for that
absence, and ``Screened.cut`` says why. A backup with no estimate (no season line, or by
position) stays, labelled unestimated; the owner's hints are never cut.

``droppable_rows`` finds the league's droppable list on the roster, weakest first.
"""

import statistics
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.events import ABSENCES
from lineups_agent.engine.roto import form_rank
from lineups_agent.models import (
    IL_SLOTS,
    Event,
    FreeAgent,
    Gain,
    LeagueInfo,
    NbaBoxScore,
    NbaPlayerLine,
    RosterRow,
    TeamPage,
)
from lineups_agent.names import normalize_name

__all__ = [
    "Candidate",
    "Cut",
    "Estimate",
    "Screened",
    "SeasonLine",
    "candidates",
    "droppable_rows",
    "estimated_rank",
    "has_open_spot",
    "league_pool",
    "screen",
    "season_lines",
]

FINAL = 3
EstimateBasis = Literal["learned", "hint", "unestimated"]


@dataclass(frozen=True)
class Estimate:
    """A backup's estimated rank in one league while the player an absence is about is out."""

    event: str  # ``Event.key``
    out: str  # the player out
    basis: EstimateBasis  # "hint": the owner's, never cut, whatever its rank
    rank: int | None  # None: no estimate
    pool: int | None  # the league's rostered pool; None when its size is not known
    why: str = ""  # with no estimate: why not


@dataclass(frozen=True)
class Candidate:
    """A free agent who stands to gain from one or more events."""

    agent: FreeAgent
    events: tuple[Event, ...]  # in the order given, each once
    tonight: NbaPlayerLine | None  # his line in tonight's box score, when he is in one
    estimates: tuple[Estimate, ...] = ()  # one per absence among ``events``, when screened


@dataclass(frozen=True)
class Cut:
    """A learned backup left out of one league for one absence: ranked outside its pool."""

    agent: FreeAgent
    event: Event
    rank: int
    pool: int

    def line(self) -> str:
        return (
            f"{self.agent.name} left out for {self.event.player} out: estimated rank "
            f"{self.rank} while he is out, outside this league's pool of {self.pool}"
        )


@dataclass(frozen=True)
class Screened:
    candidates: tuple[Candidate, ...]
    cut: tuple[Cut, ...]


# --- the rank estimate -----------------------------------------------------------------------

_COUNTING = ("points", "rebounds", "assists", "steals", "blocks", "threes", "turnovers")


@dataclass(frozen=True)
class SeasonLine:
    """A player's per-game line this season, over his games played."""

    games: int
    points: float
    rebounds: float
    assists: float
    steals: float
    blocks: float
    threes: float
    turnovers: float
    fgm: float
    fga: float
    ftm: float
    fta: float


def season_lines(games: Sequence[NbaBoxScore], min_games: int) -> dict[int, SeasonLine]:
    """Each player's per-game line over the final ``games`` (each once) he played, by NBA
    person id, for those with ``min_games`` played or more: the players ranks are counted
    among."""
    seen: set[str] = set()
    rows: dict[int, list[NbaPlayerLine]] = {}
    for box in games:
        if box.game.status != FINAL or box.game.game_id in seen:
            continue
        seen.add(box.game.game_id)
        for p in box.players:
            if p.played:
                rows.setdefault(p.person_id, []).append(p)
    lines = {}
    for pid, played in rows.items():
        n = len(played)
        if n < min_games:
            continue

        def mean(name: str, played: list[NbaPlayerLine] = played, n: int = n) -> float:
            return sum(getattr(p, name) for p in played) / n

        lines[pid] = SeasonLine(
            n, *(mean(c) for c in _COUNTING), *(mean(c) for c in ("fgm", "fga", "ftm", "fta"))
        )
    return lines


def _pct(made: float, tried: float, delta: float | None) -> float:
    """His share made plus ``delta``, kept within 0 and 1; 0 with no attempt."""
    if tried == 0:
        return 0.0
    return min(1.0, max(0.0, made / tried + (delta or 0.0)))


def _with_gain(line: SeasonLine, gain: Gain) -> SeasonLine:
    """``line`` plus the per-game deltas of ``gain`` (none below 0), his shooting at his own
    percentages plus the gain's, on his own attempts."""
    counting = {c: max(0.0, getattr(line, c) + getattr(gain, c)) for c in _COUNTING}
    return SeasonLine(
        line.games,
        **counting,
        fgm=_pct(line.fgm, line.fga, gain.fg_pct) * line.fga,
        fga=line.fga,
        ftm=_pct(line.ftm, line.fta, gain.ft_pct) * line.fta,
        fta=line.fta,
    )


def _z(values: Mapping[int, float]) -> dict[int, float]:
    """Each value's z-score over all of them (the population's deviation); 0 when they are
    all the same."""
    mean = statistics.fmean(values.values())
    sd = statistics.pstdev(values.values(), mean)
    return {k: 0.0 if sd == 0 else (v - mean) / sd for k, v in values.items()}


def _impact(lines: Mapping[int, SeasonLine], made: str, tried: str) -> dict[int, float]:
    """A percentage's weight on a team: shots made above the league's share on his attempts,
    (his share - the league's) x attempts."""
    total = sum(getattr(x, tried) for x in lines.values())
    league = sum(getattr(x, made) for x in lines.values()) / total if total else 0.0
    return {k: getattr(x, made) - league * getattr(x, tried) for k, x in lines.items()}


def _values(lines: Mapping[int, SeasonLine]) -> dict[int, float]:
    """Each player's 9-cat value: the sum of his z-scores, turnovers counted against."""
    total = dict.fromkeys(lines, 0.0)
    columns: list[tuple[dict[int, float], float]] = [
        ({k: getattr(x, c) for k, x in lines.items()}, -1.0 if c == "turnovers" else 1.0)
        for c in _COUNTING
    ]
    columns += [(_impact(lines, "fgm", "fga"), 1.0), (_impact(lines, "ftm", "fta"), 1.0)]
    for column, sign in columns:
        for k, z in _z(column).items():
            total[k] += sign * z
    return total


def estimated_rank(lines: Mapping[int, SeasonLine], person_id: int, gain: Gain) -> int | None:
    """His 9-cat rank among ``lines`` (``season_lines``) with his own line plus ``gain``:
    1 + the players valued above him. None when he has no line there."""
    mine = lines.get(person_id)
    if mine is None:
        return None
    values = _values({**lines, person_id: _with_gain(mine, gain)})
    me = values[person_id]
    return 1 + sum(1 for v in values.values() if v > me)


def league_pool(league: LeagueInfo) -> int | None:
    """The players a league rosters: its teams x its roster spots outside IL; None when its
    size is not known."""
    if league.num_teams is None:
        return None
    return league.num_teams * sum(n for s, n in league.slot_counts.items() if s not in IL_SLOTS)


def _estimate(
    event: Event, name: str, lines: Mapping[int, SeasonLine], pool: int | None
) -> Estimate:
    key = normalize_name(name)
    gains = event.gains.gains if event.gains is not None else ()
    gain = next((g for g in gains if normalize_name(g.name) == key), None)
    hint = key in {normalize_name(h) for h in event.hinted}
    rank = None if gain is None else estimated_rank(lines, gain.person_id, gain)
    if hint:
        return Estimate(event.key, event.player, "hint", rank, pool)
    if gain is None:
        return Estimate(event.key, event.player, "unestimated", None, pool, "by position")
    if rank is None:
        why = "no line of his this season to rank"
        return Estimate(event.key, event.player, "unestimated", None, pool, why)
    return Estimate(event.key, event.player, "learned", rank, pool)


# --- candidates ------------------------------------------------------------------------------


def _unique[K: Hashable, V](items: Iterable[tuple[K, V]]) -> dict[K, V]:
    """Key -> item, leaving out every key that occurs more than once."""
    seen: dict[K, V] = {}
    twice: set[K] = set()
    for key, item in items:
        if key in seen:
            twice.add(key)
        seen[key] = item
    return {k: v for k, v in seen.items() if k not in twice}


def screen(
    events: Sequence[Event],
    free_agents: Sequence[FreeAgent],
    games: Sequence[NbaBoxScore] = (),
    *,
    lines: Mapping[int, SeasonLine] | None = None,
    pool: int | None = None,
) -> Screened:
    """The ``FA`` free agents who stand to gain from ``events``, not out, in the order the
    events name them. ``games`` (tonight's box scores) give each one's line tonight.

    With ``lines`` (``season_lines``), each backup of an absence gets an ``Estimate`` in a
    league of ``pool`` players (``league_pool``; None: its size is not known, so nobody is
    cut), and a learned one ranked outside the pool is cut for that absence: a candidate
    only for the events he is not cut from, and none with none left."""
    by_name = _unique(
        ((normalize_name(a.name), a.nba_team.upper()), a)
        for a in free_agents
        if a.availability == "FA" and a.status not in OUT_STATUSES
    )
    tonight = _unique(
        ((normalize_name(p.name), p.team.upper()), p) for b in games for p in b.players
    )
    found: dict[str, tuple[FreeAgent, list[Event], list[Estimate]]] = {}
    cut: list[Cut] = []
    for event in events:
        for name in event.beneficiaries:
            agent = by_name.get((normalize_name(name), event.team.upper()))
            if agent is None:
                continue
            estimate = (
                _estimate(event, name, lines, pool)
                if lines is not None and event.kind in ABSENCES
                else None
            )
            if (out := _cut(agent, event, estimate)) is not None:
                cut.append(out)
                continue
            _, seen, estimates = found.setdefault(agent.yahoo_id, (agent, [], []))
            if event not in seen:
                seen.append(event)
                if estimate is not None:
                    estimates.append(estimate)
    kept = tuple(
        Candidate(
            agent=agent,
            events=tuple(evs),
            tonight=tonight.get((normalize_name(agent.name), agent.nba_team.upper())),
            estimates=tuple(estimates),
        )
        for agent, evs, estimates in found.values()
    )
    return Screened(kept, tuple(cut))


def _cut(agent: FreeAgent, event: Event, e: Estimate | None) -> Cut | None:
    """The cut of a learned backup ranked outside the league's pool; None for any other."""
    if e is None or e.basis != "learned" or e.pool is None:
        return None
    # A learned estimate always has a rank; the check narrows its type.
    if e.rank is None or e.rank <= e.pool:
        return None
    return Cut(agent, event, e.rank, e.pool)


def candidates(
    events: Sequence[Event],
    free_agents: Sequence[FreeAgent],
    games: Sequence[NbaBoxScore] = (),
    *,
    lines: Mapping[int, SeasonLine] | None = None,
    pool: int | None = None,
) -> tuple[Candidate, ...]:
    """``screen``'s candidates."""
    return screen(events, free_agents, games, lines=lines, pool=pool).candidates


def droppable_rows(
    page: TeamPage, entries: Sequence[Droppable], use_preseason: bool = False
) -> tuple[RosterRow, ...]:
    """The roster players on ``entries`` (one league's droppable list), weakest first by the
    roto planner's ``form_rank``; unranked first of all. A name that matches two roster
    players matches neither."""
    rows = _unique((normalize_name(r.name), r) for r in page.rows)
    wanted = {normalize_name(e.player) for e in entries if e.league == page.league_id}
    on_list = [rows[k] for k in wanted if k in rows]

    def weakness(r: RosterRow) -> tuple[bool, float, str]:
        rank = form_rank(r, use_preseason)
        return (rank is not None, 0.0 if rank is None else -rank, r.yahoo_id)

    return tuple(sorted(on_list, key=weakness))


def has_open_spot(page: TeamPage) -> bool:
    """A roster spot outside IL is empty, so a player can join without a drop."""
    places = sum(n for slot, n in page.slot_counts.items() if slot not in IL_SLOTS)
    taken = sum(1 for r in page.rows if r.slot not in IL_SLOTS)
    return taken < places
