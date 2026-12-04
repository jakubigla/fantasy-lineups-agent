"""Why each planned move happens, in one line per player, and the roster before and after.

Pure logic over the page just read, the plan, its moves and Claude's answer. It knows the
planners' rules (``h2h``, ``roto``, ``matching``, ``il_swaps``) but changes none: it only
names the rule a move follows, and says so plainly when no rule it knows explains one.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from lineups_agent.engine.eligibility import OUT_STATUSES, UNCERTAIN_STATUSES, can_play
from lineups_agent.engine.h2h import KEPT_OVERRIDE
from lineups_agent.engine.il_swaps import find_swaps
from lineups_agent.engine.notes import Note
from lineups_agent.engine.roto import FLOOR_SAT
from lineups_agent.models import BENCH, IL_SLOTS, Move, Plan, RosterRow, TeamPage
from lineups_agent.names import normalize_name

if TYPE_CHECKING:  # the engine never imports the adviser at run time
    from lineups_agent.adviser.claude import AdviceAnswer

__all__ = ["CLAUDE", "FIT", "Context", "detail_rows", "reasons"]

CLAUDE = "Claude: "  # starts a reason Claude's answer decided; the dashboard shows its why
FIT = "moved to fit the slots"  # no rule explains the move
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Context:
    """What the planners saw beside the page: the time, the user's lineup, the active
    notes, and (roto) the slot types ahead of games-played pace."""

    now: datetime
    starters: Collection[str] = frozenset()  # engine.manual.user_starters
    notes: Sequence[Note] = ()
    ahead: Collection[str] = frozenset()
    # Players Claude's answer put in or kept out of the lineup, against the same pass's
    # plan without the answer. The only ground for a reason that names Claude.
    by_claude: Collection[str] = frozenset()


def _active(slot: str) -> bool:
    return slot != BENCH and slot not in IL_SLOTS


def _rank(r: RosterRow) -> int | None:
    return r.rank_current if r.rank_current is not None else r.rank_preseason


def _rank_key(r: RosterRow) -> float:
    rank = _rank(r)
    return float("inf") if rank is None else rank


def _game(r: RosterRow) -> str:
    """His game and rank: "plays vs SAC 19:30 (rank 42)". The caller knows he has one."""
    assert r.game is not None
    opp = r.game.opponent
    where = f"at {opp[1:]}" if opp.startswith("@") else f"vs {opp}"
    rank = _rank(r)
    ranked = f" (rank {rank})" if rank is not None else ""
    return f"plays {where} {r.game.tip:%H:%M}{ranked}"


def _cannot(r: RosterRow, page: TeamPage, now: datetime) -> str | None:
    """Why ``r`` can't play on the page's date, or None if he can."""
    if r.status in OUT_STATUSES:
        return f"out: {r.status}"
    if r.game is None:
        return f"no game on {_DAYS[page.date.weekday()]}"
    if r.locked or r.game.tip <= now:
        return "his game has started"
    return None


def _names(rows: Sequence[RosterRow]) -> str:
    return ", ".join(r.name for r in rows)


class _Explainer:
    def __init__(
        self,
        page: TeamPage,
        plan: Plan,
        moves: Sequence[Move],
        answer: "AdviceAnswer | None",
        ctx: Context,
    ) -> None:
        self.page, self.ctx = page, ctx
        self.rows = {r.yahoo_id: r for r in page.rows}
        self.moves = [m for m in moves if m.yahoo_id in self.rows]
        self.moved = {m.yahoo_id: m for m in self.moves}
        applied = set(plan.notes_applied)
        self.notes: dict[str, list[Note]] = {}
        for n in ctx.notes:
            if str(n.id) in applied and n.player:
                self.notes.setdefault(normalize_name(n.player), []).append(n)
        self.partner: dict[str, str] = {}
        for s in find_swaps(page):
            if s.out_id in self.moved and s.il_id in self.moved:
                self.partner[s.out_id], self.partner[s.il_id] = s.il_id, s.out_id
        self.floor: dict[str, str] = {}
        self.overridden: set[str] = set()
        for w in plan.warnings:
            if w.startswith(f"{FLOOR_SAT}:"):
                _, pid, floor = w.split(":")
                self.floor[pid] = floor
            elif w.startswith(f"{KEPT_OVERRIDE}:"):
                self.overridden.add(w.split(":", 1)[1])
        # Claude's answer ranks the candidates of the plan's choice point.
        choice = plan.choice if answer is not None else None
        self.candidates = choice.candidates if choice else ()
        self.open_slots = choice.open_slots if choice else 0

    def plays(self, r: RosterRow) -> bool:
        return can_play(r, self.ctx.now, benched_by_note=False)

    def note(self, r: RosterRow, kinds: Collection[str]) -> str | None:
        for n in self.notes.get(normalize_name(r.name), ()):
            if n.kind in kinds:
                return f"your {n.kind} note: {n.text}"
        return None

    def into(self, slot: str) -> list[RosterRow]:
        """Players moving into ``slot``."""
        return [self.rows[m.yahoo_id] for m in self.moves if m.to_slot == slot]

    def comers(self) -> list[RosterRow]:
        """Players moving from BN or IL into an active slot."""
        return [
            self.rows[m.yahoo_id]
            for m in self.moves
            if _active(m.to_slot) and not _active(m.from_slot)
        ]

    def leavers(self) -> list[RosterRow]:
        """Players leaving an active slot for BN or IL who can't play."""
        return [
            self.rows[m.yahoo_id]
            for m in self.moves
            if _active(m.from_slot)
            and not _active(m.to_slot)
            and not self.plays(self.rows[m.yahoo_id])
        ]

    def reason(self, m: Move) -> str:
        r = self.rows[m.yahoo_id]
        if m.to_slot in IL_SLOTS:
            return self.to_il(r, m)
        if m.from_slot in IL_SLOTS:
            return self.from_il(r, m)
        if m.to_slot == BENCH:
            return self.benched(r, m)
        if m.from_slot == BENCH:
            return self.started(r, m)
        return self.shuffled(r, m)

    def to_il(self, r: RosterRow, m: Move) -> str:
        cause = _cannot(r, self.page, self.ctx.now) or "out"
        partner = self.partner.get(r.yahoo_id)
        if partner is None:
            return f"{cause}, into {m.to_slot}"
        return f"IL swap: {cause}, into {m.to_slot} for {self.rows[partner].name}"

    def from_il(self, r: RosterRow, m: Move) -> str:
        partner = self.partner.get(r.yahoo_id)
        swap = (
            f"IL swap: back from {m.from_slot} for {self.rows[partner].name}"
            if partner is not None
            else f"back from {m.from_slot}"
        )
        if _active(m.to_slot) and self.plays(r):
            return f"{swap}; {_game(r)}"
        return f"{swap}, to {m.to_slot}"

    def benched(self, r: RosterRow, m: Move) -> str:
        cause = _cannot(r, self.page, self.ctx.now)
        if cause is not None:
            return cause
        note = self.note(r, ("bench", "guidance"))
        if note is not None:
            return note
        if r.yahoo_id in self.ctx.by_claude:
            picks = [c for c in self.comers() if c.yahoo_id in self.ctx.by_claude]
            return f"{CLAUDE}picked {_names(picks)} over him" if picks else f"{CLAUDE}benched him"
        if r.yahoo_id in self.floor:
            rank = _rank(r)
            ranked = f"rank {rank}" if rank is not None else "no rank"
            return f"below the top-{self.floor[r.yahoo_id]} rank floor ({ranked})"
        if r.yahoo_id in self.ctx.starters:
            return FIT  # the planners never bench a starter who plays on their own
        if not self.into(m.from_slot) and m.from_slot in self.ctx.ahead:
            return f"{m.from_slot} is ahead of games-played pace"
        comers = [c for c in self.comers() if self.plays(c)]  # not one parked in an empty slot
        back = [c for c in comers if c.yahoo_id in self.ctx.starters]
        if back:
            return f"your starter {_names(back)} plays again"
        if comers and all(_rank_key(c) < _rank_key(r) for c in comers):
            return f"ranked behind {_names(comers)}, who start"
        return FIT

    def started(self, r: RosterRow, m: Move) -> str:
        if not self.plays(r):
            cause = _cannot(r, self.page, self.ctx.now)
            return f"{cause}; parked in an empty {m.to_slot}: the bench is full"
        if r.yahoo_id in self.overridden:
            return f"you benched him, but nobody else can fill {m.to_slot}; {_game(r)}"
        note = self.note(r, ("start",))
        if note is not None:
            return f"{note}; {_game(r)}"
        if r.yahoo_id in self.ctx.by_claude:
            among = (
                f" among {len(self.candidates)} for {self.open_slots} open slot(s)"
                if r.yahoo_id in self.candidates
                else ""
            )
            return f"{CLAUDE}picked him{among}; {_game(r)}"
        if r.yahoo_id in self.ctx.starters:
            return f"your starter, back in; {_game(r)}"
        return f"{_game(r)}; {self.opening()}"

    def opening(self) -> str:
        """Why an active place was free for a player who starts."""
        out = self.leavers()
        if len(out) == 1:
            return f"fills in for {out[0].name} ({_cannot(out[0], self.page, self.ctx.now)})"
        if out:  # each leaver's own reason is on his own row
            return f"fills one of {len(out)} places freed by players who can't play"
        held = sum(1 for x in self.page.rows if _active(x.slot))
        places = sum(n for s, n in self.page.slot_counts.items() if _active(s))
        if held < places:
            return "an active slot was empty"
        return FIT

    def shuffled(self, r: RosterRow, m: Move) -> str:
        if r.status in UNCERTAIN_STATUSES:
            return (
                f"{r.status}: moved to {m.to_slot}, where a bench player who tips later "
                "can cover him"
            )
        takers = self.into(m.from_slot)
        if takers:
            return f"moves to {m.to_slot} so {_names(takers)} fits at {m.from_slot}"
        if m.from_slot in self.ctx.ahead and r.yahoo_id not in self.ctx.starters:
            return f"{m.from_slot} is ahead of games-played pace"
        return FIT


def reasons(
    page: TeamPage,
    plan: Plan,
    moves: Sequence[Move],
    answer: "AdviceAnswer | None",
    ctx: Context,
) -> dict[str, str]:
    """One short reason per moved player (yahoo id -> line). A reason Claude's answer
    decided starts with ``CLAUDE``; one no rule explains is ``FIT``."""
    ex = _Explainer(page, plan, moves, answer, ctx)
    return {m.yahoo_id: ex.reason(m) for m in ex.moves}


def detail_rows(page: TeamPage, lineup: Mapping[str, str]) -> list[dict]:
    """Every roster row with its slot before (the page) and after (``lineup``)."""
    return [
        {
            "id": r.yahoo_id,
            "name": r.name,
            "team": r.nba_team,
            "status": r.status,
            "opponent": r.game.opponent if r.game else None,
            "tip": r.game.tip.isoformat() if r.game else None,
            "locked": r.locked,
            "rank": _rank(r),
            "allowed": list(r.allowed_slots),
            "before": r.slot,
            "after": lineup.get(r.yahoo_id, r.slot),
        }
        for r in page.rows
    ]
