"""One roto league's add decision (ADR 0002): events in, at most one validated add/drop out.

Nothing here writes. Rules gate the call (``engine.validate.add_blocked``, candidates, a
drop or an open spot), Claude chooses (``AddAdviser``), rules validate the choice
(``engine.validate.validate_add``). No answer from Claude, or any failed check, means no add,
and ``AddDecision.reason`` says why, for the summary.
"""

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from lineups_agent.adviser.claude import AddAdviser, NoAnswer
from lineups_agent.adviser.packet import build_add_packet
from lineups_agent.config import AddsConfig
from lineups_agent.engine.adds import candidates, droppable_rows, has_open_spot
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.events import link_posts
from lineups_agent.engine.validate import add_blocked, validate_add
from lineups_agent.models import (
    IL_SLOTS,
    AddAnswer,
    Event,
    FreeAgent,
    LeagueInfo,
    LinkedPost,
    NbaBoxScore,
    RosterRow,
    TeamPage,
)
from lineups_agent.signals.posts import PostSource, collect

__all__ = ["AddDecision", "decide_add"]


@dataclass(frozen=True)
class AddDecision:
    league_id: str
    add: FreeAgent | None  # set only when validate passed: the one player to add
    drop: RosterRow | None  # with ``add``: the player to drop; None uses an open spot
    answer: AddAnswer | None  # Claude's, when it answered
    reason: str  # one line for the summary: Claude's reason, or why nothing is added
    problems: tuple[str, ...] = ()  # validate's, when Claude's add was rejected


def _posts(
    sources: Sequence[PostSource], since: datetime, names: Sequence[str]
) -> tuple[LinkedPost, ...]:
    """Posts naming ``names``; none when a source breaks its promise not to raise."""
    with contextlib.suppress(Exception):
        return link_posts(collect(sources, since), names)
    return ()


def decide_add(
    adviser: AddAdviser,
    league: LeagueInfo,
    page: TeamPage,
    free_agents: Sequence[FreeAgent],
    events: Sequence[Event],
    droppable: Sequence[Droppable],
    *,
    sources: Sequence[PostSource],
    since: datetime,
    adds_today: int,
    adds_tonight: int,
    caps: AddsConfig,
    timeout_s: int,
    now: datetime,
    games: Sequence[NbaBoxScore] = (),
    standings: Mapping[str, object] | None = None,
) -> AddDecision:
    """At most one add for ``league``, checked against ``page`` and ``free_agents``, the
    team page and free-agent list just read.

    ``droppable`` is the league's droppable list; ``adds_today`` the adds made in this
    league this fantasy day and ``adds_tonight`` those in every league tonight, checked
    against ``caps``. ``sources`` give the posts since ``since``; ``games`` tonight's box
    scores. Claude is asked only when an add could pass.
    """
    lid = league.league_id

    def none(
        reason: str, answer: AddAnswer | None = None, problems: Sequence[str] = ()
    ) -> AddDecision:
        return AddDecision(lid, None, None, answer, reason, tuple(problems))

    blocked = add_blocked(league, page, adds_today=adds_today, adds_tonight=adds_tonight, caps=caps)
    if blocked:
        return none("no add: " + "; ".join(blocked))
    found = candidates(events, free_agents, games)
    if not found:
        return none("no add: no free agent stands to gain from tonight's events")
    drops = tuple(
        r for r in droppable_rows(page, droppable) if not r.locked and r.slot not in IL_SLOTS
    )
    open_spot = has_open_spot(page)
    if not drops and not open_spot:
        return none("no add: nobody on the droppable list can be dropped, and no open spot")

    names = [c.agent.name for c in found] + [e.player for c in found for e in c.events]
    posts = _posts(sources, since, names)
    packet = build_add_packet(league, found, drops, open_spot, posts, now, standings)
    answer = adviser.decide(packet, timeout_s, now.date())
    if isinstance(answer, NoAnswer):
        return none(f"no add: no answer from Claude ({answer.reason}: {answer.detail})")
    if answer.add_id is None:
        return none(f"no add: {answer.reason}", answer)
    problems = validate_add(
        answer,
        league,
        page,
        candidates=found,
        free_agents=free_agents,
        droppable=droppable,
        adds_today=adds_today,
        adds_tonight=adds_tonight,
        caps=caps,
    )
    if problems:
        return none("no add, Claude's choice rejected: " + "; ".join(problems), answer, problems)
    add = next(a for a in free_agents if a.yahoo_id == answer.add_id)
    drop = next((r for r in page.rows if r.yahoo_id == answer.drop_id), None)
    return AddDecision(lid, add, drop, answer, answer.reason)
