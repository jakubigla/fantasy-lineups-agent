"""The season's final box scores, kept locally so who gains when a player is out can be
learned from them (``engine/impact.py``).

``backfill`` reads NBA.com's season schedule and every final regular-season box score the
store doesn't hold yet, through ``NbaLive`` (its CDN, then its origin on a 403: no other
host), one request at a time with a pause between them. The first run fetches the season so
far; each later run fetches only the new finals. A failure stops the run and keeps what it
saved, so the next run carries on from there.

The store is its own SQLite file under the data dir, one row per game.
"""

import json
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Protocol

from lineups_agent import paths
from lineups_agent.models import NbaBoxScore, NbaGame, NbaPlayerLine

__all__ = ["BackfillResult", "BoxScoreStore", "backfill", "history_db", "regular_season"]

FINAL = 3
_REGULAR_SEASON = "002"  # game id prefix; "001" preseason, "004" playoffs, "006" Cup final
_PLAYER_FIELDS = tuple(f.name for f in fields(NbaPlayerLine))


def history_db() -> Path:
    return paths.data_dir() / "nba_history.sqlite3"


def regular_season(game_id: str) -> bool:
    return game_id.startswith(_REGULAR_SEASON)


def _season(game_id: str) -> str:
    return game_id[3:5]  # "0022600085" -> "26", the 2026-27 season


class BoxScoreStore:
    """Final box scores by game id, in one SQLite file."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or history_db()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._path)
        db.execute(
            "CREATE TABLE IF NOT EXISTS boxscores (game_id TEXT PRIMARY KEY, season TEXT NOT"
            " NULL, tip TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL, body TEXT NOT"
            " NULL)"
        )
        return db

    def game_ids(self) -> set[str]:
        with closing(self._connect()) as db:
            return {row[0] for row in db.execute("SELECT game_id FROM boxscores")}

    def add(self, box: NbaBoxScore) -> None:
        g = box.game
        body = {
            "game": {**asdict(g), "tip": g.tip.isoformat()},
            "fields": _PLAYER_FIELDS,
            "players": [[getattr(p, f) for f in _PLAYER_FIELDS] for p in box.players],
        }
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO boxscores VALUES (?, ?, ?, ?, ?, ?)",
                (
                    g.game_id,
                    _season(g.game_id),
                    g.tip.isoformat(),
                    g.home,
                    g.away,
                    json.dumps(body, separators=(",", ":")),
                ),
            )

    def season(self, teams: Iterable[str] | None = None) -> tuple[NbaBoxScore, ...]:
        """The latest season's games, of ``teams`` when given, oldest first."""
        with closing(self._connect()) as db:
            (latest,) = db.execute("SELECT max(season) FROM boxscores").fetchone()
            rows = db.execute(
                "SELECT home, away, body FROM boxscores WHERE season = ? ORDER BY tip, game_id",
                (latest,),
            ).fetchall()
        wanted = None if teams is None else set(teams)
        return tuple(
            _box(body)
            for home, away, body in rows
            if wanted is None or home in wanted or away in wanted
        )


def _box(body: str) -> NbaBoxScore:
    raw = json.loads(body)
    game = raw["game"]
    return NbaBoxScore(
        game=NbaGame(**{**game, "tip": datetime.fromisoformat(game["tip"])}),
        players=tuple(
            NbaPlayerLine(**dict(zip(raw["fields"], row, strict=True))) for row in raw["players"]
        ),
    )


class _Source(Protocol):
    def schedule(self) -> tuple[NbaGame, ...]: ...

    def boxscore(self, game_id: str) -> NbaBoxScore | None: ...


@dataclass(frozen=True)
class BackfillResult:
    fetched: int
    remaining: int  # finals still missing from the store after this run
    error: str | None  # why the run stopped early; None when it ran to the end


def backfill(
    live: _Source,
    store: BoxScoreStore,
    *,
    pace_s: float = 1.0,
    max_games: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> BackfillResult:
    """Fetch the final regular-season box scores ``store`` lacks, oldest first, waiting
    ``pace_s`` before each one, at most ``max_games`` of them. Stops at the first failure."""
    schedule = live.schedule()
    if not schedule:
        return BackfillResult(fetched=0, remaining=0, error="could not read the schedule")
    have = store.game_ids()
    todo = sorted(
        (
            g
            for g in schedule
            if regular_season(g.game_id) and g.status == FINAL and g.game_id not in have
        ),
        key=lambda g: (g.tip, g.game_id),
    )
    fetched = 0
    for game in todo[:max_games]:
        sleep(pace_s)
        box = live.boxscore(game.game_id)
        if box is None or box.game.status != FINAL:
            return BackfillResult(
                fetched=fetched,
                remaining=len(todo) - fetched,
                error=f"could not read the final box score of {game.game_id}",
            )
        store.add(box)
        fetched += 1
    return BackfillResult(fetched=fetched, remaining=len(todo) - fetched, error=None)
