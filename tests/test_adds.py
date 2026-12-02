"""Add candidates and droppable players (engine/adds.py), on the recorded Bucks box score of
28 Nov 2026: Myles Turner left after 15 minutes and Kel'el Ware scored 30 off the bench."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import make_free_agent, make_page, make_row

from lineups_agent.engine import events
from lineups_agent.engine.adds import candidates, droppable_rows, has_open_spot
from lineups_agent.engine.droppable import Droppable
from lineups_agent.models import Event
from lineups_agent.signals.nba_live import parse_boxscore

NOV28 = parse_boxscore(
    json.loads((Path(__file__).parent / "fixtures/nba/boxscore_0022600300.json").read_text())
)


fa = make_free_agent


def event(kind="breakout", player="A", team="MIL", beneficiaries=("A",), game="g1") -> Event:
    return Event(kind, player, 1, team, game, "why", tuple(beneficiaries))


def test_the_recorded_backups_who_are_free_agents_are_the_candidates():
    tonight = events.detect([NOV28], positions={})
    agents = [fa("Kel'el Ware"), fa("Pete Nance", availability="W"), fa("Giannis Antetokounmpo")]

    found = candidates(tonight, agents, [NOV28])

    (ware,) = found
    assert ware.agent.yahoo_id == "kel'el-ware"
    assert [e.kind for e in ware.events] == ["starter_out", "breakout"]
    assert ware.tonight is not None and ware.tonight.points == 30


def test_waiver_players_and_players_out_are_never_candidates():
    tonight = [event(beneficiaries=("A", "B", "C", "D", "E"))]
    agents = [
        fa("A", availability="W"),
        fa("B", status="O"),
        fa("C", status="INJ"),
        fa("D", status="NA"),
        fa("E", status="GTD"),
    ]
    assert [c.agent.name for c in candidates(tonight, agents)] == ["E"]


def test_a_name_is_matched_on_the_events_team_after_normalising():
    tonight = [event(beneficiaries=("Egor Demin", "Nikola Jokic"), team="BKN")]
    agents = [fa("Egor Dëmin", team="bkn"), fa("Nikola Jokić", team="DEN")]
    assert [c.agent.name for c in candidates(tonight, agents)] == ["Egor Dëmin"]


def test_a_name_two_free_agents_share_on_one_team_matches_neither():
    tonight = [event(beneficiaries=("Jalen Williams",), team="OKC")]
    agents = [
        fa("Jalen Williams", team="OKC", yahoo_id="1"),
        fa("Jalen Williams", team="OKC", yahoo_id="2"),
    ]
    assert candidates(tonight, agents) == ()


def test_one_candidate_per_player_with_each_event_once_in_order():
    first = event(kind="starter_out", player="X", beneficiaries=("B", "A"))
    second = event(kind="breakout", player="A", beneficiaries=("A",))
    found = candidates([first, second, first], [fa("A"), fa("B")])
    assert [(c.agent.name, [e.kind for e in c.events]) for c in found] == [
        ("B", ["starter_out"]),
        ("A", ["starter_out", "breakout"]),
    ]
    assert all(c.tonight is None for c in found)


def entry(player: str, league: str = "L1") -> Droppable:
    return Droppable(id=1, league=league, player=player, added_by="owner")


def test_droppable_rows_are_the_lists_players_on_the_roster_weakest_first():
    rows = [
        replace(make_row("1", ["C"], rank=100, rank_l14=140), name="Strong"),
        replace(make_row("2", ["C"], rank=200, rank_l14=260), name="Weak"),
        replace(make_row("3", ["C"]), name="Unranked"),
        replace(make_row("4", ["C"], rank=300), name="Not Listed"),
    ]
    page = make_page(rows, {"C": 1, "BN": 3})
    listed = [entry(n) for n in ("Strong", "weak", "Unranked", "Gone")] + [
        entry("Not Listed", league="L2")
    ]
    assert [r.name for r in droppable_rows(page, listed)] == ["Unranked", "Weak", "Strong"]


def test_droppable_rows_use_the_preseason_rank_in_the_preseason_weeks():
    rows = [
        replace(make_row("1", ["C"], rank=100, rank_preseason=300), name="A"),
        replace(make_row("2", ["C"], rank=200, rank_preseason=20), name="B"),
    ]
    page = make_page(rows, {"C": 1, "BN": 1})
    entries = [entry("A"), entry("B")]
    assert [r.name for r in droppable_rows(page, entries)] == ["B", "A"]
    assert [r.name for r in droppable_rows(page, entries, use_preseason=True)] == ["A", "B"]


def test_a_listed_name_two_roster_players_share_matches_neither():
    rows = [replace(make_row(i, ["C"]), name="Twin") for i in ("1", "2")]
    assert droppable_rows(make_page(rows, {"BN": 2}), [entry("Twin")]) == ()


@pytest.mark.parametrize("slot", ["IL", "IL+"])
def test_an_open_spot_is_an_empty_place_outside_il(slot):
    rows = [make_row("1", ["C"], slot="C"), make_row("2", ["C"], slot=slot)]
    assert has_open_spot(make_page(rows, {"C": 1, "BN": 1, slot: 1}))
    assert not has_open_spot(make_page(rows, {"C": 1, slot: 1}))
    assert not has_open_spot(make_page(rows, {"C": 1, slot: 2}))
