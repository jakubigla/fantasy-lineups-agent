"""The JSON packet Claude sees for each league with an open choice."""

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime

from lineups_agent.engine.notes import Note
from lineups_agent.models import BENCH, IL_SLOTS, LeagueInfo, Plan, RosterRow, TeamPage

__all__ = ["BUILD_HINT", "PacketItem", "build_packet", "packet_hash"]

BUILD_HINT = "use h2h-advisor analyze_week for this league's build"

# (league, page, plan, active notes, roto pace info or None[, BBM values or None])
PacketItem = (
    tuple[LeagueInfo, TeamPage, Plan, list[Note], dict | None]
    | tuple[LeagueInfo, TeamPage, Plan, list[Note], dict | None, Mapping[str, float] | None]
)


def _candidate(row: RosterRow, projected: Mapping[str, float] | None = None) -> dict:
    out = {
        "id": row.yahoo_id,
        "name": row.name,
        "team": row.nba_team,
        "allowed_slots": list(row.allowed_slots),
        "status": row.status,
        "tip": row.game.tip.isoformat() if row.game else None,
        "rank_current": row.rank_current,
        "rank_preseason": row.rank_preseason,
    }
    if projected and row.yahoo_id in projected:
        # BBM projection for this date; rounded so small reloads keep the packet hash.
        out["bbm_value"] = round(projected[row.yahoo_id], 2)
    return out


def _note_text(note: Note) -> str:
    parts = (
        [note.kind, note.player, note.text] if note.player else [note.kind, note.text]
    )
    return ": ".join(parts)


def _league_part(
    league: LeagueInfo,
    page: TeamPage,
    plan: Plan,
    notes: list[Note],
    pace: dict | None,
    projected: Mapping[str, float] | None = None,
) -> dict:
    if plan.choice is None:
        raise ValueError(f"plan for {league.league_id} has no choice point")
    rows = {r.yahoo_id: r for r in page.rows}
    candidates = set(plan.choice.candidates)
    part: dict = {
        "league_id": league.league_id,
        "name": league.name,
        "scoring": league.scoring,
    }
    if league.scoring == "h2h":
        part["build_hint"] = BUILD_HINT
    part.update(
        slot_counts=dict(page.slot_counts),
        kind=plan.choice.kind,
        open_slots=plan.choice.open_slots,
    )
    if plan.choice.slot_types:  # roto_margin: the slot types ahead of pace
        part["slot_types"] = list(plan.choice.slot_types)
    part.update(
        candidates=[
            _candidate(rows[pid], projected)
            for pid in plan.choice.candidates
            if pid in rows
        ],
        fixed=[
            {"id": pid, "name": rows[pid].name if pid in rows else pid, "slot": slot}
            for pid, slot in plan.lineup.items()
            if pid not in candidates and slot != BENCH and slot not in IL_SLOTS
        ],
        # Defensive: a note scoped to another league never reaches this one.
        notes=[_note_text(n) for n in notes if n.league in (None, league.league_id)],
    )
    if league.scoring == "roto" and pace is not None:
        part["pace"] = pace
    return part


def build_packet(items: list[PacketItem], now: datetime) -> dict:
    """One packet for all leagues; plans without a choice point are skipped."""
    return {
        "generated_at": now.isoformat(),
        "leagues": [
            _league_part(*item) for item in items if item[2].choice is not None
        ],
    }


def packet_hash(league_part: dict) -> str:
    """sha256 of the canonical JSON of one league's part, minus ``generated_at``."""
    body = {k: v for k, v in league_part.items() if k != "generated_at"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()
