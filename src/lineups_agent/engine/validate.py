"""Last check before a lineup is posted to Yahoo."""

from collections import Counter

from lineups_agent.browser.guard import SLOT_VALUES
from lineups_agent.engine.il_swaps import editable_ids, find_swaps, illegal_resolved
from lineups_agent.models import IL_SLOTS, Lineup, Move, TeamPage

__all__ = ["diff", "form_fields", "validate"]


def validate(page: TeamPage, lineup: Lineup) -> list[str]:
    """Problems with saving ``lineup`` over ``page``; empty means it may be posted.

    IL / IL+ change only through the page's own swaps (``find_swaps``), each
    applied in full (the out player into the slot, the player leaving it to an
    ordinary slot he can play) or not at all. An illegal roster passes only when
    the swaps fix it and every one is applied.
    """
    problems: list[str] = []
    swaps = find_swaps(page)
    into = {s.out_id: s.slot for s in swaps}
    leaving = {s.il_id for s in swaps}
    if page.form is None:
        problems.append("page has no lineup form")
    applied = [
        lineup.get(s.out_id) == s.slot and lineup.get(s.il_id) not in IL_SLOTS
        for s in swaps
    ]
    if page.roster_illegal and not (illegal_resolved(page) and all(applied)):
        problems.append("roster is illegal on Yahoo")
    known = {r.yahoo_id for r in page.rows}
    problems.extend(f"player {y} is not on the page" for y in lineup if y not in known)
    for r in page.rows:
        new = lineup.get(r.yahoo_id)
        if new is None:
            problems.append(f"player {r.yahoo_id} missing from lineup")
            continue
        if new == r.slot:
            continue
        if r.locked:
            problems.append(f"player {r.yahoo_id} is locked")
        elif r.slot in IL_SLOTS and r.yahoo_id not in leaving:
            problems.append(f"player {r.yahoo_id} is in {r.slot} and must not move")
        elif new in IL_SLOTS:
            if into.get(r.yahoo_id) != new:
                problems.append(f"player {r.yahoo_id} must not move into {new}")
        elif new not in SLOT_VALUES:
            problems.append(f"player {r.yahoo_id}: slot {new} is not allowed")
        elif new not in r.allowed_slots:
            problems.append(f"player {r.yahoo_id} cannot play {new}")
    for s, done in zip(swaps, applied, strict=True):
        untouched = lineup.get(s.il_id) == s.slot and lineup.get(s.out_id) != s.slot
        if not (done or untouched):
            problems.append(f"IL swap {s.out_id}/{s.il_id} only partly applied")
    counts = Counter(s for y, s in lineup.items() if y in known)
    for slot, n in counts.items():
        cap = page.slot_counts.get(slot, 0)
        if n > cap:
            problems.append(f"slot {slot} has {n} players, limit {cap}")
    return problems


def form_fields(page: TeamPage, lineup: Lineup) -> list[tuple[str, str]]:
    """Hidden fields in order, then (id, slot) per editable row: not locked, and
    not in IL unless ``lineup`` moves him out in one of the page's swaps."""
    fields = list(page.form.hidden) if page.form else []
    slot = {r.yahoo_id: r.slot for r in page.rows}
    fields.extend(
        (pid, lineup[pid])
        for pid in editable_ids(page)
        if slot[pid] not in IL_SLOTS or lineup[pid] != slot[pid]
    )
    return fields


def diff(page: TeamPage, lineup: Lineup) -> list[Move]:
    return [
        Move(r.yahoo_id, r.name, r.slot, lineup[r.yahoo_id])
        for r in page.rows
        if r.yahoo_id in lineup and lineup[r.yahoo_id] != r.slot
    ]
