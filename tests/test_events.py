"""Event detection on recorded NBA.com box scores (Bucks, 25-30 Nov 2026).

What happened, by the recorded box scores: on 28 Nov Myles Turner (starting C) played 15
minutes against OKC and sat the next game with a right MCL sprain; Kel'el Ware scored 30 off
the bench and started the next game. Herro, Jaquez and Kuzma, who started on 27 Nov, were
out on 28 Nov; Herro and Kuzma were back on 30 Nov.
"""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from helpers import (
    BITADZE,
    FRANZ,
    VUCEVIC,
    WCJ,
    make_page,
    make_row,
    nba_game,
    nba_line,
    orlando_seasons,
)

from lineups_agent.engine import events
from lineups_agent.engine.events import (
    EventThresholds,
    link_posts,
    night_key,
    rostered_out,
    with_hints,
)
from lineups_agent.engine.hints import Hint
from lineups_agent.engine.impact import fantasy_value, league_spreads
from lineups_agent.models import (
    Backup,
    Beneficiaries,
    Event,
    Gain,
    NbaBoxScore,
    SocialPost,
    TeamPage,
    WhoGains,
)
from lineups_agent.signals.nba_live import parse_boxscore
from lineups_agent.signals.social import parse_reddit
from lineups_agent.yahoo.parsers import parse_team_page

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
    # He may be resting at the start of the 4th, and these rows have no game clock: a game
    # still on never says he left early.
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


def test_a_recorded_post_is_passed_on_as_text_linked_by_full_name_or_surname():
    players = {"Cade Cunningham": "DET", "Alex Sarr": "WAS", "Tyrese Haliburton": "IND"}
    linked = link_posts(recorded_posts(), players)
    by_player = {name: lp.post for lp in linked for name in lp.players}
    assert by_player["Cade Cunningham"].text.startswith(
        "Cade Cunningham (knee) listed questionable for Wednesday."
    )
    assert by_player["Alex Sarr"].url.endswith("/1yb121y/")
    # Surnames only, with his team named.
    assert by_player["Tyrese Haliburton"].text.startswith(
        "Lineup alert: Pacers will start Haliburton, Nembhard"
    )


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


def test_a_name_or_surname_inside_another_word_or_a_first_name_alone_does_not_link():
    texts = ["Tyler Herrod starts", "Herrod is out", "Herros are out", "Tyler is out"]
    assert link_posts([post(t) for t in texts], {"Tyler Herro": "MIA"}) == ()


def namesakes(names: list[str]) -> list[str]:
    """``names`` and, for each, a namesake who shares his surname, so that no surname
    links on its own and only full names are tested."""
    return [*names, *(f"Namesake {name.split(maxsplit=1)[1]}" for name in names)]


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
    linked = link_posts([post(text)], namesakes(names))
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
    linked = link_posts([post(text)], namesakes(["Jordan McLaughlin", "DeAndre Jordan"]))
    assert linked[0].players == ("DeAndre Jordan",)


# --- posts by surname (#79) ----------------------------------------------------------------

# Two Williamses on two teams, and Sensabaugh, whose surname nobody else has.
WILLIAMSES = {"Jalen Williams": "OKC", "Mark Williams": "PHX", "Brice Sensabaugh": "UTA"}


@pytest.mark.parametrize(
    ("text", "players"),
    [
        ("Lineup alert: Thunder will start Gilgeous-Alexander, Williams, Holmgren", ("Jalen",)),
        ("Lineup alert: Suns will start Booker, Williams", ("Mark",)),
        ("Oklahoma City's Williams (wrist) is out", ("Jalen",)),
        ("Williams (ankle) is questionable. More from Phoenix later", ("Mark",)),
        ("Williams starts tonight", ()),
        ("Thunder at Suns: Williams is out", ()),
        ("J. Williams (wrist) is questionable", ()),  # his initial, but the surname is shared
        ("Jazz: Williams and Sensabaugh both start", ("Brice Sensabaugh",)),
    ],
)
def test_a_surname_links_by_the_team_named_or_by_being_the_only_one(text, players):
    expected = tuple(p if " " in p else f"{p} Williams" for p in players)
    linked = link_posts([post(text)], WILLIAMSES)
    assert (linked[0].players if linked else ()) == expected


def test_a_lineup_alert_by_surnames_links_the_player_whose_team_it_names():
    text = "Lineup alert: Jazz will start George, Peterson, Sensabaugh, Bailey, Nurkic on Thursday"
    players = {"Brice Sensabaugh": "UTA", "Cole Sensabaugh": "MIA", "Kevin Porter Jr.": "MIL"}
    [lp] = link_posts([post(text)], players)
    assert lp.players == ("Brice Sensabaugh",)


@pytest.mark.parametrize(
    ("text", "players"),
    [
        ("Gilgeous-Alexander scores 40", ("Shai Gilgeous-Alexander",)),
        ("Alexander-Walker starts", ("Nickeil Alexander-Walker",)),
        ("Alexander (knee) is out", ()),
        ("Gilgeous, Alexander and Walker", ()),
        ("Jackson Jr. is out", ("Jaren Jackson Jr.",)),
        ("Jackson (knee) is out", ("Jaren Jackson Jr.",)),
        ("Da Silva starts", ("Tristan Da Silva",)),
        ("(ankle) Silva starts", ()),
        ("Nene starts", ("Nene",)),  # a one-word name is his full name
    ],
)
def test_a_surname_is_every_word_after_the_first_less_a_suffix_within_one_phrase(text, players):
    names = [
        "Shai Gilgeous-Alexander",
        "Nickeil Alexander-Walker",
        "Jaren Jackson Jr.",
        "Tristan Da Silva",
        "Nene",
    ]
    linked = link_posts([post(text)], names)
    assert (linked[0].players if linked else ()) == players


def test_two_namesakes_on_the_team_named_link_neither():
    players = {"Jaren Jackson Jr.": "MEM", "GG Jackson II": "MEM", "Jalen Williams": "OKC"}
    assert link_posts([post("Grizzlies: Jackson is out")], players) == ()


@pytest.mark.parametrize(
    ("code", "team"),
    [
        ("UTAH", "Jazz"),
        ("uta", "Utah"),
        ("PHO", "Suns"),
        ("GS", "Golden State"),
        ("SA", "Spurs"),
        ("NY", "Knicks"),
        ("BRK", "Nets"),
        ("NO", "New Orleans"),
        ("WSH", "Wizards"),
        ("CHO", "Hornets"),
        (" LAL ", "Lakers"),
        ("POR", "Trail Blazers"),
        ("POR", "Blazers"),
        ("CLE", "Cavs"),
        ("DAL", "Mavs"),
        ("MIN", "Wolves"),
        ("PHI", "Sixers"),
        ("PHI", "76ers"),
        ("OKC", "Oklahoma City"),
    ],
)
def test_every_spelling_of_a_tricode_names_its_team(code, team):
    players = {"Alan Smith": code, "Bert Smith": "TOR"}
    [lp] = link_posts([post(f"{team}: Smith starts tonight")], players)
    assert lp.players == ("Alan Smith",)


def test_los_angeles_names_both_of_its_teams():
    players = {"Alan Smith": "LAL", "Bert Smith": "LAC", "Carl Smith": "TOR"}
    assert link_posts([post("Los Angeles: Smith starts tonight")], players) == ()


def test_a_post_naming_a_player_in_full_and_by_surname_lists_him_once():
    [lp] = link_posts(
        [post("Brice Sensabaugh scores 30. Sensabaugh again")], {"Brice Sensabaugh": "UTA"}
    )
    assert lp.players == ("Brice Sensabaugh",)


@pytest.mark.parametrize(
    ("text", "linked"),
    [
        ("Green scored 30 in the win", True),
        ("GREEN SCORED 30", False),  # "SCORED" is capitalised: another person's name
        ("OUT TONIGHT: GREEN", True),  # an all-caps post (#82)
        ("jalen green scored 30", True),  # a full name in any case
        ("Rockets get the green light to rest everyone", False),
        ("green scored 30", False),
    ],
)
def test_a_surname_names_him_only_capitalised(text, linked):
    found = link_posts([post(text)], {"Jalen Green": "HOU"})
    assert bool(found) is linked


@pytest.mark.parametrize(
    ("text", "linked"),
    [
        ("da Silva starts", True),
        ("Da Silva starts", True),
        ("da silva starts", False),
    ],
)
def test_a_surname_is_capitalised_where_his_own_name_is(text, linked):
    found = link_posts([post(text)], {"Tristan da Silva": "ORL"})
    assert bool(found) is linked


@pytest.mark.parametrize(
    ("text", "linked"),
    [
        ("Jaylin Williams (hip) is out tonight", False),
        ("Thunder: Williams out", True),
        ("Thunder will start Williams tonight", True),
        ("Oklahoma City Williams cleared to play", True),
        ("J. Williams (wrist) is questionable", True),
        ("Williams ruled out per Daigneault", True),
        ("after 2 Williams threes the Thunder lead", True),
        ("Thunder say 'Williams' will play", True),
        ("Starting Williams tonight", False),
    ],
)
def test_a_surname_right_after_another_persons_name_does_not_name_him(text, linked):
    found = link_posts([post(text)], {"Jalen Williams": "OKC"})
    assert bool(found) is linked


@pytest.mark.parametrize(
    ("text", "player"),
    [
        ("Utah's Sensabaugh scores 30", "Brice Sensabaugh"),
        ("Jaren Jackson (knee) is out", "Jaren Jackson Jr."),
    ],
)
def test_a_team_or_his_own_first_name_before_a_surname_still_names_him(text, player):
    players = {"Brice Sensabaugh": "UTA", "Jaren Jackson Jr.": "MEM"}
    [lp] = link_posts([post(text)], players)
    assert lp.players == (player,)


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


def test_learned_gainers_out_tonight_are_left_out_and_the_rest_ranked_as_the_map_ranks():
    tonight = sit(ORL_TONIGHT, "Jalen Suggs", "Jase Richardson")
    suggs = starter_out([tonight], ORL_SEASON, "Jalen Suggs")
    # Anthony Black lost half a minute a game but gains in 9-cat value: the map's yardstick.
    # Franz Wagner gained 3.6 minutes, at a value below 0: not listed, as in the map.
    assert suggs.beneficiaries == ("Jamal Cain", "Alex Morales", "Anthony Black")
    cain, morales, black = suggs.gains.gains
    assert black.minutes < 0 < black.shrunk
    assert cain.shrunk > morales.shrunk > black.shrunk
    # Each value is the map's: the 9-cat value over the season's spreads, shrunk by sample.
    spreads = league_spreads(ORL_SEASON)
    for g in (cain, morales, black):
        assert g.value == pytest.approx(fantasy_value(g, spreads))
        assert g.shrunk == pytest.approx(g.value * g.sample() / (g.sample() + 5))


def test_with_nobody_available_who_gained_the_backups_are_by_position():
    gainers = ("Jase Richardson", "Jamal Cain", "Alex Morales", "Franz Wagner")
    gainers += ("Tristan da Silva", "Desmond Bane", "Anthony Black", "Wendell Carter Jr.")
    gainers += ("Colin Castleton",)
    tonight = sit(ORL_TONIGHT, "Jalen Suggs", *gainers)
    suggs = starter_out([tonight], ORL_SEASON, "Jalen Suggs")
    assert suggs.gains.basis == "position" and suggs.gains.gains == ()
    assert suggs.gains.note.startswith(
        "nobody available tonight gained in value (learned from 8 games without Jalen Suggs"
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
    assert suggs.beneficiaries == ("Jase Richardson", "Alex Morales", "Anthony Black")


# --- in-game: a starter who may be hurt before the final (#26) ----------------------------
#
# NBA.com's live box scores of 2 Dec 2026 (US time), recorded every 5 minutes during all 11
# games and trimmed to the snapshots below, against every earlier box score of the season
# holding one of their starters. What happened, by the public reports of that night:
# Matisse Thybulle (LAL) hurt his ribs early in the 2nd, went to the locker room, started
# the 2nd half, came out at 9:41 of the 3rd and was ruled out; Darius Garland (LAC) was
# pulled with a sore groin after 5 minutes of the 3rd. Derrick Jones Jr. (LAC, ankle) and
# Wendell Carter Jr. (ORL, hip) left and came back (Jones was never behind his usual
# minutes). Nobody else left hurt before the 4th.

NIGHT = json.loads((FIXTURES / "nba" / "live_2026-12-02.json").read_text())
SEASON = tuple(
    parse_boxscore(b)
    for b in json.loads((FIXTURES / "nba" / "boxscores_before_2026-12-02.json").read_text())
)
LAL_NOP, MEM_DET, CHA_BOS, IND_ATL = "0022600332", "0022600327", "0022600329", "0022600336"
MIN_LAC, TOR_SAS, DEN_PHI, ORL_DAL = "0022600335", "0022600339", "0022600328", "0022600330"
THYBULLE = "Matisse Thybulle"
THYBULLE_AT_0_43 = "may be hurt: off the court with 11 min, 7 min behind his usual by now, Q3 :43.4"
# Every threshold opened up: any starter on the bench behind his usual minutes, at any time.
LOOSE = EventThresholds(
    hurt_share=1.0, hurt_behind_minutes=0.0, hurt_window=(0.0, 48.0), hurt_foul_trouble=6
)


def recorded(game_id: str, status: str) -> dict:
    return next(
        s for s in NIGHT if s["game"]["gameId"] == game_id and s["game"]["gameStatusText"] == status
    )


def at(game_id: str, status: str) -> NbaBoxScore:
    return parse_boxscore(recorded(game_id, status))


def outs(box: NbaBoxScore, thresholds=None, history=SEASON) -> list[tuple[str, str]]:
    events = detect([box], history, thresholds=thresholds)
    return [(e.player, e.reason) for e in of(events, "starter_out")]


def test_a_starter_hurt_in_the_2nd_is_starter_out_once_he_sits_far_behind_in_the_3rd():
    # He came out at 9:41 of the 3rd with 11.3 minutes; at :43.4 he is 6.8 short of the 18.1
    # he usually has by then, at 0.62 of them.
    assert outs(at(LAL_NOP, "Q3 :43.4")) == [(THYBULLE, THYBULLE_AT_0_43)]
    # Recorded 42 minutes before the final box score.
    first, final = recorded(LAL_NOP, "Q3 :43.4"), recorded(LAL_NOP, "Final")
    stamps = [datetime.strptime(s["recorded"], "%Y%m%dT%H%M%SZ") for s in (first, final)]
    assert stamps[1] - stamps[0] >= timedelta(minutes=40)


def test_the_in_game_starter_out_and_the_final_one_are_the_same_event():
    [live_event] = of(detect([at(LAL_NOP, "Q3 :43.4")], SEASON), "starter_out")
    [final_event] = of(detect([at(LAL_NOP, "Final")], SEASON), "starter_out")
    assert live_event.key == final_event.key == "starter_out:1629680:0022600332"
    assert final_event.reason == "left early: 11 min (usually 25), Final"
    assert live_event.beneficiaries and THYBULLE not in live_event.beneficiaries


@pytest.mark.parametrize("status", ["Q2 2:20", "Half", "Q3 8:34", "Q3 3:09"])
def test_a_starter_hurt_in_the_2nd_is_not_out_before_he_sits_far_behind(status):
    # Off since early in the 2nd, 3.4 short at the half; back for the 3rd, out at 9:41; at
    # 3:09 he is 5.5 short, under the 6.
    assert outs(at(LAL_NOP, status)) == []


RESTS = [
    # (game, box score, starter, what kept him on the bench)
    (MEM_DET, "Q2 7:56", "Jaylen Wells", "rest, 3.1 short at 0.65 of his usual"),
    (MEM_DET, "Q2 1:04", "Ty Jerome", "rest, 3.9 short: the most of any healthy starter"),
    (IND_ATL, "Q2 7:44", "Onyeka Okongwu", "rest, at 0.64 of his usual"),
    (CHA_BOS, "Q2 4:50", "Jordan Walsh", "the coach: 14 minutes on the bench from the 1st"),
    (MEM_DET, "Q3 :20.6", "Zach Edey", "rest in the 3rd"),
    (MIN_LAC, "Half", "Ayo Dosunmu", "foul trouble: 3 fouls in the 2nd"),
    (MIN_LAC, "END Q3", "Ayo Dosunmu", "foul trouble: 3 fouls, 7.7 short"),
    (TOR_SAS, "END Q3", "Ja'Kobe Walter", "foul trouble: 5 fouls, 8.7 short"),
    (ORL_DAL, "Half", "Zaccharie Risacher", "foul trouble: 3 fouls in the 2nd"),
    (ORL_DAL, "Q3 6:43", "Wendell Carter Jr.", "hurt (hip) and came back"),
    (DEN_PHI, "Q3 :00.7", "Aaron Gordon", "a blowout: down 24 after three"),
    (DEN_PHI, "Q3 :00.7", "VJ Edgecombe", "a blowout: up 24 after three"),
]


@pytest.mark.parametrize(("game", "status", "name", "why"), RESTS)
def test_rest_foul_trouble_and_blowouts_through_the_3rd_are_not_starter_out(
    game, status, name, why
):
    box = at(game, status)
    [p] = [p for p in box.players if p.name == name]
    assert p.starter and not p.on_court
    assert name not in dict(outs(box))
    # He has a usual line and is behind it: only the rule's thresholds keep him out.
    assert name in dict(outs(box, LOOSE))


def test_a_starter_on_the_bench_in_the_4th_never_counts():
    blowout = at(DEN_PHI, "Q4 4:30")  # Philadelphia up 24 after three; starters sat
    assert outs(blowout, replace(LOOSE, hurt_window=(0.0, 36.0))) == []
    assert outs(blowout, LOOSE)
    assert outs(at(LAL_NOP, "Q4 6:46")) == []


def test_every_recorded_box_score_but_thybulles_after_he_left_gives_no_in_game_starter_out():
    found = {
        (s["game"]["gameId"], s["game"]["gameStatusText"]): outs(parse_boxscore(s))
        for s in NIGHT
        if s["game"]["gameStatus"] == 2
    }
    assert {k: v for k, v in found.items() if v} == {
        (LAL_NOP, "Q3 :43.4"): [(THYBULLE, THYBULLE_AT_0_43)],
    }


def test_a_starter_hurt_in_the_3rd_and_close_to_a_rest_is_left_to_the_final():
    # Garland, pulled with a sore groin 5 minutes into the 3rd: at its end he is 4.5 short
    # of his usual, at 0.82 of it, as near a rest as Jerome's 3.9 (and still 20 minutes at
    # the final, over the left-early line): neither rule calls it.
    end_q3 = at(MIN_LAC, "END Q3")
    assert "Darius Garland" not in dict(outs(end_q3))
    # 4 minutes short would do, but he has 0.82 of his usual minutes: over the share.
    assert "Darius Garland" not in dict(outs(end_q3, EventThresholds(hurt_behind_minutes=4.0)))
    closer = EventThresholds(hurt_behind_minutes=4.0, hurt_share=0.85)
    assert "Darius Garland" in dict(outs(end_q3, closer))
    assert "Darius Garland" not in dict(outs(at(MIN_LAC, "Final")))


# --- in-game over the season (#26) -------------------------------------------------------
#
# Moments of earlier games rebuilt from NBA.com's public play-by-play (each starter's
# minutes, on-court flag and fouls at that game time), each holding only the named starter,
# against every earlier final of the season he played. By the public reports: Stephen Curry
# (GSW, 11 Nov US time) left 6 minutes into the 1st with an oblique tear; Lauri Markkanen
# (UTA, 26 Oct) left in the 1st with a wrist injury; Collin Murray-Boyles (TOR, 18 Nov) went
# into the concussion protocol after it. Neither came back. Every other one rested and came
# back on the court later in the game.

MOMENTS = json.loads((FIXTURES / "nba" / "season_moments.json").read_text())
EARLIER = tuple(parse_boxscore(b) for b in MOMENTS["history"])


def moment(name: str, status: str) -> NbaBoxScore:
    return next(
        b
        for b in map(parse_boxscore, MOMENTS["moments"])
        if b.game.status_text == status and b.players[0].name == name
    )


@pytest.mark.parametrize(
    ("name", "short"),
    [
        ("Mikal Bridges", 6),
        ("Alperen Sengun", 7),
        ("Zach LaVine", 9),
        ("Herbert Jones", 8),
        ("Kris Dunn", 7),
    ],
)
def test_a_starter_resting_at_the_half_is_not_starter_out(name, short):
    half = moment(name, "Half")
    assert not half.players[0].on_court
    assert outs(half, history=EARLIER) == []
    # As far behind as a hurt starter: only the window keeps him out.
    [(_, reason)] = outs(half, replace(EventThresholds(), hurt_window=(24.0, 36.0)), EARLIER)
    assert f"{short} min behind" in reason


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("Stephen Curry", "may be hurt: off the court with 6 min, 11 min behind his usual by now"),
        (
            "Lauri Markkanen",
            "may be hurt: off the court with 6 min, 14 min behind his usual by now",
        ),
        (
            "Collin Murray-Boyles",
            "may be hurt: off the court with 5 min, 9 min behind his usual by now",
        ),
    ],
)
def test_a_starter_who_left_in_the_1st_half_and_stayed_out_is_reported_3_minutes_into_the_3rd(
    name, reason
):
    assert outs(moment(name, "Half"), history=EARLIER) == []
    assert outs(moment(name, "Q3 9:00"), history=EARLIER) == [(name, reason + ", Q3 9:00")]


def test_a_q3_rest_of_6_minutes_behind_or_more_is_still_reported_as_may_be_hurt():
    # Known misses, resting starters who came back: on the season's replay about 1.5 a
    # month and a half. Sion James sat from the half to 5:05 of the 3rd, Josh Giddey the
    # last 6 minutes of it; the box score can't tell them from a hurt starter, so the
    # reason only says he may be hurt.
    assert outs(moment("Sion James", "Q3 9:00"), history=EARLIER) == []  # 5.9 behind
    assert outs(moment("Sion James", "Q3 7:30"), history=EARLIER) == [
        (
            "Sion James",
            "may be hurt: off the court with 9 min, 7 min behind his usual by now, Q3 7:30",
        )
    ]
    assert outs(moment("Josh Giddey", "END Q3"), history=EARLIER) == [
        (
            "Josh Giddey",
            "may be hurt: off the court with 15 min, 7 min behind his usual by now, END Q3",
        )
    ]


# --- blowouts (#51) ------------------------------------------------------------------------
#
# More of the season, rebuilt the same way, each box score with both teams' points by period
# from the play-by-play's running score: finals hold the named starter's final line. By the
# season's box scores: Jalen Smith (CHI, 4 Nov US time) sat from early in the 2nd, 24 down
# then and 39 down 3 minutes into the 3rd, and played the next game; so did Pelle Larsson
# (MIA, 18 Nov), with 15 of his usual 30 minutes in a game his team led by 26 after three
# and won by 7. Ivica Zubac (IND, 25 Oct) left in the 1st with the teams 6 points apart and
# missed 5 games and more with a sprained ankle; his team won by 27, 22 up after three.
# Stephen Curry left a close game.


def final(name: str) -> NbaBoxScore:
    return next(b for b in map(parse_boxscore, MOMENTS["finals"]) if b.players[0].name == name)


def test_a_starter_benched_in_a_blowout_is_no_starter_out_in_game_or_at_the_final():
    live, last = moment("Jalen Smith", "Q3 9:00"), final("Jalen Smith")
    assert outs(live, history=EARLIER) == [] and outs(last, history=EARLIER) == []
    # 39 points apart now, 34 after three: only the margin keeps him out.
    assert outs(live, EventThresholds(blowout_margin=40), EARLIER) == [
        (
            "Jalen Smith",
            "may be hurt: off the court with 7 min, 7 min behind his usual by now, Q3 9:00",
        )
    ]
    assert outs(last, EventThresholds(blowout_margin=35), EARLIER) == [
        ("Jalen Smith", "left early: 7 min (usually 25), Final")
    ]


def test_a_starter_who_left_hurt_in_a_close_game_is_still_reported():
    assert outs(final("Stephen Curry"), history=EARLIER) == [
        ("Stephen Curry", "left early: 6 min (usually 29), Final")
    ]
    # In-game, 8 points apart: test_a_starter_who_left_in_the_1st_half_and_stayed_out_...
    # Thybulle on the recorded night, 5 apart in the 3rd and 6 at the final: the tests above.
    assert outs(at(LAL_NOP, "Q3 :43.4")) == [(THYBULLE, THYBULLE_AT_0_43)]


def test_at_the_final_the_margin_is_the_one_after_the_3rd():
    # Hurt in the 1st of a game won by 27: 22 apart after three, so still reported (his
    # 3rd game: no usual line yet).
    assert outs(final("Ivica Zubac"), history=EARLIER) == [
        ("Ivica Zubac", "left early: 7 min, Final")
    ]
    assert outs(final("Ivica Zubac"), EventThresholds(blowout_margin=22), EARLIER) == []
    # 26 apart after three, won by 7: benched in a blowout.
    larsson = final("Pelle Larsson")
    assert outs(larsson, history=EARLIER) == []
    assert outs(larsson, EventThresholds(blowout_margin=27), EARLIER) == [
        ("Pelle Larsson", "left early: 15 min (usually 30), Final")
    ]


def test_a_blowout_is_the_margin_or_more():
    # Philadelphia up 24 at :00.7 of the 3rd, its starters and Denver's on the bench.
    q3 = at(DEN_PHI, "Q3 :00.7")
    assert (q3.home_periods, q3.away_periods) == ((36, 34, 29, 0), (27, 21, 27, 0))
    benched = {"Aaron Gordon", "VJ Edgecombe"}
    assert benched <= set(dict(outs(q3, LOOSE)))
    assert not benched & set(dict(outs(q3, replace(LOOSE, blowout_margin=24))))
    # SYNTHETIC: one more point for Philadelphia is 25, a blowout.
    q3_25 = replace(q3, home_periods=(36, 34, 30, 0))
    assert not benched & set(dict(outs(q3_25, LOOSE)))


def test_without_both_teams_scores_a_game_is_never_a_blowout():
    for b in (moment("Jalen Smith", "Q3 9:00"), final("Jalen Smith")):
        for unknown in ({"home_periods": ()}, {"away_periods": ()}):
            assert outs(replace(b, **unknown), history=EARLIER)


def test_a_starter_ruled_out_before_the_tip_is_starter_out_in_a_blowout():
    # SYNTHETIC: 28 Nov with Milwaukee 50 up after three; Turner (left early) is left out.
    blowout = replace(NOV28, home_periods=(50, 50, 50, 0), away_periods=(40, 40, 20, 0))
    assert {
        e.player for e in of(detect([blowout], [NOV25, NOV27], thresholds=TWO), "starter_out")
    } == {
        "Tyler Herro",
        "Jaime Jaquez Jr.",
        "Kyle Kuzma",
    }


# --- in-game: each condition and threshold (synthetic) -----------------------------------


def thybulle(box: NbaBoxScore, **changes) -> NbaBoxScore:
    return with_player(box, THYBULLE, **changes)


def test_foul_trouble_is_three_fouls():
    q3 = at(LAL_NOP, "Q3 :43.4")
    assert outs(thybulle(q3, fouls=2))
    assert not outs(thybulle(q3, fouls=3))


def test_on_the_court_ejected_or_with_no_readable_clock_he_is_not_hurt():
    q3 = at(LAL_NOP, "Q3 :43.4")
    assert not outs(thybulle(q3, on_court=True))
    assert not outs(thybulle(q3, technicals=2))
    assert outs(thybulle(q3, technicals=1))
    assert not outs(replace(q3, game=replace(q3.game, clock="")))
    assert not outs(replace(q3, game=replace(q3.game, clock="5:12")))


def test_a_starter_scratched_before_the_tip_is_not_hurt_in_game():
    q3 = at(LAL_NOP, "Q3 :43.4")
    assert not outs(thybulle(q3, played=False, minutes=0.0))


def test_without_his_usual_line_a_starter_is_never_hurt_in_game():
    assert outs(at(LAL_NOP, "Q3 :43.4")) and not of(
        detect([at(LAL_NOP, "Q3 :43.4")]), "starter_out", THYBULLE
    )


def test_a_bench_player_or_a_final_game_is_never_hurt_in_game():
    q3 = at(LAL_NOP, "Q3 :43.4")
    assert not outs(thybulle(q3, starter=False))
    # At the final only the left-early rule judges him, even one that fouled out.
    final = thybulle(at(LAL_NOP, "Final"), fouls=6)
    assert not outs(final, replace(LOOSE, hurt_foul_trouble=7))


# SYNTHETIC: Turner's three earlier games (the two recorded ones and a copy of 25 Nov two
# days before it) all set to one length, for round numbers.
NOV23 = replace(
    NOV25, game=replace(NOV25.game, game_id="0022600001", tip=NOV25.game.tip - timedelta(2))
)


def turner(usual: float, minutes: float, thresholds=None, period=3, clock="PT04M00.00S"):
    """Reasons for Myles Turner, off the court with ``minutes``, usually ``usual``; by
    default at 4:00 of the 3rd, 32 minutes of game clock played."""
    history = [with_player(b, "Myles Turner", minutes=usual) for b in (NOV23, NOV25, NOV27)]
    game = replace(NOV28.game, status=2, status_text="now", period=period, clock=clock)
    now = with_player(replace(NOV28, game=game), "Myles Turner", minutes=minutes, on_court=False)
    events = detect([now], history, thresholds=thresholds)
    return [e.reason for e in of(events, "starter_out", "Myles Turner")]


def test_six_minutes_short_of_his_usual_by_now_is_enough():
    # Usually 24 minutes: 16 by 4:00 of the 3rd. 10 is 6 short, at 0.63 of them.
    assert turner(24.0, 10.0) == [
        "may be hurt: off the court with 10 min, 6 min behind his usual by now, now"
    ]
    assert turner(24.0, 10.1) == []
    # At 4:30 of the 3rd, 31.5 minutes played: 15.75 by now, so 9.8 is 5.95 short.
    assert turner(24.0, 9.8, clock="PT04M30.00S") == []
    assert turner(24.0, 9.7, clock="PT04M30.00S")


def test_under_seven_tenths_of_his_usual_by_now_is_needed():
    # Usually 36 minutes: 24 by 4:00 of the 3rd. 17 is 7 short but at 0.71 of them.
    assert turner(36.0, 17.0) == []
    assert turner(36.0, 16.5)
    # Exactly at the share is not under it.
    at_share = EventThresholds(hurt_share=0.75, hurt_behind_minutes=3.0)
    assert turner(24.0, 12.0, at_share) == []
    assert turner(24.0, 11.9, at_share)


@pytest.mark.parametrize(
    ("period", "clock", "judged"),
    [
        (2, "PT00M00.00S", False),  # the half
        (3, "PT09M00.60S", False),  # 26.99 minutes played
        (3, "PT09M00.00S", True),  # 3 minutes into the 3rd
        (3, "PT00M00.00S", True),  # its end
        (4, "PT11M59.40S", False),  # 36.01 minutes played
    ],
)
def test_he_is_judged_from_3_minutes_into_the_3rd_to_its_end(period, clock, judged):
    assert bool(turner(30.0, 2.0, period=period, clock=clock)) is judged


# --- false links found by PR #80's review --------------------------------------------------


@pytest.mark.parametrize(
    ("text", "players"),
    [
        ("James Harden (hamstring) is questionable tonight", {"LeBron James": "LAL"}),
        ("Paul George (knee) is out tonight", {"Chris Paul": "LAC"}),
        ("Anthony Edwards scores 40", {"Cole Anthony": "MIL"}),
        ("Jordan Poole (hamstring) is out", {"DeAndre Jordan": "DEN"}),
        ("Walker Kessler (shoulder) out for the season", {"Jarace Walker": "IND"}),
        ("Mitchell Robinson will start", {"Donovan Mitchell": "CLE"}),
        ("Grant Williams (knee) is questionable", {"Jerami Grant": "POR"}),
        ("Lakers: James Harden trade talks", {"LeBron James": "LAL", "Sion James": "CHA"}),
        ("Williams III (knee) is out", {"Jalen Williams": "OKC"}),
        ("Jackson Jr. (knee) is out", {"GG Jackson II": "MEM"}),
        ("Jackson jr is out", {"GG Jackson II": "MEM"}),
    ],
)
def test_a_surname_right_before_another_persons_name_or_suffix_does_not_name_him(text, players):
    assert link_posts([post(text)], players) == ()


@pytest.mark.parametrize(
    ("text", "player"),
    [
        ("Jackson II (knee) is out", "GG Jackson II"),
        ("Grizzlies forward Jackson Memphis will miss", "GG Jackson II"),
        ("Williams Thunder forward is out", "Jalen Williams"),
    ],
)
def test_his_own_suffix_or_a_team_word_after_his_surname_still_names_him(text, player):
    players = {"GG Jackson II": "MEM", "Jalen Williams": "OKC"}
    [lp] = link_posts([post(text)], players)
    assert lp.players == (player,)


@pytest.mark.parametrize(
    ("text", "players"),
    [
        (
            "Lineup alert: Spurs will start Fox, Castle, Johnson, Vassell, Wembanyama",
            {"Jalen Johnson": "ATL"},
        ),
        ("Suns: Williams (foot) is out", {"Jalen Williams": "OKC"}),
        (
            "Lineup alert: Pacers will start Nembhard, Mathurin, Smith, Siakam",
            {"Jabari Smith Jr.": "HOU"},
        ),
    ],
)
def test_a_post_naming_another_team_never_names_the_lone_holder_of_a_surname(text, players):
    assert link_posts([post(text)], players) == ()


@pytest.mark.parametrize(
    ("text", "linked"),
    [
        ("Williams nets 30 in the win", ()),
        ("Smith rockets up the rankings", ()),
        ("Brown is a heat check guy", ()),
        ("Nets: Williams starts", ("Ziaire Williams",)),
        ("Rockets: Smith starts", ("Jabari Smith Jr.",)),
        ("Heat say Brown starts", ("Kendall Brown",)),
    ],
)
def test_a_team_is_named_only_capitalised(text, linked):
    players = {
        "Jalen Williams": "OKC",
        "Ziaire Williams": "BKN",
        "Jalen Smith": "CHI",
        "Jabari Smith Jr.": "HOU",
        "Jaylen Brown": "BOS",
        "Kendall Brown": "MIA",
    }
    found = link_posts([post(text)], players)
    assert (found[0].players if found else ()) == linked


@pytest.mark.parametrize("suffix", ["Jr.", "Sr.", "II", "III", "IV", "V"])
def test_every_suffix_is_left_out_of_his_surname(suffix):
    [lp] = link_posts([post("Hill (ankle) is out tonight")], {f"Alan Hill {suffix}": "TOR"})
    assert lp.players == (f"Alan Hill {suffix}",)


def test_the_players_a_post_names_come_in_the_order_given():
    [lp] = link_posts([post("Tyler Herro out, Kyle Kuzma starts")], ["Tyler Herro", "Kyle Kuzma"])
    assert lp.players == ("Tyler Herro", "Kyle Kuzma")


def test_a_hyphen_splits_a_word_so_a_capitalised_team_after_it_is_named():
    players = {"Jalen Williams": "OKC", "Mark Williams": "PHX"}
    [lp] = link_posts([post("pre-Thunder shootaround: Williams (wrist) is out")], players)
    assert lp.players == ("Jalen Williams",)


# --- PR #80's second review ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "players", "player"),
    [
        ("Jaren Jackson (knee) is out", {"Jaren Jackson Jr.": "MEM"}, "Jaren Jackson Jr."),
        (
            "Jaren Jackson (knee) is out vs. the Lakers",
            {"Jaren Jackson Jr.": "MEM"},
            "Jaren Jackson Jr.",
        ),
        (
            "Mikel Brown was very good against the Heat",
            {"Mikel Brown Jr.": "BKN"},
            "Mikel Brown Jr.",
        ),
        (
            "Trey Murphy scores 30 against the Lakers",
            {"Trey Murphy III": "NOP"},
            "Trey Murphy III",
        ),
        (
            "Jaren Jackson (knee) is out",
            {"Jaren Jackson Jr.": "MEM", "GG Jackson II": "MEM"},
            "Jaren Jackson Jr.",
        ),
        (
            "Mikel Brown was very good",
            {"Mikel Brown Jr.": "BKN", "Jaylen Brown": "BOS"},
            "Mikel Brown Jr.",
        ),
    ],
)
def test_his_full_name_without_its_suffix_names_him_whatever_team_or_namesake(
    text, players, player
):
    [lp] = link_posts([post(text)], players)
    assert lp.players == (player,)


@pytest.mark.parametrize(
    ("text", "players", "linked"),
    [
        (
            "Mavericks: Thompson, P.J. Washington and Davis start",
            {"Johnny Davis": "WAS", "Anthony Davis": "DAL", "P.J. Washington": "DAL"},
            ("Anthony Davis", "P.J. Washington"),
        ),
        (
            "Orlando Robinson and Carter start tonight",
            {"Orlando Robinson": "CHI", "Wendell Carter Jr.": "ORL", "Jevon Carter": "CHI"},
            ("Orlando Robinson",),
        ),
    ],
)
def test_a_team_word_inside_a_listed_players_name_names_no_team(text, players, linked):
    [lp] = link_posts([post(text)], players)
    assert lp.players == linked


def linked_players(text: str, players: dict[str, str]) -> tuple[str, ...]:
    return tuple(name for lp in link_posts([post(text)], players) for name in lp.players)


WASHINGTONS = {
    "P.J. Washington": "DAL",
    "Tre Johnson": "WAS",
    "Morez Johnson Jr.": "DAL",
    "Anthony Davis": "DAL",
    "Johnny Davis": "WAS",
}
BOSTONS = {"Brandon Boston Jr.": "LAL", "Jaylen Brown": "BOS", "Mikel Brown Jr.": "BKN"}


@pytest.mark.parametrize(
    ("text", "players", "linked"),
    [
        ("Washington: Johnson (ankle) is out tonight", WASHINGTONS, ()),
        ("Johnson is out for Washington", WASHINGTONS, ()),
        ("Mavericks at Washington: Davis (knee) is out", WASHINGTONS, ()),
        ("Washington (ankle) is out tonight", {"P.J. Washington": "DAL"}, ()),
        ("Mavs: Washington (ankle) is out tonight", {"P.J. Washington": "DAL"}, ()),
        (
            "Lineup alert: Mavericks will start Irving, Thompson, Flagg, Washington, Davis",
            {"Johnny Davis": "WAS", "P.J. Washington": "DAL"},
            (),
        ),
        ("Washington, Gafford and Lively will start; Davis rests", WASHINGTONS, ()),
        ("Boston: Brown (ankle) is out", BOSTONS, ()),
        ("Boston (ankle) is out tonight", BOSTONS, ()),
        ("Boston sits tonight per Coach B", BOSTONS, ()),
        ("Mavs: Washington sits tonight per Coach P", {"P.J. Washington": "DAL"}, ()),
        # His initial is a capital letter, both to name him and to mask the team word.
        ("Mavs: p Washington and Johnson are out", WASHINGTONS, ()),
        ("Dallas-Washington: Davis (knee) is out", {"P.J. Washington": "DAL"}, ()),
        ("Mavs' Washington (ankle) is out", {"P.J. Washington": "DAL"}, ()),
    ],
)
def test_a_surname_that_is_a_team_name_alone_names_neither_him_nor_the_team(text, players, linked):
    assert linked_players(text, players) == linked


@pytest.mark.parametrize(
    ("text", "players", "linked"),
    [
        ("Washington Wizards: Johnson (ankle) is out", WASHINGTONS, ("Tre Johnson",)),
        ("P. Washington (ankle) is out tonight", WASHINGTONS, ("P.J. Washington",)),
        ("P.J. Washington (ankle) is out tonight", WASHINGTONS, ("P.J. Washington",)),
        ("B. Boston (ankle) is out tonight", BOSTONS, ("Brandon Boston Jr.",)),
        ("Brandon Boston (ankle) is out tonight", BOSTONS, ("Brandon Boston Jr.",)),
    ],
)
def test_a_surname_that_is_a_team_name_names_him_after_his_first_name_or_initial(
    text, players, linked
):
    assert linked_players(text, players) == linked


@pytest.mark.parametrize(
    "text",
    [
        "Mavericks at Washington: Johnson (ankle) is out",
        "Dallas at Washington: Johnson (ankle) is out",
        "Mavs at Washington: Johnson (ankle) is out",
        "Mavericks-Washington preview: Johnson (ankle) is out",
        "Dallas-Washington: Johnson (ankle) is out",
        "Johnson (ankle) is out for Washington tonight against the Mavericks",
    ],
)
def test_a_lone_team_word_surname_may_name_its_team_so_namesakes_on_both_teams_link_nobody(text):
    assert linked_players(text, WASHINGTONS) == ()


@pytest.mark.parametrize(
    ("text", "players", "linked"),
    [
        (
            "Mavericks at Washington: Davis (knee) is out",
            {"P.J. Washington": "DAL", "Anthony Davis": "DAL", "Jalen Davis": "LAL"},
            ("Anthony Davis",),
        ),
        (
            "Washington: Johnson (ankle) is out",
            {"P.J. Washington": "DAL", "Tre Johnson": "WAS"},
            ("Tre Johnson",),
        ),
        (
            "Mavs: P. Washington and Johnson are out",
            WASHINGTONS,
            ("P.J. Washington", "Morez Johnson Jr."),
        ),
    ],
)
def test_a_lone_team_word_surname_blocks_no_surname_without_a_namesake_on_its_team(
    text, players, linked
):
    assert linked_players(text, players) == linked


# P.J. Washington out lists his backup Morez Johnson Jr. (DAL), and no Wizards Johnson.
DAL_ONLY = {"P.J. Washington": "DAL", "Morez Johnson Jr.": "DAL"}


@pytest.mark.parametrize(
    ("text", "players"),
    [
        ("Washington: Johnson (ankle) is out tonight", DAL_ONLY),
        ("Johnson is out for Washington", DAL_ONLY),
        ("Johnson (ankle) won't play for Washington tonight", DAL_ONLY),
        ("Boston: Brown (ankle) is out", {"Brandon Boston Jr.": "LAL", "Mikel Brown Jr.": "BKN"}),
        # The accepted cost: a Dallas post that names P.J. Washington only by "Washington"
        # reads as a Wizards one, so its Johnson links nobody.
        ("Washington (ankle) is out tonight, Johnson starts", DAL_ONLY),
    ],
)
def test_a_lone_team_word_surname_as_the_only_team_links_no_lone_holder_off_that_team(
    text, players
):
    assert linked_players(text, players) == ()


@pytest.mark.parametrize(
    ("text", "players", "linked"),
    [
        (
            "P.J. Washington (ankle) is out tonight. Johnson should start with Washington sidelined",
            DAL_ONLY,
            ("P.J. Washington", "Morez Johnson Jr."),
        ),
        (
            "P.J. Washington (ankle) is out tonight; Johnson starts in Washington's place",
            DAL_ONLY,
            ("P.J. Washington", "Morez Johnson Jr."),
        ),
        (
            "P.J. Washington (ankle) is out. Washington will miss two weeks; Davis starts",
            {"P.J. Washington": "DAL", "Anthony Davis": "DAL"},
            ("P.J. Washington", "Anthony Davis"),
        ),
        (
            "P. Washington is out and Johnson starts with Washington sidelined",
            DAL_ONLY,
            ("P.J. Washington", "Morez Johnson Jr."),
        ),
        (
            "Brandon Boston Jr. (ankle) is out. Brown starts with Boston sidelined",
            {"Brandon Boston Jr.": "LAL", "Mikel Brown Jr.": "BKN"},
            ("Brandon Boston Jr.", "Mikel Brown Jr."),
        ),
    ],
)
def test_a_lone_team_word_surname_after_his_full_name_is_him_not_the_team(text, players, linked):
    assert linked_players(text, players) == linked


@pytest.mark.parametrize(
    "text",
    [
        "Washington: Johnson (ankle) is out. P.J. Washington plays",
        "Johnson is out for Washington and P.J. Washington plays",
    ],
)
def test_a_lone_team_word_surname_before_his_full_name_may_still_name_the_team(text):
    assert linked_players(text, DAL_ONLY) == ("P.J. Washington",)


@pytest.mark.parametrize(
    ("text", "linked"),
    [
        (
            "P.J. Washington is out. Mavericks at Washington: Johnson (ankle) is out",
            ("P.J. Washington",),
        ),
        (
            "P.J. Washington (ankle) is out. Dallas at Washington: Johnson (ankle) is out",
            ("P.J. Washington",),
        ),
        ("Mavs: P.J. Washington is out. Washington: Johnson (ankle) is out", ("P.J. Washington",)),
        (
            "Mavs: P.J. Washington is out. Davis starts with Washington sidelined",
            ("P.J. Washington",),
        ),
    ],
)
def test_a_lone_team_word_surname_after_his_full_name_stays_ambiguous_when_the_post_names_a_team(
    text, linked
):
    assert linked_players(text, WASHINGTONS) == linked


@pytest.mark.parametrize(
    "text",
    [
        *(
            f"P.J. Washington (ankle) is out {word} Washington tonight. Johnson starts"
            for word in (
                "against",
                "vs",
                "at",
                "for",
                "to",
                "from",
                "over",
                "beat",
                "beats",
                "beating",
                "host",
                "hosts",
                "hosting",
                "visit",
                "visits",
            )
        ),
        "P.J. Washington scored 20 against Washington. Johnson starts",
        "P.J. Washington (ankle) is out vs. Washington tonight; Johnson starts",
        "P.J. Washington (ankle) is out v. Washington tonight; Johnson starts",
        "P.J. Washington (ankle) is out @ Washington tonight; Johnson starts",
        "P.J. Washington is questionable. Washington: Johnson (ankle) is out",
        "P.J. Washington is questionable. Tonight in Washington: Johnson (ankle) is out",
        "P.J. Washington plays tonight. Johnson (ankle) won't play for Washington",
        "P.J. Washington is out. Johnson is out for Washington",
    ],
)
def test_a_lone_team_word_surname_after_his_full_name_names_the_team_where_a_team_stands(text):
    assert linked_players(text, DAL_ONLY) == ("P.J. Washington",)


@pytest.mark.parametrize(
    "text",
    [
        # Neither a game word nor a label: the word before is not his team's context.
        "P.J. Washington (ankle) is out. Johnson starts with Washington sidelined",
        # A dot after a word that is not a game word.
        "P.J. Washington (ankle) is out. Washington will miss two weeks; Johnson starts",
        # His own name before a colon is him, not a label.
        "P.J. Washington: out tonight. Johnson starts with Washington sidelined",
        # A game word ends a question, not an abbreviation's dot ("vs.").
        "P.J. Washington (ankle) is out. Who does Johnson start for? Washington sits",
        # A separator after his surname that is not a colon.
        "P.J. Washington (ankle) is out. Johnson replaces Washington, who sits two weeks",
        # A colon after the phrase, not right after his surname.
        "P.J. Washington is out. Johnson starts with Washington sidelined: big night",
    ],
)
def test_a_lone_team_word_surname_after_his_full_name_away_from_a_team_context_is_him(text):
    assert linked_players(text, DAL_ONLY) == ("P.J. Washington", "Morez Johnson Jr.")


def test_a_lone_holder_still_links_when_the_post_may_name_no_team():
    assert linked_players("Johnson (ankle) is out tonight", DAL_ONLY) == ("Morez Johnson Jr.",)


def test_a_surname_with_a_team_word_inside_still_masks_it_against_namesakes():
    players = {"Alan Hart-Phoenix": "MIA", "Jalen Williams": "OKC", "Mark Williams": "PHX"}
    text = "Thunder: Hart-Phoenix and Williams start"
    assert linked_players(text, players) == ("Jalen Williams",)


BLACKS = {"Anthony Black": "ORL", "Leaky Black": "CHA"}


def test_a_team_word_outside_every_listed_name_names_the_team_beside_a_masked_one():
    players = {"Orlando Robinson": "SAC", **BLACKS}
    text = "Orlando Robinson scores 20 vs Orlando; Black is out"
    assert linked_players(text, players) == ("Orlando Robinson", "Anthony Black")


def test_a_listed_name_without_its_suffix_still_masks_its_team_word():
    players = {"Orlando Robinson Jr.": "SAC", **BLACKS}
    text = "Orlando Robinson scores 20; Black is out"
    assert linked_players(text, players) == ("Orlando Robinson Jr.",)


@pytest.mark.parametrize(
    ("text", "player"),
    [
        ("Kyle Denver Brown and Williams start", "Kyle Denver Brown"),
        ("Alan Hart-Phoenix and Williams start", "Alan Hart-Phoenix"),
        ("Hart-Phoenix and Williams start", "Alan Hart-Phoenix"),
    ],
)
def test_a_team_word_anywhere_in_a_listed_name_names_no_team(text, player):
    players = {"Kyle Denver Brown": "MIA", "Alan Hart-Phoenix": "MIA", "Jalen Williams": "OKC"}
    [lp] = link_posts([post(text)], players)
    assert lp.players == (player, "Jalen Williams")


def test_a_name_that_is_only_a_suffix_names_nobody_in_another_post():
    assert link_posts([post("Hill starts tonight")], ["Jr."]) == ()


# --- who gains from two seasons, the owner's hints, and rostered_out (#93) --------------------


def carter_tonight():
    """Orlando's two constructed seasons (``helpers.orlando_seasons``), Carter back to start
    game 10 this season and out again tonight, game 11."""
    this, last = orlando_seasons()
    back = nba_game(
        "26",
        10,
        replace(nba_line(WCJ, 30), starter=True),
        nba_line(BITADZE, 12),
        nba_line(VUCEVIC, 24),
        nba_line(FRANZ, 34),
    )
    tonight = nba_game(
        "26",
        11,
        nba_line(WCJ, 0, out=True),
        nba_line(BITADZE, 30),
        nba_line(VUCEVIC, 30),
        nba_line(FRANZ, 34),
    )
    return [*this, back], last, tonight


def test_a_starter_out_learns_who_gains_from_both_seasons():
    this, last, tonight = carter_tonight()
    (carter,) = of(events.detect([tonight], this, positions={}, previous=last), "starter_out")
    gains = {g.name: g for g in carter.gains.gains}
    # Bitadze: +16 over 4 games missed (vs 7 played) this season, +12 over 3 (vs 7) last
    # season at half weight: (16 x 4 + 12 x 3 x 0.5) / (4 + 1.5).
    bitadze = gains["Goga Bitadze"]
    assert (bitadze.games_without, bitadze.games_with) == (4, 7)
    assert (bitadze.past_without, bitadze.past_with) == (3, 7)
    assert bitadze.minutes == pytest.approx((16 * 4 + 12 * 1.5) / 5.5)
    assert "Moritz Wagner" not in gains  # gone since: only teammates now count
    assert carter.gains.note.endswith("last season, at half weight")
    assert carter.beneficiaries[0] == "Goga Bitadze"


def test_without_last_season_a_starter_out_learns_from_this_season_alone():
    this, _, tonight = carter_tonight()
    (carter,) = of(events.detect([tonight], this, positions={}), "starter_out")
    assert all(g.past_without == g.past_with == 0 for g in carter.gains.gains)
    assert carter.gains.note == "learned from 4 games without Wendell Carter Jr. (vs 7 with)"


def test_last_seasons_split_reads_only_the_games_before_tonight():
    this, last, tonight = carter_tonight()
    later = nba_game("26", 12, nba_line(WCJ, 0, out=True), nba_line(BITADZE, 40))
    found = events.detect([tonight], [*this, later], positions={}, previous=last)
    assert found == events.detect([tonight], this, positions={}, previous=last)


def hint(out: str, gains: str, team: str | None = "CHI", id: int = 1) -> Hint:
    return Hint(id, out, gains, team=team)


def test_the_owners_hints_join_a_starter_outs_backups_and_are_marked():
    this, last, tonight = carter_tonight()
    found = events.detect([tonight], this, positions={}, previous=last)
    hints = [
        hint("Wendell Carter Jr.", "Jonathan Isaac", "ORL"),
        hint("wendell carter jr", "Goga Bitadze", None, 2),  # learned already: once
        hint("Wendell Carter Jr.", "Someone Else", "CHI", 3),  # another team's Carter
        hint("Franz Wagner", "Nobody", "ORL", 4),
    ]
    (carter,) = of(with_hints(found, hints), "starter_out")
    (before,) = of(found, "starter_out")
    assert carter.beneficiaries == (*before.beneficiaries, "Jonathan Isaac")
    assert carter.hinted == ("Jonathan Isaac", "Goga Bitadze")
    assert with_hints(found, []) == found
    others = [e for e in found if e.kind != "starter_out"]
    assert [e for e in with_hints(found, hints) if e.kind != "starter_out"] == others
    # Only an absence has backups: a breakout's player stands to gain himself.
    franz = Event("breakout", "Franz Wagner", FRANZ, "ORL", "g", "30 pts", ("Franz Wagner",))
    assert with_hints([franz], hints) == (franz,)


ROTO_TEAM = FIXTURES / "yahoo" / "roto" / "live" / "team_50004.html"
FDATE = date(2026, 11, 28)
POWELL = 1626181


def team_page() -> TeamPage:
    """A recorded roto team page: Norman Powell (CHI), Donte DiVincenzo (MIN) and, in IL,
    CJ McCollum (ATL) show O; Jalen Smith (CHI) Q."""
    return parse_team_page(ROTO_TEAM.read_text(), "50004", "4", FDATE, ZoneInfo("Europe/Warsaw"))


def gain(name: str, minutes: float, pid: int = 0, shrunk: float = 1.0) -> Gain:
    return Gain(
        pid,
        name,
        6,
        12,
        "medium",
        minutes,
        0.01,
        5.0,
        2.0,
        1.0,
        0.5,
        0.2,
        1.0,
        0.5,
        0.02,
        None,
        value=shrunk * 11 / 6,
        shrunk=shrunk,
    )


def regular(
    player: str, team: str, *gains: Gain, pid: int = POWELL, backups: tuple[Backup, ...] = ()
) -> WhoGains:
    found = Beneficiaries(
        (player,), "learned", gains, f"learned from 6 games without {player}", backups
    )
    return WhoGains(pid, player, team, found, 6, 12, 0, 0, "medium", "SG")


JEVON = Backup(6, "Jevon Carter", "PG", 14.0, 0, 0)
NO_START = Backup(7, "Emanuel Miller", None, 9.0, 0, 0)
MAP = (
    regular(
        "Norman Powell",
        "CHI",
        gain("Coby White", 8.0, 1, 2.0),
        gain("Ayo Dosunmu", 5.0, 2, 1.5),
        gain("Kevin Huerter", 1.0, 3, 0.8),
        # The map lists by value: a gain of fewer minutes and a value above 0 is one.
        gain("Zach Collins", -2.0, 4, 0.3),
        backups=(JEVON,),
    ),
    regular("Jalen Smith", "CHI", gain("Coby White", 3.0, 1), pid=5),  # only Q
)


def test_a_regular_shown_out_on_the_roto_roster_raises_one_rostered_out_a_night():
    hints = [hint("Norman Powell", "Patrick Williams"), hint("Norman Powell", "Jalen Smith", "LAC")]
    (powell,) = rostered_out(team_page(), MAP, hints, FDATE)
    assert (powell.kind, powell.player, powell.team) == ("rostered_out", "Norman Powell", "CHI")
    assert powell.key == f"rostered_out:{POWELL}:2026-11-28"
    assert powell.reason == "out by Yahoo's status (O) on the owner's own roster"
    # The map's entry as it stands: its learned gains by value, its position backup, then the
    # owner's hint.
    assert powell.beneficiaries == (
        "Coby White",
        "Ayo Dosunmu",
        "Kevin Huerter",
        "Zach Collins",
        "Jevon Carter",
        "Patrick Williams",
    )
    assert powell.hinted == ("Patrick Williams",)
    assert powell.gains == MAP[0].found
    # Read again later the same night: the same event, decided once; the next night, a new one.
    assert rostered_out(team_page(), MAP, hints, FDATE) == (powell,)
    (tomorrow,) = rostered_out(team_page(), MAP, hints, FDATE + timedelta(days=1))
    assert tomorrow.key != powell.key


def test_a_player_out_who_is_no_regular_or_on_another_team_in_the_map_raises_nothing():
    # DiVincenzo and McCollum, out, have no entry; Powell's is for another team.
    assert rostered_out(team_page(), [], [], FDATE) == ()
    elsewhere = replace(MAP[0], team="LAC")
    assert rostered_out(team_page(), [elsewhere], [hint("Norman Powell", "X", None)], FDATE) == ()


def test_a_player_out_and_inactive_in_tonights_box_score_raises_one_event_not_two():
    out_tonight = Event("starter_out", "Norman Powell", POWELL, "CHI", "g1", "out tonight", ())
    assert rostered_out(team_page(), MAP, [], FDATE, [out_tonight]) == ()
    breakout = replace(out_tonight, kind="breakout")
    assert len(rostered_out(team_page(), MAP, [], FDATE, [breakout])) == 1


@pytest.mark.parametrize(
    ("status", "raised"), [("O", 1), ("INJ", 1), ("NA", 1), ("GTD", 0), (None, 0)]
)
def test_only_yahoos_out_statuses_raise_a_rostered_out(status, raised):
    row = replace(make_row("p1", ["SF"], status=status), name="Norman Powell", nba_team="chi")
    page = make_page([row], {"SF": 1})
    assert len(rostered_out(page, MAP, [], FDATE)) == raised


def test_a_regular_with_no_sample_raises_one_with_his_position_backups_and_hints():
    found = Beneficiaries(("Norman Powell",), "position", (), "0 missed", (JEVON,))
    (powell,) = rostered_out(
        team_page(),
        [replace(MAP[0], found=found)],
        [hint("Norman Powell", "Coby White")],
        FDATE,
    )
    assert powell.gains == found
    assert powell.beneficiaries == ("Jevon Carter", "Coby White")
    assert powell.hinted == ("Coby White",)
    bare = replace(MAP[0], found=Beneficiaries(("Norman Powell",), "position", (), "0 missed"))
    (powell,) = rostered_out(team_page(), [bare], [], FDATE)
    assert (powell.gains.note, powell.beneficiaries) == ("0 missed", ())


def test_one_absence_has_one_night_key_and_every_other_event_keeps_its_own():
    assert night_key("rostered_out:1626167:2026-11-28") == "absence:1626167"
    assert night_key("starter_out:1626167:0022600300") == "absence:1626167"
    assert night_key("starter_out:1641705:0022600300") == "absence:1641705"
    for key in ("breakout:1626167:0022600300", "breakout:1641705:0022600300", "trending:6047:"):
        assert night_key(key) == key


def test_rostered_outs_backups_come_in_the_maps_line_order():
    # Every learned gain of low confidence: the map puts the backups at his position first,
    # and one of no known position stays last.
    low = tuple(replace(g, confidence="low") for g in MAP[0].found.gains[:2])
    found = replace(MAP[0].found, gains=low, backups=(JEVON, NO_START), backups_first=True)
    (powell,) = rostered_out(team_page(), [replace(MAP[0], found=found)], [], FDATE)
    assert powell.beneficiaries == ("Jevon Carter", "Coby White", "Ayo Dosunmu", "Emanuel Miller")
    assert powell.beneficiaries == tuple(x.name for x in found.ordered())
    assert [line.split(" (")[0] for line in found.lines()] == list(powell.beneficiaries)
