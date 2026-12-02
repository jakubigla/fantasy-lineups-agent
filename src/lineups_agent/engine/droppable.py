"""The droppable list: per league, the players the owner lets the agent drop (ADR 0002).

A local JSON file beside the notes. Nothing here touches Yahoo. An entry lasts until the
owner removes it, or through its ``until`` fantasy date when one is given.
"""

import json
import os
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from lineups_agent.names import normalize_name

AddedBy = Literal["owner", "agent"]


@dataclass(frozen=True)
class Droppable:
    id: int
    league: str
    player: str
    added_by: AddedBy
    until: date | None = None


class DroppableStore:
    def __init__(self, path: Path):
        self._path = path

    def _load(self) -> tuple[list[Droppable], int]:
        if not self._path.exists():
            return [], 1
        raw = json.loads(self._path.read_text())
        entries = [
            Droppable(
                id=e["id"],
                league=e["league"],
                player=e["player"],
                added_by=e["added_by"],
                until=date.fromisoformat(e["until"]) if e["until"] else None,
            )
            for e in raw["droppable"]
        ]
        return entries, raw["next_id"]

    def _save(self, entries: list[Droppable], next_id: int) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "droppable": [
                {**asdict(e), "until": e.until.isoformat() if e.until else None} for e in entries
            ],
            "next_id": next_id,
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, self._path)

    def _put(self, league: str, player: str, added_by: AddedBy, until: date | None) -> Droppable:
        """Add an entry; one already there for this league and player is replaced in place."""
        if not league.isdigit():
            raise ValueError(f"league must be a Yahoo league id (digits), got {league!r}")
        if not player.strip():
            raise ValueError("player is required")
        entries, next_id = self._load()
        key = normalize_name(player)
        old = next(
            (e for e in entries if e.league == league and normalize_name(e.player) == key), None
        )
        if old is None:
            entry = Droppable(next_id, league, player.strip(), added_by, until)
            self._save([*entries, entry], next_id + 1)
        else:
            entry = Droppable(old.id, league, player.strip(), added_by, until)
            self._save([entry if e is old else e for e in entries], next_id)
        return entry

    def add(self, league: str, player: str, today: date, until: date | None = None) -> Droppable:
        """The owner marks a player droppable in one league, for good or through ``until``."""
        if until is not None and until < today:
            raise ValueError(f"until {until.isoformat()} is already past")
        return self._put(league, player, "owner", until)

    def mark_agent_added(self, league: str, name: str) -> Droppable:
        """A player the agent added joins that league's list, until the owner removes him."""
        return self._put(league, name, "agent", None)

    def remove(self, id: int) -> bool:
        entries, next_id = self._load()
        kept = [e for e in entries if e.id != id]
        if len(kept) == len(entries):
            return False
        self._save(kept, next_id)
        return True

    def all(self, today: date) -> list[Droppable]:
        """Every entry still in force on fantasy date ``today``, in every league."""
        entries, _ = self._load()
        return [e for e in entries if e.until is None or e.until >= today]

    def droppable(self, league: str, today: date) -> list[Droppable]:
        """The players the agent may drop in ``league`` on fantasy date ``today``."""
        return [e for e in self.all(today) if e.league == league]
