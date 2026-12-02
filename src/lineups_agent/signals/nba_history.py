"""The season's final box scores, kept locally so who gains when a player is out can be
learned from them (``engine/impact.py``).

``backfill`` reads NBA.com's season schedule and every final regular-season box score the
store doesn't hold yet, through ``NbaLive`` (its CDN, then its origin on a 403: no other
host), one request at a time with a pause between them. The first run fetches the season so
far; each later run fetches only the new finals. A box score that can't be read is skipped
and tried again on later runs; ``stop_after`` failures in a row end the run, and the next
one carries on from there. A failure counts against its game only when a later read in the
same run succeeds, so NBA.com being down never does; after ``max_attempts`` counted
failures the game is given up.

The store is its own SQLite file under the data dir, one row per game, each stamped with the
layout of the models it was written from. A row of another layout, or one that can't be
read, is dropped with one log line, so the next backfill fetches that game again.
"""

import json
import logging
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

log = logging.getLogger(__name__)

FINAL = 3
_REGULAR_SEASON = "002"  # game id prefix; "001" preseason, "004" playoffs, "006" Cup final
_PLAYER_FIELDS = tuple(f.name for f in fields(NbaPlayerLine))
_LAYOUT = json.dumps([[f.name for f in fields(NbaGame)], _PLAYER_FIELDS])


def history_db() -> Path:
    return paths.data_dir() / "nba_history.sqlite3"


def regular_season(game_id: str) -> bool:
    return game_id.startswith(_REGULAR_SEASON)


def _season(game_id: str) -> str:
    return game_id[3:5]  # "0022600085" -> "26", the 2026-27 season


class BoxScoreStore:
    """Final box scores by game id, and the games that could not be read, in one SQLite
    file."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or history_db()
        self._layout = _LAYOUT

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._path)
        db.execute(
            "CREATE TABLE IF NOT EXISTS boxscores (game_id TEXT PRIMARY KEY, season TEXT NOT"
            " NULL, tip TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL, layout TEXT NOT"
            " NULL, body TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS failures (game_id TEXT PRIMARY KEY, attempts INTEGER"
            " NOT NULL)"
        )
        return db

    def game_ids(self) -> set[str]:
        """The games held in today's layout."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT game_id FROM boxscores WHERE layout = ?", (self._layout,))
            return {row[0] for row in rows}

    def add(self, box: NbaBoxScore) -> None:
        g = box.game
        body = {
            "game": {**asdict(g), "tip": g.tip.isoformat()},
            "fields": _PLAYER_FIELDS,
            "players": [[getattr(p, f) for f in _PLAYER_FIELDS] for p in box.players],
        }
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO boxscores VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    g.game_id,
                    _season(g.game_id),
                    g.tip.isoformat(),
                    g.home,
                    g.away,
                    self._layout,
                    json.dumps(body, separators=(",", ":")),
                ),
            )
            db.execute("DELETE FROM failures WHERE game_id = ?", (g.game_id,))

    def failed(self, game_id: str) -> int:
        """Count one more failed read of ``game_id``; return the count."""
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO failures VALUES (?, 1)"
                " ON CONFLICT(game_id) DO UPDATE SET attempts = attempts + 1",
                (game_id,),
            )
            (attempts,) = db.execute(
                "SELECT attempts FROM failures WHERE game_id = ?", (game_id,)
            ).fetchone()
        return attempts

    def attempts(self) -> dict[str, int]:
        with closing(self._connect()) as db:
            return dict(db.execute("SELECT game_id, attempts FROM failures"))

    def season(self, teams: Iterable[str] | None = None) -> tuple[NbaBoxScore, ...]:
        """The latest season's games, of ``teams`` when given, oldest first."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT game_id, home, away, layout, body FROM boxscores WHERE season ="
                " (SELECT max(season) FROM boxscores) ORDER BY tip, game_id"
            ).fetchall()
        wanted = None if teams is None else set(teams)
        boxes, unreadable = [], []
        for game_id, home, away, layout, body in rows:
            box = _box(body) if layout == self._layout else None
            if box is None:
                unreadable.append(game_id)
            elif wanted is None or home in wanted or away in wanted:
                boxes.append(box)
        if unreadable:
            self._drop(unreadable)
        return tuple(boxes)

    def _drop(self, game_ids: list[str]) -> None:
        log.warning(
            "nba history: dropped %d stored games of an older or unreadable layout;"
            " the next backfill fetches them again",
            len(game_ids),
        )
        with closing(self._connect()) as db, db:
            db.executemany("DELETE FROM boxscores WHERE game_id = ?", [(g,) for g in game_ids])


def _box(body: str) -> NbaBoxScore | None:
    try:
        raw = json.loads(body)
        game = raw["game"]
        return NbaBoxScore(
            game=NbaGame(**{**game, "tip": datetime.fromisoformat(game["tip"])}),
            players=tuple(
                NbaPlayerLine(**dict(zip(raw["fields"], row, strict=True)))
                for row in raw["players"]
            ),
        )
    except (KeyError, TypeError, ValueError):
        return None


class _Source(Protocol):
    def schedule(self) -> tuple[NbaGame, ...]: ...

    def boxscore(self, game_id: str) -> NbaBoxScore | None: ...


@dataclass(frozen=True)
class BackfillResult:
    fetched: int
    remaining: int  # finals still missing and still to be tried, after this run
    error: str | None  # the last failure of this run; None when there was none
    failed: tuple[str, ...] = ()  # the game ids this run could not read
    stopped: bool = False  # ``stop()`` ended the run before ``max_games`` were tried


def backfill(
    live: _Source,
    store: BoxScoreStore,
    *,
    pace_s: float = 1.0,
    max_games: int | None = None,
    max_attempts: int = 3,
    stop_after: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    stop: Callable[[], bool] | None = None,
) -> BackfillResult:
    """Fetch the final regular-season box scores ``store`` lacks, oldest first, waiting
    ``pace_s`` before each one, at most ``max_games`` of them. A game that fails is skipped,
    and counted as failed only once a later read in this run succeeds: the next box score,
    or a stored game read again at the end. One with ``max_attempts`` counted failures is no
    longer tried. ``stop_after`` failures in a row end the run, and ``stop()`` true ends it before the next box
    score (a lineup check is due)."""
    schedule = live.schedule()
    if not schedule:
        return BackfillResult(fetched=0, remaining=0, error="could not read the schedule")
    have = store.game_ids()
    tried = store.attempts()
    todo = sorted(
        (
            g
            for g in schedule
            if regular_season(g.game_id)
            and g.status == FINAL
            and g.game_id not in have
            and tried.get(g.game_id, 0) < max_attempts
        ),
        key=lambda g: (g.tip, g.game_id),
    )
    fetched, failed, unproven, last_read = 0, [], [], max(have, default=None)
    stopped = False
    for game in todo[:max_games]:
        if stop is not None and stop():
            stopped = True
            break
        sleep(pace_s)
        box = live.boxscore(game.game_id)
        if box is None or box.game.status != FINAL:
            failed.append(game.game_id)
            unproven.append(game.game_id)
            if len(unproven) >= stop_after:
                break
            continue
        store.add(box)
        fetched += 1
        last_read = game.game_id
        _count(store, unproven, max_attempts)
        unproven = []
    # Failures with no success after them: one read of a stored game tells a bad game from
    # NBA.com being down.
    if unproven and last_read is not None:
        sleep(pace_s)
        if live.boxscore(last_read) is not None:
            _count(store, unproven, max_attempts)
    attempts = store.attempts()
    gave_up = sum(1 for g in set(failed) if attempts.get(g, 0) >= max_attempts)
    return BackfillResult(
        fetched=fetched,
        remaining=len(todo) - fetched - gave_up,
        error=f"could not read the final box score of {failed[-1]}" if failed else None,
        failed=tuple(failed),
        stopped=stopped,
    )


def _count(store: BoxScoreStore, game_ids: list[str], max_attempts: int) -> None:
    """Count one failed run against each of ``game_ids``."""
    for game_id in game_ids:
        attempts = store.failed(game_id)
        if attempts >= max_attempts:
            log.warning(
                "nba history: giving up on box score %s after %d failed runs", game_id, attempts
            )
