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

from lineups_agent.engine import events
from lineups_agent.engine.events import EventThresholds, link_posts
from lineups_agent.models import NbaBoxScore, SocialPost
from lineups_agent.signals.nba_live import parse_boxscore
from lineups_agent.signals.social import parse_reddit

FIXTURES = Path(__file__).parent / "fixtures"


def detect(games, history=(), positions=None, thresholds=None):
    """``events.detect`` with no positions known unless a test gives some."""
    return events.detect(games, history, positions=positions or {}, thresholds=thresholds)


def box(game_id: str) -> NbaBoxScore:
    return parse_boxscore(json.loads((FIXTURES / "nba" / f"boxscore_{game_id}.json").read_text()))


NOV25, NOV27, NOV28, NOV30 = (
    box(g) for g in ("0022600060", "0022600065", "0022600300", "0022600317")
)


# Two earlier games are all the recorded history before 28 Nov holds; the default is 3.
TWO = EventThresholds(min_history_games=2)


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
    events = detect([NOV28], [NOV25, NOV27], thresholds=TWO)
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
    events = detect([NOV28], [NOV25, NOV27], thresholds=TWO)
    [ware] = of(events, "breakout", "Kel'el Ware")
    assert ware.reason.endswith("(usually 21 min, 10 pts)")
    # Rollins: 28 points against a usual 7. Burries: 37 minutes against a usual 25.
    assert {e.player for e in of(events, "breakout")} == {
        "Kel'el Ware",
        "Ryan Rollins",
        "Brayden Burries",
    }


def test_too_short_a_history_is_no_usual_line():
    # 27 Nov: Rollins, a starter, played 30 minutes after 18.6 on 25 Nov. One game is not
    # his line, so his ordinary night is no breakout.
    assert not of(detect([NOV27], [NOV25]), "breakout")
    # 28 Nov with two earlier games: only Ware's bench night, by the no-history rule.
    events = detect([NOV28], [NOV25, NOV27])
    assert [(e.player, e.reason) for e in of(events, "breakout")] == [
        ("Kel'el Ware", "30 pts, 13 reb, 1 ast, 2 3pm, 1 stl, 1 blk in 31 min")
    ]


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


def test_a_game_listed_twice_in_the_history_counts_once():
    # Ware's usual points: 10 over two games, 9 if 27 Nov counted twice.
    assert detect([NOV28], [NOV25, NOV27, NOV27]) == detect([NOV28], [NOV25, NOV27])


def test_games_after_tonight_are_not_history():
    assert detect([NOV28], [NOV25, NOV27, NOV30]) == detect([NOV28], [NOV25, NOV27])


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


def test_a_starter_on_the_bench_in_a_game_still_on_has_not_left_early():
    # He may be resting at the start of the 4th: only a final game says he left.
    assert not of(detect([live(NOV28, 4)]), "starter_out")
    assert not of(detect([live(NOV28, 3)]), "starter_out")
    rest = with_player(live(NOV28, 4), "Nate Ament", minutes=12.0)
    assert not of(detect([rest]), "starter_out")


def test_a_starter_who_fouled_out_or_was_ejected_has_not_left_injured():
    fouled_out = with_player(NOV28, "Myles Turner", fouls=6)
    assert not of(detect([fouled_out]), "starter_out")
    assert not of(
        detect([fouled_out], [NOV25, NOV27], thresholds=TWO), "starter_out", "Myles Turner"
    )
    assert not of(detect([with_player(NOV28, "Myles Turner", technicals=2)]), "starter_out")
    # Five fouls or one technical leave him in the game: still left early.
    assert of(detect([with_player(NOV28, "Myles Turner", fouls=5, technicals=1)]), "starter_out")


def test_the_no_history_line_is_15_minutes():
    assert of(
        detect([with_player(NOV28, "Gary Trent Jr.", minutes=14.9)]),
        "starter_out",
        "Gary Trent Jr.",
    )
    at_line = with_player(NOV28, "Gary Trent Jr.", minutes=15.0)
    assert not of(detect([at_line]), "starter_out", "Gary Trent Jr.")


def test_before_tip_backups_are_ranked_by_usual_minutes_and_nobody_breaks_out():
    scheduled = replace(NOV28, game=replace(NOV28.game, status=1, status_text="7:00 pm ET"))
    events = detect([scheduled], [NOV25, NOV27], thresholds=TWO)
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
    t = EventThresholds(breakout_points=99, min_history_games=2)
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


def recorded_posts() -> list[SocialPost]:
    path = FIXTURES / "scrapecreators" / "reddit_fantasybball_new.json"
    return parse_reddit(json.loads(path.read_text()))


def test_a_recorded_post_is_passed_on_as_text_linked_by_full_name():
    linked = link_posts(recorded_posts(), ["Cade Cunningham", "Alex Sarr", "Tyrese Haliburton"])
    by_player = {name: lp.post for lp in linked for name in lp.players}
    assert by_player["Cade Cunningham"].text.startswith(
        "Cade Cunningham (knee) listed questionable for Wednesday."
    )
    assert by_player["Alex Sarr"].url.endswith("/1yb121y/")
    # "Lineup alert: Pacers will start Haliburton, Nembhard, ...": surnames only, no link.
    assert "Tyrese Haliburton" not in by_player


def post(text: str) -> SocialPost:
    return SocialPost(
        "reddit", "r/fantasybball", "1", text, "https://www.reddit.com/", datetime.now(UTC)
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


def test_an_active_starter_held_out_with_a_reason_is_starter_out():
    held = with_player(NOV28, "Tyler Herro", status="ACTIVE", not_playing_reason="DND_INJURY")
    assert of(detect([held], [NOV25, NOV27]), "starter_out", "Tyler Herro")


@pytest.mark.parametrize("reason", [None, "DNP_COACH"])
def test_a_starter_the_coach_left_on_the_bench_is_not_out(reason):
    benched = with_player(NOV28, "Tyler Herro", status="ACTIVE", not_playing_reason=reason)
    assert not of(detect([benched], [NOV25, NOV27]), "starter_out", "Tyler Herro")


def test_a_bench_player_who_sits_is_not_a_starter_out():
    sat = with_player(NOV30, "Pete Nance", status="INACTIVE", played=False, minutes=0.0)
    assert not of(detect([sat], [NOV25, NOV27, NOV28]), "starter_out", "Pete Nance")


def test_a_bench_player_back_from_an_injury_with_no_description_is_returning():
    hurt = with_player(
        NOV28,
        "Pete Nance",
        status="INACTIVE",
        played=False,
        minutes=0.0,
        not_playing_reason="INACTIVE_INJURY",
        not_playing_description=None,
    )
    [nance] = of(detect([NOV30], [NOV25, NOV27, hurt]), "returning", "Pete Nance")
    assert nance.reason == "back after missing the last game (INACTIVE_INJURY)"


def test_an_injury_reason_without_a_description_still_counts_as_returning():
    plain = with_player(NOV28, "Kyle Kuzma", not_playing_description=None)
    assert of(detect([NOV30], [NOV25, NOV27, plain]), "returning", "Kyle Kuzma")


def test_left_early_is_measured_against_his_usual_minutes():
    # Turner usually plays 27.4: 15.5 minutes is under 60% of that, but not under 15.
    short = with_player(NOV28, "Myles Turner", minutes=15.5)
    assert of(detect([short], [NOV25, NOV27], thresholds=TWO), "starter_out", "Myles Turner")
    assert not of(detect([short]), "starter_out", "Myles Turner")
    # Rollins usually plays 24.5: 14.8 minutes is under 15, not under 60% of his usual.
    rollins = with_player(NOV28, "Ryan Rollins", minutes=14.8)
    assert not of(detect([rollins], [NOV25, NOV27], thresholds=TWO), "starter_out", "Ryan Rollins")


def test_points_must_also_be_far_above_his_usual_points():
    # Herro usually scores 24: 30 is over 25 but not 12 above his line.
    herro = with_player(NOV30, "Tyler Herro", points=30)
    assert not of(detect([herro], [NOV25, NOV27, NOV28], thresholds=TWO), "breakout", "Tyler Herro")
    # 37 points, 13 above his line, is.
    herro = with_player(NOV30, "Tyler Herro", points=37)
    assert of(detect([herro], [NOV25, NOV27, NOV28], thresholds=TWO), "breakout", "Tyler Herro")


def test_a_player_never_names_himself_as_his_backup():
    # Burries started on 28 Nov for the first time; say he left after 10 minutes.
    hurt = with_player(NOV28, "Brayden Burries", minutes=10.0)
    [burries] = of(detect([hurt], [NOV25, NOV27]), "starter_out", "Brayden Burries")
    assert "Brayden Burries" not in burries.beneficiaries


def test_a_regular_starter_is_never_a_backup():
    # Rollins started both games; even listed at center he takes nobody's minutes.
    t = EventThresholds(max_beneficiaries=20)
    events = detect([NOV28], [NOV25, NOV27], positions={"Ryan Rollins": ["C"]}, thresholds=t)
    [turner] = of(events, "starter_out", "Myles Turner")
    assert "Ryan Rollins" not in turner.beneficiaries


def test_a_newcomer_who_starts_is_a_backup():
    newcomer = with_player(NOV28, "Gary Trent Jr.", person_id=999)
    [herro] = of(detect([newcomer], [NOV25, NOV27]), "starter_out", "Tyler Herro")
    assert herro.beneficiaries[0] == "Gary Trent Jr."


def test_a_post_with_no_words_links_nobody():
    assert link_posts([post("🔥🔥"), post("")], ["", "Tyler Herro"]) == ()


def test_a_teammate_held_out_with_a_reason_is_never_a_backup():
    held = with_player(
        NOV28, "Pete Nance", played=False, minutes=0.0, not_playing_reason="DND_INJURY"
    )
    t = EventThresholds(max_beneficiaries=20)
    [turner] = of(detect([held], thresholds=t), "starter_out", "Myles Turner")
    assert "Pete Nance" not in turner.beneficiaries
    assert "Kam Jones" in turner.beneficiaries  # active, didn't play, no reason: a backup


def test_a_starter_back_from_any_absence_is_returning_not_a_lineup_change():
    leave = with_player(
        NOV28, "Kyle Kuzma", not_playing_reason="INACTIVE_PERSONAL", not_playing_description=None
    )
    events = detect([NOV30], [NOV25, NOV27, leave])
    [kuzma] = of(events, "returning", "Kyle Kuzma")
    assert kuzma.reason == "back after missing the last game (INACTIVE_PERSONAL)"
    assert not of(events, "lineup_change", "Kyle Kuzma")


def test_a_bench_player_back_from_a_non_injury_absence_is_not_returning():
    # Pete Nance was inactive with no reason on 25 Nov and played off the bench on 27 Nov.
    assert not of(detect([NOV27], [NOV25]), "returning")


@pytest.mark.parametrize(
    ("text", "players"),
    [
        ("Spurs: DeAndre Jordan, McLaughlin out", ("DeAndre Jordan",)),
        ("Magic starters: Suggs, Cole Anthony. Black jerseys tonight", ("Cole Anthony",)),
        ("Out: Herro; Tyler (knee) and Kuzma", ()),
        ("Jaren Jackson Jr. will start. Herro sits", ("Jaren Jackson Jr.",)),
        ("P.J. Washington (ankle) is out", ("P.J. Washington",)),
        ("Shai Gilgeous-Alexander/Jalen Williams both play", ("Shai Gilgeous-Alexander",)),
        ("Anthony\nBlack starts", ()),
    ],
)
def test_a_name_never_spans_a_separator(text, players):
    names = [
        "Jordan McLaughlin",
        "DeAndre Jordan",
        "Anthony Black",
        "Cole Anthony",
        "Tyler Herro",
        "Jaren Jackson Jr.",
        "P.J. Washington",
        "Shai Gilgeous-Alexander",
    ]
    linked = link_posts([post(text)], names)
    assert (linked[0].players if linked else ()) == players


@pytest.mark.parametrize(
    "text",
    [
        *(
            f"DeAndre Jordan{between}McLaughlin out"
            for between in [" - ", " -", "- ", "--", " & ", "&", " + ", "*", "…", " ~ ", "="]
            + [" < ", ">", "_", "#"]
        ),
        "DeAndre Jordan \u2018McLaughlin is ready\u2019",
        "DeAndre Jordan `McLaughlin` out",
        "DeAndre Jordan\u2032 McLaughlin out",
        "DeAndre Jordan \u02bc McLaughlin out",
    ],
)
def test_any_character_a_name_cannot_hold_separates_two_names(text):
    # Only characters a name holds may sit between its words: a separator such as " - " or
    # "&", or a quote mark not between two letters, must not join DeAndre Jordan and the
    # surname after it into a third player, Jordan McLaughlin.
    linked = link_posts([post(text)], ["Jordan McLaughlin", "DeAndre Jordan"])
    assert linked[0].players == ("DeAndre Jordan",)


@pytest.mark.parametrize(
    ("text", "player"),
    [
        ("Karl-Anthony Towns (calf) is out", "Karl-Anthony Towns"),
        ("De'Aaron Fox & Keldon Johnson start", "De'Aaron Fox"),
        ("De’Aaron Fox’s minutes are up", "De'Aaron Fox"),
        ("Out - P.J. Washington", "P.J. Washington"),
        ("Jaren Jackson Jr. + Ja Morant", "Jaren Jackson Jr."),
        ("Kasparas Jakuc\u030cionis (wrist) > questionable", "Kasparas Jakučionis"),
        ("Cole\tAnthony starts", "Cole Anthony"),
        ("JA MORANT'S ANKLE", "Ja Morant"),
        ("JA MORANT’S ANKLE", "Ja Morant"),
    ],
)
def test_hyphens_apostrophes_initials_suffixes_and_accents_stay_inside_a_name(text, player):
    [lp] = link_posts([post(text)], [player])
    assert lp.players == (player,)


@pytest.mark.parametrize(
    ("text", "player"),
    [
        ("Le\u200bBron James out", "LeBron James"),
        ("Le\u00adBron James out", "LeBron James"),
        ("Karl-Anthony\u200b Towns out", "Karl-Anthony Towns"),
        ("De\u2018Aaron Fox out", "De'Aaron Fox"),
        ("De`Aaron Fox out", "De'Aaron Fox"),
        ("De\u2032Aaron Fox out", "De'Aaron Fox"),
        ("De\u02bcAaron Fox out", "De'Aaron Fox"),
        ("Karl\u2010Anthony Towns out", "Karl-Anthony Towns"),
        ("Karl\u2011Anthony Towns out", "Karl-Anthony Towns"),
    ],
)
def test_invisible_characters_and_other_apostrophes_and_hyphens_stay_inside_a_name(text, player):
    [lp] = link_posts([post(text)], [player])
    assert lp.players == (player,)


def test_positions_must_be_given():
    with pytest.raises(TypeError):
        events.detect([NOV28])  # type: ignore[call-arg]


def test_without_positions_a_center_ranks_after_the_guard_who_matches():
    # Herro (SG): Trent Jr. started at SG; Ware, a center off the bench, has no NBA.com
    # position, so he comes after the known match whatever his minutes.
    [herro] = of(detect([NOV28], [NOV25, NOV27]), "starter_out", "Tyler Herro")
    assert herro.beneficiaries[0] == "Gary Trent Jr."
    [herro] = of(
        detect([NOV28], [NOV25, NOV27], positions={"Kel'el Ware": ["C"]}),
        "starter_out",
        "Tyler Herro",
    )
    assert "Kel'el Ware" not in herro.beneficiaries


def test_a_starter_ruled_out_after_lineups_is_no_lineup_change():
    scratched = with_player(NOV28, "Gary Trent Jr.", status="INACTIVE", played=False, minutes=0.0)
    assert not of(detect([scratched], [NOV25, NOV27]), "lineup_change", "Gary Trent Jr.")


# --- who gains, learned from the season (Orlando, 21 Oct to 29 Nov 2026) -----------------

ORL = sorted(
    (
        parse_boxscore(b)
        for b in json.loads((FIXTURES / "nba" / "boxscores_orl_2026-27.json").read_text())
    ),
    key=lambda b: b.game.tip,
)
ORL_SEASON, ORL_TONIGHT = ORL[:-1], ORL[-1]  # 29 Nov at DET; all three started on 28 Nov


def sit(b: NbaBoxScore, *names: str) -> NbaBoxScore:
    for name in names:
        b = with_player(
            b, name, status="INACTIVE", played=False, minutes=0.0, not_playing_reason="X"
        )
    return b


def starter_out(games, history, name):
    (event,) = of(detect(games, history), "starter_out", name)
    return event


def test_a_starter_out_names_who_gained_when_he_missed_games_this_season():
    suggs = starter_out([sit(ORL_TONIGHT, "Jalen Suggs")], ORL_SEASON, "Jalen Suggs")
    assert suggs.beneficiaries == ("Jase Richardson", "Jamal Cain", "Alex Morales")
    gains = suggs.gains
    assert (gains.basis, gains.out) == ("learned", ("Jalen Suggs",))
    # Banchero is out tonight too, but out nearly all season: the baseline, not a split.
    assert gains.note == (
        "learned from 8 games without Jalen Suggs (vs 10 with); not counted: "
        "Paolo Banchero: 16 games missed, 2 played (needs 3 of each)"
    )
    assert [g.name for g in gains.gains] == list(suggs.beneficiaries)
    assert gains.gains[0].minutes > 15


def test_learned_gainers_out_tonight_or_without_more_minutes_are_left_out():
    tonight = sit(ORL_TONIGHT, "Jalen Suggs", "Jase Richardson")
    suggs = starter_out([tonight], ORL_SEASON, "Jalen Suggs")
    assert suggs.beneficiaries == ("Jamal Cain", "Alex Morales", "Franz Wagner")
    assert all(g.minutes > 0 for g in suggs.gains.gains)


def test_with_nobody_available_who_gained_the_backups_are_by_position():
    gainers = ("Jase Richardson", "Jamal Cain", "Alex Morales", "Franz Wagner")
    gainers += ("Tristan da Silva", "Desmond Bane", "Anthony Black", "Wendell Carter Jr.")
    gainers += ("Colin Castleton",)
    tonight = sit(ORL_TONIGHT, "Jalen Suggs", *gainers)
    suggs = starter_out([tonight], ORL_SEASON, "Jalen Suggs")
    assert suggs.gains.basis == "position" and suggs.gains.gains == ()
    assert suggs.gains.note.startswith(
        "nobody available tonight gained minutes (learned from 8 games without Jalen Suggs"
    )
    assert suggs.beneficiaries  # still named, by position and minutes


def test_a_starter_who_never_missed_a_game_gets_backups_by_position_labelled():
    carter = starter_out([sit(ORL_TONIGHT, "Wendell Carter Jr.")], ORL_SEASON, "Wendell Carter Jr.")
    assert carter.gains.basis == "position"
    assert carter.gains.note == (
        "Wendell Carter Jr.: 0 games missed, 18 played (needs 3 of each); "
        "Paolo Banchero: 16 games missed, 2 played (needs 3 of each)"
    )
    # #18's rule: off the bench tonight or new starters, by position, then minutes.
    assert carter.beneficiaries == ("Tristan da Silva", "Anthony Black", "Alex Morales")


def test_out_with_a_teammate_who_has_a_split_but_none_of_his_own_is_position():
    tonight = sit(ORL_TONIGHT, "Wendell Carter Jr.", "Jalen Suggs")
    carter = starter_out([tonight], ORL_SEASON, "Wendell Carter Jr.")
    assert carter.gains.basis == "position" and carter.gains.gains == ()
    assert carter.gains.note.startswith("no split of his own; learned from 8 games without")
    suggs = starter_out([tonight], ORL_SEASON, "Jalen Suggs")
    assert suggs.gains.basis == "learned"


def test_only_starter_out_events_carry_gains():
    events = detect([sit(ORL_TONIGHT, "Jalen Suggs")], ORL_SEASON)
    assert {e.kind for e in events if e.gains is not None} == {"starter_out"}


def test_a_learned_gainer_missing_from_tonights_box_score_is_left_out():
    tonight = sit(ORL_TONIGHT, "Jalen Suggs")
    tonight = replace(tonight, players=tuple(q for q in tonight.players if q.name != "Jamal Cain"))
    suggs = starter_out([tonight], ORL_SEASON, "Jalen Suggs")
    assert suggs.beneficiaries == ("Jase Richardson", "Alex Morales", "Franz Wagner")
