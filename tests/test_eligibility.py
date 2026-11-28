from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lineups_agent.engine.eligibility import can_play, is_uncertain
from lineups_agent.models import Game, RosterRow

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
BASE = RosterRow(
    yahoo_id="1", name="A B", nba_team="LAL", slot="BN",
    allowed_slots=("PG", "Util", "BN"), status=None,
    game=Game(tip=NOW + timedelta(hours=3), opponent="SAC"),
    locked=False, rank_current=10, rank_preseason=12,
)


def test_base_can_play():
    assert can_play(BASE, NOW, benched_by_note=False)


@pytest.mark.parametrize("s,ok", [("O", False), ("INJ", False), ("NA", False),
                                  ("Q", True), ("GTD", True), ("D", True)])
def test_out_cannot_play_questionable_can(s, ok):
    assert can_play(replace(BASE, status=s), NOW, False) is ok


def test_uncertain():
    assert is_uncertain(replace(BASE, status="Q"))
    assert not is_uncertain(replace(BASE, status="O"))
    assert not is_uncertain(BASE)


def test_started_game_cannot_play():
    g = Game(tip=NOW, opponent="SAC")
    assert not can_play(replace(BASE, game=g), NOW, False)


def test_no_game_after_postponement_cannot_play():
    assert not can_play(replace(BASE, game=None), NOW, benched_by_note=False)


def test_locked_and_note():
    assert not can_play(replace(BASE, locked=True), NOW, False)
    assert not can_play(BASE, NOW, True)
