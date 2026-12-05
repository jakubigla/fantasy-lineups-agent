"""The owner's who-gains hints: kept by name, tied to the team the two share, gone once either
leaves it."""

import json
from datetime import date

import pytest

from lineups_agent.engine.hints import Hint, HintStore

TODAY = date(2026, 12, 5)
IND = {"tyrese haliburton": {"IND"}, "andrew nembhard": {"IND"}, "jalen brunson": {"NYK"}}


@pytest.fixture
def hints(tmp_path):
    return HintStore(tmp_path / "hints.json")


def test_a_hint_takes_the_team_the_two_share_and_is_read_by_the_out_players_name(hints):
    hint = hints.add("Tyrese Haliburton", " Andrew Nembhard ", TODAY, IND, note="runs the point")
    assert hint == Hint(1, "Tyrese Haliburton", "Andrew Nembhard", "runs the point", None, "IND")
    assert hints.when_out("tyrese  HALIBURTON", TODAY) == [hint]
    assert hints.when_out("Andrew Nembhard", TODAY) == []


def test_a_hint_whose_teammate_has_left_the_team_no_longer_shows(hints):
    kept = hints.add("Tyrese Haliburton", "Andrew Nembhard", TODAY, IND)
    other = hints.add("Jalen Brunson", "Josh Hart", TODAY, {**IND, "josh hart": {"NYK"}})
    traded = {**IND, "andrew nembhard": {"BOS"}, "josh hart": {"NYK"}}
    assert hints.retire(traded) == [kept]
    assert hints.all(TODAY) == [other]
    assert hints.when_out("Tyrese Haliburton", TODAY) == []
    # Back on the team later: the hint stays gone.
    assert hints.retire({**IND, "josh hart": {"NYK"}}) == []
    assert hints.all(TODAY) == [other]


def test_a_hint_the_rosters_dont_show_yet_waits_and_takes_the_team_once_they_do(hints):
    hint = hints.add("Tyrese Haliburton", "A Rookie", TODAY, IND)
    assert hint.team is None
    assert hints.retire(IND) == [] and hints.all(TODAY) == [hint]
    assert hints.retire({**IND, "a rookie": {"IND"}}) == []
    (seen,) = hints.all(TODAY)
    assert seen.team == "IND"
    assert hints.retire(IND) == [seen]  # the rookie has left since
    assert hints.all(TODAY) == []


def test_without_rosters_nothing_is_retired(hints):
    hint = hints.add("Tyrese Haliburton", "Andrew Nembhard", TODAY, IND)
    assert hints.retire({}) == [] and hints.all(TODAY) == [hint]


def test_the_same_pair_again_replaces_the_hint_in_place(hints):
    hints.add("Tyrese Haliburton", "Andrew Nembhard", TODAY, IND)
    again = hints.add("tyrese haliburton", "andrew nembhard", TODAY, IND, note="more", until=TODAY)
    assert again.id == 1 and again.note == "more"
    assert hints.all(TODAY) == [again]
    assert hints.add("Tyrese Haliburton", "T.J. McConnell", TODAY, IND).id == 2


def test_hints_expire_after_until_and_are_removed_by_id(hints):
    hints.add("Tyrese Haliburton", "Andrew Nembhard", TODAY, IND, until=TODAY)
    assert hints.all(TODAY) and hints.all(date(2026, 12, 6)) == []
    assert hints.remove(1) and not hints.remove(1)


@pytest.mark.parametrize(
    ("out", "gains", "until", "error"),
    [
        ("", "Andrew Nembhard", None, "both players are required"),
        ("Tyrese Haliburton", "  ", None, "both players are required"),
        ("Tyrese Haliburton", "tyrese haliburton", None, "his own absence"),
        ("Tyrese Haliburton", "Andrew Nembhard", date(2026, 12, 4), "already past"),
        ("Tyrese Haliburton", "Jalen Brunson", None, "not teammates"),
    ],
)
def test_bad_hints_are_refused(hints, out, gains, until, error):
    with pytest.raises(ValueError, match=error):
        hints.add(out, gains, TODAY, IND, until=until)
    assert hints.all(TODAY) == []


def test_the_file_keeps_dates_and_the_next_id(hints, tmp_path):
    hints.add("Tyrese Haliburton", "Andrew Nembhard", TODAY, IND, until=date(2026, 12, 9))
    hints.remove(1)
    hints.add("Tyrese Haliburton", "Andrew Nembhard", TODAY, IND, until=date(2026, 12, 9))
    raw = json.loads((tmp_path / "hints.json").read_text())
    assert raw["next_id"] == 3 and raw["hints"][0]["until"] == "2026-12-09"
    assert HintStore(tmp_path / "hints.json").all(TODAY)[0].until == date(2026, 12, 9)


def test_a_hint_stored_before_the_rosters_goes_once_they_show_two_teams(hints):
    hint = hints.add("Star", "Backup", TODAY, {})  # before the map's first build
    assert hint.team is None
    assert hints.retire({"star": {"AAA"}}) == []  # Backup not shown yet: it waits
    assert hints.retire({"star": {"AAA"}, "backup": {"BBB"}}) == [hint]
    assert hints.when_out("Star", TODAY) == []
