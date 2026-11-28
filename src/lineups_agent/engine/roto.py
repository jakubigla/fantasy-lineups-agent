"""Roto lineup planner: H2H rules plus the top-100 rule and games-played pace.

Top players (by Yahoo rank) are planned exactly like H2H. Other players may
not take a slot whose type is ahead of the games-played pace; that is done with
a per-player allowed-slot override on the shared H2H planner. Pure logic.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime

from lineups_agent.config import RotoConfig
from lineups_agent.engine.eligibility import can_play
from lineups_agent.engine.h2h import _fallback_key, _is_active, _named, _plan
from lineups_agent.engine.notes import NotesStore
from lineups_agent.models import (
    BENCH,
    IL_SLOTS,
    ChoicePoint,
    LeagueInfo,
    Lineup,
    Plan,
    RosterRow,
    TeamPage,
)
from lineups_agent.names import normalize_name

__all__ = ["MissingRanks", "is_top", "plan_roto", "season_fraction", "slot_pace"]

PACE_UNKNOWN = "pace_unknown"
PACE_RELAXED = "pace_relaxed"


_Override = dict[str, tuple[str, ...]]  # yahoo id -> allowed slots


@dataclass(frozen=True)
class _Solved:
    plan: Plan
    override: _Override
    restricted: _Override  # still restricted after any relaxing
    relaxed: bool
    strict: bool  # planned with every BN pin kept


class MissingRanks(ValueError):
    """No current rank on any non-IL row while the current rank is in use.

    "No ranks" must never read as "nobody is top-100": the caller keeps the
    current lineup and alerts.
    """


def season_fraction(today: date, start: date, end: date) -> float:
    """Share of the season elapsed on ``today``, clamped to [0, 1]."""
    span = (end - start).days
    if span <= 0:
        return 1.0 if today >= end else 0.0
    return min(max((today - start).days / span, 0.0), 1.0)


def slot_pace(
    gp: Mapping[str, tuple[int, int]], fraction: float, tolerance: float
) -> dict[str, bool]:
    """Slot type -> ahead of pace: ``played / limit > fraction + tolerance``.

    A slot with no games left to use (limit 0) counts as ahead.
    """
    return {
        slot: played / limit > fraction + tolerance if limit > 0 else True
        for slot, (played, limit) in gp.items()
    }


def is_top(row: RosterRow, top_n: int, use_preseason: bool) -> bool:
    """Top-``top_n`` by preseason rank while ``use_preseason``, else by current
    rank. A missing rank is not top."""
    rank = row.rank_preseason if use_preseason else row.rank_current
    return rank is not None and rank <= top_n


def _week(league: LeagueInfo, today: date) -> int | None:
    if league.week is not None:
        return league.week
    if league.season_start is None:
        return None
    return (today - league.season_start).days // 7 + 1


def _ahead_slots(
    page: TeamPage,
    league: LeagueInfo,
    gp: Mapping[str, tuple[int, int]],
    today: date,
    tolerance: float,
) -> frozenset[str] | None:
    """Active slot types of the page that are ahead of pace; None if the pace
    can't be computed (season dates or games played unknown). Pace keys that
    aren't active slots of the page are ignored; an active slot with no entry
    is not ahead."""
    if league.season_start is None or league.season_end is None or not gp:
        return None
    fraction = season_fraction(today, league.season_start, league.season_end)
    pace = slot_pace(gp, fraction, tolerance)
    return frozenset(
        s
        for s, ahead in pace.items()
        if ahead and s in page.slot_counts and _is_active(s)
    )


def _projected_key(
    top: Collection[str], projected: Mapping[str, float]
) -> Callable[[RosterRow], tuple]:
    """Order key: top players by rank, then projected non-top players by BBM
    value (highest first), then unprojected ones by rank."""

    def key(r: RosterRow) -> tuple:
        if r.yahoo_id in top:
            return (0, 0, 0.0, *_fallback_key(r))
        value = projected.get(r.yahoo_id)
        if value is None:
            return (1, 1, 0.0, *_fallback_key(r))
        return (1, 0, -value, *_fallback_key(r))

    return key


def plan_roto(
    page: TeamPage,
    league: LeagueInfo,
    gp: Mapping[str, tuple[int, int]],
    now: datetime,
    today: date,
    notes: NotesStore,
    saved: Lineup | None,
    cfg: RotoConfig,
    priority: Sequence[str] | None = None,
    claude_bench: Sequence[str] = (),
    pregame: bool = False,
    projected: Mapping[str, float] | None = None,
) -> Plan:
    """Plan one roto league's lineup.

    - Top players start like in H2H, ahead of every non-top player.
    - Non-top players who can play may not take a slot type that is ahead of
      pace. Exempt: forced-start notes (full eligibility), and players already
      started (a kept manual start, or a starter in a pre-game check), who may
      keep their current slot but not move into another ahead slot.
    - Bench notes beat the top rule (as in H2H). ``claude_bench`` is honoured
      for non-top players, and for top players only with a bench or guidance
      note behind it (as in H2H).
    - If Yahoo's BN can't hold everyone the pace rule sits, the restriction is
      lifted for the best-ranked restricted players until the lineup fits
      (warning ``pace_relaxed``). Pace is relaxed before any BN pin (bench
      note, kept manual bench, honoured ``claude_bench``) is dropped.
    - Unknown pace (season dates or games played missing): no slot type is
      ahead (warning ``pace_unknown``).
    - Choice point ``roto_margin`` (day passes only) when at least two non-top
      players eligible for an ahead slot type sit only because of pace;
      ``open_slots`` is how many of them could start at once. With an answer
      (``priority`` given), the candidates Claude ranks first, up to
      ``open_slots`` and skipping the ones in ``claude_bench``, may take ahead
      slots. Otherwise the H2H choice points apply, without pace-blocked
      players among the overflow candidates.

    ``projected`` (yahoo id -> BBM daily value) orders non-top players instead
    of Yahoo rank: highest value first, unprojected players after every
    projected one (then by rank). Top players keep the rank order and stay
    first. None plans by rank alone.

    Preseason weeks use ``rank_preseason``, or ``rank_current`` if no non-IL
    row has a preseason rank. Raises ``MissingRanks`` when the rank in use is
    missing on every non-IL row.
    """
    rows = page.rows
    week = _week(league, today)
    use_preseason = week is not None and week <= cfg.preseason_weeks
    ranked = [r for r in rows if r.slot not in IL_SLOTS]
    if use_preseason and ranked and all(r.rank_preseason is None for r in ranked):
        use_preseason = False
    if not use_preseason and ranked and all(r.rank_current is None for r in ranked):
        raise MissingRanks(f"{page.league_id}: no current rank on any player")

    top = {r.yahoo_id for r in rows if is_top(r, cfg.top_n, use_preseason)}
    active_notes = notes.active(today, page.league_id)
    forced = _named(active_notes, ("start",))
    advice = _named(active_notes, ("bench", "guidance"))
    norm = {r.yahoo_id: normalize_name(r.name) for r in rows}

    def bench_filter(r: RosterRow) -> bool:
        return r.yahoo_id not in top or norm[r.yahoo_id] in advice

    order_key = _projected_key(top, projected) if projected is not None else None

    warnings: list[str] = []
    ahead = _ahead_slots(page, league, gp, today, cfg.pace_tolerance)
    if ahead is None:
        warnings.append(PACE_UNKNOWN)
        ahead = frozenset()

    # Per-player allowed slots under the pace rule.
    restricted: dict[str, tuple[str, ...]] = {}
    exempt: dict[str, tuple[str, ...]] = {}  # started: may keep the current slot
    by_note: dict[str, tuple[str, ...]] = {}  # forced start: not restricted
    for r in sorted(rows, key=order_key or _fallback_key):
        if (
            not ahead
            or r.locked
            or r.slot in IL_SLOTS
            or r.yahoo_id in top
            or not can_play(r, now, benched_by_note=False)
        ):
            continue
        started = _is_active(r.slot) and (
            pregame or (saved is not None and saved.get(r.yahoo_id) == BENCH)
        )
        allowed = tuple(
            s for s in r.allowed_slots if s not in ahead or (started and s == r.slot)
        )
        if allowed == r.allowed_slots:
            continue
        if norm[r.yahoo_id] in forced:
            by_note[r.yahoo_id] = allowed
        else:
            (exempt if started else restricted)[r.yahoo_id] = allowed

    by_id = {r.yahoo_id: r for r in rows}

    def run(prio: Sequence[str] | None, override: _Override, strict: bool) -> Plan:
        return _plan(
            page,
            now,
            notes,
            today,
            saved,
            prio,
            claude_bench,
            pregame,
            allowed_override=override,
            bench_filter=bench_filter,
            top=top,
            strict_pins=strict,
            order_key=order_key,
        )

    def solve(prio: Sequence[str] | None, lift: Collection[str]) -> _Solved:
        """Plan with the pace restriction except for ``lift``. If the lineup
        doesn't fit, lift the best-ranked restrictions one at a time with every
        BN pin kept; only with pace fully lifted may BN pins drop."""
        items = [(k, v) for k, v in restricted.items() if k not in lift]
        attempts = [(n, True) for n in range(len(items) + 1)] + [(len(items), False)]
        for i, (lifted, strict) in enumerate(attempts):
            left = dict(items[lifted:])
            override = {**exempt, **left}
            try:
                plan = run(prio, override, strict)
            except ValueError:
                if i == len(attempts) - 1:
                    raise
                continue
            return _Solved(plan, override, left, lifted > 0, strict)
        raise AssertionError("unreachable")

    def margin(fb: _Solved) -> ChoicePoint | None:
        """roto_margin over the fallback plan, or None."""
        if pregame:
            return None
        candidates: list[str] = []
        types: set[str] = set()
        for pid in fb.restricted:
            eligible = ahead & set(by_id[pid].allowed_slots)
            if fb.plan.lineup[pid] != BENCH or not eligible:
                continue
            if pid in fb.plan.kept.benched:
                continue  # benched by hand: not Claude's marginal call
            lifted = {k: v for k, v in fb.override.items() if k != pid}
            trial = run(None, lifted, fb.strict)
            if _is_active(trial.lineup[pid]):
                candidates.append(pid)
                types |= eligible
        if len(candidates) < 2:
            return None
        # How many of them could start at once with pace lifted for all.
        free = {k: v for k, v in fb.override.items() if k not in candidates}
        trial = run(None, free, fb.strict)
        return ChoicePoint(
            kind="roto_margin",
            league_id=page.league_id,
            candidates=tuple(candidates),
            open_slots=sum(1 for pid in candidates if _is_active(trial.lineup[pid])),
            slot_types=tuple(sorted(types)),
        )

    solved = solve(None, ())
    choice = margin(solved)
    if priority is not None and choice is not None:
        picks = [
            pid
            for pid in dict.fromkeys(priority)
            if pid in choice.candidates and pid not in claude_bench
        ]
        solved = solve(priority, picks[: choice.open_slots])
    elif priority is not None:
        solved = solve(priority, ())
    plan = solved.plan
    if solved.relaxed:
        warnings.append(PACE_RELAXED)

    # A start note that only beat pace changed the lineup too.
    applied = set(plan.notes_applied)
    for pid, allowed in by_note.items():
        if not _is_active(plan.lineup[pid]):
            continue
        try:
            trial = run(priority, {**solved.override, pid: allowed}, solved.strict)
        except ValueError:
            continue
        if not _is_active(trial.lineup[pid]):
            applied.update(str(i) for i in forced[norm[pid]])
    plan = replace(plan, notes_applied=tuple(sorted(applied, key=int)))

    if choice is None and plan.choice is not None and plan.choice.kind == "overflow":
        # Players pace keeps out of every active slot aren't overflow candidates.
        blocked = {
            pid
            for pid, allowed in solved.restricted.items()
            if not any(_is_active(s) for s in allowed)
        }
        kept = tuple(pid for pid in plan.choice.candidates if pid not in blocked)
        choice = replace(plan.choice, candidates=kept) if kept else None
    elif choice is None:
        choice = plan.choice
    plan = replace(plan, choice=choice)

    # Keep the H2H planner's warnings (kept_override) ahead of the pace ones.
    return replace(plan, warnings=(*plan.warnings, *warnings))
