"""Manual lineup changes on Yahoo: which ones the agent keeps, and the
user's starters behind the agent's own fills."""

from collections.abc import Collection
from collections.abc import Set as AbstractSet

from lineups_agent.models import BENCH, IL_SLOTS, Fills, KeptChoices, Lineup

__all__ = ["KeptChoices", "fills_for", "kept_choices", "user_starters"]


def _active(slot: str | None) -> bool:
    return slot is not None and slot != BENCH and slot not in IL_SLOTS


def user_starters(current: Lineup, fills: Fills | None) -> frozenset[str]:
    """The user's starters on a page: everyone active, less the players the
    agent started itself (``fills.started``), plus the user's starters it
    benched who are still on BN. ``fills`` is the latest record on or before
    the page's date (Yahoo carries a lineup forward to later dates)."""
    active = {pid for pid, slot in current.items() if _active(slot)}
    if fills is None:
        return frozenset(active)
    back = {pid for pid in fills.benched if current.get(pid) == BENCH}
    return frozenset((active - fills.started) | back)


def fills_for(starters: Collection[str], lineup: Lineup) -> Fills:
    """The agent's changes in ``lineup`` against the user's ``starters``."""
    mine = set(starters)
    return Fills(
        started=frozenset(
            pid for pid, slot in lineup.items() if _active(slot) and pid not in mine
        ),
        benched=frozenset(pid for pid in mine if lineup.get(pid) == BENCH),
    )


def kept_choices(
    saved: Lineup | None, current: Lineup, playable: AbstractSet[str]
) -> KeptChoices:
    """Compare the lineup the agent last saved with Yahoo's current one.

    ``benched``: active in ``saved``, ``BN`` in ``current``, and can play.
    ``started``: ``BN`` in ``saved``, active in ``current``, and can play.
    Without a saved lineup there is nothing to compare, so nothing is kept.
    """
    if saved is None:
        return KeptChoices(benched=frozenset(), started=frozenset())
    benched = frozenset(
        pid
        for pid, slot in current.items()
        if slot == BENCH and _active(saved.get(pid)) and pid in playable
    )
    started = frozenset(
        pid
        for pid, slot in current.items()
        if _active(slot) and saved.get(pid) == BENCH and pid in playable
    )
    return KeptChoices(benched=benched, started=started)
