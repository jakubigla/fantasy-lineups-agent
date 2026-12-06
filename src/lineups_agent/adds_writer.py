"""The live add/drop save of a watch pass (#20, ADR 0002): ``AddsWatcher``'s writer.

Only a watch pass in ``[adds] mode = "live"`` hands it a decision, one per league, each
already checked by ``validate_add`` against the pages the pass just read and within the
caps. It registers the pair with the roto session (``expect_add_drop``) and saves it
through ``submit_add_drop``, which reads the add page fresh, posts once (one retry) and
re-reads the team page. Every save that reached Yahoo (kept, read back as not kept, or
unconfirmed) bumps the league's ``adds:<league>`` counter, as ``lineups adds-once`` does,
so the caps count it; a kept one puts the new player on that league's droppable list
(``added_by: agent``). The session raises the ``roster:`` alert for each outcome after a
POST. The writer never raises: whatever it did is its answer's one line.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from lineups_agent.adds_once import adds_counter, effective_date
from lineups_agent.adviser.adds import AddDecision
from lineups_agent.browser.session import AddDropUnconfirmed
from lineups_agent.engine.droppable import DroppableStore
from lineups_agent.models import LeagueInfo
from lineups_agent.state import StateStore

__all__ = ["UNCONFIRMED", "LiveWriter", "Written"]

log = logging.getLogger(__name__)

# How the line of a save that left but could not be checked starts: Yahoo may have kept it.
UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class Written:
    """What a save did: ``line`` for the summary; ``sent`` when a POST may have reached
    Yahoo (it counts against the caps); ``saved`` when the re-read shows it kept."""

    line: str
    sent: bool = False
    saved: bool = False


class LiveWriter:
    """Saves one validated add/drop on the open roto session. ``alert(key, title, body,
    at)`` is the daemon's alert sink: the session's ``roster:`` and ``guard:`` alerts go
    there."""

    def __init__(
        self,
        store: StateStore,
        droppable: DroppableStore,
        alert: Callable[[str, str, str, datetime], Any],
    ) -> None:
        self._store = store
        self._droppable = droppable
        self._alert = alert

    def __call__(
        self, session: Any, league: LeagueInfo, decision: AddDecision, at: datetime, fdate: date
    ) -> Written:
        add, drop = decision.add, decision.drop
        if add is None:
            return Written("not sent: nothing to add")
        lid = league.league_id
        on = effective_date(league, fdate)
        if on is None:
            return Written("not sent: the league changes rosters weekly")
        try:
            session.expect_add_drop(lid, add.yahoo_id, drop.yahoo_id if drop else None)
            result = session.submit_add_drop(
                lid, league.team_id, on, alert=lambda k, t, b: self._alert(k, t, b, at)
            )
        except AddDropUnconfirmed as exc:
            self._count(lid, fdate)
            return Written(
                f"{UNCONFIRMED}: {exc.reason}; Yahoo may have kept it: check the team page",
                sent=True,
            )
        except Exception as exc:  # noqa: BLE001 - nothing left the machine (submit_add_drop)
            log.warning("adds: league %s: add/drop not sent: %s", lid, exc)
            return Written(f"not sent: {exc}")
        if not result.posts:
            return Written(f"not sent: {result.problem}")
        self._count(lid, fdate)
        if not result.saved:
            return Written(f"not saved: {result.problem}", sent=True)
        try:
            self._droppable.mark_agent_added(lid, add.name, on)
        except Exception as exc:  # noqa: BLE001 - the save stands; the owner can list him
            log.warning("adds: could not list %s as droppable in %s: %s", add.name, lid, exc)
        return Written("saved", sent=True, saved=True)

    def _count(self, league_id: str, fdate: date) -> None:
        """Count a save that reached Yahoo against the caps. A failing store must not hide
        the outcome: the pass's own record of it (``sent``) still counts it there."""
        try:
            self._store.bump(adds_counter(league_id), fdate)
        except Exception as exc:  # noqa: BLE001
            log.warning("adds: could not count an add/drop in %s: %s", league_id, exc)
