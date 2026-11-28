"""Last check before a lineup is posted to Yahoo."""

from collections import Counter

from lineups_agent.browser.guard import SLOT_VALUES
from lineups_agent.models import IL_SLOTS, Lineup, Move, TeamPage

__all__ = ["diff", "form_fields", "validate"]


def validate(page: TeamPage, lineup: Lineup) -> list[str]:
    problems: list[str] = []
    if page.form is None:
        problems.append("page has no lineup form")
    if page.roster_illegal:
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
        elif r.slot in IL_SLOTS:
            problems.append(f"player {r.yahoo_id} is in {r.slot} and must not move")
        elif new in IL_SLOTS:
            problems.append(f"player {r.yahoo_id} must not move into {new}")
        elif new not in SLOT_VALUES:
            problems.append(f"player {r.yahoo_id}: slot {new} is not allowed")
        elif new not in r.allowed_slots:
            problems.append(f"player {r.yahoo_id} cannot play {new}")
    counts = Counter(s for y, s in lineup.items() if y in known)
    for slot, n in counts.items():
        cap = page.slot_counts.get(slot, 0)
        if n > cap:
            problems.append(f"slot {slot} has {n} players, limit {cap}")
    return problems


def form_fields(page: TeamPage, lineup: Lineup) -> list[tuple[str, str]]:
    """Hidden fields in order, then (id, slot) per editable row (no IL, no locked)."""
    fields = list(page.form.hidden) if page.form else []
    fields.extend(
        (r.yahoo_id, lineup[r.yahoo_id])
        for r in page.rows
        if not r.locked and r.slot not in IL_SLOTS
    )
    return fields


def diff(page: TeamPage, lineup: Lineup) -> list[Move]:
    return [
        Move(r.yahoo_id, r.name, r.slot, lineup[r.yahoo_id])
        for r in page.rows
        if r.yahoo_id in lineup and lineup[r.yahoo_id] != r.slot
    ]
