"""Add candidates and droppable players (engine/adds.py), on the recorded Bucks box score of
28 Nov 2026: Myles Turner left after 15 minutes and Kel'el Ware scored 30 off the bench."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from helpers import make_free_agent, make_league, make_page, make_row

from lineups_agent.engine import events
from lineups_agent.engine.adds import (
    Estimate,
    SeasonLine,
    candidates,
    claim_line,
    claims,
    droppable_rows,
    estimated_rank,
    has_open_spot,
    league_pool,
    screen,
    season_lines,
)
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.impact import ImpactSettings
from lineups_agent.engine.window import CandidateWindow, Window, WindowGame
from lineups_agent.models import (
    Backup,
    Beneficiaries,
    Event,
    Gain,
    InjuryReport,
    InjuryRow,
    MissSource,
    NbaBoxScore,
    NbaPlayerLine,
)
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


def test_droppable_rows_weigh_the_last_14_days_as_the_roto_planner_does():
    # weakest is form_rank's mean of the season and last-14-days ranks: the season rank alone
    # would call Slumping (season 150) the stronger, but his mean, 250, is weaker than 220
    rows = [
        replace(make_row("1", ["C"], rank=150, rank_l14=350), name="Slumping"),
        replace(make_row("2", ["C"], rank=200, rank_l14=240), name="Steady"),
    ]
    page = make_page(rows, {"C": 1, "BN": 1})
    listed = [entry("Steady"), entry("Slumping")]
    assert [r.name for r in droppable_rows(page, listed)] == ["Slumping", "Steady"]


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
    # Three players alike but for points, turnovers and field goals, 10 games each. The
    # backup (1) gains 22 points, 11/6 turnovers and 5.5 shots over a sample of 6 games:
    # shrunk by 6 / (6 + 5) as the map shrinks, +12 pts, +1 to, +3 fga: 22 pts, 2 to, 4/13.
    lines = {
        1: line(10, 4, turnovers=1),
        2: line(20, 5, turnovers=3),
        3: line(15, 6, turnovers=1),
    }
    # Points 22, 20, 15: mean 19, sd sqrt(26/3) = 2.944; z 1.019, 0.340, -1.359.
    # Turnovers 2, 3, 1: mean 2, sd 0.816; z 0, 1.225, -1.225, counted against.
    # FG: the league's 150 of 300 = 0.5; each season's rate pulled toward it by 50 shots:
    # (40 + 25) / 150 = 0.433, 75 / 150 = 0.5, 85 / 150 = 0.567. On his attempts, 13, 10, 10:
    # -0.867, 0, 0.667; mean -0.067, sd 0.628; z -1.274, 0.106, 1.168. FT alike for all: 0.
    # Values: 1.019 - 1.274 = -0.255, 0.340 - 1.225 + 0.106 = -0.779, -1.359 + 1.225 + 1.168
    # = 1.034: 2nd.
    assert estimated_rank(lines, 1, gain(points=22, turnovers=11 / 6, fga=5.5)) == 2
    assert estimated_rank(lines, 1, gain()) == 3  # his own line ranks last


def test_a_percentage_counts_by_the_attempts_behind_it():
    # 6 of 10 is worth more than 1.4 of 2 (70%): more makes above the league's share.
    lines = {1: line(10, 6, 10), 2: line(10, 1.4, 2), 3: line(10, 4, 10)}
    assert estimated_rank(lines, 2, gain(pid=2)) == 2
    assert estimated_rank(lines, 1, gain(pid=1)) == 1


# 21 players of 10 to 30 points, shooting 5 of 10 and 2 of 4: the league's rates.
FIELD = {pid: line(pid) for pid in range(10, 31)}


def test_shooting_gains_count_by_volume_at_his_season_rate_and_the_splits_rate_counts_nothing():
    # A 40% shooter of 21.5 points ranks last; 11 fewer shots a game (6 once shrunk) lift him.
    lines = FIELD | {1: line(20, 6), 2: line(21.5, 4)}
    assert estimated_rank(lines, 2, gain(pid=2)) == 23
    assert estimated_rank(lines, 2, gain(pid=2, fga=-11)) == 21
    assert estimated_rank(lines, 2, gain(pid=2, fg_pct=0.5, ft_pct=0.5)) == 23  # noise


def test_a_season_rate_is_pulled_toward_the_leagues_by_his_attempts():
    # 2 of 2 a game (20 of 20) against 5.8 of 10 (58 of 100), points alike. Unpulled, 100% on
    # 2 shots (+0.98) beats 58% on 10 (+0.72); pulled by 50 shots, (20 + 25.4) / 70 = 0.649
    # on 2 (+0.28) is behind (58 + 25.4) / 150 = 0.556 on 10 (+0.48).
    lines = FIELD | {1: line(20, 2, 2), 2: line(20, 5.8, 10)}
    assert estimated_rank(lines, 1, gain(pid=1)) == 2
    assert estimated_rank(lines, 2, gain(pid=2)) == 1
    unpulled = ImpactSettings(fg_shrink_attempts=1e-9)
    assert estimated_rank(lines, 1, gain(pid=1), unpulled) == 1
    # Free throws by 20: 2 of 2 a game against 2.9 of 4.
    lines = FIELD | {1: line(20, ftm=2, fta=2), 2: line(20, ftm=2.9, fta=4)}
    assert estimated_rank(lines, 1, gain(pid=1)) == 2
    assert estimated_rank(lines, 1, gain(pid=1), ImpactSettings(fg_shrink_attempts=1e-9)) == 2
    assert estimated_rank(lines, 1, gain(pid=1), ImpactSettings(ft_shrink_attempts=1e-9)) == 1


def test_rates_count_each_players_season_by_its_games():
    # 2 of 2 a game over 3 games (6 shots) is pulled further toward the league's than over 30
    # (60 shots): the 30-game shooter ranks first, the 3-game one behind three of the field.
    lines = FIELD | {1: replace(line(20, 2, 2), games=3), 2: replace(line(20, 2, 2), games=30)}
    assert [estimated_rank(lines, p, gain(pid=p)) for p in (1, 2)] == [4, 1]
    # The league's rate is over every shot of the season: a 70% shooter over 100 games lifts
    # it to (21 x 50 + 700 + 22 + 55) / (21 x 100 + 1000 + 40 + 100) = 0.564, against 0.512
    # were each line one game; 2.2 of 4 (55%) is then below it, and ranks 6th, not 11th.
    lines = FIELD | {
        3: replace(line(15, 7, 10), games=100),
        1: line(20, 2.2, 4),
        2: line(20.3, 5.5),
    }
    assert estimated_rank(lines, 1, gain()) == 6


def test_a_counting_stat_or_attempts_plus_their_gain_never_go_below_0():
    lines = {1: line(2, 5.1), 2: line(0), 3: line(20), 4: line(20)}
    # 2 - 22 points (12 once shrunk) is 0, level with the 0 scorer, whom his FG% puts above.
    assert estimated_rank(lines, 1, gain(points=-22)) == 1
    # A poor shooter's attempts fall to 0, not below, which would count as makes.
    lines = FIELD | {1: line(20, 2, 10)}
    assert estimated_rank(lines, 1, gain(fga=-100)) == estimated_rank(
        lines, 1, gain(fga=-10 * 11 / 6)
    )


def test_no_line_is_no_estimate_and_a_category_alike_for_all_ranks_nobody():
    assert estimated_rank({1: line(10)}, 2, gain(pid=2)) is None
    alike = {1: line(10), 2: line(10), 3: line(10)}
    assert estimated_rank(alike, 1, gain()) == 1  # everyone ties, no division by 0
    # No attempt: his rate is the league's, so no weight; level with a 50% shooter.
    assert estimated_rank({1: line(10, 0, 0), 2: line(10)}, 1, gain()) == 1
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
# scores none of his own and gains 26.875 over 20 games when Myles Turner is out: 21.5 once
# shrunk by 20 / (20 + 5), so 179 players above him.
RANKED = {pid: line(pid) for pid in range(1, 201)} | {1000: line(0)}
TURNER_GAIN = replace(gain(1000, points=26.875), games_without=20, games_with=20)
LEARNED = Beneficiaries(("Myles Turner",), "learned", (TURNER_GAIN,), "learned")
TURNER_OUT = Event("starter_out", "Myles Turner", 7, "MIL", "g1", "out", ("Backup",), gains=LEARNED)
JEVON = Backup(2000, "Jevon Carter", "PG", 14.0, 0, 0)


def brief(e: Estimate) -> tuple:
    return (e.event, e.out, e.basis, e.rank, e.pool, e.why)


def test_the_same_learned_backup_is_a_candidate_in_a_20_team_league_and_cut_in_a_10_team_one():
    agents = [fa("Backup")]
    # 13 spots outside IL: 20 x 13 = 260 and 10 x 13 = 130, by hand.
    big = screen([TURNER_OUT], agents, lines=RANKED, pool=260)
    (backup,) = big.candidates
    (estimate,) = backup.estimates
    assert brief(estimate) == (TURNER_OUT.key, "Myles Turner", "learned", 180, 260, "")
    assert estimate.teammate == TURNER_GAIN
    assert estimate.line == LEARNED.lines()[0]
    assert estimate.summary() == "estimated rank 180 vs pool 260"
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


def test_a_small_samples_gain_is_shrunk_before_the_cut():
    # +80.5 points over 4 games without him: 80.5 x 4 / 9 = 35.8 once shrunk, 165 players
    # above him, outside a pool of 130. The same gain over 1000 games is 80.1: rank 121.
    small = replace(TURNER_GAIN, points=80.5, games_without=4)
    four = replace(TURNER_OUT, gains=replace(LEARNED, gains=(small,)))
    screened = screen([four], [fa("Backup")], lines=RANKED, pool=130)
    assert screened.candidates == ()
    assert [(c.rank, c.pool) for c in screened.cut] == [(166, 130)]
    solid = replace(small, games_without=1000, games_with=1000)
    assert estimated_rank(RANKED, 1000, solid) == 121
    assert estimated_rank(RANKED, 1000, solid, ImpactSettings(shrink_games=1250)) == 166


def test_the_owners_hint_is_never_cut_and_a_backup_with_no_estimate_stays_labelled():
    hinted = replace(TURNER_OUT, hinted=("backup",))
    (kept,) = screen([hinted], [fa("Backup")], lines=RANKED, pool=130).candidates
    assert [brief(e) for e in kept.estimates] == [
        (hinted.key, "Myles Turner", "hint", 180, 130, "")
    ]

    by_position = replace(TURNER_OUT, gains=replace(LEARNED, basis="position", gains=()))
    (kept,) = screen([by_position], [fa("Backup")], lines=RANKED, pool=130).candidates
    assert [brief(e) for e in kept.estimates] == [
        (by_position.key, "Myles Turner", "unestimated", None, 130, "by position")
    ]
    assert kept.estimates[0].teammate is None and kept.estimates[0].line == ""
    assert kept.estimates[0].summary() == "unestimated: by position"
    no_gains = replace(TURNER_OUT, gains=None)
    (kept,) = screen([no_gains], [fa("Backup")], lines=RANKED, pool=130).candidates
    assert kept.estimates[0].why == "by position"

    (kept,) = screen([TURNER_OUT], [fa("Backup")], lines={}, pool=130).candidates
    assert [brief(e) for e in kept.estimates] == [
        (
            TURNER_OUT.key,
            "Myles Turner",
            "unestimated",
            None,
            130,
            "no line of his this season to rank",
        )
    ]


def test_a_maps_position_backup_stays_a_candidate_labelled_with_its_line():
    found = replace(LEARNED, backups=(JEVON,))
    rostered = Event(
        "rostered_out",
        "Myles Turner",
        7,
        "MIL",
        "2026-11-28",
        "out by Yahoo's status (O) on the owner's own roster",
        ("Backup", "Jevon Carter"),
        gains=found,
    )
    lines = RANKED | {2000: line(300)}  # a line that would rank first: not estimated
    screened = screen([rostered], [fa("Jevon Carter"), fa("Backup")], lines=lines, pool=260)
    backup, jevon = screened.candidates
    (estimate,) = jevon.estimates
    assert brief(estimate) == (
        rostered.key,
        "Myles Turner",
        "unestimated",
        None,
        260,
        "position backup",
    )
    assert estimate.teammate == JEVON
    assert estimate.line == found.lines()[1]
    assert estimate.line.startswith("Jevon Carter (position, PG)")
    assert estimate.summary() == "unestimated: position backup"
    assert backup.estimates[0].rank == 181  # the backup's line ranks above him
    # A backup the owner names too is the owner's call.
    hinted = replace(rostered, hinted=("Jevon Carter",))
    (estimate,) = (
        screen([hinted], [fa("Jevon Carter")], lines=lines, pool=130).candidates[0].estimates
    )
    assert (estimate.basis, estimate.rank, estimate.teammate) == ("hint", None, JEVON)
    assert estimate.summary() == "unestimated: position backup"


def test_a_hinted_teammate_with_no_estimate_says_why_it_has_none():
    """The cause of 81d5dff: a hint was returned before its reason was set, so the owner's
    pick, a position backup the owner named or a hinted backup with no season line all read
    just "unestimated", with nothing to say why."""
    by_position = replace(TURNER_OUT, gains=replace(LEARNED, basis="position", gains=()))
    owners = replace(by_position, hinted=("Backup",))
    named = replace(
        TURNER_OUT,
        beneficiaries=("Jevon Carter",),
        gains=replace(LEARNED, backups=(JEVON,)),
        hinted=("Jevon Carter",),
    )
    hinted = replace(TURNER_OUT, hinted=("Backup",))
    for event, agent, lines, why in [
        (owners, "Backup", RANKED, "the owner's hint"),
        (named, "Jevon Carter", RANKED, "position backup"),
        (hinted, "Backup", {}, "no line of his this season to rank"),
    ]:
        (kept,) = screen([event], [fa(agent)], lines=lines, pool=130).candidates
        (estimate,) = kept.estimates
        assert (estimate.basis, estimate.rank, estimate.why) == ("hint", None, why)
        assert estimate.summary() == f"unestimated: {why}"


def test_an_estimates_summary_without_a_known_pool_or_reason():
    assert (
        Estimate("k", "A", "learned", 12, None).summary() == "estimated rank 12 vs pool not known"
    )
    assert Estimate("k", "A", "hint", None, 130).summary() == "unestimated"


def test_each_backup_is_estimated_on_his_own_gain():
    # The first learned teammate, who gains nothing, ranks far below the pool; Backup is
    # estimated on his own +21.5 points.
    first = replace(gain(5000, name="Other"), points=0.0)
    two = replace(TURNER_OUT, gains=replace(LEARNED, gains=(first, *LEARNED.gains)))
    (backup,) = screen([two], [fa("Backup")], lines=RANKED | {5000: line(0)}, pool=260).candidates
    assert backup.estimates[0].rank == 180


def test_a_league_of_unknown_size_cuts_nobody_and_without_lines_nothing_is_estimated():
    (kept,) = screen([TURNER_OUT], [fa("Backup")], lines=RANKED, pool=None).candidates
    assert [brief(e) for e in kept.estimates] == [
        (TURNER_OUT.key, "Myles Turner", "learned", 180, None, "")
    ]
    (kept,) = screen([TURNER_OUT], [fa("Backup")]).candidates
    assert kept.estimates == ()


def test_a_backup_cut_for_one_absence_stays_a_candidate_for_his_other_events():
    rostered = replace(TURNER_OUT, kind="rostered_out", game_id="2026-11-28")
    breakout = event(kind="breakout", player="Backup", beneficiaries=("Backup",))
    screened = screen([TURNER_OUT, breakout, rostered], [fa("Backup")], lines=RANKED, pool=130)
    (kept,) = screened.candidates
    assert kept.events == (breakout,) and kept.estimates == ()  # a breakout has no estimate
    assert [c.event for c in screened.cut] == [TURNER_OUT, rostered]


# --- worth a claim (#131) --------------------------------------------------------------------


def test_a_waiver_backup_of_an_absence_is_worth_a_claim_and_never_a_candidate():
    out = event(kind="starter_out", player="X", beneficiaries=("W1", "F1", "W2", "Wout", "Wbos"))
    agents = [
        fa("W1", availability="W"),
        fa("F1"),
        fa("W2", availability="W", status="GTD"),
        fa("Wout", availability="W", status="O"),
        fa("Wbos", availability="W", team="BOS"),
    ]
    found = claims([out], agents)
    assert [(c.agent.name, c.event) for c in found] == [("W1", out), ("W2", out)]
    assert [c.agent.name for c in candidates([out], agents)] == ["F1"]


def test_only_an_absence_makes_a_claim_each_player_once_for_the_first():
    breakout = event(kind="breakout", player="W1", beneficiaries=("W1",))
    first = event(kind="starter_out", player="X", beneficiaries=("W1",))
    rostered = event(kind="rostered_out", player="Y", beneficiaries=("W1", "W2"), game="g2")
    agents = [fa("W1", availability="W"), fa("W2", availability="W")]
    assert claims([breakout], agents) == ()
    found = claims([breakout, first, rostered], agents)
    assert [(c.agent.name, c.event) for c in found] == [("W1", first), ("W2", rostered)]
    twins = [fa("W1", availability="W", yahoo_id="1"), fa("W1", availability="W", yahoo_id="2")]
    assert claims([first], twins) == ()  # a name two waiver players share matches neither


def test_a_waiver_backup_the_league_size_cut_leaves_out_is_no_claim():
    agents = [fa("Backup", availability="W")]
    assert [c.event for c in claims([TURNER_OUT], agents, lines=RANKED, pool=260)] == [TURNER_OUT]
    assert claims([TURNER_OUT], agents, lines=RANKED, pool=130) == ()
    rostered = replace(TURNER_OUT, kind="rostered_out", game_id="2026-11-28")
    # Cut for both absences: no claim; a pool of unknown size cuts nobody.
    assert claims([TURNER_OUT, rostered], agents, lines=RANKED, pool=130) == ()
    assert len(claims([TURNER_OUT], agents, lines=RANKED, pool=None)) == 1


def test_a_claim_line_says_when_he_clears_as_yahoos_column_shows_it():
    assert claim_line("A", date(2026, 12, 5)) == "worth a claim: A (clears Dec 5)"
    assert claim_line("A", date(2027, 1, 12)) == "worth a claim: A (clears Jan 12)"
    assert claim_line("A", None) == "worth a claim: A"


# --- a may_miss and its window (#148) --------------------------------------------------------


def test_a_may_misss_learned_backup_is_estimated_cut_and_claimed_as_an_absences_is():
    may = replace(TURNER_OUT, kind="may_miss", game_id="2026-11-27")
    agents = [fa("Backup")]
    (kept,) = screen([may], agents, lines=RANKED, pool=260).candidates
    assert [brief(e) for e in kept.estimates] == [
        (may.key, "Myles Turner", "learned", 180, 260, "")
    ]
    assert [c.event for c in screen([may], agents, lines=RANKED, pool=130).cut] == [may]
    waiver = [fa("Backup", availability="W")]
    assert [c.event for c in claims([may], waiver, lines=RANKED, pool=260)] == [may]


def test_a_candidate_carries_each_window_of_his_events_with_his_own_games_in_it():
    may = replace(TURNER_OUT, kind="may_miss", game_id="2026-11-27")
    breakout = event(kind="breakout", player="Backup", beneficiaries=("Backup",))
    games = (
        WindowGame("g2", date(2026, 11, 29), "BOS", True),
        WindowGame("g3", date(2026, 12, 1), "NYK", False),
    )
    said = MissSource("post", datetime(2026, 11, 28, tzinfo=UTC), "1", "Turner out")
    window = Window(may.key, "Myles Turner", "MIL", games, said)
    report = InjuryReport(
        datetime(2026, 11, 28, tzinfo=UTC),
        "https://ak-static.cms.nba.com/r.pdf",
        (InjuryRow("Backup", "MIL", date(2026, 12, 1), "Out", "Injury/Illness - Knee"),),
    )
    (c,) = screen(
        [may, breakout], [fa("Backup")], windows={may.key: window}, report=report
    ).candidates
    assert c.windows == (CandidateWindow(window, games[:1]),)
    (plain,) = screen([may, breakout], [fa("Backup")]).candidates
    assert plain.windows == ()
