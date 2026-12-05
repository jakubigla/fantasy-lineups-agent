"""This season's and last season's final box scores, kept locally so who gains when a player
is out can be learned from them (``engine/impact.py``).

``backfill`` reads NBA.com's season schedule and every final regular-season box score the
store doesn't hold yet, through ``NbaLive`` (its CDN, then its origin on a 403: no other
host), one request at a time with a pause between them. The first run fetches the season so
far; each later run fetches only the new finals. Once this season has no final left to
fetch, it goes on to the previous regular season, whose games the schedule no longer lists:
they are asked for by id, ``002<yy>00001`` through ``002<yy>01230``, in that order. A box
score that can't be read is skipped and tried again on later runs; ``stop_after`` failures
in a row end the run, and the next one carries on from there. A failure counts against its
game only when a later read in the same run succeeds, so NBA.com being down never does;
after ``max_attempts`` counted failures the game is given up.

The store is its own SQLite file under the data dir, one row per game, each stamped with the
layout of the models it was written from. A row of another layout, or one that can't be
read, is dropped with one log line, so the next backfill fetches that game again.
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Protocol

from lineups_agent import paths
from lineups_agent.models import NbaBoxScore, NbaGame, NbaPlayerLine

__all__ = [
    "GAMES_PER_SEASON",
    "BackfillResult",
    "BoxScoreStore",
    "PastSeasonResult",
    "backfill",
    "history_db",
    "regular_season",
    "season_ids",
    "season_of",
    "this_and_last",
]

log = logging.getLogger(__name__)

FINAL = 3
_REGULAR_SEASON = "002"  # game id prefix; "001" preseason, "004" playoffs, "006" Cup final
_PLAYER_FIELDS = tuple(f.name for f in fields(NbaPlayerLine))
_LAYOUT = json.dumps([[f.name for f in fields(NbaGame)], _PLAYER_FIELDS])
GAMES_PER_SEASON = 1230  # regular-season games: 30 teams x 82 / 2


def history_db() -> Path:
    return paths.data_dir() / "nba_history.sqlite3"


def regular_season(game_id: str) -> bool:
    return game_id.startswith(_REGULAR_SEASON)


def season_of(game_id: str) -> str:
    return game_id[3:5]  # "0022600085" -> "26", the 2026-27 season


def this_and_last(
    games: Sequence[NbaBoxScore],
) -> tuple[tuple[NbaBoxScore, ...], tuple[NbaBoxScore, ...]]:
    """``games`` split into this season's (the newest among them) and last season's (the one
    before it; an older season is not last season), each in the order given."""
    newest = max((season_of(b.game.game_id) for b in games), default="00")
    before = f"{(int(newest) - 1) % 100:02d}"
    this = tuple(b for b in games if season_of(b.game.game_id) == newest)
    return this, tuple(b for b in games if season_of(b.game.game_id) == before)


def season_ids(season: str) -> tuple[str, ...]:
    """Every regular-season game id of ``season`` ("25": the 2025-26 season), in order."""
    return tuple(f"{_REGULAR_SEASON}{season}{n:05d}" for n in range(1, GAMES_PER_SEASON + 1))


class BoxScoreStore:
    """Final box scores by game id, and the games that could not be read, in one SQLite
    file."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or history_db()
        self._layout = _LAYOUT

    @property
    def path(self) -> Path:
        return self._path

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
                    season_of(g.game_id),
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
        return self.seasons(1, teams)

    def seasons(self, n: int, teams: Iterable[str] | None = None) -> tuple[NbaBoxScore, ...]:
        """The latest ``n`` seasons' games, of ``teams`` when given, oldest first."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT game_id, home, away, layout, body FROM boxscores WHERE season IN"
                " (SELECT DISTINCT season FROM boxscores ORDER BY season DESC LIMIT ?)"
                " ORDER BY tip, game_id",
                (n,),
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
class PastSeasonResult:
    """How far the previous regular season has come."""

    season: str  # "25", the 2025-26 season
    held: int  # its games in the store, of ``GAMES_PER_SEASON``
    fetched: int = 0
    error: str | None = None  # the last failure of this run; None when there was none
    failed: tuple[str, ...] = ()  # the game ids this run could not read
    stopped: bool = False  # ``stop()`` ended the run in this season's games


@dataclass(frozen=True)
class BackfillResult:
    fetched: int
    remaining: int  # finals still missing and still to be tried, after this run
    error: str | None  # the last failure of this run; None when there was none
    failed: tuple[str, ...] = ()  # the game ids this run could not read
    # ``stop()`` ended the run before ``max_games`` were tried, in this season's games or
    # in last season's (``past.stopped``)
    stopped: bool = False
    # The previous season, when ``past_max_games`` was given and the schedule read; its
    # games are tried only once ``remaining`` is 0.
    past: PastSeasonResult | None = None


def backfill(
    live: _Source,
    store: BoxScoreStore,
    *,
    pace_s: float = 1.0,
    max_games: int | None = None,
    past_max_games: int | None = None,
    max_attempts: int = 3,
    stop_after: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    stop: Callable[[], bool] | None = None,
) -> BackfillResult:
    """Fetch the final regular-season box scores ``store`` lacks, oldest first, waiting
    ``pace_s`` before each one, at most ``max_games`` of them. A game that fails is skipped,
    and counted as failed only once a later read in this run succeeds: the next box score,
    or a stored game read again at the end. One with ``max_attempts`` counted failures is no
    longer tried. ``stop_after`` failures in a row end the run, and ``stop()`` true ends it
    before the next box score (a lineup check is due).

    With ``past_max_games`` (None: the previous season is left alone), a run that leaves no
    final of this season to fetch goes on to the previous season's games the store lacks, in
    id order, at most ``past_max_games`` of them, under the same rules."""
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
    fetch = partial(
        _fetch,
        live,
        store,
        pace_s=pace_s,
        max_attempts=max_attempts,
        stop_after=stop_after,
        sleep=sleep,
        stop=stop,
    )
    this = fetch([g.game_id for g in todo[:max_games]], max(have, default=None))
    attempts = store.attempts()
    gave_up = sum(1 for g in set(this.failed) if attempts.get(g, 0) >= max_attempts)
    remaining = len(todo) - this.fetched - gave_up
    past = None
    if past_max_games is not None:
        season = f"{(int(max(season_of(g.game_id) for g in schedule)) - 1) % 100:02d}"
        ids = season_ids(season)
        if remaining == 0:  # a stop leaves a game of this season untried
            left = [g for g in ids if g not in have and attempts.get(g, 0) < max_attempts]
            last = fetch(left[:past_max_games], this.last_read)
        else:
            last = _Run()
        past = PastSeasonResult(
            season=season,
            held=len(store.game_ids().intersection(ids)),
            fetched=last.fetched,
            error=f"could not read the box score of {last.failed[-1]}" if last.failed else None,
            failed=tuple(last.failed),
            stopped=last.stopped,
        )
    return BackfillResult(
        fetched=this.fetched,
        remaining=remaining,
        error=f"could not read the final box score of {this.failed[-1]}" if this.failed else None,
        failed=tuple(this.failed),
        stopped=this.stopped or (past is not None and past.stopped),
        past=past,
    )


@dataclass
class _Run:
    fetched: int = 0
    failed: list[str] = field(default_factory=list)
    stopped: bool = False
    last_read: str | None = None  # the newest game read, else the one given


def _fetch(
    live: _Source,
    store: BoxScoreStore,
    game_ids: list[str],
    last_read: str | None,
    *,
    pace_s: float,
    max_attempts: int,
    stop_after: int,
    sleep: Callable[[float], None],
    stop: Callable[[], bool] | None,
) -> _Run:
    """Read and store each of ``game_ids`` in turn; ``last_read`` is a stored game to read
    again when the run ends on failures, to tell a bad game from NBA.com being down."""
    run, unproven = _Run(last_read=last_read), []
    for game_id in game_ids:
        if stop is not None and stop():
            run.stopped = True
            break
        sleep(pace_s)
        box = live.boxscore(game_id)
        if box is None or box.game.status != FINAL:
            run.failed.append(game_id)
            unproven.append(game_id)
            if len(unproven) >= stop_after:
                break
            continue
        store.add(box)
        run.fetched += 1
        run.last_read = game_id
        _count(store, unproven, max_attempts)
        unproven = []
    # Failures with no success after them: one read of a stored game tells a bad game from
    # NBA.com being down.
    if unproven and run.last_read is not None:
        sleep(pace_s)
        if live.boxscore(run.last_read) is not None:
            _count(store, unproven, max_attempts)
    return run


def _count(store: BoxScoreStore, game_ids: list[str], max_attempts: int) -> None:
    """Count one failed run against each of ``game_ids``."""
    for game_id in game_ids:
        attempts = store.failed(game_id)
        if attempts >= max_attempts:
            log.warning(
                "nba history: giving up on box score %s after %d failed runs", game_id, attempts
            )
