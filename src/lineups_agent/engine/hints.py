"""The owner's who-gains hints: "when X is out, Y gains", for pairs the box scores can't show
until the injury happens. Shown beside the learned map (``gains_map``), marked as the owner's.

A local JSON file beside the droppable list. Nothing here touches Yahoo. Players are matched by
``normalize_name``. A hint records the team the two share as the box scores' current rosters
show it (``rosters``: each player's teams by normalized name, ``impact.current_rosters``), when
they show both. One for a player they don't show yet waits: it takes the team once both show
on one, and goes once both show with no team in common. A hint lasts until the owner removes
it, through its ``until`` fantasy date when one is given, or until either player has left that
team (``retire``), so a pair split by a trade or a waiver never shows again.

The daemon and the owner's plugin may change the file from different processes: every change
re-reads it under an exclusive lock on a file beside it, so neither loses the other's.
"""

import fcntl
import json
import os
from collections.abc import Iterator, Mapping, Set
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path

from lineups_agent.names import normalize_name

__all__ = ["Hint", "HintStore", "Rosters"]

Rosters = Mapping[str, Set[str]]  # normalized name -> his teams now


@dataclass(frozen=True)
class Hint:
    id: int
    out: str  # the player out
    gains: str  # the teammate who gains
    note: str | None = None
    until: date | None = None
    team: str | None = None  # the team they share; None until the rosters show both on one


def _shared(rosters: Rosters, out: str, gains: str) -> set[str] | None:
    """The teams both are on now; None when the rosters don't show one of them."""
    a, b = rosters.get(normalize_name(out)), rosters.get(normalize_name(gains))
    return None if not a or not b else set(a) & set(b)


class HintStore:
    def __init__(self, path: Path):
        self._path = path

    def _load(self) -> tuple[list[Hint], int]:
        if not self._path.exists():
            return [], 1
        raw = json.loads(self._path.read_text())
        hints = [
            Hint(
                id=h["id"],
                out=h["out"],
                gains=h["gains"],
                note=h["note"],
                until=date.fromisoformat(h["until"]) if h["until"] else None,
                team=h["team"],
            )
            for h in raw["hints"]
        ]
        return hints, raw["next_id"]

    def _save(self, hints: list[Hint], next_id: int) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "hints": [
                {**asdict(h), "until": h.until.isoformat() if h.until else None} for h in hints
            ],
            "next_id": next_id,
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, self._path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the file's lock: a change made inside is read and saved whole."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path.with_name(self._path.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def add(
        self,
        out: str,
        gains: str,
        today: date,
        rosters: Rosters,
        *,
        note: str | None = None,
        until: date | None = None,
    ) -> Hint:
        """The owner's "when ``out`` is out, ``gains`` gains". One already there for the same
        pair is replaced in place. Refused when the rosters show the two on different teams."""
        out, gains = out.strip(), gains.strip()
        if not out or not gains:
            raise ValueError("both players are required")
        if normalize_name(out) == normalize_name(gains):
            raise ValueError("a player can't gain from his own absence")
        if until is not None and until < today:
            raise ValueError(f"until {until.isoformat()} is already past")
        shared = _shared(rosters, out, gains)
        if shared is not None and not shared:
            raise ValueError(f"{out} and {gains} are not teammates in the latest box scores")
        team = min(shared) if shared else None
        key = (normalize_name(out), normalize_name(gains))
        with self._locked():
            hints, next_id = self._load()
            old = next(
                (h for h in hints if (normalize_name(h.out), normalize_name(h.gains)) == key), None
            )
            if old is None:
                hint = Hint(next_id, out, gains, note or None, until, team)
                self._save([*hints, hint], next_id + 1)
            else:
                hint = Hint(old.id, out, gains, note or None, until, team)
                self._save([hint if h is old else h for h in hints], next_id)
        return hint

    def remove(self, id: int) -> bool:
        with self._locked():
            hints, next_id = self._load()
            kept = [h for h in hints if h.id != id]
            if len(kept) == len(hints):
                return False
            self._save(kept, next_id)
            return True

    def retire(self, rosters: Rosters) -> list[Hint]:
        """Upkeep against the current ``rosters``: a hint whose players both show on one team
        takes that team; one with a team either player is no longer on is removed, and so is
        one with no team yet whose players both show with no team in common (``add`` would
        refuse it now). Returns the removed. No rosters (the map not built yet) changes
        nothing."""
        if not rosters:
            return []
        with self._locked():
            hints, next_id = self._load()
            kept: list[Hint] = []
            gone: list[Hint] = []
            for h in hints:
                shared = _shared(rosters, h.out, h.gains)
                if h.team is None and shared is None:
                    kept.append(h)  # the rosters don't show both yet
                elif h.team is None and shared:
                    kept.append(replace(h, team=min(shared)))
                elif h.team is not None and h.team in (shared or ()):
                    kept.append(h)
                else:
                    gone.append(h)
            if kept != hints:
                self._save(kept, next_id)
            return gone

    def all(self, today: date) -> list[Hint]:
        """Every hint still in force on fantasy date ``today``."""
        hints, _ = self._load()
        return [h for h in hints if h.until is None or h.until >= today]

    def when_out(self, player: str, today: date) -> list[Hint]:
        """The hints for ``player`` out, in force on ``today``."""
        key = normalize_name(player)
        return [h for h in self.all(today) if normalize_name(h.out) == key]
