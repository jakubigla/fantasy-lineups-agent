"""SQLite state store: saved lineups, the agent's fills, Claude answer cache,
daily counters, event log, alert throttle, small named values (signal cursors) and the
owner's verdicts from the cockpit."""

import json
import sqlite3
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from lineups_agent.models import Fills, Lineup, Verdict
from lineups_agent.paths import Account

SCHEMA_VERSION = 1
RESERVE_DAYS = 7  # the lineups' page reserve follows their use over this many days

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS lineups (
    league TEXT NOT NULL, fdate TEXT NOT NULL, lineup TEXT NOT NULL,
    PRIMARY KEY (league, fdate));
CREATE TABLE IF NOT EXISTS fills (
    league TEXT NOT NULL, fdate TEXT NOT NULL, fills TEXT NOT NULL,
    PRIMARY KEY (league, fdate));
CREATE TABLE IF NOT EXISTS answers (
    league TEXT NOT NULL, fdate TEXT NOT NULL, input_hash TEXT NOT NULL, answer TEXT NOT NULL,
    PRIMARY KEY (league, fdate, input_hash));
CREATE TABLE IF NOT EXISTS counters (
    counter TEXT NOT NULL, day TEXT NOT NULL, n INTEGER NOT NULL,
    PRIMARY KEY (counter, day));
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, at TEXT NOT NULL,
    at_ts REAL NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_at ON events (at_ts, id);
CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, last_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS verdicts (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, account TEXT NOT NULL, league TEXT NOT NULL,
    fdate TEXT NOT NULL, verdict TEXT NOT NULL, note TEXT NOT NULL, at TEXT NOT NULL);
"""
# An ``answers`` row ``settings:<team id>``: one league's settings (``LeagueInfo`` JSON), cached
# per day by ``runner.load_leagues``.
SETTINGS_KEY = "settings"
VERDICT_KINDS = ("lineup", "add")
VERDICTS = ("agree", "disagree")
# The event kind of one league's decision in one adds watch pass (``adds_runner``): the
# lineup passes read it too, for the players a live add kept (``runner.agent_added``).
ADDS_DECISION = "adds_decision"
# The event kind of one ``lineups adds-once`` save (``adds_once``): a kept one is an agent
# add for the lineup passes too (``runner.agent_added``).
ADD_DROP = "add_drop"


def watch_pages(account: Account) -> str:
    """The counter of the pages the adds watch passes read, per local day: a part of
    ``pages:<account>``, which counts every page."""
    return f"pages:{account}:watch"


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return moment


class StateStore:
    def __init__(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA busy_timeout = 5000")
        self._db.execute("PRAGMA journal_mode = WAL")
        with self._lock:
            self._db.executescript(_SCHEMA)
            if self._db.execute("SELECT 1 FROM schema_version").fetchone() is None:
                self._db.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _one(self, sql: str, args: tuple) -> tuple | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _write(self, sql: str, args: tuple) -> None:
        with self._lock:
            self._db.execute(sql, args)

    def save_lineup(self, league: str, fdate: date, lineup: Lineup) -> None:
        self._write(
            "INSERT OR REPLACE INTO lineups VALUES (?, ?, ?)",
            (league, fdate.isoformat(), json.dumps(lineup)),
        )

    def saved_lineup(self, league: str, fdate: date) -> Lineup | None:
        row = self._one(
            "SELECT lineup FROM lineups WHERE league=? AND fdate=?",
            (league, fdate.isoformat()),
        )
        return json.loads(row[0]) if row else None

    def save_fills(self, league: str, fdate: date, fills: Fills) -> None:
        body = {"started": sorted(fills.started), "benched": sorted(fills.benched)}
        self._write(
            "INSERT OR REPLACE INTO fills VALUES (?, ?, ?)",
            (league, fdate.isoformat(), json.dumps(body)),
        )

    def latest_fills(self, league: str, fdate: date) -> Fills | None:
        """The fills saved for ``fdate``, else for the latest date before it."""
        row = self._one(
            "SELECT fills FROM fills WHERE league=? AND fdate<=? ORDER BY fdate DESC LIMIT 1",
            (league, fdate.isoformat()),
        )
        if row is None:
            return None
        body = json.loads(row[0])
        return Fills(started=frozenset(body["started"]), benched=frozenset(body["benched"]))

    def cache_answer(self, league: str, fdate: date, input_hash: str, answer_json: str) -> None:
        self._write(
            "INSERT OR REPLACE INTO answers VALUES (?, ?, ?, ?)",
            (league, fdate.isoformat(), input_hash, answer_json),
        )

    def cached_answer(self, league: str, fdate: date, input_hash: str) -> str | None:
        row = self._one(
            "SELECT answer FROM answers WHERE league=? AND fdate=? AND input_hash=?",
            (league, fdate.isoformat(), input_hash),
        )
        return row[0] if row else None

    def latest_settings(self, since: date) -> dict[str, str]:
        """Per league, its latest cached settings (``SETTINGS_KEY``) on or after ``since``."""
        with self._lock:
            rows = self._db.execute(
                "SELECT league, answer FROM answers WHERE input_hash LIKE ? AND fdate >= ?"
                " ORDER BY fdate",
                (f"{SETTINGS_KEY}:%", since.isoformat()),
            ).fetchall()
        return dict(rows)

    def bump(self, counter: str, day: date, by: int = 1) -> int:
        with self._lock:
            row = self._db.execute(
                "INSERT INTO counters VALUES (?, ?, ?) "
                "ON CONFLICT(counter, day) DO UPDATE SET n = n + excluded.n RETURNING n",
                (counter, day.isoformat(), by),
            ).fetchone()
        return int(row[0])

    def count(self, counter: str, day: date) -> int:
        row = self._one(
            "SELECT n FROM counters WHERE counter=? AND day=?",
            (counter, day.isoformat()),
        )
        return int(row[0]) if row else 0

    def value(self, key: str) -> str | None:
        row = self._one("SELECT value FROM kv WHERE key=?", (key,))
        return row[0] if row else None

    def set_value(self, key: str, value: str) -> None:
        self._write("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, value))

    def clear_value(self, key: str) -> None:
        self._write("DELETE FROM kv WHERE key=?", (key,))

    def lineup_pages(self, account: Account, day: date) -> int:
        """The Yahoo pages ``account``'s lineups read on local ``day``: its pages
        (``pages:<account>``) less its watch passes' (``watch_pages``)."""
        return self.count(f"pages:{account}", day) - self.count(watch_pages(account), day)

    def lineup_reserve(self, account: Account, today: date, floor: int, margin: int) -> int:
        """The pages of a day the watch passes leave to ``account``'s lineups: what its
        lineups read on the second busiest of the ``RESERVE_DAYS`` days before ``today`` that
        have any, plus ``margin``, and never under ``floor`` (``[adds] page_reserve``). One
        heavy day (a restart storm, a day of live checks) doesn't shut the watch passes out
        for the week; two such days do. With one such day only (a fresh install, back from a
        week off), it counts: there is no other day to judge it against."""
        days = (today - timedelta(days=n) for n in range(1, RESERVE_DAYS + 1))
        used = sorted((n for d in days if (n := self.lineup_pages(account, d)) > 0), reverse=True)
        kept = used[min(1, len(used) - 1)] if used else 0
        return max(floor, kept + margin)

    def page_counter(self, today: Callable[[], date]) -> Callable[[Account], int]:
        """A BrowserSession PageCounter: bumps ``pages:<account>`` for today."""

        def counter(account: Account) -> int:
            return self.bump(f"pages:{account}", today())

        return counter

    def log(self, kind: str, payload: dict, at: datetime) -> None:
        at = _aware(at)
        self._write(
            "INSERT INTO events (kind, at, at_ts, payload) VALUES (?, ?, ?, ?)",
            (kind, at.isoformat(), at.timestamp(), json.dumps(payload)),
        )

    def events(self, since: datetime, kinds: Iterable[str] | None = None) -> list[dict]:
        since = _aware(since)
        sql = "SELECT kind, at, payload FROM events WHERE at_ts >= ?"
        args: list = [since.timestamp()]
        if kinds is not None:
            wanted = list(kinds)
            sql += f" AND kind IN ({','.join('?' * len(wanted))})"
            args += wanted
        sql += " ORDER BY at_ts, id"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [
            {
                "kind": k,
                "at": datetime.fromisoformat(a).astimezone(UTC),
                "payload": json.loads(p),
            }
            for k, a, p in rows
        ]

    def alert_allowed(self, key: str, now: datetime, every: timedelta = timedelta(hours=6)) -> bool:
        now = _aware(now)
        ts = now.timestamp()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute("SELECT last_ts FROM alerts WHERE key=?", (key,)).fetchone()
                allowed = row is None or ts - row[0] >= every.total_seconds()
                if allowed:
                    self._db.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?)", (key, ts))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return allowed

    def set_verdict(self, v: Verdict) -> None:
        """Store the owner's verdict on one decision, replacing an earlier one on its key."""
        if v.kind not in VERDICT_KINDS or v.verdict not in VERDICTS:
            raise ValueError(f"not a verdict: {v.kind!r} {v.verdict!r}")
        self._write(
            "INSERT OR REPLACE INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                v.key,
                v.kind,
                v.account,
                v.league,
                v.fdate.isoformat(),
                v.verdict,
                v.note,
                _aware(v.at).isoformat(),
            ),
        )

    def verdicts(self) -> list[Verdict]:
        """Every verdict, oldest judged first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT key, kind, account, league, fdate, verdict, note, at FROM verdicts"
            ).fetchall()
        found = [
            Verdict(k, kind, acct, lg, date.fromisoformat(fd), v, note, datetime.fromisoformat(at))
            for k, kind, acct, lg, fd, v, note, at in rows
        ]
        return sorted(found, key=lambda v: v.at)
