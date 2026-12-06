"""Who an overnight roto add may bring in and who it may drop (ADR 0002). Pure.

``candidates`` turns events into free agents: for each event, the players who stand to gain
(``Event.beneficiaries``: his backups, learned from the box scores, from the who-gains map or
by position as ``Event.gains`` says, and the owner's hints, for an absence; the player
himself for the other kinds) who are on that league's free-agent page as ``FA``, on the
event's team, and not out. A ``W`` player is a waiver claim, which the agent never makes:
``claims`` lists the ``W`` players who stand to gain from an absence the same way (the cut
below applies), for the owner to claim (``claim_line``), and nothing else reads them.
Names are matched after ``normalize_name``; a name that matches two free agents matches
neither.

``screen`` also applies the league-size cut: for each learned backup of an absence, his
estimated rank while the player is out (``estimated_rank``: his line this season plus the
gain shrunk by its sample as the who-gains map shrinks it, valued the standard 9-cat way,
FG% and FT% at his season make rate pulled toward the league's by his attempts). A league's
pool is its teams times its roster spots outside IL (``league_pool``); a learned backup
ranked outside it is no candidate for that absence, and ``Screened.cut`` says why. A backup
with no estimate (a position backup of the map, one by position tonight, or no season line)
stays, labelled unestimated; the owner's hints are never cut.

An absence is any of ``events.MISSES``: a regular out tonight (``starter_out``,
``rostered_out``) or one who may miss his team's next games (``may_miss``). A candidate carries
the window of each of his events that has one (``engine.window``), with his own games in it.

``droppable_rows`` finds the league's droppable list on the roster, weakest first.
"""

import statistics
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.events import MISSES
from lineups_agent.engine.impact import ImpactSettings, shrink
from lineups_agent.engine.roto import form_rank
from lineups_agent.engine.window import CandidateWindow, Window, his_games
from lineups_agent.models import (
    IL_SLOTS,
    Backup,
    Event,
    FreeAgent,
    Gain,
    InjuryReport,
    LeagueInfo,
    NbaBoxScore,
    NbaPlayerLine,
    RosterRow,
    TeamPage,
)
from lineups_agent.names import normalize_name

__all__ = [
    "Candidate",
    "Claim",
    "Cut",
    "Estimate",
    "Screened",
    "SeasonLine",
    "candidates",
    "claim_line",
    "claims",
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
    why: str = ""  # with no estimate: why not ("position backup", ...)
    # His gain or position backup as the event has it (the map's for a ``rostered_out``),
    # whose value, sample and confidence the packet shows; None when it has neither.
    teammate: Gain | Backup | None = None
    line: str = ""  # its line, as ``Beneficiaries.lines`` gives it

    def summary(self) -> str:
        """One line: his estimated rank against the pool, or why there is none."""
        if self.rank is None:
            return f"unestimated: {self.why}" if self.why else "unestimated"
        pool = f"pool {self.pool}" if self.pool is not None else "pool not known"
        return f"estimated rank {self.rank} vs {pool}"


@dataclass(frozen=True)
class Candidate:
    """A free agent who stands to gain from one or more events."""

    agent: FreeAgent
    events: tuple[Event, ...]  # in the order given, each once
    tonight: NbaPlayerLine | None  # his line in tonight's box score, when he is in one
    estimates: tuple[Estimate, ...] = ()  # one per absence among ``events``, when screened
    # Each window among his events' (``engine.window``), with his own games in it: an add of
    # his is judged over them, and ``validate_add`` holds it to them.
    windows: tuple[CandidateWindow, ...] = ()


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


def claim_line(name: str, clears: date | None) -> str:
    """A waiver player worth a claim, as the summary and the cockpit say it, with the day he
    clears: the date in Yahoo's availability column (``W (Dec 5)``), as ``clears Dec 5``."""
    when = f" (clears {clears:%b} {clears.day})" if clears is not None else ""
    return f"worth a claim: {name}{when}"


@dataclass(frozen=True)
class Claim:
    """A ``W`` player who stands to gain from an absence: worth a claim, which only the owner
    makes. Never a ``Candidate``: nothing that adds reads one."""

    agent: FreeAgent
    event: Event  # the first absence he gains from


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


def _with_gain(line: SeasonLine, gain: Gain, s: ImpactSettings) -> SeasonLine:
    """``line`` plus the per-game deltas of ``gain`` shrunk by its sample (``impact.shrink``,
    as the map shrinks its value), none below 0: the counting stats and the shots attempted.
    His make rates stay his season's (``_rates``), as the map values shooting by volume."""
    n = gain.sample()

    def plus(name: str) -> float:
        return max(0.0, getattr(line, name) + shrink(getattr(gain, name), n, s.shrink_games))

    return replace(line, **{c: plus(c) for c in (*_COUNTING, "fga", "fta")})


def _rates(
    lines: Mapping[int, SeasonLine], made: str, tried: str, k: float
) -> tuple[float, dict[int, float]]:
    """The league's share made over every line's season, and each player's own, pulled
    toward it by his attempts as the map pulls it: (made + k x league) / (attempts + k)."""
    attempts = sum(getattr(x, tried) * x.games for x in lines.values())
    league = sum(getattr(x, made) * x.games for x in lines.values()) / attempts if attempts else 0.0
    return league, {
        pid: (getattr(x, made) * x.games + k * league) / (getattr(x, tried) * x.games + k)
        for pid, x in lines.items()
    }


def _z(values: Mapping[int, float]) -> dict[int, float]:
    """Each value's z-score over all of them (the population's deviation); 0 when they are
    all the same."""
    mean = statistics.fmean(values.values())
    sd = statistics.pstdev(values.values(), mean)
    return {k: 0.0 if sd == 0 else (v - mean) / sd for k, v in values.items()}


def _impact(
    lines: Mapping[int, SeasonLine], rates: tuple[float, Mapping[int, float]], tried: str
) -> dict[int, float]:
    """A percentage's weight on a team: shots made above the league's share on his attempts,
    (his share - the league's) x attempts, his share as ``_rates`` pulls it."""
    league, mine = rates
    return {k: (mine[k] - league) * getattr(x, tried) for k, x in lines.items()}


def _values(
    lines: Mapping[int, SeasonLine],
    fg: tuple[float, Mapping[int, float]],
    ft: tuple[float, Mapping[int, float]],
) -> dict[int, float]:
    """Each player's 9-cat value: the sum of his z-scores, turnovers counted against, FG%
    and FT% at the ``fg`` and ``ft`` make rates (``_rates``)."""
    total = dict.fromkeys(lines, 0.0)
    columns: list[tuple[dict[int, float], float]] = [
        ({k: getattr(x, c) for k, x in lines.items()}, -1.0 if c == "turnovers" else 1.0)
        for c in _COUNTING
    ]
    columns += [(_impact(lines, fg, "fga"), 1.0), (_impact(lines, ft, "fta"), 1.0)]
    for column, sign in columns:
        for k, z in _z(column).items():
            total[k] += sign * z
    return total


def estimated_rank(
    lines: Mapping[int, SeasonLine],
    person_id: int,
    gain: Gain,
    settings: ImpactSettings | None = None,
) -> int | None:
    """His 9-cat rank among ``lines`` (``season_lines``) with his own line plus ``gain``,
    shrunk by its sample as the map shrinks it (``shrink_games``): 1 + the players valued
    above him. FG% and FT% count each player's season make rate, pulled toward the league's
    by ``fg_shrink_attempts`` and ``ft_shrink_attempts``, on his attempts. None when he has
    no line there."""
    s = settings or ImpactSettings()
    mine = lines.get(person_id)
    if mine is None:
        return None
    fg = _rates(lines, "fgm", "fga", s.fg_shrink_attempts)
    ft = _rates(lines, "ftm", "fta", s.ft_shrink_attempts)
    values = _values({**lines, person_id: _with_gain(mine, gain, s)}, fg, ft)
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
    found = event.gains
    listed = found.ordered() if found is not None else ()
    mate = next((x for x in listed if normalize_name(x.name) == key), None)
    gain = mate if isinstance(mate, Gain) else None
    line = found.line(mate) if found is not None and mate is not None else ""
    hint = key in {normalize_name(h) for h in event.hinted}
    rank = None if gain is None else estimated_rank(lines, gain.person_id, gain)

    if isinstance(mate, Backup):
        why = "position backup"
    elif gain is None:
        why = "the owner's hint" if hint else "by position"
    elif rank is None:
        why = "no line of his this season to rank"
    else:
        why = ""
    basis: EstimateBasis = "hint" if hint else "unestimated" if rank is None else "learned"
    return Estimate(event.key, event.player, basis, rank, pool, why, mate, line)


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
    windows: Mapping[str, Window] | None = None,
    report: InjuryReport | None = None,
) -> Screened:
    """The ``FA`` free agents who stand to gain from ``events``, not out, in the order the
    events name them. ``games`` (tonight's box scores) give each one's line tonight.
    ``windows`` (by event key, ``engine.window.windows``) give each the windows of his events,
    each with his games in it as ``report`` (the injury report, None: none) leaves them.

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
                if lines is not None and event.kind in MISSES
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
    spans = windows or {}
    kept = tuple(
        Candidate(
            agent=agent,
            events=tuple(evs),
            tonight=tonight.get((normalize_name(agent.name), agent.nba_team.upper())),
            estimates=tuple(estimates),
            windows=tuple(
                CandidateWindow(w, his_games(w, agent.name, report))
                for e in evs
                if (w := spans.get(e.key)) is not None
            ),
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


def claims(
    events: Sequence[Event],
    free_agents: Sequence[FreeAgent],
    *,
    lines: Mapping[int, SeasonLine] | None = None,
    pool: int | None = None,
) -> tuple[Claim, ...]:
    """The ``W`` players of ``free_agents`` who stand to gain from an absence among
    ``events`` (``MISSES``), on its team and not out, each once for the first absence the
    league-size cut leaves him in (``screen``'s cut, with ``lines`` and ``pool``)."""
    by_name = _unique(
        ((normalize_name(a.name), a.nba_team.upper()), a)
        for a in free_agents
        if a.availability == "W" and a.status not in OUT_STATUSES
    )
    found: dict[str, Claim] = {}
    for event in events:
        if event.kind not in MISSES:
            continue
        for name in event.beneficiaries:
            agent = by_name.get((normalize_name(name), event.team.upper()))
            if agent is None or agent.yahoo_id in found:
                continue
            estimate = _estimate(event, name, lines, pool) if lines is not None else None
            if _cut(agent, event, estimate) is None:
                found[agent.yahoo_id] = Claim(agent, event)
    return tuple(found.values())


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
