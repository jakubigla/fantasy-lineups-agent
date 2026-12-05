"""The who-gains map: for each NBA regular, the teammates who gained most when he was out,
learned from this season's and last season's box scores and ranked by their 9-cat value shrunk
by sample, then the teammates at his position with no games without him yet
(``engine.impact.standing_map``).

It lives in the history store's SQLite file (``nba_history.sqlite3``), in its own tables:
one row per regular, and each team's current roster (``impact.current_rosters``: the team
his latest row this season is for, while he has a row of any status in one of its latest
``roster_boxes`` box scores), which the owner's hints (``engine.hints``) are checked against. ``rebuild`` replaces both whole in one
transaction, so a reader sees the old map or the new one, never half of either; a rebuild that
fails leaves the old map as it was. Each row is stamped with the layout of the models it was
written from: a row of another layout reads as absent, and a map with none of today's layout is
empty, so the next rebuild writes it again.
"""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

from lineups_agent.engine.impact import ImpactSettings, Roster, standing_map
from lineups_agent.models import Backup, Beneficiaries, Gain, WhoGains
from lineups_agent.names import normalize_name
from lineups_agent.signals.nba_history import BoxScoreStore, history_db, this_and_last

__all__ = ["GainsMap", "MapRow", "entry_from", "rebuild"]

_LAYOUT = json.dumps(
    [[f.name for f in fields(c)] for c in (WhoGains, Beneficiaries, Gain, Backup)],
    separators=(",", ":"),
)


@dataclass(frozen=True)
class MapRow:
    entry: WhoGains
    computed_at: datetime


class GainsMap:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or history_db()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._path)
        db.execute(
            "CREATE TABLE IF NOT EXISTS who_gains (person_id INTEGER NOT NULL, team TEXT NOT"
            " NULL, player_key TEXT NOT NULL, layout TEXT NOT NULL, computed_at TEXT NOT NULL,"
            " body TEXT NOT NULL, PRIMARY KEY (person_id, team))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS who_gains_rosters (team TEXT NOT NULL, person_id"
            " INTEGER NOT NULL, player TEXT NOT NULL, PRIMARY KEY (team, person_id))"
        )
        return db

    def replace(
        self, entries: Sequence[WhoGains], rosters: Mapping[str, Roster], at: datetime
    ) -> None:
        """The whole map and the rosters, in one transaction."""
        rows = [
            (
                e.person_id,
                e.team,
                normalize_name(e.player),
                _LAYOUT,
                at.isoformat(),
                json.dumps(asdict(e), separators=(",", ":")),
            )
            for e in entries
        ]
        players = [(team, pid, name) for team, r in rosters.items() for pid, name in r.items()]
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM who_gains")
            db.execute("DELETE FROM who_gains_rosters")
            db.executemany("INSERT INTO who_gains VALUES (?, ?, ?, ?, ?, ?)", rows)
            db.executemany("INSERT INTO who_gains_rosters VALUES (?, ?, ?)", players)

    def empty(self) -> bool:
        """No row of today's layout."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT 1 FROM who_gains WHERE layout = ? LIMIT 1", (_LAYOUT,))
            return row.fetchone() is None

    def find(self, player: str) -> list[MapRow]:
        """The entries of every regular by that name (matched by ``normalize_name``)."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT computed_at, body FROM who_gains WHERE player_key = ? AND layout = ?"
                " ORDER BY team",
                (normalize_name(player), _LAYOUT),
            ).fetchall()
        return _rows(rows)

    def all(self) -> list[MapRow]:
        """Every regular's entry, by team, then name."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT computed_at, body FROM who_gains WHERE layout = ? ORDER BY team, player_key",
                (_LAYOUT,),
            ).fetchall()
        return _rows(rows)

    def rosters(self) -> dict[str, set[str]]:
        """Each player's teams now, by ``normalize_name``; empty before the first build."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT team, player FROM who_gains_rosters").fetchall()
        teams: dict[str, set[str]] = {}
        for team, player in rows:
            teams.setdefault(normalize_name(player), set()).add(team)
        return teams


def _rows(rows: Sequence[tuple[str, str]]) -> list[MapRow]:
    found = []
    for at, body in rows:
        entry = _entry(body)
        if entry is not None:
            found.append(MapRow(entry, datetime.fromisoformat(at)))
    return found


def entry_from(raw: dict) -> WhoGains:
    """An entry from its JSON form (``dataclasses.asdict``); KeyError, TypeError or
    ValueError for one of another layout."""
    found = raw["found"]
    return WhoGains(
        **{
            **raw,
            "found": Beneficiaries(
                out=tuple(found["out"]),
                basis=found["basis"],
                gains=tuple(Gain(**g) for g in found["gains"]),
                note=found["note"],
                backups=tuple(Backup(**b) for b in found["backups"]),
                backups_first=found["backups_first"],
            ),
        }
    )


def _entry(body: str) -> WhoGains | None:
    try:
        return entry_from(json.loads(body))
    except (KeyError, TypeError, ValueError):
        return None


def rebuild(
    history: BoxScoreStore,
    gains_map: GainsMap,
    at: datetime,
    settings: ImpactSettings | None = None,
) -> int:
    """Learn the map from the store's two latest seasons and replace the stored one with it;
    the number of regulars. The older season counts as last season only when it is the one
    before."""
    this, last = this_and_last(history.seasons(2))
    entries, rosters = standing_map(this, last, settings=settings)
    gains_map.replace(entries, rosters, at)
    return len(entries)
