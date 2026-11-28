"""Can a rostered player be started right now?"""

from datetime import datetime

from lineups_agent.models import RosterRow

OUT_STATUSES = frozenset({"O", "INJ", "NA"})
UNCERTAIN_STATUSES = frozenset({"Q", "GTD", "D"})


def can_play(row: RosterRow, now: datetime, benched_by_note: bool) -> bool:
    return (
        row.game is not None
        and row.game.tip > now
        and row.status not in OUT_STATUSES
        and not row.locked
        and not benched_by_note
    )


def is_uncertain(row: RosterRow) -> bool:
    return row.status in UNCERTAIN_STATUSES
