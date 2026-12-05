"""One BBM projections page read as asked: GET, then only the approved postbacks, and only
where the page differs (bbm.source, on h2h-advisor's fixtures and a fake session)."""

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from lineups_agent.bbm import source, urls
from lineups_agent.bbm.parsers import ParseError
from lineups_agent.bbm.source import BbmStateError
from lineups_agent.browser.session import PageResult

FIXTURES = Path(__file__).parent / "fixtures" / "bbm"
DAILY = (FIXTURES / "daily_2026-11-25.html").read_text(encoding="utf-8")  # league 30101
ROS = (FIXTURES / "ros.html").read_text(encoding="utf-8")  # league 30101
DAY = date(2026, 11, 25)


def _select(html: str, name: str, value: str) -> str:
    """``html`` with ``value`` the selected option of ``<select name=name>``, if it has one."""
    if f'<select name="{name}"' not in html:
        return html
    start = html.index(f'<select name="{name}"')
    end = html.index("</select>", start)
    body = html[start:end].replace(' selected="selected"', "")
    body = body.replace(
        f'<option value="{value}">', f'<option value="{value}" selected="selected">'
    )
    return html[:start] + body + html[end:]


@dataclass
class FakeBbm:
    """BBM's server and the bbm session in one: the account's league, the page's filter and
    date, rendered into the fixture. ``ignores`` names fields BBM does not take."""

    html: str
    league: str = "30101"
    filter: str = "AvailableAndMyPlayers"
    day: str = "2026-11-25"
    ignores: frozenset[str] = frozenset()
    calls: list[tuple] = field(default_factory=list)

    def _page(self, url: str) -> PageResult:
        html = _select(self.html, urls.LEAGUE_CONTROL, self.league)
        html = _select(html, urls.FILTER_CONTROL, self.filter)
        html = re.sub(r'(name="GAMEDATE" id="GAMEDATE" value=")[^"]*', rf"\g<1>{self.day}", html)
        return PageResult(url, url, html, datetime(2026, 11, 25, 22, tzinfo=UTC))

    def fetch(self, url: str) -> PageResult:
        self.calls.append(("fetch", url))
        return self._page(url)

    def postback(self, url: str, event_target: str, select: dict[str, str] | None = None):
        self.calls.append(("postback", url, event_target, dict(select or {})))
        for name, value in (select or {}).items():
            if name in self.ignores:
                continue
            if name == urls.LEAGUE_CONTROL and event_target == urls.LEAGUE_CONTROL:
                self.league = value
            elif name == urls.FILTER_CONTROL:
                self.filter = value
            elif name == urls.DATE_FIELD:
                self.day = value
        return self._page(url)


def test_a_page_already_as_asked_is_read_with_one_get():
    bbm = FakeBbm(ROS, filter="AllPlayers")
    page = source.read(bbm, "ros", "30101")
    assert bbm.calls == [("fetch", urls.PROJECTIONS_PAGE["ros"])]
    assert page.league_value == "30101" and page.filter_value == "AllPlayers"
    assert len(page.rows) == 110


def test_the_filter_is_posted_back_to_every_player():
    bbm = FakeBbm(ROS)
    page = source.read(bbm, "ros", "30101")
    assert bbm.calls[1:] == [
        ("postback", urls.PROJECTIONS_PAGE["ros"], "PlayerFilterControl",
         {"PlayerFilterControl": "AllPlayers"}),
    ]  # fmt: skip
    assert page.filter_value == "AllPlayers"


def test_the_daily_page_posts_its_date_with_the_filter():
    bbm = FakeBbm(DAILY, filter="AllPlayers", day="2026-11-24")
    page = source.read(bbm, "day", "30101", DAY)
    assert bbm.calls[1:] == [
        ("postback", urls.PROJECTIONS_PAGE["day"], "PlayerFilterControl",
         {"PlayerFilterControl": "AllPlayers", "GAMEDATE": "2026-11-25"}),
    ]  # fmt: skip
    assert page.game_date == DAY


def test_a_league_switch_posts_the_league_and_the_filter_once():
    bbm = FakeBbm(ROS, league="703")
    page = source.read(bbm, "ros", "30101")
    assert bbm.calls[1:] == [
        ("postback", urls.PROJECTIONS_PAGE["ros"], "pageTitleRowLeague",
         {"pageTitleRowLeague": "30101", "PlayerFilterControl": "AllPlayers"}),
    ]  # fmt: skip
    assert (page.league_value, page.filter_value) == ("30101", "AllPlayers")


def test_a_league_that_took_without_the_filter_and_date_sets_them_once_more():
    bbm = FakeBbm(DAILY, league="703", day="2026-11-24", ignores=frozenset({"PlayerFilterControl"}))
    with pytest.raises(BbmStateError, match="filter 'AvailableAndMyPlayers'"):
        source.read(bbm, "day", "30101", DAY)
    assert [c[2] for c in bbm.calls[1:]] == ["pageTitleRowLeague", "PlayerFilterControl"]
    assert bbm.calls[2][3] == {"PlayerFilterControl": "AllPlayers", "GAMEDATE": "2026-11-25"}


def test_a_league_switch_that_sets_all_but_the_date_refilters_with_the_date():
    bbm = FakeBbm(DAILY, league="703", day="2026-11-24")
    page = source.read(bbm, "day", "30101", DAY)
    assert [c[2] for c in bbm.calls[1:]] == ["pageTitleRowLeague", "PlayerFilterControl"]
    assert (page.league_value, page.filter_value, page.game_date) == ("30101", "AllPlayers", DAY)


def test_a_league_bbm_would_not_switch_to_is_a_state_error_without_a_refilter():
    bbm = FakeBbm(ROS, league="703", ignores=frozenset({"pageTitleRowLeague"}))
    with pytest.raises(BbmStateError, match="league '703', wanted '30101'"):
        source.read(bbm, "ros", "30101")
    assert [c[2] for c in bbm.calls[1:]] == ["pageTitleRowLeague"]


def test_a_date_bbm_would_not_take_is_a_state_error():
    bbm = FakeBbm(DAILY, day="2026-11-24", ignores=frozenset({"GAMEDATE"}))
    with pytest.raises(BbmStateError, match="date 2026-11-24, wanted 2026-11-25"):
        source.read(bbm, "day", "30101", DAY)


def test_a_league_not_on_the_account_is_never_posted():
    bbm = FakeBbm(ROS)
    with pytest.raises(BbmStateError, match="unknown BBM league '99999'"):
        source.read(bbm, "ros", "99999")
    assert bbm.calls == [("fetch", urls.PROJECTIONS_PAGE["ros"])]


def test_a_page_that_does_not_read_raises_the_parsers_error():
    bbm = FakeBbm("<html><body>changed layout</body></html>")
    with pytest.raises(ParseError):
        source.read(bbm, "ros", "30101")


@pytest.mark.parametrize(("scope", "day"), [("day", None), ("ros", DAY)])
def test_the_daily_page_takes_a_day_and_the_season_none(scope, day):
    bbm = FakeBbm(ROS)
    with pytest.raises(ValueError, match="read for a day"):
        source.read(bbm, scope, "30101", day)
    assert bbm.calls == []
