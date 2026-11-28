"""User notes (bench / start / guidance) with expiry, stored as JSON."""

import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from lineups_agent.names import normalize_name

Kind = Literal["bench", "start", "guidance"]
_KINDS = ("bench", "start", "guidance")
_TODAY_RE = re.compile(r"\b(tonight|today)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Note:
    id: int
    kind: Kind
    player: str | None
    league: str | None
    text: str
    created: date
    until: date


class NotesStore:
    def __init__(self, path: Path):
        self._path = path

    def _load(self) -> tuple[list[Note], int]:
        if not self._path.exists():
            return [], 1
        raw = json.loads(self._path.read_text())
        notes = [
            Note(
                id=n["id"],
                kind=n["kind"],
                player=n.get("player"),
                league=n.get("league"),
                text=n["text"],
                created=date.fromisoformat(n["created"]),
                until=date.fromisoformat(n["until"]),
            )
            for n in raw.get("notes", [])
        ]
        next_id = raw.get("next_id", max((n.id for n in notes), default=0) + 1)
        return notes, max(next_id, max((n.id for n in notes), default=0) + 1)

    def _save(self, notes: list[Note], next_id: int) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "notes": [
                {
                    **asdict(n),
                    "created": n.created.isoformat(),
                    "until": n.until.isoformat(),
                }
                for n in notes
            ],
            "next_id": next_id,
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, self._path)

    def all(self, today: date) -> list[Note]:
        """Every stored note that has not expired, whatever its league or start date."""
        notes, _ = self._load()
        return [n for n in notes if n.until >= today]

    def active(self, today: date, league: str) -> list[Note]:
        notes, _ = self._load()
        return [
            n
            for n in notes
            if n.until >= today and n.created <= today and n.league in (None, league)
        ]

    def add(
        self,
        kind: str,
        player: str | None,
        league: str | None,
        text: str,
        today: date,
        until: date | None = None,
    ) -> Note:
        if kind not in _KINDS:
            raise ValueError(f"invalid note kind: {kind!r}")
        if kind in ("bench", "start") and not player:
            raise ValueError(f"{kind} notes require a player")
        if until is None:
            short = kind in ("bench", "start") and _TODAY_RE.search(text)
            until = today if short else today + timedelta(days=14)
        notes, next_id = self._load()
        note = Note(next_id, kind, player, league, text, today, until)  # type: ignore[arg-type]
        self._save([*notes, note], next_id + 1)
        return note

    def remove(self, id: int) -> bool:
        notes, next_id = self._load()
        kept = [n for n in notes if n.id != id]
        if len(kept) == len(notes):
            return False
        self._save(kept, next_id)
        return True

    def _players(self, kind: str, today: date, league: str) -> set[str]:
        return {
            normalize_name(n.player)
            for n in self.active(today, league)
            if n.kind == kind and n.player
        }

    def benched(self, today: date, league: str) -> set[str]:
        return self._players("bench", today, league)

    def forced_start(self, today: date, league: str) -> set[str]:
        return self._players("start", today, league)
