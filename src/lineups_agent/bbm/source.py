"""One Basketball Monster projections page, read as asked (h2h-advisor's ``BbmSource``,
ported): GET the page, then drive the approved postbacks only where it differs.

BBM keeps the selected league on the account and the page remembers its last filter, so
nothing is assumed about the state a load starts in: the page is parsed, compared with
what was asked for (the owner's league, every player, and on the daily page the date),
and posted back only when it differs. A league switch posts the league and the filter;
when the league took but the filter or the date did not, the filter's postback sets them
once more. The wanted state is checked again on the answer: a page that still shows the
wrong league, filter or date raises ``BbmStateError``, never returns.
"""

from datetime import date
from typing import Protocol

from lineups_agent.bbm import parsers, urls
from lineups_agent.browser.session import PageResult
from lineups_agent.models import BbmPage, BbmScope

__all__ = ["BbmStateError", "Session", "read"]


class BbmStateError(Exception):
    """BBM would not show the league, filter or date that was asked for."""


class Session(Protocol):
    """The ``bbm`` profile's session, as far as a read uses it."""

    def fetch(self, url: str) -> PageResult: ...

    def postback(
        self, url: str, event_target: str, select: dict[str, str] | None = None
    ) -> PageResult: ...


def _problems(page: BbmPage, league: str, day: date | None) -> list[str]:
    found: list[str] = []
    if page.league_value != league:
        found.append(f"league {page.league_value!r}, wanted {league!r}")
    if page.filter_value != urls.FILTER_ALL:
        found.append(f"filter {page.filter_value!r}, wanted {urls.FILTER_ALL!r}")
    if day is not None and page.game_date != day:
        shown = page.game_date.isoformat() if page.game_date else None
        found.append(f"date {shown}, wanted {day.isoformat()}")
    return found


def read(session: Session, scope: BbmScope, league: str, day: date | None = None) -> BbmPage:
    """Every player's projection on ``scope``'s page in BBM league ``league``: the daily
    page for ``day`` (``scope`` ``day``), or the rest of the season. Raises the parsers'
    ``ParseError`` for a page that does not read, ``BbmStateError`` for one BBM would not
    set as asked (an unknown league among them), and the session's errors as they are."""
    if (scope == "day") != (day is not None):
        raise ValueError("the daily page is read for a day, the rest of the season for none")
    url = urls.PROJECTIONS_PAGE[scope]
    page = parsers.parse_page(session.fetch(url).html, scope)
    if league not in page.league_options:
        raise BbmStateError(f"unknown BBM league {league!r}")
    if not _problems(page, league, day):
        return page

    dated = {urls.DATE_FIELD: day.isoformat()} if day is not None else {}
    refilter = {urls.FILTER_CONTROL: urls.FILTER_ALL, **dated}
    switching = page.league_value != league
    if switching:
        select = {urls.LEAGUE_CONTROL: league, urls.FILTER_CONTROL: urls.FILTER_ALL}
        page = parsers.parse_page(session.postback(url, urls.LEAGUE_CONTROL, select).html, scope)
    if not switching or (page.league_value == league and _problems(page, league, day)):
        page = parsers.parse_page(session.postback(url, urls.FILTER_CONTROL, refilter).html, scope)
    problems = _problems(page, league, day)
    if problems:
        raise BbmStateError("BBM page shows " + "; ".join(problems))
    return page
