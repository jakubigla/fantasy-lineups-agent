"""IL swaps: an out player takes the IL / IL+ slot of a player who is no longer out.

The only IL change the agent makes. It is always one for one, in the same save,
so the number of players in each IL slot type never changes.

A player leaves IL only on a date he has a game, and only to start: Yahoo
carries a save forward, so a swap that gains nothing that date can strand the
out player in IL on the next one, when he may be cleared. A swap of a player
with no game is held here (``held_swaps``); one whose player the plan would sit
on BN is held by the runner, through ``TeamPage.held_il``, once Claude, offered
him on BN at a choice point, has not started him either, and so is one whose
place Claude gives to a returning player it ranks higher, when the plan with
that hold is no worse (``runner._no_worse``). Unless Yahoo calls the roster
illegal: the runner saves nothing on an illegal page without the swaps that fix
it, so there it holds them only when nothing else changes.
"""

from dataclasses import replace

from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.models import BENCH, IL_SLOTS, ILSwap, RosterRow, TeamPage

__all__ = ["editable_ids", "find_swaps", "held_swaps", "illegal_resolved", "swapped_view"]


def _out_key(r: RosterRow) -> tuple[bool, float, float, str, str]:
    """Active rows first, then rank, preseason rank, name, id (missing ranks last)."""
    big = float("inf")
    return (
        r.slot == BENCH,
        r.rank_current if r.rank_current is not None else big,
        r.rank_preseason if r.rank_preseason is not None else big,
        r.name,
        r.yahoo_id,
    )


def _leaves_il(r: RosterRow) -> bool:
    return not r.locked and r.slot in IL_SLOTS and r.status not in OUT_STATUSES


def _pair(
    page: TeamPage, leaving: list[RosterRow], used: frozenset[str] = frozenset()
) -> tuple[ILSwap, ...]:
    """Pair each row in ``leaving`` (page order) with the first out row not in
    ``used`` whose Yahoo select offers that exact IL slot."""
    out_rows = sorted(
        (
            r
            for r in page.rows
            if not r.locked and r.slot not in IL_SLOTS and r.status in OUT_STATUSES
        ),
        key=_out_key,
    )
    taken = set(used)
    swaps: list[ILSwap] = []
    for il in leaving:
        partner = next(
            (r for r in out_rows if r.yahoo_id not in taken and il.slot in r.allowed_slots),
            None,
        )
        if partner is not None:
            taken.add(partner.yahoo_id)
            swaps.append(ILSwap(partner.yahoo_id, il.yahoo_id, il.slot))
    return tuple(swaps)


def find_swaps(page: TeamPage) -> tuple[ILSwap, ...]:
    """Pair each IL row that may leave (page order) with the first unused out row
    whose Yahoo select offers that exact IL slot. A row in ``page.held_il``
    never leaves; one with no game on the page's date leaves only when Yahoo
    calls the roster illegal."""
    return _pair(
        page,
        [
            r
            for r in page.rows
            if _leaves_il(r)
            and r.yahoo_id not in page.held_il
            and (r.game is not None or page.roster_illegal)
        ],
    )


def held_swaps(page: TeamPage) -> tuple[ILSwap, ...]:
    """The swaps held on the page's date, one per out player left out of IL. On a
    legal page those ``find_swaps`` leaves out: each row in ``page.held_il``, then
    each whose returning player has no game, paired with the out rows it left
    unused. On an illegal one it keeps the swaps of a player with no game, for the
    runner to hold."""
    if page.roster_illegal:
        ids = {r.yahoo_id for r in page.rows if _leaves_il(r) and r.game is None}
        return tuple(s for s in find_swaps(page) if s.il_id in ids)
    held = [r for r in page.rows if _leaves_il(r) and r.yahoo_id in page.held_il]
    idle = [
        r for r in page.rows if _leaves_il(r) and r.game is None and r.yahoo_id not in page.held_il
    ]
    return _pair(page, [*held, *idle], frozenset(s.out_id for s in find_swaps(page)))


def swapped_view(page: TeamPage) -> TeamPage:
    """The page as the planners should see it: each out player already in his
    IL slot, each returning player on BN. The page itself if there are no swaps."""
    swaps = find_swaps(page)
    if not swaps:
        return page
    slot = {s.out_id: s.slot for s in swaps} | {s.il_id: BENCH for s in swaps}
    rows = tuple(replace(r, slot=slot[r.yahoo_id]) if r.yahoo_id in slot else r for r in page.rows)
    return replace(page, rows=rows)


def editable_ids(page: TeamPage) -> list[str]:
    """Rows a save may name: not locked, and not in IL unless leaving it in a swap."""
    leaving = {s.il_id for s in find_swaps(page)}
    return [
        r.yahoo_id
        for r in page.rows
        if not r.locked and (r.slot not in IL_SLOTS or r.yahoo_id in leaving)
    ]


def illegal_resolved(page: TeamPage) -> bool:
    """At least one swap, and every IL row not out (the usual reason Yahoo calls
    a roster illegal) leaves in one. No swap means the cause is something else."""
    leaving = {s.il_id for s in find_swaps(page)}
    return bool(leaving) and all(
        r.yahoo_id in leaving
        for r in page.rows
        if r.slot in IL_SLOTS and r.status not in OUT_STATUSES
    )
