"""Add candidates and droppable players (engine/adds.py), on the recorded Bucks box score of
28 Nov 2026: Myles Turner left after 15 minutes and Kel'el Ware scored 30 off the bench."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import make_free_agent, make_league, make_page, make_row

from lineups_agent.engine import events
from lineups_agent.engine.adds import (
    Estimate,
    SeasonLine,
    candidates,
    droppable_rows,
    estimated_rank,
    has_open_spot,
    league_pool,
    screen,
    season_lines,
)
from lineups_agent.engine.droppable import Droppable
from lineups_agent.models import Beneficiaries, Event, Gain, NbaBoxScore, NbaPlayerLine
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


# --- the league-size cut (#93) ----------------------------------------------------------------


def line(points: float, fgm: float = 5.0, fga: float = 10.0, **more: float) -> SeasonLine:
    """A season line: ``points`` and shooting as given, every other category the same."""
    base = {
        "rebounds": 5.0,
        "assists": 2.0,
        "steals": 1.0,
        "blocks": 1.0,
        "threes": 1.0,
        "turnovers": 1.0,
        "ftm": 2.0,
        "fta": 4.0,
    }
    return SeasonLine(10, points, **{**base, **more}, fgm=fgm, fga=fga)


def gain(pid: int = 1, name: str = "Backup", **deltas: float | None) -> Gain:
    base: dict = dict.fromkeys(
        ("points", "rebounds", "assists", "steals", "blocks", "threes", "turnovers"), 0.0
    )
    base |= {"fg_pct": None, "ft_pct": None, "usage": None}
    return Gain(pid, name, 6, 12, "medium", 8.0, **{**base, **deltas})


def test_an_estimated_rank_matches_a_hand_computed_9_cat_z_score_value():
    # Three players alike but for points, turnovers and field goals. The backup (1) gains
    # 12 points, a turnover and 15 points of FG%: 22 pts, 2 to, 5.5/10.
    lines = {
        1: line(10, 4, turnovers=1),
        2: line(20, 5, turnovers=3),
        3: line(15, 6, turnovers=1),
    }
    # Points 22, 20, 15: mean 19, sd sqrt(26/3) = 2.944; z 1.019, 0.340, -1.359.
    # Turnovers 2, 3, 1: mean 2, sd 0.816; z 0, 1.225, -1.225, counted against.
    # FG: league 16.5/30 = 0.55; makes above it, 5.5 - 5.5, 5 - 5.5, 6 - 5.5 = 0, -0.5, 0.5:
    # sd 0.408; z 0, -1.225, 1.225. Every other category is the same for all: z 0.
    # Values: 1.019, 0.340 - 1.225 - 1.225 = -2.110, -1.359 + 1.225 + 1.225 = 1.091: 2nd.
    # (Turnovers counted for him, the 3rd would fall to -1.359 and he would be 1st.)
    assert estimated_rank(lines, 1, gain(points=12, turnovers=1, fg_pct=0.15)) == 2
    assert estimated_rank(lines, 1, gain()) == 3  # his own line ranks last


def test_a_percentage_counts_by_the_attempts_behind_it():
    # 6 of 10 is worth more than 1.4 of 2 (70%): more makes above the league's share.
    lines = {1: line(10, 6, 10), 2: line(10, 1.4, 2), 3: line(10, 4, 10)}
    assert estimated_rank(lines, 2, gain(pid=2)) == 2
    assert estimated_rank(lines, 1, gain(pid=1)) == 1


def test_a_percentage_gain_counts_on_his_own_attempts():
    assert estimated_rank({1: line(10, 4), 2: line(10, 5)}, 1, gain()) == 2
    assert estimated_rank({1: line(10, 4), 2: line(10, 5)}, 1, gain(fg_pct=0.2)) == 1
    free_throws = {1: line(10, ftm=2, fta=4), 2: line(10, ftm=3, fta=4)}
    assert estimated_rank(free_throws, 1, gain()) == 2
    assert estimated_rank(free_throws, 1, gain(ft_pct=0.5)) == 1


@pytest.mark.parametrize(
    ("lines", "deltas"),
    [
        # 60% + 90 points is 100%, level with the 100% shooter half a point ahead of him.
        ({1: line(10, 6), 2: line(10.5, 10), 3: line(10, 4), 4: line(20, 5)}, {"fg_pct": 0.9}),
        # 40% - 90 points is 0%, level with the 0% shooter half a point behind him.
        ({1: line(10, 4), 2: line(9.5, 0), 3: line(10, 6), 4: line(20, 5)}, {"fg_pct": -0.9}),
        (
            {
                1: line(10, ftm=3, fta=5),
                2: line(10.5, ftm=5, fta=5),
                3: line(10, ftm=2, fta=5),
                4: line(20, ftm=3, fta=5),
            },
            {"ft_pct": 0.9},
        ),
    ],
)
def test_a_percentage_plus_its_gain_stays_within_0_and_1(lines, deltas):
    assert estimated_rank(lines, 1, gain(**deltas)) == 3


def test_a_counting_stat_plus_its_gain_never_goes_below_0():
    lines = {1: line(2, 5.1), 2: line(0), 3: line(20), 4: line(20)}
    # 2 - 12 points is 0, level with the 0 scorer, whom his FG% puts him above.
    assert estimated_rank(lines, 1, gain(points=-12)) == 1


def test_no_line_is_no_estimate_and_a_category_alike_for_all_ranks_nobody():
    assert estimated_rank({1: line(10)}, 2, gain(pid=2)) is None
    alike = {1: line(10), 2: line(10), 3: line(10)}
    assert estimated_rank(alike, 1, gain()) == 1  # everyone ties, no division by 0
    # No attempt: no share to add a gain to, and no weight; level with a 50% shooter.
    assert estimated_rank({1: line(10, 0, 0), 2: line(10)}, 1, gain(fg_pct=0.5)) == 1
    nobody_shot = {1: line(10, 0, 0), 2: line(12, 0, 0)}  # no league share to compare with
    assert estimated_rank(nobody_shot, 1, gain()) == 2


def final(n: int, *rows: NbaPlayerLine, status: int = 3) -> NbaBoxScore:
    return replace(NOV28, game=replace(NOV28.game, game_id=f"g{n}", status=status), players=rows)


def test_season_lines_are_per_game_over_final_games_played_with_min_games():
    mine = next(p for p in NOV28.players if p.played)
    other = replace(mine, person_id=99, team="OKC")
    sat = replace(mine, played=False, points=0)
    games = [
        final(1, mine, other),
        final(1, mine, other),  # the same game twice counts once
        final(2, replace(mine, team="OKC", points=mine.points + 10)),  # traded: still his
        final(3, sat),  # did not play
        final(4, mine, status=2),  # not final
    ]
    (only,) = season_lines(games, 2).items()
    pid, got = only
    assert pid == mine.person_id and got.games == 2
    assert got.points == mine.points + 5
    assert got.fga == mine.fga and got.turnovers == mine.turnovers
    assert set(season_lines(games, 1)) == {mine.person_id, 99}


def test_a_leagues_pool_is_its_teams_times_its_spots_outside_il():
    league = replace(make_league(), slot_counts={"PG": 2, "Util": 3, "BN": 8, "IL": 1, "IL+": 1})
    assert league_pool(replace(league, num_teams=20)) == 260
    assert league_pool(replace(league, num_teams=10)) == 130
    assert league_pool(league) is None  # size not known


# 200 players of 1 to 200 points a game, alike in every other category; the backup (1000)
# scores none of his own and gains 21.5 when Myles Turner is out: 179 players above him.
RANKED = {pid: line(pid) for pid in range(1, 201)} | {1000: line(0)}
LEARNED = Beneficiaries(("Myles Turner",), "learned", (gain(1000, points=21.5),), "learned")
TURNER_OUT = Event("starter_out", "Myles Turner", 7, "MIL", "g1", "out", ("Backup",), gains=LEARNED)


def test_the_same_learned_backup_is_a_candidate_in_a_20_team_league_and_cut_in_a_10_team_one():
    agents = [fa("Backup")]
    # 13 spots outside IL: 20 x 13 = 260 and 10 x 13 = 130, by hand.
    big = screen([TURNER_OUT], agents, lines=RANKED, pool=260)
    (backup,) = big.candidates
    assert backup.estimates == (Estimate(TURNER_OUT.key, "Myles Turner", "learned", 180, 260),)
    assert big.cut == ()

    small = screen([TURNER_OUT], agents, lines=RANKED, pool=130)
    assert small.candidates == ()
    (cut,) = small.cut
    assert (cut.agent.name, cut.event, cut.rank, cut.pool) == ("Backup", TURNER_OUT, 180, 130)
    assert cut.line() == (
        "Backup left out for Myles Turner out: estimated rank 180 while he is out, outside "
        "this league's pool of 130"
    )
    assert candidates([TURNER_OUT], agents, lines=RANKED, pool=130) == ()
    (edge,) = screen([TURNER_OUT], agents, lines=RANKED, pool=180).candidates  # inside it
    assert edge.estimates[0].rank == 180


def test_the_owners_hint_is_never_cut_and_a_backup_with_no_estimate_stays_labelled():
    hinted = replace(TURNER_OUT, hinted=("backup",))
    (kept,) = screen([hinted], [fa("Backup")], lines=RANKED, pool=130).candidates
    assert kept.estimates == (Estimate(hinted.key, "Myles Turner", "hint", 180, 130),)

    by_position = replace(TURNER_OUT, gains=replace(LEARNED, basis="position", gains=()))
    (kept,) = screen([by_position], [fa("Backup")], lines=RANKED, pool=130).candidates
    assert kept.estimates == (
        Estimate(by_position.key, "Myles Turner", "unestimated", None, 130, "by position"),
    )
    no_gains = replace(TURNER_OUT, gains=None)
    (kept,) = screen([no_gains], [fa("Backup")], lines=RANKED, pool=130).candidates
    assert kept.estimates[0].why == "by position"

    (kept,) = screen([TURNER_OUT], [fa("Backup")], lines={}, pool=130).candidates
    assert kept.estimates == (
        Estimate(
            TURNER_OUT.key,
            "Myles Turner",
            "unestimated",
            None,
            130,
            "no line of his this season to rank",
        ),
    )


def test_each_backup_is_estimated_on_his_own_gain():
    # The first learned teammate, who gains nothing, ranks far below the pool; Backup is
    # estimated on his own +21.5 points.
    first = replace(gain(5000, name="Other"), points=0.0)
    two = replace(TURNER_OUT, gains=replace(LEARNED, gains=(first, *LEARNED.gains)))
    (backup,) = screen([two], [fa("Backup")], lines=RANKED | {5000: line(0)}, pool=260).candidates
    assert backup.estimates[0].rank == 180


def test_a_league_of_unknown_size_cuts_nobody_and_without_lines_nothing_is_estimated():
    (kept,) = screen([TURNER_OUT], [fa("Backup")], lines=RANKED, pool=None).candidates
    assert kept.estimates == (Estimate(TURNER_OUT.key, "Myles Turner", "learned", 180, None),)
    (kept,) = screen([TURNER_OUT], [fa("Backup")]).candidates
    assert kept.estimates == ()


def test_a_backup_cut_for_one_absence_stays_a_candidate_for_his_other_events():
    rostered = replace(TURNER_OUT, kind="rostered_out", game_id="2026-11-28")
    breakout = event(kind="breakout", player="Backup", beneficiaries=("Backup",))
    screened = screen([TURNER_OUT, breakout, rostered], [fa("Backup")], lines=RANKED, pool=130)
    (kept,) = screened.candidates
    assert kept.events == (breakout,) and kept.estimates == ()  # a breakout has no estimate
    assert [c.event for c in screened.cut] == [TURNER_OUT, rostered]
