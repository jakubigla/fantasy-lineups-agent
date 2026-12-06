"""Basketball Monster's projections for a watch pass's add call (#75).

A pass reads BBM only once it is about to ask Claude (``decide_add`` calls the reader just
before it builds the packet), at most once per pass, and each page at most once every
``PAGE_EVERY``: a page read in the hour before, for the same BBM league and fantasy date,
is taken from the state DB (``CACHE_KEY``). The daily page is read for the pass's fantasy
date, the rest-of-season page for none. The league is ``[adds] bbm_league_id``; unset, BBM
is never read.

Nothing here raises. Logged out of BBM is a ``login:bbm`` alert (throttled as every alert
is) and the pass goes on without projections; any other failure (a busy profile, the page
cap, a page that does not load, a layout change, a league BBM would not show) is a
``could not read BBM: ...`` status and no projections from that page. A failed read is
remembered as each page it did not read, for the same league and date, and counts as a
read for ``PAGE_EVERY``: a pass in that hour opens no Chrome for it and reports the same
status, with no new alert. A failure kept from before the daemon's latest start
(``health.STARTED``) is read again: the restart may have brought the code that reads it.
"""

import json
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Any

from lineups_agent.bbm import source
from lineups_agent.browser.session import NeedsLogin
from lineups_agent.models import AnalystTag, BbmLine, BbmProjections, BbmRow, BbmScope
from lineups_agent.signals import health as _health
from lineups_agent.state import StateStore

__all__ = [
    "CACHE_KEY",
    "LOGIN_ALERT",
    "NEEDS_LOGIN",
    "NOT_CONFIGURED",
    "OK",
    "PAGE_EVERY",
    "BbmOpener",
    "BbmReader",
    "health",
    "projections_from",
]

log = logging.getLogger(__name__)

PAGE_EVERY = timedelta(hours=1)
# state DB value: a page's last read (league, day, at, and its rows or the failed status)
CACHE_KEY = "bbm:{scope}"
LOGIN_ALERT = "login:bbm"
OK = "ok"
NOT_CONFIGURED = "not configured: set [adds] bbm_league_id"
NEEDS_LOGIN = "needs login: run `lineups login bbm`"
NAME = "BBM"  # its source health line's name
SCOPES: tuple[BbmScope, ...] = ("day", "ros")

Sent = list[tuple[str, str, str]]  # (method, URL, "sent" or "blocked: <reason>")
# Opens the bbm profile's session: the session and its own log of what it sent or blocked.
BbmOpener = Callable[[], AbstractContextManager[tuple[Any, Sent]]]
Alert = Callable[[str, str, str, datetime], Any]
Page = tuple[tuple[BbmRow, ...], datetime]  # a page's rows, and when they were read


def _rows_from(raw: list[dict]) -> tuple[BbmRow, ...]:
    return tuple(
        BbmRow(
            **{
                **r,
                "positions": tuple(r["positions"]),
                "line": BbmLine(**r["line"]),
                "tags": tuple(AnalystTag(**t) for t in r["tags"]),
            }
        )
        for r in raw
    )


def projections_from(raw: dict | None) -> BbmProjections | None:
    """``asdict(BbmProjections)`` as JSON holds it (times as ISO text), read back; None for
    none: a pass's record."""
    if raw is None:
        return None

    def at(key: str) -> datetime | None:
        return datetime.fromisoformat(raw[key]) if raw.get(key) else None

    return BbmProjections(
        _rows_from(raw.get("today", [])),
        at("today_at"),
        _rows_from(raw.get("ros", [])),
        at("ros_at"),
    )


class BbmReader:
    """One pass's BBM projections, read the first time they are asked for; the same answer
    every time after. ``status`` says how the read went (None: never asked)."""

    def __init__(
        self,
        store: StateStore,
        opener: BbmOpener | None,
        league: str | None,
        fdate: date,
        now: datetime,
        requests: Sent,
        alert: Alert | None = None,
    ) -> None:
        self._store = store
        self._opener = opener
        self._league = league
        self._fdate = fdate
        self._now = now
        self._requests = requests  # the pass's log: the bbm session's requests join it
        self._alert = alert
        self.status: str | None = None
        self.value: BbmProjections | None = None

    @property
    def asked(self) -> bool:
        return self.status is not None

    def __call__(self) -> BbmProjections | None:
        if self.asked:
            return self.value
        if self._league is None or self._opener is None:
            self.status = NOT_CONFIGURED
            return None
        cached = {s: self._cached(s) for s in SCOPES}
        pages: dict[BbmScope, Page | None] = {
            s: c if isinstance(c, tuple) else None for s, c in cached.items()
        }
        failed = [c for c in cached.values() if isinstance(c, str)]
        stale = [s for s in SCOPES if cached[s] is None]
        status = self._read(stale, pages) if stale else OK
        self.status = failed[0] if failed and status == OK else status
        day, ros = pages["day"], pages["ros"]
        if day is not None or ros is not None:
            self.value = BbmProjections(
                day[0] if day else (),
                day[1] if day else None,
                ros[0] if ros else (),
                ros[1] if ros else None,
            )
        return self.value

    def _day(self, scope: BbmScope) -> date | None:
        return self._fdate if scope == "day" else None

    def _cached(self, scope: BbmScope) -> Page | str | None:
        """``scope``'s page as read in the last ``PAGE_EVERY`` for this league and date, or
        the status of a read of it that failed then (in this run of the daemon); None: read
        it."""
        try:
            raw = json.loads(self._store.value(CACHE_KEY.format(scope=scope)) or "null")
            if raw is None:
                return None
            day = self._day(scope)
            at = datetime.fromisoformat(raw["at"])
            if (
                raw["league"] != self._league
                or raw["day"] != (day.isoformat() if day else None)
                or not self._now - PAGE_EVERY < at <= self._now
            ):
                return None
            if "failed" in raw:
                started = _health.started_at(self._store.value(_health.STARTED))
                if started is not None and at < started:
                    return None  # failed before the restart: this code may read it
                return str(raw["failed"])
            return _rows_from(raw["rows"]), at
        except (ValueError, KeyError, TypeError) as e:
            log.warning("bbm: the cached %s page does not read: %s", scope, e)
            return None

    def _read(
        self,
        stale: list[BbmScope],
        pages: dict[BbmScope, Page | None],
    ) -> str:
        """Read each ``stale`` page in one bbm session into ``pages`` and the cache; the
        read's status. A failure is kept as each stale page it left unread."""
        status = self._read_pages(stale, pages)
        if status != OK:
            for scope in stale:
                if pages[scope] is None:
                    self._keep(scope, {"failed": status})
        return status

    def _read_pages(self, stale: list[BbmScope], pages: dict[BbmScope, Page | None]) -> str:
        assert self._opener is not None and self._league is not None
        sent: Sent = []
        try:
            with self._opener() as (session, sent):
                for scope in stale:
                    page = source.read(session, scope, self._league, self._day(scope))
                    pages[scope] = (page.rows, self._now)
                    self._keep(scope, {"rows": [asdict(r) for r in page.rows]})
        except NeedsLogin as e:
            if self._alert is not None:
                self._alert(
                    LOGIN_ALERT,
                    "Basketball Monster login needed",
                    f"The adds read no BBM projections: run `lineups login bbm`. ({e.reason})",
                    self._now,
                )
            return NEEDS_LOGIN
        except Exception as e:  # noqa: BLE001 - BBM is optional: never cost the add call
            log.warning("bbm: could not read: %s", e)
            return f"could not read BBM: {e}"
        finally:
            self._requests.extend(sent)
        return OK

    def _keep(self, scope: BbmScope, outcome: dict[str, Any]) -> None:
        """``scope``'s read now: its rows, or the status it failed with."""
        day = self._day(scope)
        entry = {
            "league": self._league,
            "day": day.isoformat() if day else None,
            "at": self._now.isoformat(),
            **outcome,
        }
        self._store.set_value(CACHE_KEY.format(scope=scope), json.dumps(entry))


def health(
    status: str | None, league: str | None, projections: BbmProjections | None
) -> _health.SourceHealth:
    """Basketball Monster's line in a watch pass's source health (#74), from the reader's
    ``status``: the players of the daily page when it read them, ``off`` when it needs a
    login, ``failed`` with why it could not read, ``not configured`` without ``[adds]
    bbm_league_id``, else ``not read`` (no add call in this pass asked for it)."""
    if status == OK:
        count = len(projections.today) if projections else 0
        return _health.SourceHealth(NAME, _health.OK, count, unit="player")
    if status == NEEDS_LOGIN:
        return _health.SourceHealth(NAME, _health.OFF, reason=NEEDS_LOGIN)
    if status == NOT_CONFIGURED or league is None:
        return _health.SourceHealth(NAME, _health.NOT_CONFIGURED)
    if status is None:
        return _health.SourceHealth(NAME, _health.NOT_READ, reason="no add call")
    failed = status.removeprefix("could not read BBM: ")
    return _health.SourceHealth(NAME, _health.FAILED, reason=_health.first_line(failed))
