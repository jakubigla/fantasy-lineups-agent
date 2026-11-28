"""Manual lineup changes on Yahoo: which ones the agent keeps."""

from collections.abc import Set as AbstractSet

from lineups_agent.models import BENCH, IL_SLOTS, KeptChoices, Lineup

__all__ = ["KeptChoices", "kept_choices"]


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

    def active(slot: str | None) -> bool:
        return slot is not None and slot != BENCH and slot not in IL_SLOTS

    benched = frozenset(
        pid
        for pid, slot in current.items()
        if slot == BENCH and active(saved.get(pid)) and pid in playable
    )
    started = frozenset(
        pid
        for pid, slot in current.items()
        if active(slot) and saved.get(pid) == BENCH and pid in playable
    )
    return KeptChoices(benched=benched, started=started)
