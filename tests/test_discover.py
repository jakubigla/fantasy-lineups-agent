from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from lineups_agent.browser.session import PageResult
from lineups_agent.cli import _team
from lineups_agent.discover import discover, find_teams
from lineups_agent.sanitize import sanitize

FIXTURE = Path(__file__).resolve().parent / "fixtures/yahoo/h2h/home.html"
ROTO_HOME = Path(__file__).resolve().parent / "fixtures/yahoo/roto/live/home.html"


def test_find_teams_h2h_fixture():
    assert dict(find_teams(FIXTURE.read_text())) == {
        "51006": "9",
        "210011": "9",
        "250013": "9",
        "57007": "6",
        "59008": "7",
    }


def test_find_teams_roto_live_home():
    # Roto home: a "Teams - Rotisserie" table; each row has the team link
    # /nba/<L>/<T> (name may differ per league) followed by the league link /nba/<L>.
    assert find_teams(ROTO_HOME.read_text()) == [
        ("1801", "12"),
        ("2902", "5"),
        ("20003", "3"),
        ("50004", "12"),
        ("51005", "9"),
        ("91010", "1"),
        ("210012", "6"),
        ("83009", "5"),
    ]


def test_find_teams_roto_row_ignores_other_league_link():
    html = (
        '<div id="gamehome-teams"><table><tr><td>'
        '<a href="/nba/10/2">Me</a><a href="/nba/11">other league</a>'
        "</td></tr></table></div>"
    )
    assert find_teams(html) == []


def test_find_teams_roto_fallback():
    html = (
        '<div id="gamehome-teams"><h3><a href="/nba/777">R</a></h3><ul><li>'
        '<a href="/nba/777/standings">s</a><a href="/nba/777/4">T</a>'
        '<a href="/nba/777/5">other</a></li></ul></div>'
    )
    assert find_teams(html) == [("777", "4")]


class FakeSession:
    def __init__(self):
        self.urls = []

    def fetch(self, url):
        self.urls.append(url)
        html = '<input name="crumb" value="SECRET"><a href="/nba/777/4/addplayer">x</a>'
        if url.endswith("/nba"):
            html += '<div id="gamehome-teams"></div>'
        return PageResult(url, url, html, datetime.now(UTC))


def test_discover_writes_sanitized_files(tmp_path):
    session = FakeSession()
    paths = discover("roto", session, tmp_path, [("777", "4")], today=date(2026, 11, 26))
    assert {p.name for p in paths} == {
        "home.html",
        "settings_777.html",
        "standings_777.html",
        "team_777.html",
        "team_777_tomorrow.html",
        "team_777_season.html",
        "links_777.txt",
    }
    assert any(u.endswith("/nba/777/4?date=2026-11-27") for u in session.urls)
    assert any(u.endswith("/nba/777/4?stat1=S_AS_2026") for u in session.urls)
    assert "SECRET" not in (tmp_path / "team_777.html").read_text()
    assert 'value="X"' in (tmp_path / "team_777.html").read_text()
    assert (tmp_path / "links_777.txt").read_text() == "/nba/777/4/addplayer\n"


def test_discover_saves_each_leagues_standings_page_sanitized(tmp_path):
    """#134: each league's classic standings view (``?opt_out=1``, the one shape the guard
    lets out: Live Standings needs a script it denies), saved as
    ``standings_<league>.html`` from that league's own URL, crumbs masked."""

    class Pages(FakeSession):
        def fetch(self, url):
            r = super().fetch(url)
            return PageResult(url, url, r.html + f"<p>page {url}</p>", r.fetched_at)

    session = Pages()
    paths = discover("roto", session, tmp_path, [("777", "4"), ("888", "2")], today=date.today())
    for league in ("777", "888"):
        url = f"https://basketball.fantasysports.yahoo.com/nba/{league}/standings?opt_out=1"
        assert session.urls.count(url) == 1
        page = tmp_path / f"standings_{league}.html"
        assert page in paths
        assert f"page {url}" in page.read_text()
        assert "SECRET" not in page.read_text()


@pytest.mark.parametrize("account", ["h2h", "bbm"])
def test_discover_skips_the_standings_for_an_account_the_guard_denies_them(tmp_path, account):
    """#134: the guard grants the standings view to roto alone, so discover for any other
    account never asks for it (it would be a refused, alarming request) and saves the rest."""
    session = FakeSession()
    paths = discover(account, session, tmp_path, [("777", "4")], today=date(2026, 11, 26))
    assert not any("standings" in u for u in session.urls)
    assert {p.name for p in paths} == {
        "home.html",
        "settings_777.html",
        "team_777.html",
        "team_777_tomorrow.html",
        "team_777_season.html",
        "links_777.txt",
    }


def test_sanitize_cases_and_idempotent():
    raw = (
        '<input type="hidden" name="crumb" value="abc123">'
        '<a href="/x?crumb=abc%2F1&amp;a=b">l</a>'
        '<script>{"crumb":"zzz"}; document.cookie="a=b"</script>'
        "mail me@example.com Set-Cookie: a=b"
    )
    out = sanitize(raw)
    for bad in ("abc123", "abc%2F1", "zzz", "me@example.com", "document.cookie", "Set-Cookie"):
        assert bad not in out
    assert 'name="crumb" value="X"' in out
    assert "crumb=X&amp;a=b" in out
    assert '"crumb":"X"' in out
    assert "user@example.invalid" in out
    assert sanitize(out) == out


def test_no_crumb_leaks_into_any_file_including_links(tmp_path):
    class S(FakeSession):
        def fetch(self, url):
            r = super().fetch(url)
            html = r.html + '<a href="/nba/51006/9/addplayer?crumb=SECRET">a</a>'
            return PageResult(url, url, html, r.fetched_at)

    paths = discover("h2h", S(), tmp_path, [("51006", "9")], today=date(2026, 11, 26))
    assert any(p.name == "links_51006.txt" for p in paths)
    for p in paths:
        assert "SECRET" not in p.read_text()
    assert "crumb=X" in (tmp_path / "links_51006.txt").read_text()


def test_sanitize_other_crumbs_and_account_name():
    raw = (
        '<input type="hidden" name="uh-crumb" value="aaa111">'
        '<input name="jsapicrumb" type="hidden" value="bbb222">'
        '{"chat_context_crumb":"chat_context|ccc333"} crumb: \'ddd444\','
        '<button aria-label="Manage your Yahoo accounts: Jane (me@example.com)">'
        '<h2 class="_yb_77urh7"><span class="_yb_a">Jane</span>'
        '<span class="_yb_b">Doe</span><div class="_yb_c">me@example.com</div></h2>'
    )
    out = sanitize(raw)
    for bad in ("aaa111", "bbb222", "ccc333", "ddd444", "Jane", "Doe"):
        assert bad not in out
    assert 'name="uh-crumb" value="X"' in out
    assert "Manage your Yahoo accounts: User (user@example.invalid)" in out
    assert sanitize(out) == out


def test_team_arg_validation():
    assert _team("51006:9") == ("51006", "9")
    for bad in ("51006", "a:9", "1:", ":2", "1:2:3"):
        with pytest.raises(Exception, match="LEAGUE:TEAM"):
            _team(bad)
