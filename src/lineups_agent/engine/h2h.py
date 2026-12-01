"""H2H lineup planner: rules, notes, manual changes and choice points. Pure logic."""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import date, datetime

from lineups_agent.engine.eligibility import can_play
from lineups_agent.engine.manual import kept_choices
from lineups_agent.engine.matching import best_assignment
from lineups_agent.engine.notes import Note, NotesStore
from lineups_agent.models import (
    BENCH,
    IL_SLOTS,
    ChoicePoint,
    Lineup,
    Plan,
    RosterRow,
    TeamPage,
)
from lineups_agent.names import normalize_name
from lineups_agent.yahoo.parsers import lineup_of

__all__ = ["KEPT_OVERRIDE", "plan_h2h"]

KEPT_OVERRIDE = "kept_override"

BenchFilter = Callable[[RosterRow], bool]
OrderKey = Callable[[RosterRow], tuple]


def _is_active(slot: str) -> bool:
    return slot != BENCH and slot not in IL_SLOTS


def _fallback_key(r: RosterRow) -> tuple[float, float, str, str]:
    big = float("inf")
    return (
        r.rank_current if r.rank_current is not None else big,
        r.rank_preseason if r.rank_preseason is not None else big,
        r.name,
        r.yahoo_id,
    )


def _priority(
    rows: Sequence[RosterRow],
    priority: Sequence[str] | None,
    forced: Collection[str],
    first: Sequence[Collection[str]] = (),
    top: Collection[str] = (),
    key: OrderKey | None = None,
) -> list[str]:
    """Forced-start players first, then each group of ``first`` in turn (each
    in fallback order), then ``top`` players, then everyone else; ``top`` and
    everyone else each in ``priority`` order (unknown ids ignored), then the
    fallback order (current rank, preseason rank, name; ``key`` replaces it,
    e.g. roto's form order)."""
    fallback = [r.yahoo_id for r in sorted(rows, key=key or _fallback_key)]
    order = [pid for pid in fallback if pid in forced]
    seen = set(order)
    for group in first:
        for pid in fallback:
            if pid in group and pid not in seen:
                seen.add(pid)
                order.append(pid)
    known = set(fallback)
    for group in (top, known):
        for pid in (*(priority or ()), *fallback):
            if pid in group and pid in known and pid not in seen:
                seen.add(pid)
                order.append(pid)
    return order


def _named(notes: Iterable[Note], kinds: Collection[str]) -> dict[str, list[int]]:
    """Normalized player name -> ids of the notes of ``kinds`` naming him."""
    out: dict[str, list[int]] = {}
    for n in notes:
        if n.kind in kinds and n.player:
            out.setdefault(normalize_name(n.player), []).append(n.id)
    return out


def _bench_held(
    rows: Sequence[RosterRow],
    held: Collection[str],
    slot_counts: Mapping[str, int],
    key: OrderKey | None = None,
) -> list[str]:
    """Held players to pin on BN, best fallback priority first.

    Pinning stops an idle held player from staying in an active place. Within BN
    capacity only (locked BN players count against it); the rest are left to
    the matching, which may keep them active to respect BN capacity.
    """
    movable = sorted(
        (
            r
            for r in rows
            if r.yahoo_id in held and not r.locked and r.slot not in IL_SLOTS
        ),
        key=key or _fallback_key,
    )
    cap = slot_counts.get(BENCH)
    if cap is not None:
        room = cap - sum(1 for r in rows if r.locked and r.slot == BENCH)
        movable = movable[: max(room, 0)]
    return [r.yahoo_id for r in movable]


def _late_swap(
    rows: Sequence[RosterRow],
    page: TeamPage,
    current: Lineup,
    fallback: Lineup,
    playable: Collection[str],
    staying: Collection[str],
    order: Sequence[str],
    trial_assign: Callable[[set[str]], Lineup],
) -> ChoicePoint | None:
    """Pre-game choice point, only when there is something to decide.

    1. A swap is needed: ``fallback`` differs from ``current`` in an active place.
    2. Freed places exist: active places not held by a player who stays (can
       still play, or is locked).
    3. At least two playable bench players are eligible for them, directly or
       via a chain of moves: ``trial_assign(players)`` plans with only
       ``players`` playing, and a bench player is eligible if he and every
       staying player start.
    4. The fallback leaves at least one eligible player on BN.
    """
    if not any(
        current[r.yahoo_id] != fallback[r.yahoo_id]
        and (_is_active(current[r.yahoo_id]) or _is_active(fallback[r.yahoo_id]))
        for r in rows
    ):
        return None
    stays = {r.yahoo_id for r in rows if r.yahoo_id in staying or r.locked}
    freed = sum(
        n - sum(1 for pid in stays if current[pid] == slot)
        for slot, n in page.slot_counts.items()
        if _is_active(slot)
    )
    if freed <= 0:
        return None
    keep = set(staying)

    def fits(pid: str) -> bool:
        trial = trial_assign(keep | {pid})
        return all(_is_active(trial[p]) for p in keep | {pid})

    eligible = [
        pid for pid in order if current[pid] == BENCH and pid in playable and fits(pid)
    ]
    if len(eligible) < 2 or all(_is_active(fallback[pid]) for pid in eligible):
        return None
    return ChoicePoint(
        kind="late_swap",
        league_id=page.league_id,
        candidates=tuple(eligible),
        open_slots=freed,
    )


def _last_resort(
    lineup: Lineup,
    order: Sequence[str],
    benched: Collection[str],
    playable: set[str],
    held: set[str],
    assign: Callable[..., Lineup],
    strict: bool,
) -> tuple[Lineup, list[str]]:
    """Start hand-benched players only where nobody else can play.

    They go last in the order, so the greedy matching accepts one only if he
    adds an active player; the best-ranked of them come first.
    """
    if not benched:
        return lineup, []
    last = [p for p in order if p not in benched] + [p for p in order if p in benched]
    try:
        alt = assign(
            last,
            playing=playable | set(benched),
            hold=held - set(benched),
            strict=strict,
        )
    except ValueError:
        return lineup, []
    used = [p for p in last if p in benched and _is_active(alt[p])]
    return (alt, used) if used else (lineup, [])


def _plan(
    page: TeamPage,
    now: datetime,
    notes: NotesStore,
    today: date,
    saved: Lineup | None,
    priority: Sequence[str] | None,
    claude_bench: Sequence[str],
    pregame: bool,
    *,
    allowed_override: Mapping[str, tuple[str, ...]] | None = None,
    bench_filter: BenchFilter | None = None,
    top: Collection[str] = (),
    strict_pins: bool = False,
    order_key: OrderKey | None = None,
    starters: Collection[str] | None = None,
) -> Plan:
    """Plan one league's lineup.

    The agent fills slots; it never benches a starter who can play.
    ``starters`` is the user's lineup (``engine.manual.user_starters``: the
    agent's own earlier fills taken out, the starters it benched put back);
    None means everyone active on the page. Each of them who can play
    (protected) keeps an active place, though he may move to another slot to
    cover someone. Bench notes and kept manual benches still sit them.

    Priority: forced-start players, then the must-start players in this order:
    kept manual starts, protected starters already active, protected starters
    on BN (back from the agent's own cover, so only into a place a fill
    holds), and in pre-game every other starter who can still play; then
    ``priority``, then the fallback order.

    ``allowed_override`` replaces ``row.allowed_slots`` per player (roto pace).
    ``top`` players come right after the must-start players, ahead of
    ``priority`` (roto top-100). ``strict_pins``: the main assignment raises
    ValueError instead of dropping a BN pin (roto relaxes pace first).
    ``order_key`` replaces the fallback order (Yahoo rank) everywhere: roto
    passes its form-rank order (season and last-14-days rank).

    ``bench_filter(row)`` decides which ``claude_bench`` ids are honoured; the
    default (H2H) honours only players named by an active ``bench`` or
    ``guidance`` note. A protected starter needs such a note whatever the
    filter, and players the user started by hand are never benched on
    Claude's word.

    Last resort: an active place nobody else can fill (its starter is out, has
    no game, or it is empty) goes to the best player the user benched by hand
    (``kept.benched``), with warning ``kept_override:<id>``. Players benched by
    a note never are.

    Never raises for a lineup Yahoo shows (one within slot capacities): BN pins
    that make the plan infeasible are dropped.
    """
    rows = page.rows
    league = page.league_id
    slot_counts = page.slot_counts
    by_id = {r.yahoo_id: r for r in rows}
    norm = {r.yahoo_id: normalize_name(r.name) for r in rows}
    active_notes = notes.active(today, league)
    bench_notes = _named(active_notes, ("bench",))
    start_notes = _named(active_notes, ("start",))
    advice_notes = _named(active_notes, ("bench", "guidance"))
    current = lineup_of(page)

    can: set[str] = set()
    note_held: set[str] = set()  # could play, but a bench note sits him
    for r in rows:
        noted = norm[r.yahoo_id] in bench_notes
        if can_play(r, now, benched_by_note=noted):
            can.add(r.yahoo_id)
        elif noted and can_play(r, now, benched_by_note=False):
            note_held.add(r.yahoo_id)

    kept = kept_choices(saved, current, can)
    playable = can - kept.benched
    mine = (
        {pid for pid, slot in current.items() if _is_active(slot)}
        if starters is None
        else set(starters)
    )
    protected = (mine & playable) - {r.yahoo_id for r in rows if r.locked}

    if bench_filter is None:

        def bench_filter(r: RosterRow) -> bool:
            return norm[r.yahoo_id] in advice_notes

    advice_held = {
        pid
        for pid in claude_bench
        if pid in playable
        and pid not in kept.started
        and bench_filter(by_id[pid])
        and (pid not in protected or norm[pid] in advice_notes)
    }
    protected -= advice_held
    playable -= advice_held
    held = note_held | kept.benched | advice_held

    forced = {r.yahoo_id for r in rows if norm[r.yahoo_id] in start_notes}
    staying = (
        {pid for pid in playable if _is_active(current[pid])} if pregame else set()
    )
    must = (
        kept.started,
        {pid for pid in protected if _is_active(current[pid])},
        protected,
        staying,
    )
    slot_fixed = {r.yahoo_id for r in rows if r.locked or r.slot in IL_SLOTS}

    def assign(
        order: Sequence[str],
        playing: set[str] | None = None,
        hold: Collection[str] | None = None,
        strict: bool = False,
    ) -> Lineup:
        """best_assignment with held players pinned to BN; a pin that makes the
        plan infeasible is dropped, lowest priority first."""
        pins = _bench_held(
            rows, held if hold is None else hold, slot_counts, key=order_key
        )
        while True:
            try:
                return best_assignment(
                    rows,
                    slot_counts,
                    playable if playing is None else playing,
                    order,
                    dict.fromkeys(pins, BENCH),
                    now,
                    allowed_override=allowed_override,
                )
            except ValueError:
                if strict or not pins:
                    raise
                pins.pop()

    order = _priority(rows, priority, forced, must, top=top, key=order_key)
    lineup = assign(order, strict=strict_pins)
    lineup, overrides = _last_resort(
        lineup, order, kept.benched, playable, held, assign, strict_pins
    )

    # A note is applied only if the player would be placed differently
    # without it.
    applied: set[int] = set()
    if forced & playable:
        plain = assign(_priority(rows, priority, (), must, top=top, key=order_key))
        for pid in sorted(forced & playable):
            if _is_active(lineup[pid]) and not _is_active(plain[pid]):
                applied.update(start_notes[norm[pid]])
    for pid, by_name in (
        *((pid, bench_notes) for pid in sorted(note_held)),
        *((pid, advice_notes) for pid in sorted(advice_held)),
    ):
        if lineup[pid] != BENCH:
            continue  # his BN pin was dropped: the note changed nothing
        alt = assign(order, playing=playable | {pid}, hold=held - {pid})
        if _is_active(alt[pid]):
            applied.update(by_name.get(norm[pid], ()))

    fallback_order = _priority(rows, None, forced, top=top, key=order_key)
    choice = None
    if pregame:
        fallback = (
            lineup
            if priority is None
            else assign(_priority(rows, None, forced, must, top=top, key=order_key))
        )

        def trial_assign(players: set[str]) -> Lineup:
            return assign(sorted(players), playing=players)

        choice = _late_swap(
            rows,
            page,
            current,
            fallback,
            playable,
            staying,
            fallback_order,
            trial_assign,
        )
    else:
        keeps = kept.started | protected
        keep_order = (kept.started, must[1], protected)
        candidates = tuple(
            pid
            for pid in fallback_order
            if pid in playable and pid not in slot_fixed and pid not in keeps
        )
        places = sum(n for slot, n in slot_counts.items() if _is_active(slot))
        taken = sum(1 for pid in slot_fixed | keeps if _is_active(lineup[pid]))
        # A real choice: some benched candidate could start in a maximum
        # assignment that keeps the forced, kept and protected starts.
        if places > taken and any(
            _is_active(
                assign(
                    _priority(rows, [pid], forced, keep_order, top=top, key=order_key)
                )[pid]
            )
            for pid in candidates
            if lineup[pid] == BENCH
        ):
            choice = ChoicePoint(
                kind="overflow",
                league_id=league,
                candidates=candidates,
                open_slots=places - taken,
            )

    return Plan(
        league_id=league,
        lineup=lineup,
        choice=choice,
        kept=kept,
        notes_applied=tuple(str(i) for i in sorted(applied)),
        warnings=tuple(f"{KEPT_OVERRIDE}:{pid}" for pid in overrides),
    )


def plan_h2h(
    page: TeamPage,
    now: datetime,
    notes: NotesStore,
    today: date,
    saved: Lineup | None,
    priority: Sequence[str] | None = None,
    claude_bench: Sequence[str] = (),
    pregame: bool = False,
    starters: Collection[str] | None = None,
) -> Plan:
    return _plan(
        page, now, notes, today, saved, priority, claude_bench, pregame,
        starters=starters,
    )
