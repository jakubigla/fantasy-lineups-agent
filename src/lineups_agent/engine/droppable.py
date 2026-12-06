"""The droppable list: per league, the players the owner lets the agent drop (ADR 0002).

A local JSON file beside the notes. Nothing here touches Yahoo. An entry lasts until the
owner removes it, through its ``until`` fantasy date when one is given, or until a roster read
shows the player has left the team (``retire``), never a read of a date before an agent add
shows on the roster (the next day where changes take effect tomorrow): entries are kept by
name, so a player traded away and later re-acquired is not silently droppable again. The file also keeps each league's
roster as last read, so a player listed while on it counts as seen from the start.

The daemon and the owner's plugin or CLI change the file from different processes: every
change re-reads it under an exclusive lock on a file beside it, so neither loses the other's.
"""

import fcntl
import json
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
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
    seen: bool = False  # a roster read has shown him on the team
    shows_from: date | None = None  # an agent add: the first fantasy date the roster shows him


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
                seen=bool(e.get("seen", False)),
                shows_from=date.fromisoformat(e["shows_from"]) if e.get("shows_from") else None,
            )
            for e in raw["droppable"]
        ]
        return entries, raw["next_id"]

    def _rosters(self) -> dict[str, list[str]]:
        """Per league, the normalized names its last roster read showed."""
        if not self._path.exists():
            return {}
        return json.loads(self._path.read_text()).get("rosters", {})

    def _save(
        self, entries: list[Droppable], next_id: int, rosters: dict[str, list[str]] | None = None
    ) -> None:
        """Write the file; ``rosters`` None keeps the rosters it holds."""
        rosters = self._rosters() if rosters is None else rosters
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "droppable": [
                {
                    **asdict(e),
                    "until": e.until.isoformat() if e.until else None,
                    "shows_from": e.shows_from.isoformat() if e.shows_from else None,
                }
                for e in entries
            ],
            "next_id": next_id,
            "rosters": rosters,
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

    def _put(
        self,
        league: str,
        player: str,
        added_by: AddedBy,
        until: date | None,
        shows_from: date | None = None,
    ) -> Droppable:
        """Add an entry; one already there for this league and player is replaced in place."""
        if not league.isdigit():
            raise ValueError(f"league must be a Yahoo league id (digits), got {league!r}")
        if not player.strip():
            raise ValueError("player is required")
        with self._locked():
            return self._put_locked(league, player, added_by, until, shows_from)

    def _put_locked(
        self,
        league: str,
        player: str,
        added_by: AddedBy,
        until: date | None,
        shows_from: date | None,
    ) -> Droppable:
        entries, next_id = self._load()
        key = normalize_name(player)
        old = next(
            (e for e in entries if e.league == league and normalize_name(e.player) == key), None
        )
        # On the team as last read, or just added by the agent: seen from the start, so he is
        # retired once a read no longer shows him.
        on_team = added_by == "agent" or key in self._rosters().get(league, [])
        if old is None:
            entry = Droppable(next_id, league, player.strip(), added_by, until, on_team, shows_from)
            self._save([*entries, entry], next_id + 1)
        else:
            entry = Droppable(
                old.id,
                league,
                player.strip(),
                added_by,
                until,
                old.seen or on_team,
                shows_from or old.shows_from,
            )
            self._save([entry if e is old else e for e in entries], next_id)
        return entry

    def add(self, league: str, player: str, today: date, until: date | None = None) -> Droppable:
        """The owner marks a player droppable in one league, for good or through ``until``."""
        if until is not None and until < today:
            raise ValueError(f"until {until.isoformat()} is already past")
        return self._put(league, player, "owner", until)

    def mark_agent_added(self, league: str, name: str, on: date) -> Droppable:
        """A player the agent added joins that league's list, until the owner removes him.
        ``on`` is the first fantasy date the roster shows him (``adds_once.effective_date``):
        a read of an earlier date's roster, which can't show him yet, never retires him."""
        return self._put(league, name, "agent", None, on)

    def remove(self, id: int) -> bool:
        with self._locked():
            entries, next_id = self._load()
            kept = [e for e in entries if e.id != id]
            if len(kept) == len(entries):
                return False
            self._save(kept, next_id)
            return True

    def retire(self, league: str, roster: Iterable[str], on: date) -> list[Droppable]:
        """Upkeep after a read of ``league``'s whole roster on fantasy date ``on``
        (``roster``: every name on it, IL included). An entry on it is marked seen; one seen
        before and now gone has left the team and is removed, so re-acquiring him never makes
        him droppable again. An entry never seen stays: the owner may list a player before he
        joins. So does an agent add the roster of ``on`` can't show yet. Returns the removed."""
        on_team = {normalize_name(name) for name in roster}
        with self._locked():
            entries, next_id = self._load()
            kept: list[Droppable] = []
            gone: list[Droppable] = []
            for e in entries:
                if e.league != league:
                    kept.append(e)
                elif normalize_name(e.player) in on_team:
                    kept.append(e if e.seen else replace(e, seen=True))
                elif e.seen and (e.shows_from is None or on >= e.shows_from):
                    gone.append(e)
                else:
                    kept.append(e)
            rosters = self._rosters()
            if kept != entries or rosters.get(league) != sorted(on_team):
                self._save(kept, next_id, {**rosters, league: sorted(on_team)})
            return gone

    def all(self, today: date) -> list[Droppable]:
        """Every entry still in force on fantasy date ``today``, in every league."""
        entries, _ = self._load()
        return [e for e in entries if e.until is None or e.until >= today]

    def droppable(self, league: str, today: date) -> list[Droppable]:
        """The players the agent may drop in ``league`` on fantasy date ``today``."""
        return [e for e in self.all(today) if e.league == league]
