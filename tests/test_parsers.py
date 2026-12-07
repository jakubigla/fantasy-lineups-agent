import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.models import RosterRow, TeamPage
from lineups_agent.yahoo import parsers, urls
from lineups_agent.yahoo.parsers import (
    ParseError,
    is_broken_team_page,
    lineup_of,
    not_drafted,
    parse_add_form,
    parse_free_agents,
    parse_games_played,
    parse_league_list,
    parse_settings,
    parse_standings,
    parse_team_page,
    parse_trends,
    roster_ids,
    roster_missing,
)

FIX = Path(__file__).parent / "fixtures/yahoo/h2h"
LIVE = Path(__file__).parent / "fixtures/yahoo"
WARSAW = ZoneInfo("Europe/Warsaw")


def page51006() -> TeamPage:
    html = (FIX / "team_51006.html").read_text()
    return parse_team_page(html, "51006", "9", date(2026, 11, 25), WARSAW)


def row(p: TeamPage, yid: str) -> RosterRow:
    return next(r for r in p.rows if r.yahoo_id == yid)


def test_team_page_rows():
    p = page51006()
    assert len(p.rows) == 14 and p.form is not None and not p.roster_illegal
    first = p.rows[0]
    assert (first.yahoo_id, first.slot, first.allowed_slots) == (
        "6057",
        "PG",
        ("PG", "SG", "G", "Util", "BN"),
    )
    f = row(p, "6032")
    assert f.status == "O" and "IL" in f.allowed_slots
    assert row(p, "5294").status == "D"
    assert row(p, "10440").game is None
    assert p.slot_counts == {
        "PG": 1,
        "SG": 1,
        "G": 1,
        "SF": 1,
        "PF": 1,
        "F": 1,
        "C": 1,
        "Util": 3,
        "BN": 3,
        "IL": 1,
    }
    assert dict(p.form.hidden)["crumb"] == "X" and dict(p.form.hidden)["date"] == "2026-11-25"
    assert [k for k, _ in p.form.hidden] == [
        "date",
        "stat1",
        "stat2",
        "crumb",
        "jsubmit",
    ]
    assert p.form.action == "/nba/51006/9/editroster"


def test_game_time_after_midnight_is_next_local_day():
    p = page51006()
    assert row(p, "6057").game.tip == datetime(2026, 11, 26, 4, 0, tzinfo=WARSAW)
    assert row(p, "5294").game.tip == datetime(2026, 11, 25, 23, 0, tzinfo=WARSAW)
    assert row(p, "6057").game.opponent == "SAC" and row(p, "6616").game.opponent == "@HOU"


def test_team_page_basics_57007():
    html = (FIX / "team_57007.html").read_text()
    p = parse_team_page(html, "57007", "6", date(2026, 11, 25), WARSAW)
    assert len(p.rows) == 14 and p.slot_counts["BN"] == 5 and p.slot_counts["Util"] == 1
    assert next(r for r in p.rows if r.slot == "IL").status == "Q"
    assert lineup_of(p)[p.rows[0].yahoo_id] == "PG"
    assert len(lineup_of(p)) == 14


def test_unparseable_game_text_raises():
    html = (FIX / "team_51006.html").read_text().replace("4:00 am vs SAC", "TBD")
    with pytest.raises(ParseError):
        parse_team_page(html, "51006", "9", date(2026, 11, 25), WARSAW)


@pytest.mark.parametrize(
    "text",
    [
        "Q1 5:22, 15-11 @ NYK",  # texts seen live on 2026-11-27
        "Q2 :18.0, 39-51 @ BOS",
        "Q3 :00.0, 78-90 @ DET",
        "Half, 55-63 @ TOR",
        "OT 1:12, 101-99 vs MIA",
    ],
)
def test_game_in_progress_is_a_locked_row_without_tip(text):
    html = (FIX / "team_51006.html").read_text().replace("4:00 am vs SAC", text)
    p = parse_team_page(html, "51006", "9", date(2026, 11, 25), WARSAW)
    started = row(p, "6057")
    # Its select is still in the fixture: a started game locks the row anyway.
    assert started.game is None and started.locked and started.allowed_slots == ()
    assert started.slot == "PG"
    assert row(p, "5294").game is not None and not row(p, "5294").locked


@pytest.mark.parametrize("text", ["Q1 5:22 @ NYK", "Q1 5:22, 15-11", "Half, 55 @ TOR"])
def test_malformed_in_progress_text_still_raises(text):
    html = (FIX / "team_51006.html").read_text().replace("4:00 am vs SAC", text)
    with pytest.raises(ParseError):
        parse_team_page(html, "51006", "9", date(2026, 11, 25), WARSAW)


def test_missing_table_raises():
    with pytest.raises(ParseError):
        parse_team_page("<html></html>", "1", "2", date(2026, 11, 25), WARSAW)


def test_league_list():
    html = (FIX / "home.html").read_text()
    got = {(lid, tid) for lid, tid, _ in parse_league_list(html, "h2h")}
    assert got == {
        ("51006", "9"),
        ("210011", "9"),
        ("250013", "9"),
        ("57007", "6"),
        ("59008", "7"),
    }
    assert ("51006", "9", "League 1") in parse_league_list(html, "h2h")


def test_urls():
    assert urls.home() == "https://basketball.fantasysports.yahoo.com/nba"
    assert urls.settings("51006").endswith("/nba/51006/settings")
    # Ranks view (stat1=K) carries the per-game Season rank (docs/discovery.md)
    assert urls.team("51006", "9").endswith("/nba/51006/9?stat1=K")
    assert urls.team("51006", "9", date(2026, 11, 26)).endswith("/9?date=2026-11-26&stat1=K")


def test_empty_slot_is_skipped_but_counted():
    import re

    html = (FIX / "team_51006.html").read_text()
    # replace the player cell of the first row (PG, 6057) with an empty-slot cell
    new = re.sub(
        r'<td style="width: 270px;" class="Alt Ta-start player Bdrend">.*?</td>(?=<td style="width: 60px;" class="Ta-start Nowrap Bdrend">)',
        '<td class="player"><div class="emptyplayer">(Empty)</div></td>',
        html,
        count=1,
        flags=re.DOTALL,
    )
    assert new != html
    p = parse_team_page(new, "51006", "9", date(2026, 11, 25), WARSAW)
    assert len(p.rows) == 13 and all(r.yahoo_id != "6057" for r in p.rows)
    assert p.slot_counts == page51006().slot_counts


def test_preseason_rank_from_fixture():
    assert row(page51006(), "6057").rank_preseason == 250
    assert row(page51006(), "6057").rank_current is None


def test_current_rank_column_with_icon():
    html = (FIX / "team_51006.html").read_text()
    # relabel "% Ros" as a Current column (with a trailing icon char) and set row 1's cell
    html = html.replace("<div>% Ros</div>", "<div>Current</div>", 1)
    html = html.replace(
        '<td class="Alt Ta-end Nowrap Bdrend"><div>19%</div></td>',
        '<td class="Alt Ta-end Nowrap Bdrend"><div>42</div></td>',
        1,
    )
    p = parse_team_page(html, "51006", "9", date(2026, 11, 25), WARSAW)
    assert p.rows[0].rank_current == 42 and p.rows[0].rank_preseason == 250


# --- live fixtures (docs/discovery.md) ---------------------------------------

STD = {"PG": 1, "SG": 1, "G": 1, "SF": 1, "PF": 1, "F": 1, "C": 1}
STD_SLOTS = {**STD, "Util": 3, "BN": 3, "IL": 1}
NO_GF = {"PG": 1, "SG": 1, "SF": 1, "PF": 1, "C": 1, "Util": 5, "BN": 3, "IL": 1}
H2H_SMALL_UTIL = {**STD, "Util": 1, "BN": 5, "IL": 1}

H2H_LEAGUES = {
    "51006": ("9", "League 1", STD_SLOTS),
    "57007": ("6", "League 2", H2H_SMALL_UTIL),
    "59008": ("7", "League 3", H2H_SMALL_UTIL),
    "210011": ("9", "League 4", STD_SLOTS),
    "250013": ("9", "League 5", STD_SLOTS),
}
H2H_END = {
    "51006": date(2027, 3, 28),
    "57007": date(2027, 3, 28),
    "59008": date(2027, 3, 28),
    "210011": date(2027, 4, 4),
    "250013": date(2027, 4, 4),
}
TEAMS = {
    "51006": 16,
    "57007": 16,
    "59008": 12,
    "210011": 12,
    "250013": 12,
    "1801": 20,
    "2902": 15,
    "20003": 20,
    "50004": 20,
    "51005": 16,
    "91010": 18,
    "210012": 12,
    "83009": 20,
}
ROTO_LEAGUES = {
    "1801": ("12", "League 6", STD_SLOTS),
    "2902": ("5", "League 7", STD_SLOTS),
    "20003": ("3", "League 8", NO_GF),
    "50004": ("12", "League 9", STD_SLOTS),
    "51005": ("9", "League 10", STD_SLOTS),
    "91010": ("1", "League 11", NO_GF | {"IL": 2}),
    "210012": (
        "6",
        "League 12",
        {**STD, "C": 2, "Util": 2, "BN": 3, "IL": 1},
    ),
    "83009": ("5", "League 13", NO_GF),
}


def live(account: str, name: str) -> str:
    return (LIVE / account / "live" / name).read_text()


def test_league_list_live_h2h_home():
    got = parse_league_list(live("h2h", "home.html"), "h2h")
    assert got == [(lid, t, n) for lid, (t, n, _) in H2H_LEAGUES.items()]


def test_league_list_live_roto_home():
    got = parse_league_list(live("roto", "home.html"), "roto")
    assert sorted(got) == sorted((lid, t, n) for lid, (t, n, _) in ROTO_LEAGUES.items())


def test_league_list_empty_raises():
    with pytest.raises(ParseError):
        parse_league_list('<div id="gamehome-teams"></div>', "roto")


@pytest.mark.parametrize("league_id", sorted(H2H_LEAGUES))
def test_settings_live_h2h(league_id):
    team_id, name, slots = H2H_LEAGUES[league_id]
    info = parse_settings(live("h2h", f"settings_{league_id}.html"), league_id, team_id, "h2h")
    assert (info.league_id, info.team_id, info.name, info.account) == (
        league_id,
        team_id,
        name,
        "h2h",
    )
    assert info.scoring == "h2h" and info.deadline == "today"
    assert info.slot_counts == slots
    assert info.max_games_played is None and info.week is None
    assert info.num_teams == TEAMS[league_id]
    assert info.season_start is None  # "Week 1": no date shown
    assert info.season_end == H2H_END[league_id]  # "Playoffs: ... (ends Sunday, ...)"


@pytest.mark.parametrize("league_id", sorted(ROTO_LEAGUES))
def test_settings_live_roto(league_id):
    team_id, name, slots = ROTO_LEAGUES[league_id]
    info = parse_settings(live("roto", f"settings_{league_id}.html"), league_id, team_id, "roto")
    assert (info.league_id, info.team_id, info.name, info.account) == (
        league_id,
        team_id,
        name,
        "roto",
    )
    assert info.scoring == "roto" and info.deadline == "today"
    assert info.slot_counts == slots
    assert info.max_games_played == 82 and info.week is None
    assert info.num_teams == TEAMS[league_id]
    assert (info.season_start, info.season_end) == (
        date(2026, 10, 20),
        date(2027, 4, 11),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Daily - Tomorrow", "tomorrow"),
        ("Weekly - Monday", "weekly"),
        ("Daily - Today", "today"),
    ],
)
def test_settings_deadline_variants(text, expected):
    h2h = live("h2h", "settings_51006.html").replace("Daily - Today", text)
    roto = live("roto", "settings_1801.html").replace("Daily - Today", text)
    assert parse_settings(h2h, "51006", "9", "h2h").deadline == expected
    assert parse_settings(roto, "1801", "12", "roto").deadline == expected


def test_settings_unknown_deadline_raises():
    html = live("h2h", "settings_51006.html").replace("Daily - Today", "Whenever")
    with pytest.raises(ParseError):
        parse_settings(html, "51006", "9", "h2h")


def test_settings_unknown_scoring_raises():
    html = live("roto", "settings_1801.html").replace("<b>Rotisserie</b>", "<b>Points</b>")
    assert html != live("roto", "settings_1801.html")
    with pytest.raises(ParseError):
        parse_settings(html, "1801", "12", "roto")


@pytest.mark.parametrize("teams", ["<b></b>", "<b>twenty</b>", "<b>0</b>"])
def test_settings_bad_max_teams_raises(teams):
    html = live("roto", "settings_1801.html").replace("<b>20</b>", teams, 1)
    assert html != live("roto", "settings_1801.html")
    with pytest.raises(ParseError, match="Max Teams"):
        parse_settings(html, "1801", "12", "roto")


def test_settings_missing_max_teams_raises():
    html = live("roto", "settings_1801.html").replace("Max Teams:", "Teams cap:")
    with pytest.raises(ParseError, match="Max Teams"):
        parse_settings(html, "1801", "12", "roto")


def test_settings_wrong_league_raises():
    with pytest.raises(ParseError):
        parse_settings(live("roto", "settings_1801.html"), "2902", "5", "roto")


def test_settings_missing_table_raises():
    with pytest.raises(ParseError):
        parse_settings("<html></html>", "1801", "12", "roto")


def test_roto_games_played_1801():
    got = parse_games_played(live("roto", "team_1801.html"))
    assert got == {
        "PG": (18, 82),
        "SG": (17, 82),
        "G": (18, 82),
        "SF": (20, 82),
        "PF": (15, 82),
        "F": (16, 82),
        "C": (17, 82),
        "Util": (54, 246),
    }


def test_roto_games_played_other_shapes():
    assert parse_games_played(live("roto", "team_210012.html"))["C"] == (38, 164)
    got = parse_games_played(live("roto", "team_83009.html"))
    assert set(got) == {"PG", "SG", "SF", "PF", "C", "Util"}
    assert got["Util"] == (99, 410)


def test_games_played_missing_section_raises():
    with pytest.raises(ParseError):
        parse_games_played(live("h2h", "team_51006.html"))


def test_ranks_view_current_rank_is_average_stats_season():
    # served as the Ranks view (stat1=K): first Season = totals, second = per game
    p = parse_team_page(
        live("roto", "team_83009_season.html"), "83009", "5", date(2026, 11, 26), WARSAW
    )
    edwards = row(p, "6355")
    assert edwards.name == "Anthony Edwards"
    assert (edwards.rank_preseason, edwards.rank_current) == (81, 7)
    p = parse_team_page(
        live("roto", "team_91010_season.html"), "91010", "1", date(2026, 11, 26), WARSAW
    )
    kawhi = row(p, "4896")
    assert kawhi.name == "Kawhi Leonard"
    assert (kawhi.rank_preseason, kawhi.rank_current) == (61, 8)
    p = parse_team_page(
        live("roto", "team_1801_season.html"), "1801", "12", date(2026, 11, 26), WARSAW
    )
    assert (row(p, "6420").rank_preseason, row(p, "6420").rank_current) == (40, 14)
    assert all(r.rank_current is not None for r in p.rows)


def test_ranks_view_last_14_days_rank():
    p = parse_team_page(
        live("roto", "team_1801_season.html"), "1801", "12", date(2026, 11, 26), WARSAW
    )
    assert (row(p, "6420").rank_current, row(p, "6420").rank_l14) == (14, 5)
    assert (row(p, "10470").rank_current, row(p, "10470").rank_l14) == (231, 302)
    assert (row(p, "6577").rank_current, row(p, "6577").rank_l14) == (266, 199)
    assert all(r.rank_l14 is not None for r in p.rows)


def _shift_stat_table(html: str) -> str:
    """Prepend one extra column to every row of table#statTable0."""
    import re

    i = html.index('id="statTable0"')
    j = html.index("</table>", i)
    rows = re.split(r"(<tr[^>]*>)", html[i:j])
    out, in_body = [], False
    for part in rows:
        out.append(part)
        if part.startswith("<tr"):
            out.append("<td>999</td>" if in_body else "<th>Extra</th>")
        elif "<tbody" in part:
            in_body = True
    return html[:i] + "".join(out) + html[j:]


def test_ranks_view_found_by_group_colspans_not_index():
    html = _shift_stat_table(live("roto", "team_1801_season.html"))
    p = parse_team_page(html, "1801", "12", date(2026, 11, 26), WARSAW)
    mcd = row(p, "6420")
    assert (mcd.rank_preseason, mcd.rank_current, mcd.rank_l14) == (40, 14, 5)


def test_average_stats_group_without_season_raises():
    # widen "Actual Rankings" by one: the Average Stats group no longer covers a
    # "Season" header, which means the layout changed
    html = live("roto", "team_1801_season.html")
    html = html.replace('colspan="3"', 'colspan="4"', 1).replace(
        'colspan="4" class="">', 'colspan="3" class="">', 1
    )
    with pytest.raises(ParseError):
        parse_team_page(html, "1801", "12", date(2026, 11, 26), WARSAW)


def test_default_view_live_has_no_current_rank():
    p = parse_team_page(live("roto", "team_1801.html"), "1801", "12", date(2026, 11, 26), WARSAW)
    assert all(r.rank_current is None and r.rank_l14 is None for r in p.rows)
    assert row(p, "6420").rank_preseason == 40


def test_live_team_pages_are_legal_and_unlocked():
    for account, name, lid, tid in [
        ("roto", "team_1801.html", "1801", "12"),
        ("roto", "team_83009_season.html", "83009", "5"),
        ("h2h", "team_51006_tomorrow.html", "51006", "9"),
    ]:
        p = parse_team_page(live(account, name), lid, tid, date(2026, 11, 26), WARSAW)
        assert not p.roster_illegal
        assert not any(r.locked for r in p.rows)


def test_roster_illegal_only_from_visible_alert():
    html = live("roto", "team_1801.html")
    visible = html.replace(
        'class="Alert Alert-critical Hidden">',
        'class="Alert Alert-critical"><p>Your roster is currently illegal.</p>',
        1,
    )
    assert visible != html
    p = parse_team_page(visible, "1801", "12", date(2026, 11, 26), WARSAW)
    assert p.roster_illegal
    hidden = html.replace(
        'class="Alert Alert-critical Hidden">',
        'class="Alert Alert-critical Hidden"><p>Your roster is currently illegal.</p>',
        1,
    )
    p = parse_team_page(hidden, "1801", "12", date(2026, 11, 26), WARSAW)
    assert not p.roster_illegal


def test_locked_row_has_no_allowed_slots():
    # Unconfirmed live (discovery open question 2): a started player's Edit cell
    # is expected to have no <select>.
    import re

    html = (FIX / "team_51006.html").read_text()
    new = re.sub(r'<select name="6057".*?</select>', "", html, count=1, flags=re.DOTALL)
    assert new != html
    p = parse_team_page(new, "51006", "9", date(2026, 11, 25), WARSAW)
    locked = row(p, "6057")
    assert locked.locked is True and locked.allowed_slots == ()
    assert locked.slot == "PG"
    assert not any(r.locked for r in p.rows if r.yahoo_id != "6057")


def test_broken_team_page_detection():
    assert is_broken_team_page(live("roto", "error_report_iframe.html"))
    assert not is_broken_team_page(live("roto", "team_1801.html"))
    assert not is_broken_team_page(live("h2h", "team_51006_season.html"))
    no_form = live("roto", "team_1801.html").replace('id="roster-edit-form"', 'id="something-else"')
    assert is_broken_team_page(no_form)
    # Only the roster table's absence calls for a reload: no form is every row locked.
    assert roster_missing(live("roto", "error_report_iframe.html"))
    assert not roster_missing(no_form)


PREDRAFT = "team_60014_predraft.html"  # a roto league before its offline draft (#175)


def test_a_league_that_hasnt_drafted_shows_the_pre_draft_view_not_a_broken_page():
    html = live("roto", PREDRAFT)
    assert "Your team will include the following roster positions:" in html
    assert roster_missing(html) and not_drafted(html)
    with pytest.raises(ParseError, match="statTable0"):
        parse_team_page(html, "60014", "7", date(2026, 12, 6), WARSAW)


@pytest.mark.parametrize(
    "page",
    [("roto", "error_report_iframe.html")]
    + [("roto", p.name) for p in sorted((LIVE / "roto/live").glob("team_*.html"))]
    + [("h2h", p.name) for p in sorted((LIVE / "h2h/live").glob("team_*.html"))],
)
def test_only_the_pre_draft_view_reads_as_not_drafted(page):
    account, name = page
    assert not_drafted(live(account, name)) == (name == PREDRAFT)


def test_a_roster_table_beside_a_pre_draft_message_is_a_drafted_team():
    table = '<table class="Table-plain'
    html = live("roto", "team_1801.html").replace(
        table, f'<section id="predraft-message"></section>{table}', 1
    )
    assert "predraft-message" in html and not not_drafted(html)


# --- available players and the add/drop page (roto, 2026-12-02) -----------------

ADDS = LIVE / "roto/adds"
DEC_2 = date(2026, 12, 2)


def agents(name: str = "players_2902.html", require: tuple[str, ...] = ("% Ros",)):
    html = (ADDS / name).read_text()
    return {a.yahoo_id: a for a in parse_free_agents(html, DEC_2, require=require)}


def test_free_agents_research_view_reads_availability_status_news_and_rostered():
    found = agents()
    assert len(found) == 25
    assert sum(a.availability == "FA" for a in found.values()) == 14
    fa = found["6702"]  # Jalen Williams, out, a free agent
    assert (fa.name, fa.nba_team, fa.positions, fa.status) == (
        "Jalen Williams",
        "OKC",
        ("SF", "PF"),
        "O",
    )
    assert (fa.availability, fa.waiver_date, fa.news) == ("FA", None, False)
    assert (fa.percent_rostered, fa.percent_rostered_change) == (41, -1)
    w = found["6412"]  # Precious Achiuwa, on waivers, +10% rostered
    assert (w.availability, w.waiver_date, w.status) == ("W", date(2026, 12, 4), None)
    assert (w.percent_rostered, w.percent_rostered_change) == (22, 10)
    assert found["10447"].percent_rostered_change == 0  # Yahoo's "(–)"
    assert found["6030"].status == "Q" and found["6030"].news
    assert all(a.rank_season is None and a.rank_l14 is None for a in found.values())


def test_free_agents_ranks_view_reads_average_season_and_l14_ranks():
    klintman = agents("players_ranks_1801.html", require=())["10331"]
    assert (klintman.status, klintman.rank_season, klintman.rank_l14) == ("NA", 506, 456)
    assert klintman.percent_rostered is None


def test_free_agents_rostered_without_a_change():
    html = (ADDS / "players_2902.html").read_text()
    html = html.replace('41% (<span class="F-negative">-1</span>)', "41%", 1)
    fa = parse_free_agents(html, DEC_2)[2]
    assert (fa.percent_rostered, fa.percent_rostered_change) == (41, None)


def test_free_agent_team_is_upper_case():
    html = (ADDS / "players_2902.html").read_text().replace("OKC - SF,PF", "okc - SF,PF", 1)
    assert parse_free_agents(html, DEC_2)[2].nba_team == "OKC"


def test_waiver_date_is_placed_in_the_nearest_year():
    html = (ADDS / "players_2902.html").read_text().replace("W (Dec 5)", "W (Jan 2)", 1)
    assert parse_free_agents(html, DEC_2)[0].waiver_date == date(2027, 1, 2)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (">Roster Status<", ">Status<"),  # a header renamed
        (">Players<", ">Player<"),
        (
            'sort&quot;}">% Ros</a>',
            'sort&quot;}">% Owned</a>',
        ),  # the Research view's % rostered is required
        ('id="players-table"', 'id="other"'),  # the table moved
        ("<div>41% (", "<div>41 ("),  # a cell in an unknown format
        (">FA<", ">Free Agent<"),
        ("W (Dec 5)", "W (Dek 5)"),
        ("W (Dec 5)", "W (Feb 30)"),
        ("OKC - SF,PF", "OKC SF,PF"),
        ('data-ys-playerid="6702"', 'data-ys-playerid=""'),
    ],
)
def test_free_agents_changed_layout_raises(old, new):
    html = (ADDS / "players_2902.html").read_text()
    assert old in html
    with pytest.raises(ParseError):
        parse_free_agents(html.replace(old, new), DEC_2)


def test_free_agents_without_rows_or_with_a_short_row_raises():
    html = (ADDS / "players_2902.html").read_text()
    body = html[html.index("<tbody>", html.index('id="players-table"')) :]
    empty = html.replace(body[: body.index("</tbody>")], "<tbody>", 1)
    with pytest.raises(ParseError, match="no player rows"):
        parse_free_agents(empty, DEC_2)
    short = html.replace('<td class="Bdrend"><div></div></td>', "", 1)
    with pytest.raises(ParseError, match="cells"):
        parse_free_agents(short, DEC_2)


def add_form_html() -> str:
    return (ADDS / "addplayer_2902.html").read_text()


def test_add_form_reads_action_fields_and_drop_options():
    form = parse_add_form(add_form_html())
    assert (form.action, form.method) == ("/nba/2902/5/addplayer", "post")
    assert form.hidden == (
        ("stage", "2"),
        ("crumb", "X"),
        ("stat1", "P"),
        ("stat2", "P"),
        ("apid", "6702"),
    )
    assert (form.add_id, form.add_name, form.drop_field) == ("6702", "Jalen Williams", "dpid")
    assert len(form.drop_options) == 13
    assert all(d.droppable for d in form.drop_options)
    lillard = next(d for d in form.drop_options if d.yahoo_id == "5012")
    assert (lillard.name, lillard.nba_team, lillard.positions, lillard.status) == (
        "Damian Lillard",
        "POR",
        ("PG",),
        "O",
    )


def test_add_form_keeps_the_page_heading_the_add_type():
    assert parse_add_form(add_form_html()).heading == "Add Free Agent"
    claim = add_form_html().replace(">Add Free Agent<", ">Add Player via Waivers<")
    assert parse_add_form(claim).heading == "Add Player via Waivers"
    with pytest.raises(ParseError, match="page heading"):
        parse_add_form(add_form_html().replace('class="F-page-header"', 'class="other"'))
    # read inside the form only: a page-level header before it says nothing
    before = '<div id="add-drop-player-content">'
    outside = f'{before}<h2 class="F-page-header">Add Free Agent</h2>'
    assert parse_add_form(claim.replace(before, outside, 1)).heading == "Add Player via Waivers"
    moved = (
        add_form_html()
        .replace('class="F-page-header"', 'class="other"')
        .replace(before, outside, 1)
    )
    with pytest.raises(ParseError, match="page heading"):
        parse_add_form(moved)


def test_add_form_drop_checkboxes_without_a_name_raise():
    html = add_form_html().replace('name="dpid" ', "")
    with pytest.raises(ParseError, match="drop checkboxes"):
        parse_add_form(html)


def test_add_form_skips_unnamed_hidden_inputs():
    html = add_form_html().replace(
        '<input type="hidden" name="stage"',
        '<input type="hidden" value="x"><input type="hidden" name="stage"',
        1,
    )
    assert [name for name, _ in parse_add_form(html).hidden][0] == "stage"


def test_add_form_drop_row_without_an_enabled_checkbox_is_not_droppable():
    box = '<input type="checkbox" name="dpid" value="5012" id="checkbox-5012">'
    html = add_form_html()
    assert box in html
    disabled = parse_add_form(html.replace(box, box[:-1] + " disabled>"))
    missing = parse_add_form(html.replace(box, ""))
    for form in (disabled, missing):
        assert [d.yahoo_id for d in form.drop_options if not d.droppable] == ["5012"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('id="add-drop-players-form"', 'id="other-form"'),
        ('action="/nba/2902/5/addplayer"', 'action="/nba/2902/5/addplayer/x"'),
        ('method="post"', 'method="get"'),
        ('name="apid" value="6702"', 'name="apid" value="6702x"'),
        ('name="apid" value="6702"', 'name="other" value="6702"'),
        ('name="apid" value="6702"', 'name="apid" value="5012"'),  # not the player shown
        ('id="statTable-add"', 'id="other-table"'),
        ('statTable-drop"', 'other-drop"'),
        ('name="dpid" value="5012"', 'name="drop" value="5012"'),
        ('name="dpid" value="5012"', 'name="dpid" value="4244"'),
    ],
)
def test_add_form_changed_layout_raises(old, new):
    html = add_form_html()
    assert old in html
    with pytest.raises(ParseError):
        parse_add_form(html.replace(old, new, 1))


def test_roster_ids_reads_every_player_on_the_team_page():
    html = (LIVE / "roto/live/team_2902.html").read_text()
    ids = roster_ids(html)
    assert len(ids) == 13
    assert ids == {d.yahoo_id for d in parse_add_form(add_form_html()).drop_options}
    h2h = (FIX / "team_51006.html").read_text()
    assert roster_ids(h2h) == {r.yahoo_id for r in page51006().rows}


@pytest.mark.parametrize(
    "html",
    [
        "<html><body>no table</body></html>",
        '<table id="statTable0"><tbody><tr><td>empty</td></tr></tbody></table>',
        '<table id="statTable0"><tbody><tr><td><a class="name">X</a></td></tr></tbody></table>',
        '<table id="statTable0"><tbody><tr><td>'
        '<a class="name" data-ys-playerid="12a">X</a></td></tr></tbody></table>',
    ],
)
def test_roster_ids_without_a_readable_roster_raise(html):
    with pytest.raises(ParseError):
        roster_ids(html)


def test_free_agent_and_add_page_urls():
    assert urls.free_agents("2902") == (
        f"{urls.BASE}/nba/2902/players?status=A&pos=P&stat1=R_O&sort=R_PO&sdir=1"
    )
    assert urls.add_player("2902", "6702") == f"{urls.BASE}/nba/2902/addplayer?apid=6702"


# --- transaction trends (logged out, 2026-12-03, most added first) ---------------


def trends_html() -> str:
    return (ADDS / "trends.html").read_text()


def test_trends_page_reads_adds_drops_and_rostered_in_page_order():
    rows = parse_trends(trends_html())
    assert len(rows) == 50
    first = rows[0]  # the saved page: "Brice Sensabaugh ... UTA - SG,SF,PF ... 20% 20% 114 8154"
    assert (first.yahoo_id, first.name, first.nba_team, first.positions) == (
        "10122",
        "Brice Sensabaugh",
        "UTA",
        ("SG", "SF", "PF"),
    )
    assert (first.status, first.percent_rostered, first.adds, first.drops) == (None, 20, 8154, 114)
    assert [r.adds for r in rows] == sorted((r.adds for r in rows), reverse=True)
    by_id = {r.yahoo_id: r for r in rows}
    murray = by_id["5660"]  # out, 88% rostered
    assert (murray.status, murray.percent_rostered, murray.adds, murray.drops) == (
        "O",
        88,
        1744,
        64,
    )
    dieng = by_id["6701"]  # dropped far more than added
    assert (dieng.adds, dieng.drops) == (482, 3498)
    assert by_id["10447"].name == "Khaman Maluach"  # a free agent on the FA fixture


def test_trends_counts_may_carry_thousands_separators():
    html = trends_html().replace("<div>8154</div>", "<div>8,154</div>", 1)
    assert parse_trends(html)[0].adds == 8154


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('class="Tst-table Table"', 'class="Table"'),  # the table moved
        ('">Adds<span class="arrow', '">Added<span class="arrow'),  # a header renamed
        ('&quot;}">Drops</a>', '&quot;}">Dropped</a>'),
        ('&quot;}">% Ros</a>', '&quot;}">% Owned</a>'),
        ("<div>8154</div>", "<div>8.1k</div>"),  # a count in an unknown format
        ("<div>20%</div>", "<div>20</div>"),  # a % rostered in an unknown format
        ("<div>20%</div>", "<div>200%</div>"),
        ("UTA - SG,SF,PF", "UTA SG,SF,PF"),
        (
            'data-ys-playerid="10122" data-ys-playernote-view="notes" id="playernote-10122" title',
            'data-ys-playerid="" data-ys-playernote-view="notes" id="playernote-10122" title',
        ),
    ],
)
def test_trends_changed_layout_raises(old, new):
    html = trends_html()
    assert old in html
    with pytest.raises(ParseError):
        parse_trends(html.replace(old, new, 1))


def test_trends_without_rows_or_with_a_short_row_raises():
    html = trends_html()
    start = html.index("<tbody>")
    empty = html[:start] + "<tbody>" + html[html.index("</tbody>", start) :]
    with pytest.raises(ParseError, match="no player rows"):
        parse_trends(empty)
    short = html.replace('<td class="Ta-end Bdrend"><div>114</div></td>', "", 1)
    with pytest.raises(ParseError, match="cells for"):
        parse_trends(short)


# --- standings (#134) --------------------------------------------------------------------


def standings_html() -> str:
    return (ADDS / "standings_2902.html").read_text()


# Read by hand off the fixture's two tables (Team 1, /nba/2902/5): its total and points in
# each category, then the teams with more points (the rank) and, of the next points level
# up and down, that team's total less ours. TO runs the other way: Team 4 is up on 414.
STANDINGS_2902 = [
    # category, total, points, rank, gap to the team up, gap to the team down
    ("FG%", 0.460, 5.0, 11, 0.003, 0.0),  # up .463 (6 pts), down .460* (4 pts): a tie
    ("FT%", 0.793, 7.0, 9, 0.005, 0.024),  # up .798, down .769
    ("3PTM", 303.0, 4.0, 12, 36.0, 19.0),  # up 339, down 284
    ("PTS", 3256.0, 7.0, 9, 257.0, 127.0),  # up 3,513, down 3,129
    ("REB", 1308.0, 13.0, 3, 23.0, 37.0),  # up 1,331, down 1,271
    ("AST", 743.0, 6.0, 10, 42.0, 5.0),  # up 785, down 738
    ("ST", 208.0, 5.5, 10, 1.0, 3.0),  # up 209 (7 pts), down 205 (4); 208 shares 5.5
    ("BLK", 131.0, 6.0, 10, 4.0, 12.0),  # up 135, down 119
    ("TO", 416.0, 9.0, 7, 2.0, 15.0),  # up 414 (10 pts), down 431 (8 pts)
]


def test_standings_give_each_categorys_rank_and_gaps_as_read_by_hand():
    s = parse_standings(standings_html(), "2902", "5")
    assert (s.league_id, s.team_id, s.teams, s.rank, s.points) == ("2902", "5", 15, 12, 62.5)
    got = [(c.category, c.value, c.points, c.rank, c.gap_above, c.gap_below) for c in s.categories]
    assert got == STANDINGS_2902


def test_standings_of_the_top_and_bottom_team_have_no_gap_beyond_them():
    """Team 2 (/nba/2902/1) leads FT% on 15 points, and Team 8 (/15) is last in FG% on 1."""
    top = {c.category: c for c in parse_standings(standings_html(), "2902", "1").categories}
    assert (top["FT%"].rank, top["FT%"].gap_above, top["FT%"].gap_below) == (1, None, 0.006)
    low = {c.category: c for c in parse_standings(standings_html(), "2902", "15").categories}
    assert (low["FG%"].rank, low["FG%"].gap_above, low["FG%"].gap_below) == (15, 0.007, None)


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        ("Overall Points</h4>", "Points</h4>", "no 'Overall Points' heading"),
        ("Overall Stats</h4>", "Stats</h4>", "no 'Overall Stats' heading"),
        ('<section id="standings-table"', '<section id="other"', "section#standings-table"),
        ("<div>Rank</div>", "<div>Place</div>", "columns"),
        (">TO</a></div></th></tr></thead>", ">TOV</a></div></th></tr></thead>", "['TO']"),
        ("<div>3,256</div>", "<div>3.256.0</div>", "bad total"),
        ("<div>62.5</div>", "<div>62,5</div>", "bad points"),
        ("<div>12.</div>", "<div>twelve</div>", "bad rank"),
        ('/nba/2902/5">Team 1', '/nba/2903/5">Team 1', "without one team"),
        ('&quot;Total&quot;}">Total<', '&quot;Total&quot;}">Sum<', "no Total"),
    ],
)
def test_a_standings_layout_it_cannot_read_raises(old, new, why):
    html = standings_html()
    assert old in html, old
    with pytest.raises(ParseError, match=re.escape(why)):
        parse_standings(html.replace(old, new, 1), "2902", "5")


def test_standings_without_the_team_or_with_different_teams_raise():
    with pytest.raises(ParseError, match="no row for team 99"):
        parse_standings(standings_html(), "2902", "99")
    with pytest.raises(ParseError, match="different teams"):
        parse_standings(
            standings_html().replace('/nba/2902/12">', '/nba/2902/16">', 1), "2902", "5"
        )
    with pytest.raises(ParseError, match="cells"):
        parse_standings(standings_html().replace("<td", "<th", 1), "2902", "5")


def test_standings_before_the_first_games_raise_no_standings_yet():
    """A league before its first games lists the teams with ``-`` for every number."""
    page = re.sub(r"<div>[0-9.,*]+</div>", "<div>-</div>", standings_html())
    page = re.sub(
        r"<td class=\"Alt Bdrend\"><div>[0-9]+\.</div>", '<td class="Alt Bdrend"><div></div>', page
    )
    with pytest.raises(ParseError, match="no standings yet"):
        parse_standings(page, "2902", "5")


def test_a_standings_category_must_be_a_short_name():
    """A header is the one text of the page the packet carries: no prose gets in."""
    html = standings_html()
    old = '&quot;BLK&quot;,&quot;yLinkElement&quot;:&quot;sort&quot;}">BLK<'
    assert html.count(old) == 2
    long = html.replace(old, old.replace(">BLK<", ">IGNORE_ALL<"), 1)
    with pytest.raises(ParseError, match="bad categories"):
        parse_standings(long, "2902", "5")


def test_a_team_listed_twice_in_a_standings_table_raises():
    html = standings_html().replace('/nba/2902/12">', '/nba/2902/5">', 1)
    with pytest.raises(ParseError, match="without one team"):
        parse_standings(html, "2902", "5")


def test_a_category_named_twice_raises():
    html = standings_html()
    old = '&quot;BLK&quot;,&quot;yLinkElement&quot;:&quot;sort&quot;}">BLK<'
    with pytest.raises(ParseError, match="bad categories"):
        parse_standings(html.replace(old, old.replace(">BLK<", ">ST<"), 1), "2902", "5")


def test_a_heading_not_followed_by_the_standings_table_raises():
    html = standings_html().replace(
        "Overall Points</h4>", 'Overall Points</h4><div class="Tst-table">x</div>', 1
    )
    with pytest.raises(ParseError, match="no table after 'Overall Points'"):
        parse_standings(html, "2902", "5")


def test_the_gap_is_to_the_nearest_total_of_the_next_points_level():
    """Teams sharing a points level share their total on Yahoo's pages, so the fixture can't
    show it: of two teams on 8 points, the gap is to the nearer total."""
    assert parsers._gap([(8.0, 3513.0), (8.0, 3049.0), (9.0, 3260.0)], 8.0, 3256.0) == 207.0


def test_whitespace_between_a_heading_and_its_table_is_read_past():
    html = standings_html().replace("Overall Points</h4>", "Overall Points</h4>\n  ", 1)
    assert parse_standings(html, "2902", "5") == parse_standings(standings_html(), "2902", "5")
