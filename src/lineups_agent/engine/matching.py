"""Assign roster players to lineup slots. Pure logic, no I/O."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from functools import cache

from lineups_agent.engine.eligibility import is_uncertain
from lineups_agent.models import BENCH, IL_SLOTS, Lineup, RosterRow

_Instance = tuple[str, int]  # (slot, index among that slot's open places)


def _fixed_slots(rows: Sequence[RosterRow], fixed: Lineup) -> Lineup:
    by_id = {r.yahoo_id: r for r in rows}
    unknown = sorted(set(fixed) - set(by_id))
    if unknown:
        raise ValueError(f"fixed players not on roster: {unknown}")
    out: Lineup = {}
    for r in rows:
        if r.locked or r.slot in IL_SLOTS:
            if r.yahoo_id in fixed and fixed[r.yahoo_id] != r.slot:
                raise ValueError(
                    f"{r.yahoo_id} is locked or on IL at {r.slot}, "
                    f"fixed asks for {fixed[r.yahoo_id]}"
                )
            out[r.yahoo_id] = r.slot
        elif r.yahoo_id in fixed:
            slot = fixed[r.yahoo_id]
            if slot in IL_SLOTS:
                raise ValueError(f"{r.yahoo_id} may not be moved into {slot}")
            if slot != BENCH and slot not in r.allowed_slots:
                raise ValueError(f"{r.yahoo_id} is not eligible for fixed slot {slot}")
            out[r.yahoo_id] = slot
    return out


def _check_capacity(fixed: Lineup, slot_counts: Mapping[str, int]) -> None:
    used: dict[str, int] = {}
    for slot in fixed.values():
        used[slot] = used.get(slot, 0) + 1
    for slot, n in sorted(used.items()):
        cap = slot_counts.get(slot)
        if cap is None and (slot == BENCH or slot in IL_SLOTS):
            continue  # capacity not given for bench/IL: not checked
        if n > (cap or 0):
            raise ValueError(f"{n} fixed players in {slot}, capacity {cap or 0}")


def _order(rows: Sequence[RosterRow], priority: Sequence[str]) -> list[RosterRow]:
    """Candidates in `priority` order, the rest by rank, preseason rank, name, id."""
    by_id = {r.yahoo_id: r for r in rows}
    seen: set[str] = set()
    head: list[RosterRow] = []
    for pid in priority:
        if pid in by_id and pid not in seen:
            seen.add(pid)
            head.append(by_id[pid])
    big = float("inf")
    tail = sorted(
        (r for r in rows if r.yahoo_id not in seen),
        key=lambda r: (
            r.rank_current if r.rank_current is not None else big,
            r.rank_preseason if r.rank_preseason is not None else big,
            r.name,
            r.yahoo_id,
        ),
    )
    return head + tail


def best_assignment(
    rows: Sequence[RosterRow],
    slot_counts: dict[str, int],
    playing: set[str],
    priority: Sequence[str],
    fixed: Lineup,
    now: datetime,
    *,
    allowed_override: Mapping[str, tuple[str, ...]] | None = None,
) -> Lineup:
    """Assign every row a slot.

    1. Fixed players (``fixed``, locked, IL/IL+) keep their slot.
    2. Playing players fill active places: greedy in priority order, a player
       is accepted only if a maximum matching still includes him.
    3. Non-playing players keep their current place if it is still empty;
       others fill empty places only as far as needed to keep BN within
       capacity (ValueError if it can't be).
    4. Playing starters are rearranged over their places to maximise the
       placement score (see ``_place``).
    """
    override = allowed_override or {}

    def allowed(r: RosterRow) -> tuple[str, ...]:
        return override.get(r.yahoo_id, r.allowed_slots)

    pinned = _fixed_slots(rows, fixed)
    _check_capacity(pinned, slot_counts)

    active = sorted(s for s in slot_counts if s != BENCH and s not in IL_SLOTS)
    used = {s: sum(1 for v in pinned.values() if v == s) for s in active}
    instances: list[_Instance] = [
        (s, i) for s in active for i in range(slot_counts[s] - used[s])
    ]
    free = [r for r in _order(rows, priority) if r.yahoo_id not in pinned]
    # Try a player's current slot first so nobody moves without a reason.
    edges: dict[str, list[_Instance]] = {
        r.yahoo_id: sorted(
            (inst for inst in instances if inst[0] in allowed(r)),
            key=lambda inst, cur=r.slot: (inst[0] != cur, inst),
        )
        for r in free
    }
    owner: dict[_Instance, str] = {}

    def augment(pid: str, visited: set[_Instance]) -> bool:
        for inst in edges[pid]:
            if inst in visited:
                continue
            visited.add(inst)
            if inst not in owner or augment(owner[inst], visited):
                owner[inst] = pid
                return True
        return False

    # Greedy on a transversal matroid: accept a player only if an augmenting
    # path (Kuhn) exists with him in it. Accepted players stay matched.
    for r in free:
        if r.yahoo_id in playing:
            augment(r.yahoo_id, set())

    # Non-playing players keep their current place if it is still empty. In a
    # maximum matching no playing bench player is eligible for an empty place,
    # so this never blocks one.
    idle = [r for r in free if r.yahoo_id not in playing]
    for r in idle:
        spot = next(
            (
                inst
                for inst in edges[r.yahoo_id]
                if inst[0] == r.slot and inst not in owner
            ),
            None,
        )
        if spot is not None:
            owner[spot] = r.yahoo_id

    # Keep BN within capacity: move non-playing bench players into empty
    # places (augmenting paths may reroute anyone already placed).
    bn_cap = slot_counts.get(BENCH)
    if bn_cap is not None:
        placed = set(owner.values())
        on_bench = sum(1 for r in free if r.yahoo_id not in placed)
        on_bench += sum(1 for v in pinned.values() if v == BENCH)
        # First places that are simply empty (nobody else moves), then
        # augmenting paths.
        for direct in (True, False):
            for r in idle:
                if on_bench <= bn_cap:
                    break
                if r.yahoo_id in placed:
                    continue
                if direct:
                    spot = next((i for i in edges[r.yahoo_id] if i not in owner), None)
                    if spot is None:
                        continue
                    owner[spot] = r.yahoo_id
                elif not augment(r.yahoo_id, set()):
                    continue
                placed.add(r.yahoo_id)
                on_bench -= 1
        if on_bench > bn_cap:
            raise ValueError(f"{on_bench} players for {bn_cap} BN places")

    lineup: Lineup = dict(pinned)
    for inst, pid in owner.items():
        lineup[pid] = inst[0]
    for r in rows:
        lineup.setdefault(r.yahoo_id, BENCH)

    starters = sorted(
        (r for r in free if r.yahoo_id in playing and lineup[r.yahoo_id] != BENCH),
        key=lambda r: r.yahoo_id,
    )
    lineup.update(_place(rows, starters, lineup, playing, now, allowed))
    return {r.yahoo_id: lineup[r.yahoo_id] for r in rows}


def _place(
    rows: Sequence[RosterRow],
    starters: list[RosterRow],
    lineup: Lineup,
    playing: set[str],
    now: datetime,
    allowed: Callable[[RosterRow], tuple[str, ...]],
) -> Lineup:
    """Best arrangement of the playing starters over the places they occupy.

    Score = sum over uncertain (Q/GTD/D) starters only of the number of bench
    players (unlocked, playing, tip later than the starter's) eligible for his
    slot. Exact max over all arrangements (bitmask DP, at most ~10 places);
    ties prefer more players in their current slot, then the first
    arrangement in sorted-id / sorted-slot order.
    """
    bench = [
        r
        for r in rows
        if lineup[r.yahoo_id] == BENCH
        and not r.locked
        and r.yahoo_id in playing
        and r.game is not None
        and r.game.tip > now
    ]

    def gain(r: RosterRow, slot: str) -> int:
        if not is_uncertain(r) or r.game is None:
            return 0
        tip = r.game.tip
        return sum(
            1
            for b in bench
            if b.game is not None and b.game.tip > tip and slot in allowed(b)
        )

    places = sorted(lineup[r.yahoo_id] for r in starters)
    n = len(starters)

    @cache
    def best(i: int, mask: int) -> tuple[tuple[int, int], tuple[str, ...]] | None:
        if i == n:
            return (0, 0), ()
        r = starters[i]
        out: tuple[tuple[int, int], tuple[str, ...]] | None = None
        tried: set[str] = set()
        for j, slot in enumerate(places):
            if mask >> j & 1 or slot in tried or slot not in allowed(r):
                continue
            tried.add(slot)
            rest = best(i + 1, mask | 1 << j)
            if rest is None:
                continue
            (g, k), tail = rest
            cand = ((g + gain(r, slot), k + (slot == r.slot)), (slot, *tail))
            if out is None or cand[0] > out[0]:
                out = cand
        return out

    result = best(0, 0)
    assert result is not None  # the current arrangement is feasible
    return {r.yahoo_id: slot for r, slot in zip(starters, result[1], strict=True)}
