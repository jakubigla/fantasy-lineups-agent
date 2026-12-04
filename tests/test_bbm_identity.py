"""BBM rows matched to Yahoo players by name and team (ported from h2h-advisor's
tests/test_identity.py)."""

import pytest

from lineups_agent.bbm.identity import match, normalize_name, player_key, team_code
from lineups_agent.models import BbmLine, BbmRow

LINE = BbmLine(10, 1, 5, 3, 1, 0.5, 1, 0.5, 8, 0.8, 2)


def row(name: str, team: str) -> BbmRow:
    return BbmRow(name, team, "1", ("PG",), 0.5, 10, 1, LINE)


@pytest.mark.parametrize(
    "a,b",
    [
        ("Nikola Jokić", "Nikola Jokic"),
        ("Jaren Jackson Jr.", "Jaren Jackson"),
        ("Luka Dončić", "luka doncic"),
        ("Shai Gilgeous-Alexander", "Shai Gilgeous Alexander"),
        ("De'Aaron Fox", "DeAaron Fox"),
        ("De’Aaron Fox", "DeAaron Fox"),
        ("Alperen Şengün", "Alperen Sengun"),
        ("Kristaps Porziņģis", "Kristaps Porzingis"),
        ("Marvin Bagley III", "Marvin Bagley"),
        ("Tim Hardaway Jr", "Tim Hardaway"),
        ("  Victor   Wembanyama ", "victor wembanyama"),
    ],
)
def test_names_of_one_player_normalise_alike_across_sites(a, b):
    assert normalize_name(a) == normalize_name(b)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("P.J. Washington", "pj washington"),
        ("Đorđe Đurić", "dorde duric"),
        ("Søren Æther", "soren aether"),
        ("Straße Müller", "strasse muller"),
    ],
)
def test_letters_nfkd_does_not_decompose_are_mapped(raw, expected):
    assert normalize_name(raw) == expected


def test_a_suffix_goes_only_as_the_last_of_several_tokens():
    assert normalize_name("Jr") == "jr"
    assert normalize_name("Junior Bridgeman") == "junior bridgeman"
    assert normalize_name("Wendell Carter Jr.") == "wendell carter"


@pytest.mark.parametrize(
    "code,expected",
    [("GS", "GSW"), ("NOR", "NOP"), ("PHO", "PHX"), ("BRK", "BKN"), ("CHO", "CHA"),
     (" gs ", "GSW"), ("lal", "LAL"), ("ZZZ", "ZZZ")],
)  # fmt: skip
def test_team_codes_become_canonical_tricodes(code, expected):
    assert team_code(code) == expected


def test_player_key_is_the_normal_name_and_tricode():
    assert player_key("Nikola Jokić", "den") == "nikola jokic|DEN"


def test_an_exact_name_and_team_match_wins():
    rows = [row("Jaylin Williams", "OKC"), row("Jaylin Williams", "SAS")]
    assert match("Jaylin Williams", "SAS", rows) is rows[1]


def test_yahoos_short_first_name_matches_bbm_spelled_out_on_the_same_team():
    rows = [row("Nickeil Alexander-Walker", "ATL"), row("Jalen Brunson", "NYK")]
    assert match("N. Alexander-Walker", "ATL", rows) is rows[0]
    rows = [row("Nicolas Claxton", "CHI")]
    assert match("Nic Claxton", "CHI", rows) is rows[0]


def test_two_spelled_out_names_on_one_team_match_neither():
    rows = [row("John Smith", "BOS"), row("Jake Smith", "BOS")]
    assert match("J. Smith", "BOS", rows) is None


def test_a_first_name_that_is_no_prefix_does_not_match():
    assert match("Nick Claxton", "CHI", [row("Nicolas Claxton", "CHI")]) is None


def test_single_token_names_never_match_by_prefix():
    assert match("Nene", "HOU", [row("Nene Hilario", "HOU")]) is None


def test_a_traded_player_matches_his_one_row_of_that_name():
    assert match("Dennis Schroder", "LAL", [row("Dennis Schröder", "BKN")]) is not None


def test_two_rows_of_that_name_elsewhere_match_neither():
    rows = [row("Jaylin Williams", "OKC"), row("Jaylin Williams", "SAS")]
    assert match("Jaylin Williams", "LAL", rows) is None


def test_two_exact_rows_match_neither():
    rows = [row("Same Name", "LAL"), row("Same Name", "LAL")]
    assert match("Same Name", "LAL", rows) is None


def test_nobody_on_the_page_is_no_match():
    assert match("Nobody Here", "LAL", [row("Someone Else", "LAL")]) is None
    assert match("Nobody Here", "LAL", []) is None
