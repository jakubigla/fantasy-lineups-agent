"""One roto league's add decision (ADR 0002): events in, at most one validated add/drop out.

Nothing here writes. Rules gate the call (``engine.validate.add_blocked``, candidates, a
drop or an open spot), Claude chooses and cites its sources (``AddAdviser``), rules check
each source (``engine.validate.check_sources``) and validate the choice
(``engine.validate.validate_add``: no verified source, no add). No answer from Claude, or any failed check, means no add,
and ``AddDecision.reason`` says why, for the summary.
"""

import contextlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from lineups_agent.adviser.claude import AddAdviser, NoAnswer
from lineups_agent.adviser.packet import build_add_packet
from lineups_agent.config import AddsConfig
from lineups_agent.engine.adds import (
    Candidate,
    SeasonLine,
    droppable_rows,
    has_open_spot,
    league_pool,
    screen,
)
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.events import link_posts
from lineups_agent.engine.validate import add_blocked, add_sources, check_sources, validate_add
from lineups_agent.engine.window import SlotPace, Window
from lineups_agent.models import (
    IL_SLOTS,
    AddAnswer,
    BbmProjections,
    Event,
    FreeAgent,
    InjuryReport,
    LeagueInfo,
    LinkedPost,
    NbaBoxScore,
    RosterRow,
    Source,
    TeamPage,
)
from lineups_agent.signals.posts import PostSource, collect

__all__ = ["AddDecision", "Yielded", "decide_add"]


class Yielded(Exception):
    """A lineup check came due before the add call: no call, no decision (``decide_add``)."""


@dataclass(frozen=True)
class AddDecision:
    league_id: str
    add: FreeAgent | None  # set only when validate passed: the one player to add
    drop: RosterRow | None  # with ``add``: the player to drop; None uses an open spot
    answer: AddAnswer | None  # Claude's, when it answered
    reason: str  # one line for the summary: Claude's reason, or why nothing is added
    problems: tuple[str, ...] = ()  # validate's, when Claude's add was rejected
    events: tuple[str, ...] = ()  # with ``add``: the keys of the events it acted on
    # The packet Claude was sent, once the call was made: what the owner judges it against.
    packet: Mapping | None = field(default=None, compare=False, repr=False)
    # Claude's sources, each checked against the packet and the call's tool log.
    sources: tuple[Source, ...] = ()
    # The learned backups the league-size cut left out, each with why (``engine.adds.Cut``).
    cut: tuple[str, ...] = ()
    # A replay's answer kept before Claude cited sources: validate ran without the source check.
    source_unchecked: bool = False


def _posts(
    sources: Sequence[PostSource], since: datetime, names: Mapping[str, str]
) -> tuple[LinkedPost, ...]:
    """Posts naming ``names`` (name -> NBA team); none when a source breaks its promise not
    to raise."""
    with contextlib.suppress(Exception):
        return link_posts(collect(sources, since).posts, names)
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
    standings: Callable[[], Mapping[str, object] | None] | None = None,
    added_tonight: Mapping[str, Sequence[str]] | None = None,
    projections: Callable[[], BbmProjections | None] | None = None,
    must_yield: Callable[[], bool] | None = None,
    lines: Mapping[int, SeasonLine] | None = None,
    check_source: bool = True,
    windows: Mapping[str, Window] | None = None,
    report: InjuryReport | None = None,
    pace: Sequence[SlotPace] = (),
) -> AddDecision:
    """At most one add for ``league``, checked against ``page`` and ``free_agents``, the
    team page and free-agent list just read.

    ``droppable`` is the league's droppable list; ``adds_today`` the adds made in this
    league this fantasy day and ``adds_tonight`` those in every league tonight, checked
    against ``caps``. ``sources`` give the posts since ``since``; ``games`` tonight's box
    scores. ``added_tonight``: event key -> the players already added in this league tonight
    for that event, so Claude weighs a second add for one absence knowingly. Claude is asked
    only when an add could pass. ``projections`` gives Basketball Monster's projections, and
    is called only then, just before the packet is built (a pass reads BBM only for a call);
    ``standings`` gives the league's category standings (``packet.standings_view``) the
    same way, read only for a call. A reader that raises gives none: the call goes on.
    ``must_yield()`` true after those reads (a lineup check is due) raises ``Yielded``: the
    call is not made. ``lines`` (``engine.adds.season_lines``) apply the league-size cut
    (``engine.adds.screen``) in a league of ``league_pool(league)`` players.
    ``check_source`` False is only for a replay of an answer kept before Claude cited
    sources: ``validate_add`` runs every check but the source one, and the decision says so
    (``source_unchecked``).
    ``windows`` (by event key, ``engine.window.windows``) frame each absence that has one over
    its games, each candidate's own as ``report`` (the injury report) leaves them, and
    ``pace`` gives the league's games played per slot type for them: Claude judges such an
    add over the window, and ``validate_add`` holds it to it.
    """
    lid = league.league_id
    cut: tuple[str, ...] = ()
    found: tuple[Candidate, ...] = ()

    def none(
        reason: str,
        answer: AddAnswer | None = None,
        problems: Sequence[str] = (),
        packet: Mapping | None = None,
        unchecked: bool = False,
    ) -> AddDecision:
        cited: tuple[Source, ...] = ()
        if answer is not None and packet is not None and answer.add_id is None:
            cited = check_sources(answer.sources, packet, answer.web)
        elif answer is not None and packet is not None:  # a rejected add: as validate_add saw it
            chosen = next((c for c in found if c.agent.yahoo_id == answer.add_id), None)
            cited = add_sources(answer.sources, packet, answer.web, chosen)
        return AddDecision(
            lid,
            None,
            None,
            answer,
            reason,
            tuple(problems),
            packet=packet,
            sources=cited,
            cut=cut,
            source_unchecked=unchecked,
        )

    blocked = add_blocked(league, page, adds_today=adds_today, adds_tonight=adds_tonight, caps=caps)
    if blocked:
        return none("no add: " + "; ".join(blocked))
    screened = screen(
        events,
        free_agents,
        games,
        lines=lines,
        pool=league_pool(league),
        windows=windows,
        report=report,
    )
    found = screened.candidates
    cut = tuple(c.line() for c in screened.cut)
    if not found:
        why = "; left out by league size: " + "; ".join(cut) if cut else ""
        return none("no add: no free agent stands to gain from tonight's events" + why)
    drops = tuple(
        r for r in droppable_rows(page, droppable) if not r.locked and r.slot not in IL_SLOTS
    )
    open_spot = has_open_spot(page)
    if not drops and not open_spot:
        return none("no add: nobody on the droppable list can be dropped, and no open spot")

    names = {c.agent.name: c.agent.nba_team for c in found}
    names |= {e.player: e.team for c in found for e in c.events}
    posts = _posts(sources, since, names)
    bbm = None
    if projections is not None:
        with contextlib.suppress(Exception):  # a reader that breaks its promise not to raise
            bbm = projections()
    table = None
    if standings is not None:
        with contextlib.suppress(Exception):  # the same: no standings, the call goes on
            table = standings()
    if must_yield is not None and must_yield():  # the read took long enough for a check
        raise Yielded
    packet = build_add_packet(
        found,
        drops,
        open_spot,
        posts,
        now,
        table,
        added_tonight=added_tonight,
        projections=bbm,
        pace=pace,
    )
    answer = adviser.decide(lid, packet, timeout_s, now.date())
    if isinstance(answer, NoAnswer):
        return none(
            f"no add: no answer from Claude ({answer.reason}: {answer.detail})", packet=packet
        )
    if answer.add_id is None:
        return none(f"no add: {answer.reason}", answer, packet=packet)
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
        packet=packet if check_source else None,
    )
    if problems:
        return none(
            "no add, Claude's choice rejected: " + "; ".join(problems),
            answer,
            problems,
            packet,
            unchecked=not check_source,
        )
    chosen = next(c for c in found if c.agent.yahoo_id == answer.add_id)  # validate_add: one
    drop = next((r for r in page.rows if r.yahoo_id == answer.drop_id), None)
    keys = tuple(e.key for e in chosen.events)
    return AddDecision(
        lid,
        chosen.agent,
        drop,
        answer,
        answer.reason,
        events=keys,
        packet=packet,
        sources=add_sources(answer.sources, packet, answer.web, chosen),
        cut=cut,
        source_unchecked=not check_source,
    )
