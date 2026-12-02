"""Who an overnight roto add may bring in and who it may drop (ADR 0002). Pure.

``candidates`` turns events into free agents: for each event, the players who stand to gain
(``Event.beneficiaries``: his backups, learned from the season's box scores or by position as
``Event.gains`` says, for ``starter_out``; the player himself for the other kinds) who are on
that league's free-agent page as ``FA``, on the event's team, and not out. A ``W`` player is
a waiver claim, which the agent never makes. Names are matched after ``normalize_name``; a
name that matches two free agents matches neither.

``droppable_rows`` finds the league's droppable list on the roster, weakest first.
"""

from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass

from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.roto import form_rank
from lineups_agent.models import (
    IL_SLOTS,
    Event,
    FreeAgent,
    NbaBoxScore,
    NbaPlayerLine,
    RosterRow,
    TeamPage,
)
from lineups_agent.names import normalize_name

__all__ = ["Candidate", "candidates", "droppable_rows", "has_open_spot"]


@dataclass(frozen=True)
class Candidate:
    """A free agent who stands to gain from one or more events."""

    agent: FreeAgent
    events: tuple[Event, ...]  # in the order given, each once
    tonight: NbaPlayerLine | None  # his line in tonight's box score, when he is in one


def _unique[K: Hashable, V](items: Iterable[tuple[K, V]]) -> dict[K, V]:
    """Key -> item, leaving out every key that occurs more than once."""
    seen: dict[K, V] = {}
    twice: set[K] = set()
    for key, item in items:
        if key in seen:
            twice.add(key)
        seen[key] = item
    return {k: v for k, v in seen.items() if k not in twice}


def candidates(
    events: Sequence[Event],
    free_agents: Sequence[FreeAgent],
    games: Sequence[NbaBoxScore] = (),
) -> tuple[Candidate, ...]:
    """The ``FA`` free agents who stand to gain from ``events``, not out, in the order the
    events name them. ``games`` (tonight's box scores) give each one's line tonight."""
    by_name = _unique(
        ((normalize_name(a.name), a.nba_team.upper()), a)
        for a in free_agents
        if a.availability == "FA" and a.status not in OUT_STATUSES
    )
    lines = _unique(((normalize_name(p.name), p.team.upper()), p) for b in games for p in b.players)
    found: dict[str, tuple[FreeAgent, list[Event]]] = {}
    for event in events:
        for name in event.beneficiaries:
            agent = by_name.get((normalize_name(name), event.team.upper()))
            if agent is None:
                continue
            _, seen = found.setdefault(agent.yahoo_id, (agent, []))
            if event not in seen:
                seen.append(event)
    return tuple(
        Candidate(
            agent=agent,
            events=tuple(evs),
            tonight=lines.get((normalize_name(agent.name), agent.nba_team.upper())),
        )
        for agent, evs in found.values()
    )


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
