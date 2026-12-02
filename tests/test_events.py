"""Event detection on recorded NBA.com box scores (Bucks, 25-30 Nov 2026).

What happened, by the recorded box scores: on 28 Nov Myles Turner (starting C) played 15
minutes against OKC and sat the next game with a right MCL sprain; Kel'el Ware scored 30 off
the bench and started the next game. Herro, Jaquez and Kuzma, who started on 27 Nov, were
out on 28 Nov; Herro and Kuzma were back on 30 Nov.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lineups_agent.engine.events import EventThresholds, detect, link_posts
from lineups_agent.models import NbaBoxScore, SocialPost
from lineups_agent.signals.nba_live import parse_boxscore
from lineups_agent.signals.social import parse_x_search

FIXTURES = Path(__file__).parent / "fixtures"


def box(game_id: str) -> NbaBoxScore:
    return parse_boxscore(json.loads((FIXTURES / "nba" / f"boxscore_{game_id}.json").read_text()))


NOV25, NOV27, NOV28, NOV30 = (
    box(g) for g in ("0022600060", "0022600065", "0022600300", "0022600317")
)


def of(events, kind, player=None):
    return [e for e in events if e.kind == kind and (player is None or e.player == player)]


def with_player(b: NbaBoxScore, name: str, **changes) -> NbaBoxScore:
    players = tuple(replace(p, **changes) if p.name == name else p for p in b.players)
    return replace(b, players=players)


# --- acceptance: one recorded box score, no history ---------------------------------------


def test_a_starter_who_left_injured_is_one_starter_out_naming_his_backups():
    events = detect([NOV28])
    out = of(events, "starter_out")
    assert len(out) == 1
    turner = out[0]
    assert (turner.player, turner.team, turner.game_id) == ("Myles Turner", "MIL", "0022600300")
    assert turner.reason == "left early: 15 min, Final"
    assert turner.beneficiaries == ("Kel'el Ware", "Pete Nance", "Ousmane Dieng")
    assert turner.key == "starter_out:1626167:0022600300"


def test_a_30_point_bench_player_is_a_breakout():
    events = detect([NOV28])
    [ware] = of(events, "breakout")
    assert (ware.player, ware.team, ware.beneficiaries) == ("Kel'el Ware", "MIL", ("Kel'el Ware",))
    assert ware.reason == "30 pts, 13 reb, 1 ast, 2 3pm, 1 stl, 1 blk in 31 min"
    # Jared McCain played 31 minutes off OKC's bench but scored 9: minutes alone don't count.
    assert len(of(events, "breakout")) == 1


# --- with history ------------------------------------------------------------------------


def test_starters_ruled_out_before_tip_are_starter_out_with_the_new_starters_first():
    events = detect([NOV28], [NOV25, NOV27])
    out = {e.player: e for e in of(events, "starter_out")}
    assert set(out) == {"Myles Turner", "Tyler Herro", "Jaime Jaquez Jr.", "Kyle Kuzma"}
    assert out["Kyle Kuzma"].reason == "out tonight: Left Foot Inflammation / Soreness"
    # Each one's backups: the new starter at his position, then the bench by minutes.
    assert out["Tyler Herro"].beneficiaries == ("Gary Trent Jr.", "Kel'el Ware", "Pete Nance")
    assert out["Jaime Jaquez Jr."].beneficiaries[0] == "Nate Ament"
    assert out["Kyle Kuzma"].beneficiaries[0] == "Brayden Burries"
    assert out["Myles Turner"].reason == "left early: 15 min (usually 27), Final"


def test_new_starters_are_lineup_changes():
    events = detect([NOV28], [NOV25, NOV27])
    assert {e.player for e in of(events, "lineup_change")} == {
        "Brayden Burries",
        "Nate Ament",
        "Gary Trent Jr.",
    }
    [ament] = of(events, "lineup_change", "Nate Ament")
    assert ament.reason == "starts; came off the bench last game"


def test_a_breakout_is_measured_against_his_usual_line():
    events = detect([NOV28], [NOV25, NOV27])
    [ware] = of(events, "breakout", "Kel'el Ware")
    assert ware.reason.endswith("(usually 21 min, 10 pts)")
    # Rollins: 28 points against a usual 7. Burries: 37 minutes against a usual 25.
    assert {e.player for e in of(events, "breakout")} == {
        "Kel'el Ware",
        "Ryan Rollins",
        "Brayden Burries",
    }


def test_the_night_after():
    events = detect([NOV30], [NOV25, NOV27, NOV28])
    assert {e.player for e in of(events, "returning")} == {"Tyler Herro", "Kyle Kuzma"}
    [kuzma] = of(events, "returning", "Kyle Kuzma")
    assert kuzma.reason == "back after missing the last game (Left Foot Inflammation / Soreness)"
    assert not of(events, "lineup_change", "Kyle Kuzma")  # returning, not a lineup change
    [turner] = of(events, "starter_out")
    assert turner.player == "Myles Turner" and turner.reason == "out tonight: Right MCL Sprain"
    assert turner.beneficiaries[0] == "Kel'el Ware"  # the new starter at center
    assert [e.player for e in of(events, "lineup_change")] == ["Kel'el Ware"]
    assert not of(events, "breakout")  # Ware's 20 in 29 minutes is near his line now


def test_history_order_and_duplicates_do_not_matter():
    assert detect([NOV30], [NOV28, NOV25, NOV27, NOV28]) == detect([NOV30], [NOV25, NOV27, NOV28])


def test_tonights_game_in_the_history_is_ignored():
    assert detect([NOV28], [NOV25, NOV27, NOV28]) == detect([NOV28], [NOV25, NOV27])


def test_a_player_not_on_the_roster_last_game_who_starts_is_a_lineup_change():
    newcomer = with_player(NOV28, "Gary Trent Jr.", person_id=999)
    [e] = of(detect([newcomer], [NOV25, NOV27]), "lineup_change", "Gary Trent Jr.")
    assert e.reason == "starts; not on the roster last game"


# --- in-game and pre-tip states (recorded rows, changed state) -----------------------------


def live(b: NbaBoxScore, period: int) -> NbaBoxScore:
    return replace(b, game=replace(b.game, status=2, status_text=f"Q{period}", period=period))


def test_a_starter_off_court_in_the_4th_with_few_minutes_left_early():
    events = detect([live(NOV28, 4)])
    [turner] = of(events, "starter_out")
    assert turner.reason == "left early: 15 min, Q4"


def test_a_starter_on_court_or_before_the_4th_has_not_left():
    on_court = with_player(live(NOV28, 4), "Myles Turner", on_court=True)
    assert not of(detect([on_court]), "starter_out")
    assert not of(detect([live(NOV28, 3)]), "starter_out")


def test_before_tip_backups_are_ranked_by_usual_minutes_and_nobody_breaks_out():
    scheduled = replace(NOV28, game=replace(NOV28.game, status=1, status_text="7:00 pm ET"))
    events = detect([scheduled], [NOV25, NOV27])
    [herro] = of(events, "starter_out", "Tyler Herro")
    # Usual minutes: Ware 21, LeVert 9, Nance 9 (one game), Dieng none.
    assert herro.beneficiaries == ("Gary Trent Jr.", "Kel'el Ware", "Caris LeVert")
    assert not of(events, "breakout")


def test_a_player_active_before_tip_after_missing_a_game_is_returning():
    # 30 Nov before tip: nobody has played yet.
    pre = replace(
        NOV30,
        game=replace(NOV30.game, status=1),
        players=tuple(replace(p, played=False, minutes=0.0) for p in NOV30.players),
    )
    assert {e.player for e in of(detect([pre], [NOV25, NOV27, NOV28]), "returning")} == {
        "Tyler Herro",
        "Kyle Kuzma",
    }


def test_active_but_did_not_play_after_an_absence_is_not_returning():
    sat = with_player(NOV30, "Kyle Kuzma", played=False, minutes=0.0, starter=False)
    assert not of(detect([sat], [NOV25, NOV27, NOV28]), "returning", "Kyle Kuzma")


def test_a_starter_with_no_history_never_breaks_out_but_one_with_history_can():
    rollins = with_player(NOV28, "Ryan Rollins", points=40)
    assert not of(detect([rollins]), "breakout", "Ryan Rollins")


def test_minutes_alone_far_above_his_line_are_a_breakout():
    t = EventThresholds(breakout_points=99)
    events = detect([NOV28], [NOV25, NOV27], thresholds=t)
    assert {e.player for e in of(events, "breakout")} == {"Brayden Burries", "Ryan Rollins"}


# --- positions ---------------------------------------------------------------------------


def test_backups_with_another_position_are_left_out_and_known_matches_come_first():
    positions = {"Kel'el Ware": ["PF", "C"], "Pete Nance": ["PF"], "Ousmane Dieng": ["SF", "PF"]}
    [turner] = of(detect([NOV28], positions=positions), "starter_out")
    assert turner.beneficiaries == ("Kel'el Ware", "AJ Green", "Caris LeVert")


def test_yahoo_g_and_f_cover_both_guard_and_both_forward_spots():
    positions = {"AJ Green": ["G"], "Pete Nance": ["F,C"]}
    events = detect([NOV28], [NOV25, NOV27], positions=positions)
    [herro] = of(events, "starter_out", "Tyler Herro")  # SG
    assert herro.beneficiaries[:2] == ("AJ Green", "Gary Trent Jr.")  # both guards, by minutes
    assert "Pete Nance" not in herro.beneficiaries
    [kuzma] = of(events, "starter_out", "Kyle Kuzma")  # SF
    assert kuzma.beneficiaries[:2] == ("Brayden Burries", "Pete Nance")


def test_max_beneficiaries():
    [turner] = of(detect([NOV28], thresholds=EventThresholds(max_beneficiaries=1)), "starter_out")
    assert turner.beneficiaries == ("Kel'el Ware",)


# --- posts -------------------------------------------------------------------------------


def recorded_posts(name: str) -> list[SocialPost]:
    data = json.loads((FIXTURES / "scrapecreators" / name).read_text())
    return parse_x_search(data)


def test_an_insider_start_post_is_passed_on_as_text_linked_by_name():
    posts = recorded_posts("x_search_underdognba_will_start.json")
    linked = link_posts(posts, ["Duncan Robinson", "Kel'el Ware", "Matas Buzelis"])
    [robinson] = [lp for lp in linked if "Duncan Robinson" in lp.players]
    assert robinson.post.text == "Duncan Robinson (quad) will start Monday."
    assert robinson.post.author == "UnderdogNBA"
    assert robinson.players == ("Duncan Robinson",)
    # "Lineup alert: Bulls will start Giddey, Hield, Okoro, Buzelis, Smith": last names only.
    assert all("Matas Buzelis" not in lp.players for lp in linked)


def post(text: str) -> SocialPost:
    return SocialPost(
        "x", "someone", "1", text, "https://x.com/someone/status/1", datetime.now(UTC)
    )


@pytest.mark.parametrize(
    "text",
    [
        "KEL'EL WARE will start tonight",
        "Kel’el Ware's minutes are up",
        "Ware, Kel'el? no: Kel'el Ware.",
        "Kasparas Jakucionis and Kelel Ware",
    ],
)
def test_names_match_across_case_accents_and_possessives(text):
    [lp] = link_posts([post(text)], ["Kel'el Ware", "Kasparas Jakučionis"])
    assert "Kel'el Ware" in lp.players


def test_a_name_inside_another_word_or_a_partial_name_does_not_link():
    assert link_posts([post("Tyler Herrod starts"), post("Herro is out")], ["Tyler Herro"]) == ()


def test_a_post_naming_two_players_lists_both_once():
    [lp] = link_posts(
        [post("Tyler Herro out, Kyle Kuzma starts")],
        ["Kyle Kuzma", "Tyler Herro", "kyle kuzma", ""],
    )
    assert lp.players == ("Kyle Kuzma", "Tyler Herro")
