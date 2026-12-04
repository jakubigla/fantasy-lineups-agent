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
``could not read BBM: ...`` status and no projections from that page.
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
    "projections_from",
    "projections_json",
]

log = logging.getLogger(__name__)

PAGE_EVERY = timedelta(hours=1)
CACHE_KEY = "bbm:{scope}"  # state DB value: a page's last read (league, day, at, rows)
LOGIN_ALERT = "login:bbm"
OK = "ok"
NOT_CONFIGURED = "not configured: set [adds] bbm_league_id"
NEEDS_LOGIN = "needs login: run `lineups login bbm`"
SCOPES: tuple[BbmScope, ...] = ("day", "ros")

Sent = list[tuple[str, str, str]]  # (method, URL, "sent" or "blocked: <reason>")
# Opens the bbm profile's session: the session and its own log of what it sent or blocked.
BbmOpener = Callable[[], AbstractContextManager[tuple[Any, Sent]]]
Alert = Callable[[str, str, str, datetime], Any]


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


def projections_json(p: BbmProjections) -> dict:
    """``p`` as JSON can hold it (times as ISO text): a pass's record, a cache entry."""
    return {
        "today": [asdict(r) for r in p.today],
        "today_at": p.today_at.isoformat() if p.today_at else None,
        "ros": [asdict(r) for r in p.ros],
        "ros_at": p.ros_at.isoformat() if p.ros_at else None,
    }


def projections_from(raw: dict | None) -> BbmProjections | None:
    """What ``projections_json`` wrote, read back; None for none."""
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
        pages = {s: self._cached(s) for s in SCOPES}
        stale = [s for s in SCOPES if pages[s] is None]
        self.status = self._read(stale, pages) if stale else OK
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

    def _cached(self, scope: BbmScope) -> tuple[tuple[BbmRow, ...], datetime] | None:
        """``scope``'s page as read in the last ``PAGE_EVERY`` for this league and date."""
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
            return _rows_from(raw["rows"]), at
        except (ValueError, KeyError, TypeError) as e:
            log.warning("bbm: the cached %s page does not read: %s", scope, e)
            return None

    def _read(
        self,
        stale: list[BbmScope],
        pages: dict[BbmScope, tuple[tuple[BbmRow, ...], datetime] | None],
    ) -> str:
        """Read each ``stale`` page in one bbm session into ``pages`` and the cache; the
        read's status."""
        assert self._opener is not None and self._league is not None
        sent: Sent = []
        try:
            with self._opener() as (session, sent):
                for scope in stale:
                    page = source.read(session, scope, self._league, self._day(scope))
                    pages[scope] = (page.rows, self._now)
                    self._keep(scope, page.rows)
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

    def _keep(self, scope: BbmScope, rows: tuple[BbmRow, ...]) -> None:
        day = self._day(scope)
        entry = {
            "league": self._league,
            "day": day.isoformat() if day else None,
            "at": self._now.isoformat(),
            "rows": [asdict(r) for r in rows],
        }
        self._store.set_value(CACHE_KEY.format(scope=scope), json.dumps(entry))
