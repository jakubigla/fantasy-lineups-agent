"""Roto lineup planner: H2H rules plus the top-100 rule, a rank floor sized by
the league, and games-played pace.

As in H2H, a starter who can play is never benched; these rules only decide
who fills an open slot. Top players (by Yahoo rank) fill first. Players ranked
below the floor never move into an active slot; other players may not take a
slot whose type is ahead of the games-played pace. Both are per-player
allowed-slot overrides on the shared H2H planner. Pure logic.
"""

import math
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

__all__ = [
    "FLOOR_RELAXED",
    "FLOOR_SAT",
    "PACE_BEHIND",
    "MissingRanks",
    "form_rank",
    "is_top",
    "plan_roto",
    "rank_floor",
    "season_fraction",
    "slot_pace",
]

PACE_UNKNOWN = "pace_unknown"
PACE_RELAXED = "pace_relaxed"
FLOOR_RELAXED = "floor_relaxed"
FLOOR_SAT = "floor_sat"  # floor_sat:<id>:<floor>
PACE_BEHIND = "pace_behind"  # pace_behind:<slot>:<played>:<expected>:<limit>


_Override = dict[str, tuple[str, ...]]  # yahoo id -> allowed slots


@dataclass(frozen=True)
class _Solved:
    plan: Plan
    override: _Override
    restricted: _Override  # still restricted after any relaxing
    relaxed: bool  # a pace restriction was lifted
    floor_relaxed: bool  # a floor restriction was lifted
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


def rank_floor(teams: int | None, slot_counts: Mapping[str, int], cfg: RotoConfig) -> int | None:
    """Worst Yahoo rank that may move into an active slot:
    ``max(top_n, ceil(floor_factor * teams * active slots))``. None (no floor)
    when the league size is unknown."""
    if teams is None:
        return None
    active = sum(n for s, n in slot_counts.items() if _is_active(s))
    return max(cfg.top_n, math.ceil(cfg.floor_factor * teams * active))


def form_rank(row: RosterRow, use_preseason: bool) -> float | None:
    """How good a non-top player is now: the mean of the season and last-14-days
    per-game ranks (either one alone if the other is missing), else the preseason
    rank. In the preseason weeks: the preseason rank, else the current one."""
    if use_preseason:
        return row.rank_preseason if row.rank_preseason is not None else row.rank_current
    ranks = [r for r in (row.rank_current, row.rank_l14) if r is not None]
    if ranks:
        return sum(ranks) / len(ranks)
    return row.rank_preseason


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
        s for s, ahead in pace.items() if ahead and s in page.slot_counts and _is_active(s)
    )


def _behind_slots(
    league: LeagueInfo,
    gp: Mapping[str, tuple[int, int]],
    today: date,
    tolerance: float,
) -> dict[str, tuple[int, int, int]]:
    """Slot type -> (played, expected by now, limit) for slot types more than
    ``tolerance`` behind pace; empty if the pace can't be computed."""
    if league.season_start is None or league.season_end is None:
        return {}
    fraction = season_fraction(today, league.season_start, league.season_end)
    return {
        slot: (played, round(fraction * limit), limit)
        for slot, (played, limit) in gp.items()
        if limit > 0 and played / limit < fraction - tolerance
    }


def _form_key(
    top: Collection[str], below: Collection[str], use_preseason: bool
) -> Callable[[RosterRow], tuple]:
    """Order key: top players by rank, then players above the floor, then those
    below it, each by form rank (no rank last), then by rank."""

    def key(r: RosterRow) -> tuple:
        if r.yahoo_id in top:
            return (0, 0.0, *_fallback_key(r))
        form = form_rank(r, use_preseason)
        group = 2 if r.yahoo_id in below else 1
        return (group, form if form is not None else math.inf, *_fallback_key(r))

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
    starters: Collection[str] | None = None,
    added: Collection[str] = (),
) -> Plan:
    """Plan one roto league's lineup.

    - The user's starters (``starters``, as in H2H; None: everyone active on
      the page) and hand starts who can play keep an active slot: the rules
      below only pick who fills an open one. Such a starter skips the floor; he
      takes a slot that isn't ahead of pace, or keeps his own, whichever lets
      more players play; another ahead slot only when that keeps more of the
      user's starters playing.
    - Top players fill open slots like in H2H, ahead of every non-top player.
    - Non-top players are ordered by ``form_rank`` (season and last-14-days
      per-game rank; the preseason rank in the preseason weeks).
    - Rank floor (``rank_floor``, sized by ``league.num_teams``): a player whose
      form rank is below it (or who has no rank) never moves into an active slot, and
      plans after every player above it. Exempt: forced-start notes, the
      user's starters, and ``added`` (players an add kept who show on the roster
      on this fantasy date, ``runner.agent_added``, #133, #140), who fill an open
      slot by form like a player above it, never past pace; a below-floor player
      the agent started itself (not in ``starters``) goes back to BN. Each one
      who sits while a slot is open (empty, or held by someone who can't play)
      gets a warning ``floor_sat:<id>:<floor>``, and each slot type he could
      have filled that is more than
      ``behind_tolerance`` behind pace gets
      ``pace_behind:<slot>:<played>:<expected>:<limit>``. The floor is lifted
      (warning ``floor_relaxed``) only when Yahoo's BN can't hold everyone,
      after every pace restriction.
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

    floor = rank_floor(league.num_teams, page.slot_counts, cfg)
    below: set[str] = set()
    if floor is not None:
        for r in rows:
            form = form_rank(r, use_preseason)
            if r.yahoo_id not in top and r.yahoo_id not in added and (form is None or form > floor):
                below.add(r.yahoo_id)
    order_key = _form_key(top, below, use_preseason)
    current = {r.yahoo_id: r.slot for r in rows}
    mine = (
        {pid for pid, slot in current.items() if _is_active(slot)}
        if starters is None
        else set(starters)
    )
    if saved is not None:  # hand starts: BN when the agent saved, active now
        mine |= {
            pid for pid, slot in current.items() if _is_active(slot) and saved.get(pid) == BENCH
        }

    warnings: list[str] = []
    ahead = _ahead_slots(page, league, gp, today, cfg.pace_tolerance)
    if ahead is None:
        warnings.append(PACE_UNKNOWN)
        ahead = frozenset()

    # Per-player allowed slots under the pace rule and the rank floor.
    restricted: dict[str, tuple[str, ...]] = {}  # pace only
    floored: dict[str, tuple[str, ...]] = {}  # below the floor (maybe pace too)
    exempt: dict[str, tuple[str, ...]] = {}  # started: may keep the current slot
    # The user's starters: off ahead slots if possible, else in their own.
    guarded: dict[str, tuple[str, ...]] = {}
    guarded_own: dict[str, tuple[str, ...]] = {}
    by_note: dict[str, tuple[str, ...]] = {}  # forced start: not restricted
    for r in sorted(rows, key=order_key):
        if (
            (not ahead and not below)
            or r.locked
            or r.slot in IL_SLOTS
            or r.yahoo_id in top
            or not can_play(r, now, benched_by_note=False)
        ):
            continue
        started = _is_active(r.slot) and (
            pregame or (saved is not None and saved.get(r.yahoo_id) == BENCH)
        )
        if r.yahoo_id in mine:  # the floor never benches the user's starter
            off = tuple(s for s in r.allowed_slots if s not in ahead)
            if off != r.allowed_slots:
                guarded[r.yahoo_id] = off
                own = tuple(s for s in r.allowed_slots if s not in ahead or s == r.slot)
                if own != r.allowed_slots:
                    guarded_own[r.yahoo_id] = own
            continue
        paced = tuple(s for s in r.allowed_slots if s not in ahead or (started and s == r.slot))
        allowed = tuple(s for s in paced if not _is_active(s)) if r.yahoo_id in below else paced
        if allowed == r.allowed_slots:
            continue
        if norm[r.yahoo_id] in forced:
            by_note[r.yahoo_id] = allowed
        elif r.yahoo_id in below:
            floored[r.yahoo_id] = allowed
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
            starters=mine,
        )

    able = {r.yahoo_id for r in rows if can_play(r, now, benched_by_note=False)}

    def kept_on(plan: Plan) -> tuple[int, int]:
        """(the user's starters playing, players playing)."""
        on = {pid for pid in able if _is_active(plan.lineup[pid])}
        return len(on & mine), len(on)

    def solve(prio: Sequence[str] | None, lift: Collection[str]) -> _Solved:
        """Plan with the pace restriction except for ``lift``, and the floor.
        If the lineup doesn't fit, lift the best-ranked pace restrictions one at
        a time, then the floor ones, with every BN pin kept; only with both
        fully lifted may BN pins drop. The user's starters stay off ahead slots
        unless that benches one of them."""
        paced = [(k, v) for k, v in restricted.items() if k not in lift]
        items = paced + list(floored.items())
        attempts = [(n, True) for n in range(len(items) + 1)] + [(len(items), False)]
        for i, (lifted, strict) in enumerate(attempts):
            left = dict(items[lifted:])
            # Off ahead slots, then in his own; the most players playing wins.
            # Any slot only if that keeps more of the user's starters playing.
            tiers = [guarded, guarded_own, {}] if guarded else [{}]
            best: tuple[Plan, _Override] | None = None
            for n, tier in enumerate(tiers):
                override = {**exempt, **tier, **left}
                try:
                    plan = run(prio, override, strict)
                except ValueError:
                    continue
                better = best is None or (
                    kept_on(plan)[0] > kept_on(best[0])[0]
                    if n == 2
                    else kept_on(plan) > kept_on(best[0])
                )
                if better:
                    best = (plan, override)
            if best is None:
                if i == len(attempts) - 1:
                    raise ValueError(f"{page.league_id}: no lineup fits")
                continue
            plan, override = best
            return _Solved(
                plan,
                override,
                left,
                relaxed=min(lifted, len(paced)) > 0,
                floor_relaxed=lifted > len(paced),
                strict=strict,
            )
        raise AssertionError("unreachable")

    def margin(fb: _Solved) -> ChoicePoint | None:
        """roto_margin over the fallback plan, or None."""
        if pregame:
            return None
        candidates: list[str] = []
        types: set[str] = set()
        for pid in fb.restricted:
            if pid in floored:
                continue  # below the floor: not a marginal call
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
    if solved.floor_relaxed:
        warnings.append(FLOOR_RELAXED)

    # Floor sits: players below it who would start without it, and the slot
    # types they could have filled that are well behind pace.
    behind = _behind_slots(league, gp, today, cfg.behind_tolerance)
    reported: set[str] = set()
    can = {r.yahoo_id for r in rows if can_play(r, now, benched_by_note=False)}

    def playing(lineup: Lineup) -> int:
        return sum(1 for pid in can if _is_active(lineup[pid]))

    for pid in floored:
        if pid not in solved.restricted or plan.lineup[pid] != BENCH:
            continue
        if pid in plan.kept.benched:
            continue  # benched by hand
        trial = run(
            priority,
            {k: v for k, v in solved.override.items() if k != pid},
            solved.strict,
        )
        # Only a slot left open (empty, or held by someone who can't play).
        if not _is_active(trial.lineup[pid]) or playing(trial.lineup) <= playing(plan.lineup):
            continue
        warnings.append(f"{FLOOR_SAT}:{pid}:{floor}")
        for s in by_id[pid].allowed_slots:
            if s in behind and s not in reported:
                reported.add(s)
                played, expected, limit = behind[s]
                warnings.append(f"{PACE_BEHIND}:{s}:{played}:{expected}:{limit}")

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
