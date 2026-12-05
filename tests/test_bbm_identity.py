"""BBM rows matched to Yahoo players by name and team (ported from h2h-advisor's
tests/test_identity.py)."""

import pytest

from lineups_agent.bbm.identity import (
    match,
    match_all,
    normalize_name,
    player_key,
    team_code,
)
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


def test_two_spelled_out_names_on_his_team_are_no_match_even_with_his_name_elsewhere():
    rows = [row("John Smith", "BOS"), row("Jake Smith", "BOS"), row("J. Smith", "LAL")]
    assert match("J. Smith", "BOS", rows) is None  # ambiguous at home: no guess elsewhere
    assert match("J. Smith", "MIA", rows) is rows[2]  # no row on his team: traded since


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


def test_the_name_tokens_after_the_first_must_all_be_the_same():
    rows = [row("Jaren Jackson Smith", "MEM")]
    assert match("J. Jones Smith", "MEM", rows) is None  # only the last name agrees
    assert match("J. Jackson Smith", "MEM", rows) is rows[0]


def test_a_near_match_on_a_row_spelled_with_bbms_team_code():
    rows = [row("Nicolas Claxton", "PHO")]
    assert match("Nic Claxton", "PHX", rows) is rows[0]


# --- the packet's players matched together (h2h-advisor's reconcile_keys) -----------------


@pytest.mark.parametrize("order", [1, -1])
def test_a_near_match_never_takes_a_row_another_player_matches_exactly(order):
    # The verifier's repro (PR #81 pass 1, C2): "Bo Smith" is a different player BBM does not
    # list; "Bob Smith" is on the page. Bo must not get Bob's numbers.
    rows = [row("Bob Smith", "BOS")]
    players = [("Bo Smith", "BOS"), ("Bob Smith", "BOS")][::order]
    found = dict(zip(players, match_all(players, rows), strict=True))
    assert found[("Bo Smith", "BOS")] is None
    assert found[("Bob Smith", "BOS")] is rows[0]
    assert match("Bo Smith", "BOS", rows) is rows[0]  # alone, the row is his


def test_a_row_two_players_would_take_goes_to_neither():
    rows = [row("Johnathan Smith", "BOS"), row("Other Player", "BOS")]
    players = [("J. Smith", "BOS"), ("John Smith", "BOS"), ("Other Player", "BOS")]
    assert match_all(players, rows) == [None, None, rows[1]]
    assert match("John Smith", "BOS", rows) is rows[0]


def test_a_traded_players_row_is_never_one_another_player_matches_exactly():
    rows = [row("John Smith", "BOS")]
    players = [("John Smith", "LAL"), ("John Smith", "BOS")]
    assert match_all(players, rows) == [None, rows[0]]
    assert match("John Smith", "LAL", rows) is rows[0]  # alone: traded since


def test_two_traded_players_claiming_one_row_get_neither():
    rows = [row("John Smith", "BOS")]
    assert match_all([("John Smith", "LAL"), ("John Smith", "MIA")], rows) == [None, None]


def test_rows_two_exact_matches_tie_on_are_still_no_one_elses():
    rows = [row("Same Name", "LAL"), row("Same Name", "LAL")]
    assert match_all([("S. Name", "LAL"), ("Same Name", "LAL")], rows) == [None, None]
    assert match("S. Name", "LAL", rows) is None


def test_one_player_listed_twice_gets_his_row_both_times():
    rows = [row("Nicolas Claxton", "BKN")]
    assert match_all([("Nic Claxton", "BKN")] * 2, rows) == [rows[0], rows[0]]
    assert match_all([], rows) == []
