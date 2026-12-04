"""The Basketball Monster parsers on h2h-advisor's sanitized fixtures (its
tests/sources/bbm/test_bbm_parsers.py, ported: the parts this repo reads)."""

import re
from collections import Counter
from datetime import date
from pathlib import Path

import pytest
from selectolax.lexbor import LexborHTMLParser

from lineups_agent.bbm import parsers
from lineups_agent.bbm.parsers import ParseError
from lineups_agent.models import BbmPage, BbmRow

FIXTURES = Path(__file__).parent / "fixtures" / "bbm"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def daily() -> BbmPage:
    return parsers.parse_page(load("daily_2026-11-25.html"), "day")


@pytest.fixture(scope="module")
def ros() -> BbmPage:
    return parsers.parse_page(load("ros.html"), "ros")


@pytest.fixture(scope="module")
def league_view() -> BbmPage:
    return parsers.parse_page(load("ros_league.html"), "ros")


def by_name(page: BbmPage, name: str) -> BbmRow:
    return next(r for r in page.rows if r.name == name)


# --- daily ----------------------------------------------------------------


def test_daily_rows_skip_the_header_repeated_in_the_body(daily):
    assert len(daily.rows) == 189


def test_daily_page_state_is_read_from_its_controls(daily):
    assert daily.game_date == date(2026, 11, 25)
    assert daily.filter_value == "AvailableAndMyPlayers"
    assert daily.league_value == "30101"


def test_a_daily_row_carries_that_days_line(daily):
    row = by_name(daily, "Victor Wembanyama")
    assert (row.nba_team, row.bbm_id, row.games, row.value) == ("SAS", "6728", 1, 1.42)
    assert row.positions == ("C",)
    line = row.line
    assert (line.pts, line.tpm, line.reb, line.ast) == (32.5, 2.4, 9.5, 3.7)
    assert (line.stl, line.blk, line.to) == (1.3, 3.2, 2.6)
    assert (line.fg_pct, line.fga, line.ft_pct, line.fta) == (0.513, 23.4, 0.821, 7.4)


def test_team_codes_are_canonicalised(daily, ros):
    teams = {r.nba_team for r in daily.rows} | {r.nba_team for r in ros.rows}
    assert {"PHX", "NOP"} <= teams
    assert not ({"PHO", "NOR"} & teams)


def test_positions_split_on_known_tokens():
    split = parsers.split_positions
    assert split("SFPF") == ("SF", "PF")
    assert split("SF PF") == ("SF", "PF")
    assert split("PGSGSF") == ("PG", "SG", "SF")
    assert split("GF") == ("G", "F")
    with pytest.raises(ParseError):
        split("XX")


def test_the_live_page_without_a_dollar_column_still_reads():
    # both tables there are table.modern-stats-table: the player table is found by header
    page = parsers.parse_page(load("daily_2026-11-25_live2.html"), "day")
    assert len(page.rows) == 190
    assert all(r.value is not None for r in page.rows)
    assert {r.nba_team for r in page.rows} >= {"PHI", "PHX", "POR"}


def test_a_day_page_after_a_postback_reads_its_per_game_columns():
    page = parsers.parse_page(load("daily_2026-11-27_pergame.html"), "day")
    assert page.game_date == date(2026, 11, 27)
    assert len(page.rows) == 120
    line = by_name(page, "Victor Wembanyama").line
    assert (line.pts, line.reb, line.ast, line.stl, line.blk, line.to) == (
        27.2, 11.6, 3.2, 1.3, 3.5, 2.2,
    )  # fmt: skip
    assert (line.tpm, line.fga, line.fta) == (1.9, 18.6, 7.1)


def test_a_day_page_with_both_name_styles_for_a_stat_is_ambiguous():
    html = load("daily_2026-11-27_pergame.html")
    both, n = re.subn(r">Ease</(a|th)>", r">pts</\1>", html)
    assert n >= 1
    with pytest.raises(ParseError, match="ambiguous columns: pts, p/g"):
        parsers.parse_page(both, "day")


def test_a_day_page_with_neither_name_style_for_a_stat_is_missing_it():
    html = load("daily_2026-11-27_pergame.html")
    broken, n = re.subn(r">p/g</(a|th)>", r">points</\1>", html)
    assert n >= 1
    with pytest.raises(ParseError, match="missing columns: pts"):
        parsers.parse_page(broken, "day")


# --- rest of season --------------------------------------------------------


def test_ros_rows_and_page_state(ros):
    assert len(ros.rows) == 110
    assert ros.game_date is None
    assert ros.filter_value == "AvailableAndMyPlayers"
    assert ros.league_value == "30101"


def test_a_ros_row_carries_the_per_game_line(ros):
    row = by_name(ros, "Victor Wembanyama")
    assert (row.games, row.value, row.rank) == (46, 1.51, 1)
    line = row.line
    assert (line.pts, line.tpm, line.reb, line.ast) == (30.6, 2.1, 10.7, 3.4)
    assert (line.stl, line.blk, line.to) == (1.2, 3.6, 2.4)
    assert (line.fg_pct, line.fga, line.ft_pct, line.fta) == (0.524, 21.3, 0.821, 7.5)


def test_the_league_view_has_an_owner_column_and_still_reads(league_view):
    assert len(league_view.rows) == 107
    assert league_view.league_value == "703"
    tatum = by_name(league_view, "Jayson Tatum")
    assert (tatum.value, tatum.line.pts, tatum.line.fga) == (0.49, 28.2, 20.5)
    assert tatum.positions == ("SF", "PF")


def test_league_options_are_the_switchs_values_and_labels(daily, league_view):
    for page in (daily, league_view):
        assert len(page.league_options) == 13
    assert daily.league_options["703"] == "_1. League 1 (Yahoo!)"


def test_ros_rows_carry_projected_minutes(ros):
    minutes = [r.minutes for r in ros.rows]
    assert all(m is not None and 0 <= m <= 48 for m in minutes)
    assert any(m is not None and m >= 20 for m in minutes)


def test_the_injury_column_gives_the_label_without_games_missed(ros):
    statuses = Counter(r.status for r in ros.rows if r.status)
    assert statuses == Counter({"INJ": 17, "Q": 7, "OUT": 2, "D": 1, "IN": 1, "Off Inj": 1})


def test_ros_rows_carry_bbm_rank(ros):
    assert all(r.rank is not None and r.rank >= 1 for r in ros.rows)


def test_analyst_tags_come_with_their_notes(ros):
    (tag,) = by_name(ros, "Jalen Suggs").tags
    assert (tag.analyst, tag.tag) == ("Josh", "Buy Low")
    assert tag.note is not None and tag.note.endswith("(0s)")
    assert by_name(ros, "Victor Wembanyama").tags == ()
    notes_only = [t for r in ros.rows for t in r.tags if t.tag is None]
    assert notes_only and all(t.analyst == "Josh" and t.note for t in notes_only)


def test_a_page_without_rank_or_analysts_columns_reads_none_and_no_tags():
    html = load("ros.html").replace(">Rank<", ">Rk<").replace(">Analysts<", ">Notes<")
    page = parsers.parse_page(html, "ros")
    assert {r.rank for r in page.rows} == {None}
    assert all(r.tags == () for r in page.rows)


# --- synthetic markup -------------------------------------------------------


def _page(*, value: str = "", fg: str = "48.8", name: str = "A. Guy Jr.") -> str:
    return f"""
    <select name="PlayerFilterControl"><option value="AllPlayers">x</option></select>
    <table class="modern-stats-table"><thead><tr>
      <th>Value</th><th>Name</th><th>Team</th><th>Pos</th>
      <th>g</th><th>p/g</th><th>3/g</th><th>r/g</th><th>a/g</th><th>s/g</th>
      <th>b/g</th><th>fg%</th><th>fga/g</th><th>ft%</th><th>fta/g</th><th>to/g</th>
    </tr></thead><tbody><tr>
      <td>{value}</td><td><a href="playerinfo.aspx?i=1">{name}</a></td>
      <td>PHO</td><td>PG</td><td>50</td><td>10</td><td>1</td><td>2</td><td>3</td>
      <td>1</td><td>0</td><td>{fg}</td><td>5</td><td>.8</td><td>2</td><td>1</td>
    </tr></tbody></table>"""


def test_a_percentage_shown_as_a_whole_number_is_a_fraction_and_a_blank_value_none():
    (row,) = parsers.parse_page(_page(), "ros").rows
    assert (row.line.fg_pct, row.line.ft_pct) == (0.488, 0.8)
    assert row.value is None
    assert (row.nba_team, row.minutes, row.status, row.rank) == ("PHX", None, None, None)


def test_the_first_option_is_the_filter_when_none_is_selected():
    assert parsers.parse_page(_page(), "ros").filter_value == "AllPlayers"


def test_a_row_without_a_name_link_is_skipped():
    html = _page().replace('<a href="playerinfo.aspx?i=1">A. Guy Jr.</a>', "A. Guy Jr.")
    assert parsers.parse_page(html, "ros").rows == ()


def test_an_empty_row_is_skipped():
    html = _page().replace("<tbody>", "<tbody><tr></tr>")
    assert len(parsers.parse_page(html, "ros").rows) == 1


def test_a_header_row_in_the_body_is_skipped_even_with_a_data_cell():
    # A repeated header (any th) is never a player row, whatever td it carries beside.
    html = _page().replace("<tbody>", "<tbody><tr><th>Value</th><td></td></tr>")
    assert len(parsers.parse_page(html, "ros").rows) == 1


def test_a_name_link_without_an_id_reads_an_empty_id():
    html = _page().replace("playerinfo.aspx?i=1", "playerinfo.aspx")
    assert parsers.parse_page(html, "ros").rows[0].bbm_id == ""


def test_a_row_of_another_width_than_the_header_is_a_parse_error():
    html = _page().replace("<td>PG</td>", "<td>PG</td><td>extra</td>")
    with pytest.raises(ParseError, match="cells"):
        parsers.parse_page(html, "ros")


def test_a_page_without_the_filter_select_is_a_parse_error():
    html = _page().replace('name="PlayerFilterControl"', 'name="Other"')
    with pytest.raises(ParseError, match="PlayerFilterControl"):
        parsers.parse_page(html, "ros")


def test_a_filter_select_without_options_is_a_parse_error():
    html = _page().replace('<option value="AllPlayers">x</option>', "")
    with pytest.raises(ParseError, match="PlayerFilterControl"):
        parsers.parse_page(html, "ros")


def test_a_page_without_a_league_switch_has_no_league():
    page = parsers.parse_page(_page(), "ros")
    assert (page.league_value, page.league_options) == (None, {})


def test_a_non_numeric_stat_is_a_parse_error():
    with pytest.raises(ParseError, match="fg%"):
        parsers.parse_page(_page(fg="n/a"), "ros")


def test_value_reads_dollars_signs_and_commas():
    assert parsers.parse_page(_page(value="+1,000"), "ros").rows[0].value == 1000.0
    assert parsers.parse_page(_page(value="$84"), "ros").rows[0].value == 84.0


# --- errors ------------------------------------------------------------------


def test_a_renamed_stat_header_is_a_parse_error():
    broken, n = re.subn(r">fga</(a|th)>", r">attempts</\1>", load("daily_2026-11-25.html"))
    assert n >= 1
    with pytest.raises(ParseError, match="fga"):
        parsers.parse_page(broken, "day")


def test_the_ros_page_is_not_a_daily_page():
    with pytest.raises(ParseError, match="GAMEDATE"):
        parsers.parse_page(load("ros.html"), "day")


def test_a_daily_page_with_a_malformed_date_is_a_parse_error():
    html = load("daily_2026-11-25.html").replace('value="2026-11-25"', 'value="25/11/2026"')
    with pytest.raises(ParseError, match="yyyy-mm-dd"):
        parsers.parse_page(html, "day")


@pytest.mark.parametrize("html", ["", "<html><body>nothing</body></html>"])
def test_a_page_without_the_player_table_is_a_parse_error(html):
    with pytest.raises(ParseError, match="player table"):
        parsers.parse_page(html, "day")


def test_two_player_tables_are_a_parse_error():
    html = load("daily_2026-11-25.html")
    start = html.index('<table class="modern-stats-table"')
    end = html.index("</table>", start) + len("</table>")
    with pytest.raises(ParseError, match="several player tables"):
        parsers.parse_page(html.replace("</body>", html[start:end] + "</body>"), "day")


def test_a_missing_base_column_is_a_parse_error():
    with pytest.raises(ParseError, match="missing columns: Value"):
        parsers.parse_page(_page().replace("<th>Value</th>", "<th>Worth</th>"), "ros")
    with pytest.raises(ParseError, match="missing columns: ft%"):
        parsers.parse_page(_page().replace("<th>ft%</th>", "<th>ftp</th>"), "ros")


def test_a_rank_that_is_not_a_positive_whole_number_is_a_parse_error():
    with pytest.raises(ParseError, match="Rank"):
        parsers._rank("1.5")
    with pytest.raises(ParseError, match="Rank"):
        parsers._rank("0")
    assert parsers._rank("") is None
    assert parsers._rank("12") == 12


def test_a_badge_without_an_analyst_is_a_parse_error():
    markup = '<table><tr><td><span class="badge">&nbsp;</span></td></tr></table>'
    cell = LexborHTMLParser(markup).css_first("td")
    assert cell is not None
    with pytest.raises(ParseError, match="analyst"):
        parsers._tags(cell)


def test_a_blank_percentage_cell_is_zero():
    assert parsers._fraction("", "fg%") == 0.0
    assert parsers._fraction("51.3", "fg%") == pytest.approx(0.513)
