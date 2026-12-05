"""Who gains when a player is out, on Orlando's recorded 2026-27 box scores and on
constructed seasons.

What the recorded games show (19 finals, 21 Oct to 29 Nov): Jalen Suggs played the first 3
and the last 8 and missed 8 in between, absent from those box scores; Paolo Banchero played
the first 2 and missed the rest; Wendell Carter Jr. played all 19. The pinned numbers below
come from a separate recomputation from NBA.com's full box scores, not from this code.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lineups_agent.engine.impact import (
    MAP_BACKUPS,
    MAP_TOP,
    ImpactSettings,
    Spreads,
    beneficiaries,
    current_rosters,
    fantasy_value,
    league_spreads,
    listed,
    shrink,
    standing_map,
    start_positions,
    unavailable,
)
from lineups_agent.models import Backup, Beneficiaries, Gain, NbaBoxScore, NbaGame, NbaPlayerLine
from lineups_agent.signals.nba_live import parse_boxscore

ORL = tuple(
    parse_boxscore(b)
    for b in json.loads(
        (Path(__file__).parent / "fixtures" / "nba" / "boxscores_orl_2026-27.json").read_text()
    )
)
SUGGS, BANCHERO, CARTER = 1630591, 1631094, 1628976


def by_name(result: Beneficiaries) -> dict[str, Gain]:
    return {g.name: g for g in result.gains}


# --- acceptance: one team's splits match a hand recomputation -----------------------------


def test_suggs_splits_match_the_hand_recomputation():
    result = beneficiaries(ORL, "ORL", {SUGGS: "Jalen Suggs"})
    assert (result.basis, result.out) == ("learned", ("Jalen Suggs",))
    assert result.note == "learned from 8 games without Jalen Suggs (vs 11 with)"
    assert [g.name for g in result.gains] == [
        "Jase Richardson",
        "Jamal Cain",
        "Alex Morales",
        "Tristan da Silva",
        "Franz Wagner",
        "Desmond Bane",
        "Anthony Black",
        "Wendell Carter Jr.",
        "Colin Castleton",
        "Nikola Vučević",
        "Jevon Carter",
        "Goga Bitadze",
    ]
    g = by_name(result)
    jase = g["Jase Richardson"]
    assert (jase.games_without, jase.games_with, jase.confidence) == (8, 11, "medium")
    assert (
        jase.minutes,
        jase.points,
        jase.rebounds,
        jase.assists,
        jase.steals,
        jase.blocks,
        jase.threes,
        jase.turnovers,
        jase.usage,
        jase.fg_pct,
        jase.ft_pct,
    ) == pytest.approx(
        (20.7298, 5.4641, 1.7870, 2.2604, 0.8484, 0.5948, 0.4782, 0.6594, 0.0252, -0.0244, 0.5),
        abs=1e-4,
    )
    # On 12 Nov, one of Suggs's absences, Cain and da Silva did not dress (DND_INJURY):
    # that game is out of their samples, not a 0-minute game.
    cain, silva = g["Jamal Cain"], g["Tristan da Silva"]
    assert (cain.games_without, silva.games_without) == (7, 6)
    assert (cain.minutes, cain.points) == pytest.approx((17.1644, 8.6166), abs=1e-4)
    assert (silva.minutes, silva.points, silva.threes) == pytest.approx(
        (3.5427, 2.8100, 0.3286), abs=1e-4
    )
    black = g["Anthony Black"]  # missed games himself: only those he was there for count
    assert (black.games_without, black.games_with) == (7, 8)
    assert (black.minutes, black.points, black.fg_pct) == pytest.approx(
        (1.9942, 6.9470, 0.0681), abs=1e-4
    )
    morales = g["Alex Morales"]  # no free throw in the games with Suggs
    assert morales.ft_pct is None
    assert morales.fg_pct == pytest.approx(0.5, abs=1e-4)
    assert g["Goga Bitadze"].minutes == pytest.approx(-9.0208, abs=1e-4)
    assert g["Colin Castleton"].confidence == "low"  # 4 games with


def test_a_player_who_has_missed_no_games_falls_back_to_position_and_says_so():
    result = beneficiaries(ORL, "ORL", {CARTER: "Wendell Carter Jr."})
    assert result == Beneficiaries(
        out=("Wendell Carter Jr.",),
        basis="position",
        gains=(),
        note="Wendell Carter Jr.: 0 games missed, 19 played (needs 3 of each)",
    )


def test_a_player_out_nearly_all_season_is_the_baseline_not_a_split():
    result = beneficiaries(ORL, "ORL", {BANCHERO: "Paolo Banchero", SUGGS: "Jalen Suggs"})
    assert (result.basis, result.out) == ("learned", ("Jalen Suggs",))
    assert result.note == (
        "learned from 8 games without Jalen Suggs (vs 11 with); not counted: "
        "Paolo Banchero: 17 games missed, 2 played (needs 3 of each)"
    )
    assert result.gains == beneficiaries(ORL, "ORL", {SUGGS: "Jalen Suggs"}).gains


def test_the_recorded_lines_read_for_claude():
    first = beneficiaries(ORL, "ORL", {SUGGS: "Jalen Suggs"}).lines()[0]
    assert first == (
        "Jase Richardson: +20.7 min, +5.5 pts, +1.8 reb, +2.3 ast, +0.5 3pm, +0.8 stl, "
        "+0.6 blk, +0.7 to, -2.4 fg%, +50.0 ft%, +0.03 usage/min per game over 8 games "
        "without Jalen Suggs (vs 11 with), medium confidence"
    )


# --- constructed seasons ---------------------------------------------------------------------

DAY0 = datetime(2026, 10, 21, 23, 0, tzinfo=UTC)
STAR, BACKUP, WING, OTHER = 1, 2, 3, 4
STARTER, BENCH, CENTER, ROOKIE, BIG = 7, 8, 9, 10, 11
NAMES = {
    STAR: "Star",
    BACKUP: "Backup",
    WING: "Wing",
    OTHER: "Other",
    5: "Newcomer",
    6: "Gone",
    STARTER: "Starter",
    BENCH: "Bench",
    CENTER: "Center",
    ROOKIE: "Rookie",
    BIG: "Big",
}


def line(
    pid: int, minutes: float = 0.0, *, status: str = "ACTIVE", reason: str | None = None, **stats
) -> NbaPlayerLine:
    fields = {
        "points": 0,
        "rebounds": 0,
        "assists": 0,
        "steals": 0,
        "blocks": 0,
        "threes": 0,
        "turnovers": 0,
        "fgm": 0,
        "fga": 0,
        "ftm": 0,
        "fta": 0,
        **stats,
    }
    return NbaPlayerLine(
        person_id=pid,
        name=NAMES[pid],
        team="AAA",
        starter=False,
        position=None,
        status=status,
        not_playing_reason=reason or ("INACTIVE_INJURY" if status == "INACTIVE" else None),
        not_playing_description=None,
        on_court=False,
        played=minutes > 0,
        minutes=minutes,
        fouls=0,
        technicals=0,
        **fields,
    )


def game(day: int, *rows: NbaPlayerLine, status: int = 3, team: str = "AAA") -> NbaBoxScore:
    g = NbaGame(
        game_id=f"00226{day:05d}",
        status=status,
        status_text="Final",
        period=4,
        clock="",
        tip=DAY0 + timedelta(days=day),
        home=team,
        away="ZZZ",
    )
    return NbaBoxScore(game=g, players=rows)


def star(day: int, out: bool) -> NbaPlayerLine:
    return line(STAR, status="INACTIVE") if out else line(STAR, 32, points=20)


def season(missed: range, games: int = 8, *extra) -> list[NbaBoxScore]:
    """Star misses the days in ``missed``; Backup plays 25 then, 10 otherwise. Each of
    ``extra`` gives a row for a day, or None."""
    return [
        game(
            d,
            star(d, d in missed),
            line(BACKUP, 25 if d in missed else 10, points=12 if d in missed else 4),
            line(WING, 30, points=10),
            *(row for e in extra if (row := e(d)) is not None),
        )
        for d in range(games)
    ]


FLAT = ImpactSettings(half_life_days=1e9)  # every game weighs the same


def test_the_backup_gains_the_minutes_the_star_leaves():
    result = beneficiaries(season(range(5, 8)), "AAA", {STAR: "Star"}, settings=FLAT)
    gains = by_name(result)
    assert result.basis == "learned"
    assert (gains["Backup"].minutes, gains["Backup"].points) == pytest.approx((15.0, 8.0))
    assert gains["Wing"].minutes == pytest.approx(0.0)
    assert [g.name for g in result.gains] == ["Backup", "Wing"]


def test_recent_games_weigh_more():
    games = season(range(5, 8))
    games[0] = game(0, star(0, False), line(BACKUP, 0), line(WING, 30))  # a DNP, long ago
    flat = by_name(beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT))["Backup"]
    weighted = by_name(beneficiaries(games, "AAA", {STAR: "Star"}))["Backup"]
    assert flat.minutes == pytest.approx(25 - 40 / 5)  # the DNP counts as 0 minutes
    # 21-day half-life over days 0-4: the DNP on day 0 weighs least, so "with" is higher.
    weights = [0.5 ** ((7 - d) / 21) for d in range(5)]
    with_ = sum(w * m for w, m in zip(weights, [0, 10, 10, 10, 10], strict=True)) / sum(weights)
    assert weighted.minutes == pytest.approx(25 - with_)


def test_a_dnp_is_not_a_missed_game():
    games = season(range(5, 8))
    for d in range(5, 8):  # Star active but did not play: no "without" games
        games[d] = game(d, line(STAR, 0), line(BACKUP, 25), line(WING, 30))
    result = beneficiaries(games, "AAA", {STAR: "Star"})
    assert result.basis == "position"
    assert result.note == "Star: 0 games missed, 5 played (needs 3 of each)"


def test_absent_from_the_box_score_while_on_the_team_is_missed():
    games = season(range(5, 8))
    games[2] = game(2, line(BACKUP, 25, points=12), line(WING, 30, points=10))  # no Star row
    result = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT)
    assert (result.gains[0].name, result.gains[0].games_without) == ("Backup", 4)
    assert result.note == "learned from 4 games without Star (vs 4 with)"


def test_a_teammate_traded_in_after_the_absences_has_no_split():
    def newcomer(d: int) -> NbaPlayerLine | None:
        return line(5, 28, points=15) if d >= 4 else None

    games = [
        game(d, star(d, d < 3), line(BACKUP, 25 if d < 3 else 10), line(WING, 30)) for d in range(8)
    ]
    games = [
        NbaBoxScore(b.game, b.players + ((newcomer(d),) if newcomer(d) else ()))
        for d, b in enumerate(games)
    ]
    result = beneficiaries(games, "AAA", {STAR: "Star"})
    assert result.basis == "learned"
    assert "Newcomer" not in by_name(result)
    assert [g.name for g in result.gains] == ["Backup", "Wing"]


def test_a_teammate_no_longer_on_the_team_is_not_ranked():
    def gone(d: int) -> NbaPlayerLine | None:
        return line(6, 30, points=20) if d < 7 else None

    games = [
        NbaBoxScore(b.game, b.players + ((gone(d),) if gone(d) else ()))
        for d, b in enumerate(season(range(0, 4)))
    ]
    assert "Gone" not in by_name(beneficiaries(games, "AAA", {STAR: "Star"}))


def test_a_player_out_who_is_not_a_regular_or_never_played_falls_back():
    games = season(range(5, 8))
    bench = beneficiaries(games, "AAA", {BACKUP: "Backup"})
    assert (bench.basis, bench.note) == ("position", "Backup is not a regular (15.6 min per game)")
    stranger = beneficiaries(games, "AAA", {99: "Stranger"})
    assert stranger.note == "Stranger has not played for AAA this season"
    assert stranger.out == ("Stranger",)


def test_no_teammate_with_games_on_both_sides_is_position():
    games = [game(d, star(d, d >= 4)) for d in range(8)]
    result = beneficiaries(games, "AAA", {STAR: "Star"})
    assert (result.basis, result.out) == ("position", ("Star",))
    assert result.note == "no teammate has 3 games on each side of Star"


def test_games_not_final_of_another_team_or_listed_twice_are_ignored():
    games = season(range(5, 8))
    noise = [games[6], game(20, star(20, True), status=2), game(21, star(21, True), team="BBB")]
    result = beneficiaries(games + noise, "AAA", {STAR: "Star"}, settings=FLAT)
    assert result.note == "learned from 3 games without Star (vs 5 with)"


def test_confidence_follows_the_smaller_sample():
    s = ImpactSettings(medium_games=4, high_games=5)
    assert (
        by_name(beneficiaries(season(range(5, 8)), "AAA", {STAR: "Star"}, settings=s))[
            "Backup"
        ].confidence
        == "low"
    )
    assert (
        by_name(beneficiaries(season(range(4, 8)), "AAA", {STAR: "Star"}, settings=s))[
            "Backup"
        ].confidence
        == "medium"
    )
    assert (
        by_name(beneficiaries(season(range(5, 10), 10), "AAA", {STAR: "Star"}, settings=s))[
            "Backup"
        ].confidence
        == "high"
    )


def test_usage_and_shooting_are_shares_and_none_without_attempts():
    games = [
        game(
            d,
            star(d, d >= 4),
            line(BACKUP, 20, fga=10, fgm=5, fta=0, turnovers=2)
            if d >= 4
            else line(BACKUP, 10, fga=4, fgm=1, fta=0),
            line(WING, 30),
        )
        for d in range(8)
    ]
    b = by_name(beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT))["Backup"]
    assert b.usage == pytest.approx(12 / 20 - 4 / 10)
    assert b.fg_pct == pytest.approx(0.5 - 0.25)
    assert b.ft_pct is None
    assert by_name(beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT))["Wing"].usage == 0


# --- two out at once --------------------------------------------------------------------------

SECOND = OTHER


def two_out(both: range, games: int = 12) -> list[NbaBoxScore]:
    """Star misses days 0-3, Other misses 4-7, and both miss the days in ``both``."""

    def rows(d: int) -> tuple[NbaPlayerLine, ...]:
        star_out = d < 4 or d in both
        other_out = 4 <= d < 8 or d in both
        minutes = 10 + 10 * star_out + 5 * other_out
        return (
            star(d, star_out),
            line(OTHER, status="INACTIVE") if other_out else line(OTHER, 30),
            line(BACKUP, minutes),
            line(WING, 30),
        )

    return [game(d, *rows(d)) for d in range(games)]


def test_two_out_together_use_the_games_both_missed_when_there_are_enough():
    result = beneficiaries(
        two_out(range(8, 11), 14), "AAA", {STAR: "Star", OTHER: "Other"}, settings=FLAT
    )
    assert (result.basis, result.out) == ("learned", ("Star", "Other"))
    assert result.note == "learned from 3 games without Star and Other (vs 3 with)"
    assert by_name(result)["Backup"].minutes == pytest.approx(15.0)


def test_two_out_with_too_few_games_together_are_summed_and_labelled():
    result = beneficiaries(
        two_out(range(8, 9)), "AAA", {STAR: "Star", OTHER: "Other"}, settings=FLAT
    )
    assert (result.basis, result.out) == ("summed", ("Star", "Other"))
    assert result.note == (
        "summed from each one's games, since Star and Other were out together in 1 "
        "and played together in 3"
    )
    backup = by_name(result)["Backup"]
    star_split = by_name(beneficiaries(two_out(range(8, 9)), "AAA", {STAR: "Star"}, settings=FLAT))
    other_split = by_name(
        beneficiaries(two_out(range(8, 9)), "AAA", {OTHER: "Other"}, settings=FLAT)
    )
    assert backup.minutes == pytest.approx(
        star_split["Backup"].minutes + other_split["Backup"].minutes
    )
    assert backup.games_without == min(
        star_split["Backup"].games_without, other_split["Backup"].games_without
    )
    assert "each one's added up" in result.lines()[0]
    # With spreads the summed gains are valued and ranked by it too.
    valued = beneficiaries(
        two_out(range(8, 9)),
        "AAA",
        {STAR: "Star", OTHER: "Other"},
        settings=FLAT,
        spreads=Spreads(points=2.0),
    )
    assert by_name(valued)["Backup"].value == pytest.approx(backup.points / 2)


def apart(star_out: set[int], other_out: set[int], backup, days: int = 12) -> list[NbaBoxScore]:
    """Star and Other out on the given days; ``backup(d)`` is Backup's row or None."""
    return [
        game(
            d,
            star(d, d in star_out),
            line(OTHER, status="INACTIVE") if d in other_out else line(OTHER, 30),
            *((row,) if (row := backup(d)) is not None else ()),
            line(WING, 30),
        )
        for d in range(days)
    ]


def test_summed_samples_are_the_smaller_of_the_parts():
    # Star misses 4 games, Other 6, never together; Star played 8, Other 6.
    games = apart({0, 1, 2, 9}, {3, 4, 5, 6, 7, 8}, lambda d: line(BACKUP, 20))
    result = beneficiaries(games, "AAA", {STAR: "Star", OTHER: "Other"})
    assert result.basis == "summed"
    backup = by_name(result)["Backup"]
    assert (backup.games_without, backup.games_with) == (4, 6)


def test_summed_shares_are_none_when_any_part_has_none():
    # Free throws only on days 4-7 and 9-11: none in the games Star missed (0-3).
    def backup(d: int) -> NbaPlayerLine:
        shoots = 4 <= d < 8 or d >= 9
        return line(BACKUP, 20, fta=2 if shoots else 0, ftm=1 if shoots else 0)

    games = apart({0, 1, 2, 3, 8}, {4, 5, 6, 7, 8}, backup)
    result = beneficiaries(games, "AAA", {STAR: "Star", OTHER: "Other"})
    assert result.basis == "summed"
    assert by_name(beneficiaries(games, "AAA", {OTHER: "Other"}))["Backup"].ft_pct is not None
    assert by_name(result)["Backup"].ft_pct is None
    assert {g.fg_pct for g in result.gains} == {None}
    assert by_name(result)["Wing"].usage == 0.0  # 0 + 0: minutes but no shots


def test_summed_with_no_teammate_in_every_part_is_position():
    # Backup has a split of Star's games but too few of Other's (he missed 6 and 7).
    games = apart({0, 1, 2, 3}, {4, 5, 6, 7}, lambda d: None if d in (6, 7) else line(BACKUP, 20))
    games = [replace(b, players=b.players[:-1]) for b in games]  # no Wing either
    assert "Backup" in by_name(beneficiaries(games, "AAA", {STAR: "Star"}))
    result = beneficiaries(games, "AAA", {STAR: "Star", OTHER: "Other"})
    assert result.basis == "position"
    assert result.note == "no teammate has 3 games on each side of each of Star and Other"


def test_a_teammate_who_joined_during_the_absences_has_no_split():
    games = season(range(5, 8), 8, lambda d: line(5, 30) if d >= 5 else None)
    assert "Newcomer" not in by_name(beneficiaries(games, "AAA", {STAR: "Star"}))


def test_equal_minutes_rank_by_points():
    games = season(range(5, 8), 8, lambda d: line(OTHER, 25 if d >= 5 else 10, points=20))
    ranked = [g.name for g in beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT).gains]
    assert ranked[:2] == ["Backup", "Other"]  # both +15 min; Backup +8 pts, Other +0


@pytest.mark.parametrize(
    ("missed", "games", "confidence"), [(4, 9, "low"), (5, 10, "medium"), (10, 20, "high")]
)
def test_default_confidence(missed, games, confidence):
    result = beneficiaries(season(range(games - missed, games), games), "AAA", {STAR: "Star"})
    assert by_name(result)["Backup"].confidence == confidence


def test_one_missed_game_reads_as_one():
    result = beneficiaries(season(range(7, 8)), "AAA", {STAR: "Star"})
    assert result.note == "Star: 1 game missed, 7 played (needs 3 of each)"


def test_a_line_leaves_out_what_has_no_value():
    morales = next(
        line
        for line in beneficiaries(ORL, "ORL", {SUGGS: "Jalen Suggs"}).lines()
        if line.startswith("Alex Morales")
    )
    assert "ft%" not in morales and ", ," not in morales
    assert "+50.0 fg%, -0.12 usage/min per game" in morales


def test_others_out_who_are_not_regulars_are_neither_counted_nor_named():
    games = season(range(5, 8))
    result = beneficiaries(games, "AAA", {STAR: "Star", BACKUP: "Backup", 99: "Stranger"})
    assert (result.basis, result.out) == ("learned", ("Star",))
    assert result.note == "learned from 3 games without Star (vs 5 with)"
    assert "Backup" not in by_name(result)


# --- who could play: one rule for the out player, his teammates and tonight's events ----------

HELD_OUT = [
    "DND_INJURY",
    "DNP_INJURY",
    "DND_ILLNESS",
    "DNP_ILLNESS",
    "DNP_PERSONAL",
    "DND_PERSONAL",
]


@pytest.mark.parametrize("reason", HELD_OUT)
def test_a_teammate_held_out_with_a_reason_is_out_of_his_sample_not_a_zero(reason):
    games = season(range(4, 8))
    games[6] = replace(
        games[6],
        players=tuple(
            line(BACKUP, reason=reason) if p.person_id == BACKUP else p for p in games[6].players
        ),
    )
    backup = by_name(beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT))["Backup"]
    assert (backup.games_without, backup.minutes) == (3, pytest.approx(15.0))


@pytest.mark.parametrize("reason", [None, "DNP_COACH", "DNP_COACH_DECISION"])
def test_a_coachs_dnp_stays_a_zero_minute_game(reason):
    games = season(range(4, 8))
    games[6] = replace(
        games[6],
        players=tuple(
            line(BACKUP, reason=reason) if p.person_id == BACKUP else p for p in games[6].players
        ),
    )
    backup = by_name(beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT))["Backup"]
    assert (backup.games_without, backup.minutes) == (4, pytest.approx(75 / 4 - 10))


def test_an_out_player_who_did_not_dress_injured_missed_that_game():
    games = season(range(5, 8))
    games[4] = replace(
        games[4],
        players=tuple(
            line(STAR, reason="DND_INJURY") if p.person_id == STAR else p for p in games[4].players
        ),
    )
    result = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT)
    assert result.note == "learned from 4 games without Star (vs 4 with)"


@pytest.mark.parametrize(
    ("status", "played", "reason", "out"),
    [
        ("INACTIVE", False, None, True),
        ("INACTIVE", False, "INACTIVE_COACH", True),
        ("ACTIVE", False, "DND_INJURY", True),
        ("ACTIVE", False, "DNP_PERSONAL", True),
        ("ACTIVE", False, None, False),
        ("ACTIVE", False, "DNP_COACH", False),
        ("ACTIVE", True, "DND_INJURY", False),  # played, then left: not held out
    ],
)
def test_unavailable(status, played, reason, out):
    row = replace(line(STAR, status=status), played=played, not_playing_reason=reason)
    assert unavailable(row) is out


# --- two seasons: this season's games and last season's at half weight ------------------------


def last_season(boxes: list[NbaBoxScore]) -> list[NbaBoxScore]:
    """``boxes`` as last season's games: ids of season 25, tips a year earlier."""
    return [
        replace(
            b,
            game=replace(
                b.game, game_id="00225" + b.game.game_id[5:], tip=b.game.tip - timedelta(days=365)
            ),
        )
        for b in boxes
    ]


# The recorded Orlando games as two seasons. Suggs played games 0-2 and 11-18 and missed 3-10:
# last season gets 0, 1, 3-6 and 11-13 (4 missed, 5 played), this season 2, 7-10 and 14-18
# (4 missed, 6 played).
LAST_GAMES = (0, 1, 3, 4, 5, 6, 11, 12, 13)
THIS_GAMES = (2, 7, 8, 9, 10, 14, 15, 16, 17, 18)
ORL_THIS = [ORL[i] for i in THIS_GAMES]
ORL_LAST = last_season([ORL[i] for i in LAST_GAMES])
CAIN = "Jamal Cain"


def test_a_two_season_gain_matches_the_hand_recomputation_with_last_season_at_half_weight():
    """Recomputed apart from this code, from the raw NBA.com JSON: each season's weighted
    per-game deltas (21-day half-life from that season's latest game), combined by each
    season's smaller side times its weight. Cain was held out (DND) once this season, so his
    samples are 3 without (vs 6 with) this season and 4 (vs 5) last season: weights 3 and
    0.5 x 4 = 2. Minutes: this season +22.7822, last +10.2643, so (3 x 22.7822 + 2 x 10.2643) / 5."""
    result = beneficiaries(ORL_THIS, "ORL", {SUGGS: "Jalen Suggs"}, previous=ORL_LAST)
    assert (result.basis, result.out) == ("learned", ("Jalen Suggs",))
    assert result.note == (
        "learned from 4 games without Jalen Suggs (vs 6 with) this season and 4 games without "
        "Jalen Suggs (vs 5 with) last season, at half weight"
    )
    cain = by_name(result)[CAIN]
    assert (cain.games_without, cain.games_with, cain.past_without, cain.past_with) == (3, 6, 4, 5)
    assert cain.confidence == "medium"  # 3 + 0.5 x 4 = 5
    assert (cain.minutes, cain.points, cain.rebounds) == pytest.approx(
        (17.775026, 8.631558, 2.979273), abs=1e-5
    )
    this_only = by_name(beneficiaries(ORL_THIS, "ORL", {SUGGS: "Jalen Suggs"}))[CAIN]
    assert this_only.minutes == pytest.approx(22.782163, abs=1e-5)
    line_ = next(x for x in result.lines() if x.startswith(CAIN))
    assert line_.endswith(
        "per game over games without Jalen Suggs: 3 (vs 6 with) this season and 4 (vs 5 with) "
        "last season, at half weight, medium confidence"
    )


@pytest.mark.parametrize("previous", [None, ()])
def test_with_no_previous_season_the_result_is_this_seasons_alone(previous):
    for out in ({SUGGS: "Jalen Suggs"}, {BANCHERO: "Paolo Banchero", SUGGS: "Jalen Suggs"}):
        assert beneficiaries(ORL, "ORL", out, previous=previous) == beneficiaries(ORL, "ORL", out)


def joined(team: str = "AAA"):
    """Newcomer's row for a day: 15 minutes, on ``team``."""
    return lambda d: replace(line(5, 15), team=team)


def gone(d: int) -> NbaPlayerLine:
    return line(6, 30, points=20)


def test_a_teammate_who_joined_this_season_has_no_last_season_sample():
    this = season(range(5, 8), 8, joined())
    last = last_season(season(range(6, 10), 10, joined("BBB"), gone))  # Newcomer elsewhere
    result = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last)
    found = by_name(result)
    newcomer, backup = found["Newcomer"], found["Backup"]
    assert (newcomer.games_without, newcomer.games_with) == (3, 5)
    assert (newcomer.past_without, newcomer.past_with) == (0, 0)
    assert (backup.past_without, backup.past_with) == (4, 6)
    assert "Gone" not in found  # on the team last season, not now
    assert backup.minutes == pytest.approx(15.0)  # +15 in both seasons
    assert newcomer.confidence == "low" and backup.confidence == "medium"  # 3; 3 + 0.5 x 6


def test_last_season_alone_teaches_who_gains_from_a_player_who_has_not_missed_yet():
    this = season(range(0), 8)  # Star played every game
    last = last_season(season(range(4, 10), 10))
    result = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last)
    assert result.note == (
        "learned from 6 games without Star (vs 4 with) last season, at half weight"
    )
    backup = by_name(result)["Backup"]
    assert (backup.games_without, backup.games_with, backup.past_without) == (0, 0, 6)
    assert backup.confidence == "low"  # 0.5 x 4
    assert backup.minutes == pytest.approx(15.0)
    assert result.lines()[0].endswith(
        "per game over games without Star: 6 (vs 4 with) last season, at half weight, "
        "low confidence"
    )


def test_last_seasons_games_count_half_toward_confidence():
    s = ImpactSettings(medium_games=5)
    this = season(range(5, 8), 8)  # 3 without, 5 with
    medium = last_season(season(range(6, 10), 10))  # 4 without: 3 + 2 = 5
    low = last_season(season(range(7, 10), 10))  # 3 without: 3 + 1.5
    assert (
        by_name(beneficiaries(this, "AAA", {STAR: "Star"}, settings=s, previous=medium))[
            "Backup"
        ].confidence
        == "medium"
    )
    assert (
        by_name(beneficiaries(this, "AAA", {STAR: "Star"}, settings=s, previous=low))[
            "Backup"
        ].confidence
        == "low"
    )


def test_seasons_are_weighted_by_their_samples_and_last_seasons_half():
    this = season(range(5, 8), 8)  # Backup +15 min over 3 (vs 5)
    last = [
        game(
            d,
            star(d, d >= 4),
            line(BACKUP, 34 if d >= 4 else 10),  # +24 over 6 (vs 4)
            line(WING, 30),
        )
        for d in range(10)
    ]
    result = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last_season(last))
    # weights 3 and 0.5 x 4 = 2
    assert by_name(result)["Backup"].minutes == pytest.approx((3 * 15 + 2 * 24) / 5)


def test_a_share_missing_in_one_season_comes_from_the_other():
    def shooting(d: int, missed: range, fta: int) -> NbaPlayerLine:
        return line(BACKUP, 25 if d in missed else 10, fga=4, fgm=2, fta=fta, ftm=fta)

    this = [game(d, star(d, d >= 5), shooting(d, range(5, 8), 0), line(WING, 30)) for d in range(8)]
    last = [
        game(d, star(d, d >= 5), shooting(d, range(5, 10), 2 if d >= 5 else 1), line(WING, 30))
        for d in range(10)
    ]
    result = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last_season(last))
    backup = by_name(result)["Backup"]
    assert backup.ft_pct == pytest.approx(0.0)  # last season's alone: 100% both sides
    assert backup.fg_pct == pytest.approx(0.0)
    assert by_name(result)["Wing"].ft_pct is None  # no free throw in either season


@pytest.mark.parametrize(
    ("this", "out", "note"),
    [
        (season(range(5, 8))[:2], STAR, "Star is not a regular (2 games played, needs 3)"),
        (season(range(5, 8))[:7], 6, "Gone has not played for AAA this season"),
        (season(range(5, 8)), BACKUP, "Backup is not a regular (15.6 min per game)"),
        (  # traded: his latest row is for BBB
            [*season(range(5, 8)), game(9, replace(line(STAR, 30), team="BBB"), team="BBB")],
            STAR,
            "Star is no longer on AAA's roster",
        ),
    ],
)
def test_two_seasons_split_over_a_regular_on_the_roster_only(this, out, note):
    last = last_season(season(range(4, 8)))
    result = beneficiaries(this, "AAA", {out: NAMES[out]}, previous=last)
    assert (result.basis, result.gains, result.note) == ("position", (), note)


def test_a_regular_with_no_split_in_either_season_says_both():
    this, last = season(range(0)), last_season(season(range(9, 10), 10))
    result = beneficiaries(this, "AAA", {STAR: "Star"}, previous=last)
    assert result.note == (
        "Star: 0 games missed, 8 played this season, 1 game missed, 9 played last season "
        "(needs 3 of each)"
    )
    with_star = beneficiaries(
        season(range(5, 8)), "AAA", {STAR: "Star", WING: "Wing"}, previous=last
    )
    assert with_star.note == (
        "learned from 3 games without Star (vs 5 with) this season; not counted: Wing: 0 games "
        "missed, 8 played this season, 0 games missed, 10 played last season (needs 3 of each)"
    )


def test_no_teammate_with_games_on_both_sides_in_either_season_is_position():
    def lone(d: int, missed: range) -> NbaBoxScore:
        return game(d, star(d, d in missed))

    this = [lone(d, range(5, 8)) for d in range(8)]
    last = last_season([lone(d, range(5, 8)) for d in range(8)])
    result = beneficiaries(this, "AAA", {STAR: "Star"}, previous=last)
    assert result.note == "no teammate has 3 games on each side of Star"


def test_two_out_over_two_seasons_are_summed_where_they_were_rarely_out_together():
    this = two_out(range(8, 11), 14)  # 3 out together, 3 in: learned
    last = last_season(two_out(range(8, 9)))  # 1 together: summed
    result = beneficiaries(
        this, "AAA", {STAR: "Star", OTHER: "Other"}, settings=FLAT, previous=last
    )
    assert (result.basis, result.out) == ("summed", ("Star", "Other"))
    assert result.note == (
        "summed from 3 games without Star and Other (vs 3 with) this season and each one's "
        "games, since Star and Other were out together in 1 and played together in 3 last "
        "season, at half weight"
    )


# --- the standing map: every regular of every team -------------------------------------------


def test_the_map_has_each_regular_on_a_roster_now_with_his_top_teammates_and_sample():
    this = season(range(5, 8), 8, joined())  # Star and Wing are regulars
    last = last_season(season(range(6, 10), 10, gone))  # Gone, a regular then, has left
    entries, rosters = standing_map(this, last, settings=FLAT, top=2)
    assert [e.player for e in entries] == ["Star", "Wing"]
    star_, wing = entries
    assert (star_.person_id, star_.team) == (STAR, "AAA")
    assert (star_.missed, star_.played, star_.past_missed, star_.past_played) == (3, 5, 4, 6)
    assert star_.confidence == "medium"  # 3 + 0.5 x 4
    spreads = league_spreads(this, FLAT)
    whole = beneficiaries(
        this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last, spreads=spreads
    )
    assert [g.name for g in whole.gains] == ["Backup", "Newcomer", "Wing"]
    # Newcomer and Wing gained nothing (value 0): the map does not list them.
    assert star_.found == replace(whole, gains=whole.gains[:1])
    # Points spread over the two regulars (Star 20, Wing 10 a game): 5. Backup +8 pts is
    # 1.6, shrunk over 3 + 0.5 x 4 = 5 games: 1.6 x 5 / 10.
    backup = star_.found.gains[0]
    assert (backup.value, backup.shrunk) == pytest.approx((1.6, 0.8))
    assert (wing.found.basis, wing.missed, wing.played, wing.confidence) == (
        "position",
        0,
        8,
        "low",
    )
    assert rosters["AAA"] == {STAR: "Star", BACKUP: "Backup", WING: "Wing", 5: "Newcomer"}


def test_the_map_keeps_the_top_five_by_default():
    def teammate(n: int):
        return lambda d: replace(
            line(BACKUP, 10 + n if d >= 5 else 10, points=n + 1 if d >= 5 else 0),
            person_id=10 + n,
        )

    this = season(range(5, 8), 8, *(teammate(n) for n in range(6)))
    (star_, *_), _ = standing_map(this)
    assert MAP_TOP == 5 and len(star_.found.gains) == 5


def test_with_no_last_season_the_map_says_what_this_season_alone_does():
    this = season(range(5, 8))
    (star_, _), _ = standing_map(this, settings=FLAT)
    alone = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT)
    assert star_.found.note == alone.note == "learned from 3 games without Star (vs 5 with)"
    assert [g.name for g in alone.gains] == ["Backup", "Wing"]
    assert [(g.name, g.minutes) for g in star_.found.gains] == [  # Wing: +0, not listed
        ("Backup", pytest.approx(alone.gains[0].minutes))
    ]
    assert (star_.past_missed, star_.past_played, star_.confidence) == (0, 0, "low")


def test_a_team_with_no_final_yet_has_no_entry_or_roster():
    assert standing_map([game(0, star(0, False), line(WING, 30), status=2)]) == ((), {})


def test_the_maps_confidence_counts_last_seasons_games_half_and_only_a_season_with_a_split():
    s = ImpactSettings(half_life_days=1e9, medium_games=3, high_games=6)
    this = season(range(5, 8), 8)  # 3 missed, 5 played
    (star_, _), _ = standing_map(this, last_season(season(range(6, 10), 10)), settings=s)
    assert star_.confidence == "medium"  # 3 + 0.5 x 4 = 5, not 3 + 4
    few = season(range(6, 8), 8)  # 2 missed: no split this season
    (star_, _), _ = standing_map(few, last_season(season(range(6, 10), 10)), settings=s)
    assert (star_.missed, star_.confidence) == (2, "low")  # 0.5 x 4 = 2, not 2 + 2


def test_two_seasons_name_others_out_only_when_they_are_regulars():
    last = last_season(season(range(4, 8)))
    result = beneficiaries(
        season(range(5, 8)), "AAA", {STAR: "Star", BACKUP: "Backup"}, previous=last
    )
    assert result.out == ("Star",) and "Backup" not in result.note


# --- the current roster: the team of each player's latest row this season ---------------------


def elsewhere(d: int, *rows: NbaPlayerLine) -> NbaBoxScore:
    """BBB's game on day ``d``, after AAA's that day."""
    box = game(d, *(replace(r, team="BBB") for r in rows), team="BBB")
    return replace(box, game=replace(box.game, game_id=f"00226{d + 100:05d}"))


def test_a_regular_out_for_weeks_stays_in_the_map_through_a_late_read():
    # Star played days 0-4, is inactive on days 5 and 6, and day 7's box score, read late,
    # has no row of his at all.
    this = [
        game(
            d,
            *((star(d, d >= 5),) if d < 7 else ()),
            line(BACKUP, 25 if d >= 5 else 10, points=12 if d >= 5 else 4),
            line(WING, 30, points=10),
        )
        for d in range(8)
    ]
    last = last_season(season(range(6, 10), 10))
    entries, rosters = standing_map(this, last, settings=FLAT)
    assert STAR in rosters["AAA"]
    star_ = next(e for e in entries if e.player == "Star")
    assert (star_.team, star_.missed, star_.played) == ("AAA", 3, 5)
    backup = by_name(star_.found)["Backup"]
    assert (backup.games_without, backup.minutes) == (3, pytest.approx(15.0))
    result = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last)
    assert result.note.startswith("learned from 3 games without Star (vs 5 with) this season")
    # This season alone keeps today's rule: no row after his last one is not a missed game.
    alone = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT)
    assert alone.note == "Star: 2 games missed, 5 played (needs 3 of each)"


GONE = 6


def waived() -> list[NbaBoxScore]:
    """Gone plays days 0-7, 30 minutes while Star is out on days 2-4, then is waived: AAA's
    box scores of days 8-13 have no row of his, and no other team's has one."""
    return [
        game(
            d,
            star(d, d in (2, 3, 4)),
            line(BACKUP, 10, points=4),
            line(WING, 30, points=10),
            *((line(GONE, 30 if d in (2, 3, 4) else 8, points=9),) if d <= 7 else ()),
        )
        for d in range(14)
    ]


def test_a_player_waived_mid_season_is_no_teammate_who_gains():
    this, last = waived(), last_season(season(range(6, 10), 10))
    entries, rosters = standing_map(this, last, settings=FLAT)
    assert rosters["AAA"] == {STAR: "Star", BACKUP: "Backup", WING: "Wing"}
    star_ = next(e for e in entries if e.player == "Star")
    assert "Gone" not in by_name(star_.found)
    two = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last)
    assert two.basis == "learned" and "Gone" not in by_name(two)


def test_a_player_is_on_the_roster_while_he_has_a_row_in_its_latest_few_box_scores():
    this = waived()[:11]  # Gone's last row, day 7, is not in AAA's latest 3 (days 8-10)
    assert GONE not in current_rosters(this)["AAA"]
    assert GONE in current_rosters(this, ImpactSettings(roster_boxes=4))["AAA"]
    assert GONE in current_rosters(waived()[:10])["AAA"]
    twice = [*waived()[:10], waived()[9]]  # a game listed twice is one game
    assert GONE in current_rosters(twice)["AAA"]
    four = ImpactSettings(half_life_days=1e9, roster_boxes=4)
    _, rosters = standing_map(this, settings=four)
    assert GONE in rosters["AAA"]
    last = last_season(season(range(6, 10), 10, gone))
    assert "Gone" in by_name(
        beneficiaries(this, "AAA", {STAR: "Star"}, settings=four, previous=last)
    )


def test_a_player_traded_mid_season_shows_only_on_his_new_team():
    # Other plays for AAA on days 0-3, then for BBB on days 4-7; Star misses 5-7.
    this = [
        game(
            d,
            star(d, d >= 5),
            line(BACKUP, 25 if d >= 5 else 10),
            line(WING, 30),
            *((line(OTHER, 30, points=15),) if d < 4 else ()),
        )
        for d in range(8)
    ] + [elsewhere(d, line(OTHER, 30, points=15), line(5, 30)) for d in range(4, 8)]
    last = last_season(season(range(6, 10), 10, lambda d: line(OTHER, 30)))
    entries, rosters = standing_map(this, last, settings=FLAT)
    assert OTHER in rosters["BBB"] and OTHER not in rosters["AAA"]
    assert current_rosters(list(reversed(this))) == rosters  # by tip, not by list order
    assert [(e.player, e.team) for e in entries if e.person_id == OTHER] == [("Other", "BBB")]
    star_ = next(e for e in entries if e.player == "Star")
    assert "Other" not in by_name(star_.found)
    traded = beneficiaries(this, "AAA", {OTHER: "Other"}, previous=last)
    assert traded.note == "Other is no longer on AAA's roster"


# --- the value of a gain: 9 categories over the league's spreads, shrunk by sample ------------


def test_the_spreads_are_over_this_seasons_regulars_per_game_played():
    """Starter and Bench are regulars, Rookie (10 min) is not. Per game: Starter 10 pts,
    4/8 FG, 2/2 FT, 1 to; Bench 20 pts, 8/10 FG, 4/5 FT, 3 to. Rates over the regulars:
    FG 36/54, FT 18/21. Made above the rate per game: FG 4 - 2/3 x 8 = -4/3 and
    8 - 2/3 x 10 = 4/3; FT 2 - 6/7 x 2 = 2/7 and 4 - 6/7 x 5 = -2/7. Each player's own
    rates count whether or not he is a regular, pulled toward the regulars' as if he had
    taken 50 more FG and 20 more FT at them: Starter's FG (12 + 50 x 2/3) / (24 + 50).
    Rookie took no shot: the regulars' rates."""

    def rows(d: int) -> tuple[NbaPlayerLine, ...]:
        return (
            line(STARTER, 30, points=10, fgm=4, fga=8, ftm=2, fta=2, turnovers=1),
            line(BENCH, 25, points=20, fgm=8, fga=10, ftm=4, fta=5, turnovers=3),
            line(ROOKIE, 10, points=30),
        )

    games = [game(d, *rows(d)) for d in range(3)]
    games += [games[0], game(9, line(STARTER, 30, points=99), status=2)]  # twice; not final
    s = league_spreads(games)
    assert (s.points, s.turnovers, s.assists) == pytest.approx((5.0, 1.0, 0.0))
    assert (s.fg_rate, s.ft_rate) == pytest.approx((36 / 54, 18 / 21))
    assert (s.fg, s.ft) == pytest.approx((4 / 3, 2 / 7))
    fg, ft = 2 / 3, 6 / 7
    rates = {
        STARTER: ((12 + 50 * fg) / 74, (6 + 20 * ft) / 26),
        BENCH: ((24 + 50 * fg) / 80, (12 + 20 * ft) / 35),
        ROOKIE: (fg, ft),
    }
    assert {pid: pytest.approx(r) for pid, r in s.rates.items()} == rates
    assert (ImpactSettings().fg_shrink_attempts, ImpactSettings().ft_shrink_attempts) == (50, 20)
    raw = league_spreads(games, ImpactSettings(fg_shrink_attempts=1e-9, ft_shrink_attempts=1e-9))
    assert {pid: pytest.approx(r) for pid, r in raw.rates.items()} == {
        STARTER: (0.5, 1.0),
        BENCH: (0.8, 0.8),
        ROOKIE: (fg, ft),
    }
    few = league_spreads(games[:2])  # 2 games played: nobody is a regular yet, no rate
    assert few == Spreads()
    assert league_spreads([*games[:2], games[0]]) == few  # a game listed twice is one
    assert league_spreads([]) == Spreads()


def gain(**deltas) -> Gain:
    fields = {
        "person_id": BENCH,
        "name": "Bench",
        "games_without": 4,
        "games_with": 6,
        "confidence": "low",
        "minutes": 0.0,
        "usage": None,
        "points": 0.0,
        "rebounds": 0.0,
        "assists": 0.0,
        "steals": 0.0,
        "blocks": 0.0,
        "threes": 0.0,
        "turnovers": 0.0,
        "fg_pct": None,
        "ft_pct": None,
        **deltas,
    }
    return Gain(**fields)


SPREADS = Spreads(
    points=5.0,
    rebounds=2.5,
    assists=2.0,
    steals=0.4,
    blocks=0.5,
    threes=1.0,
    turnovers=0.8,
    fg=0.7,
    ft=0.35,
    fg_rate=0.5,
    ft_rate=0.8,
    rates={STARTER: (0.5, 0.8), BENCH: (1 / 3, 0.9)},  # their own rates this season
)


def test_the_value_sums_each_categorys_delta_over_its_spread_turnovers_against():
    g = gain(
        points=4.0,
        rebounds=1.0,
        assists=3.0,
        steals=0.2,
        blocks=-0.5,
        threes=0.5,
        turnovers=0.4,
        fg_pct=0.3,  # his rate over the split: not valued
        fga=3.0,  # (1/3 - 0.5) x 3 = -0.5 made above the rate
        ft_pct=-0.2,
        fta=2.0,  # (0.9 - 0.8) x 2 = 0.2
    )
    by_hand = 4 / 5 + 1 / 2.5 + 3 / 2 + 0.2 / 0.4 - 0.5 / 0.5 + 0.5 / 1 - 0.4 / 0.8
    by_hand += -0.5 / 0.7 + 0.2 / 0.35
    assert fantasy_value(g, SPREADS) == pytest.approx(by_hand)
    # A category with no spread counts nothing.
    assert fantasy_value(g, Spreads(points=5.0)) == pytest.approx(0.8)


def test_shooting_counts_by_volume_at_his_own_season_rate():
    """+4 FGA a game: from a 60% shooter (league 50%) it is +0.4 made above the rate, from a
    40% one -0.4. His FG% over the split moves nothing, and with no attempt this season his
    rate is the league's."""
    rates = {BENCH: (0.6, 0.8), STARTER: (0.4, 0.8)}
    spreads = replace(SPREADS, rates=rates)
    assert fantasy_value(gain(fga=4.0), spreads) == pytest.approx(0.4 / 0.7)
    assert fantasy_value(gain(fga=4.0, person_id=STARTER), spreads) == pytest.approx(-0.4 / 0.7)
    assert fantasy_value(gain(fg_pct=0.5, ft_pct=-0.5), spreads) == pytest.approx(0.0)
    assert fantasy_value(gain(fga=4.0, fta=3.0, person_id=ROOKIE), spreads) == pytest.approx(0.0)
    assert fantasy_value(gain(fta=3.0), spreads) == pytest.approx(0.0)  # FT at the league's


def test_shrink_pulls_a_value_toward_zero_by_its_sample():
    assert shrink(2.0, 4, 5) == pytest.approx(2 * 4 / 9)
    assert shrink(2.0, 25, 5) == pytest.approx(2 * 25 / 30)
    assert gain(games_without=8, games_with=6, past_without=5, past_with=9).sample() == 8.5


def small_and_large(d: int) -> list[NbaPlayerLine]:
    """Star misses days 0-24 and plays 25-49. Bench plays all 50: 10 min and 4 pts with him,
    12 min and 8 pts without. Rookie is held out injured but for days 21-28: 4 games on each
    side, 10 min and 4 pts with Star, 20 min and 8 pts without."""
    missed = d < 25
    rookie = (
        line(ROOKIE, 20 if missed else 10, points=8 if missed else 4)
        if 21 <= d <= 28
        else line(ROOKIE, status="INACTIVE")
    )
    return [
        star(d, missed),
        line(BENCH, 12 if missed else 10, points=8 if missed else 4),
        rookie,
    ]


def test_a_small_sample_ranks_below_a_large_one_of_equal_per_game_value():
    """Both gain +4 pts a game: 4 / 2 = 2.0 with a points spread of 2. Rookie's raw delta is
    larger (+10 min against +2), but his 4 games shrink it to 2 x 4 / 9 = 0.889; Bench's 25
    keep 2 x 25 / 30 = 1.667. By minutes, Rookie would come first."""
    games = [game(d, *small_and_large(d)) for d in range(50)]
    spreads = Spreads(points=2.0)
    result = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT, spreads=spreads)
    bench, rookie = result.gains
    assert (bench.name, rookie.name) == ("Bench", "Rookie")
    assert (rookie.minutes, rookie.points, rookie.games_without) == pytest.approx((10, 4, 4))
    assert (bench.minutes, bench.points, bench.games_without) == pytest.approx((2, 4, 25))
    assert bench.value == pytest.approx(rookie.value) == pytest.approx(2.0)
    assert (bench.shrunk, rookie.shrunk) == pytest.approx((2 * 25 / 30, 2 * 4 / 9))
    unvalued = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT)
    assert [g.name for g in unvalued.gains] == ["Rookie", "Bench"]
    assert unvalued.gains[0].value is None


def test_a_small_sample_with_a_larger_value_still_ranks_below():
    """Rookie +6 pts: 3.0, shrunk 3 x 4 / 9 = 1.333, under Bench's 1.667."""
    games = [
        game(d, *(replace(r, points=10) if r.person_id == ROOKIE and d < 25 else r for r in rows))
        for d in range(50)
        for rows in [small_and_large(d)]
    ]
    result = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT, spreads=Spreads(points=2.0))
    assert [(g.name, g.value) for g in result.gains] == [
        ("Bench", pytest.approx(2.0)),
        ("Rookie", pytest.approx(3.0)),
    ]


def starter_and_bench(d: int) -> list[NbaPlayerLine]:
    """Star misses days 5-9. Starter: 33 min, 10 pts, 5 ast, 5/10 FG with him; 34 min,
    14 pts, 8 ast, 6/12 FG without. Bench: 10 min, 4 pts, 1 reb, 1/3 FG with him; 22 min,
    7 pts, 3 reb, 2/6 FG without."""
    if d >= 5:
        starter = line(STARTER, 34, points=14, assists=8, fgm=6, fga=12)
        bench = line(BENCH, 22, points=7, rebounds=3, fgm=2, fga=6)
    else:
        starter = line(STARTER, 33, points=10, assists=5, fgm=5, fga=10)
        bench = line(BENCH, 10, points=4, rebounds=1, fgm=1, fga=3)
    return [star(d, d >= 5), starter, bench]


def test_a_starter_whose_gain_is_assists_and_usage_outranks_a_bench_player_with_more_minutes():
    """With SPREADS (league rate 0.5): Starter +4 pts, +3 ast, +2 FGA at his season's 50%:
    (0.5 - 0.5) x 2 = 0, so 4/5 + 3/2 = 2.3. Bench +3 pts, +2 reb, +3 FGA at his season's
    1/3: (1/3 - 0.5) x 3 = -0.5, so 3/5 + 2/2.5 - 0.5/0.7 = 0.686. Both over 5 games,
    shrunk by 5 / 10."""
    games = [game(d, *starter_and_bench(d)) for d in range(10)]
    result = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT, spreads=SPREADS)
    starter, bench = result.gains
    assert (starter.name, bench.name) == ("Starter", "Bench")
    assert (starter.minutes, bench.minutes) == pytest.approx((1, 12))
    assert starter.usage == pytest.approx(12 / 34 - 10 / 33)  # +0.05 FGA a minute
    assert (starter.value, bench.value) == pytest.approx((2.3, 0.6 + 0.8 - 0.5 / 0.7))
    assert (starter.shrunk, bench.shrunk) == pytest.approx((1.15, (0.6 + 0.8 - 0.5 / 0.7) / 2))
    assert result.lines()[0] == (
        "Starter (learned): value +1.15 (9-cat +2.30, shooting by volume, shrunk for 5 "
        "games): +1.0 min, "
        "+4.0 pts, +0.0 reb, +3.0 ast, +0.0 3pm, +0.0 stl, +0.0 blk, +0.0 to, +0.0 fg%, "
        "+0.05 usage/min per game over 5 games without Star (vs 5 with), medium confidence"
    )
    unvalued = beneficiaries(games, "AAA", {STAR: "Star"}, settings=FLAT)
    assert [g.name for g in unvalued.gains] == ["Bench", "Starter"]


def test_one_game_of_sample_reads_as_one():
    g = replace(gain(games_without=1, games_with=1), value=1.0, shrunk=1 / 6)
    assert "shrunk for 1 game)" in Beneficiaries(("Star",), "learned", (g,), "").lines()[0]


# --- positions and the position backups -------------------------------------------------------


def started(pid: int, position: str, minutes: float = 30) -> NbaPlayerLine:
    return replace(line(pid, minutes), starter=True, position=position)


def starting(boxes: list[NbaBoxScore], pid: int, position: str) -> list[NbaBoxScore]:
    """``boxes`` with each game ``pid`` played a start at ``position``."""
    return [
        replace(
            b,
            players=tuple(
                replace(p, starter=True, position=position)
                if p.person_id == pid and p.played
                else p
                for p in b.players
            ),
        )
        for b in boxes
    ]


def test_a_position_is_the_one_listed_most_often_over_his_starts_in_either_season():
    this = [
        game(0, started(STAR, "C"), started(WING, "SF"), line(BENCH, 20)),
        game(1, started(STAR, "PF"), started(WING, "SG")),
        game(2, started(STAR, "C")),
    ]
    last = last_season([game(d, started(STAR, "PF"), started(WING, "SF")) for d in range(3)])
    # Star: PF 4 (1 this season, 3 last), C 2. Wing: SF 4. Bench: no start.
    assert start_positions([*this, *last]) == {STAR: "PF", WING: "SF"}
    # A row with a position that is no start does not count.
    bench = replace(started(BENCH, "C"), starter=False)
    assert start_positions([game(0, bench)]) == {}
    # A tie goes to his latest start's.
    assert start_positions(this[:2]) == {STAR: "PF", WING: "SG"}
    # A game listed twice is one: still a tie, so still his latest start's.
    assert start_positions([this[0], this[0], this[1]]) == {STAR: "PF", WING: "SG"}


def backups_season(d: int) -> list[NbaPlayerLine]:
    """Star (C) plays every game: no split, so every teammate with minutes is a candidate.
    Wing (SF) 30 min, Big (C) 20, Starter (PG) 15, Center (C) 12, Rookie (no start) 19.9,
    Bench (C) never plays."""
    return [
        started(STAR, "C", 32),
        started(WING, "SF") if d == 0 else line(WING, 30),
        started(STARTER, "PG", 15) if d == 0 else line(STARTER, 15),
        started(BIG, "C", 20) if d == 0 else line(BIG, 20),
        started(CENTER, "C", 12) if d == 0 else line(CENTER, 12),
        line(ROOKIE, 19.9),
        line(BENCH, status="ACTIVE", reason="DNP_COACH"),
    ]


def test_a_regular_with_no_sample_gets_the_teammates_at_his_position_by_minutes():
    this = [game(d, *backups_season(d)) for d in range(6)]
    entries, _ = standing_map(this, settings=FLAT)
    star_ = next(e for e in entries if e.player == "Star")
    assert (star_.found.basis, star_.found.gains, star_.position) == ("position", (), "C")
    assert not star_.found.backups_first  # nothing learned to put them before
    # Center matches; Rookie, with no start in either season, comes after him though he plays
    # more; Big (C) plays a regular's 20 minutes: no backup. Starter (G), more minutes than
    # Center, and Wing (F) are at other positions; Bench never played.
    assert ImpactSettings().regular_minutes == 20.0
    assert star_.found.backups == (
        Backup(CENTER, "Center", "C", 12.0, 0, 0),
        Backup(ROOKIE, "Rookie", None, 19.9, 0, 0),
    )
    assert star_.found.lines() == (
        "Center (position, C): 12.0 min per game this season, no games without Star yet",
        "Rookie (position, no start in either season): 19.9 min per game this season, "
        "no games without Star yet",
    )


def test_a_regular_of_no_known_position_gets_no_backups():
    """Star never started: no teammate is known to be at his position, so none is listed,
    not even Center or Rookie, who arrive after his absences and would be for a center."""

    def extra(d: int) -> list[NbaPlayerLine]:
        center = started(CENTER, "C", 12) if d == 8 else line(CENTER, 12)
        return [center, line(ROOKIE, 10)] if d >= 8 else []

    games = season(range(5, 8), 12)
    this = [game(d, *box.players, *extra(d)) for d, box in enumerate(games)]
    (star_, *_), _ = standing_map(this, settings=FLAT)
    assert (star_.player, star_.position, star_.found.backups) == ("Star", None, ())
    (center, *_), _ = standing_map(starting(this, STAR, "C"), settings=FLAT)
    assert [b.name for b in center.found.backups] == ["Center", "Rookie"]


def test_a_backup_has_not_moved_into_the_lineup_over_his_latest_five_games():
    """Star (C) plays all 10 games; every other center started his first. Over the latest 5:
    Big played 20 a game with no start (15 for the season, as a backup who covers more
    lately) and Center 12 with 1 start: both backups. Other has started each at 30 a game
    (19 for the season); Starter (15) started 2, the first and the last; Newcomer averaged
    25.0 (29, then 24 four times; 17.5 for the season): none is a backup."""

    def row(pid: int, d: int, minutes: float, starts: tuple[int, ...] = ()) -> NbaPlayerLine:
        return started(pid, "C", minutes) if d == 0 or d in starts else line(pid, minutes)

    lately = range(5, 10)
    this = [
        game(
            d,
            started(STAR, "C", 32),
            row(BIG, d, 10 if d < 5 else 20),
            row(CENTER, d, 12, starts=(9,)),
            row(OTHER, d, 8 if d < 5 else 30, starts=tuple(lately)),
            row(STARTER, d, 15, starts=(5, 9)),
            row(5, d, 10 if d < 5 else 29 if d == 5 else 24),
        )
        for d in range(10)
    ]
    (star_, *_), _ = standing_map(this, settings=FLAT)
    assert star_.player == "Star"
    assert [(b.name, b.minutes) for b in star_.found.backups] == [("Big", 15.0), ("Center", 12.0)]
    defaults = ImpactSettings()
    assert (
        defaults.backup_recent_games,
        defaults.backup_recent_starts,
        defaults.backup_recent_minutes,
    ) == (5, 1, 25.0)
    # Over more games than he has played, his latest are all of them: Newcomer's 17.5 and
    # Other's 6 starts in 10.
    every = replace(FLAT, backup_recent_games=20)
    (star_, *_), _ = standing_map(this, settings=every)
    assert [(b.name, b.minutes) for b in star_.found.backups] == [
        ("Newcomer", 17.5),
        ("Big", 15.0),
    ]


def test_a_backups_latest_five_are_his_own_games_played_not_the_teams():
    """Star (C) plays all 10 games; Other and Starter sit out (coach's decision) the team's
    latest 3. Their latest 5 games played are days 2-6: Other's at 35, 35, 35, 10, 10 (25.0;
    19.3 for the season), Starter's with starts on days 3 and 4. Over the team's latest 5,
    days 5-6 alone, both would pass. Neither is a backup: only Center (11) is."""

    def sits(pid: int, d: int, row: NbaPlayerLine) -> NbaPlayerLine:
        return line(pid, status="ACTIVE", reason="DNP_COACH") if d >= 7 else row

    def other(d: int) -> NbaPlayerLine:
        minutes = 5 if d < 2 else 35 if d < 5 else 10
        return started(OTHER, "C", minutes) if d == 0 else line(OTHER, minutes)

    def starter(d: int) -> NbaPlayerLine:
        return started(STARTER, "C", 12) if d in (0, 3, 4) else line(STARTER, 12)

    this = [
        game(
            d,
            started(STAR, "C", 32),
            started(CENTER, "C", 11) if d == 0 else line(CENTER, 11),
            sits(OTHER, d, other(d)),
            sits(STARTER, d, starter(d)),
        )
        for d in range(10)
    ]
    (star_, *_), _ = standing_map(this, settings=FLAT)
    assert star_.player == "Star"
    assert [b.name for b in star_.found.backups] == ["Center"]


def test_a_backups_latest_five_are_games_the_regular_played_too():
    """Star (C) is out on day 6 and rested (a coach's DNP) on days 7 and 8. Newcomer started
    those 3, at 45, 30 and 30, and plays 10 otherwise (17.5 for the season): that is the
    gain. Over his latest 5 games played with Star on the floor (days 2-5 and 9) he started
    none at 10 a game, so he is a backup; over his latest 5 overall he started 3 at 25.0,
    and over those with Star merely available, 2. Other started each of the 5 with Star
    playing, at 30 (19.0 for the season): no backup."""
    absent = {6: 45, 7: 30, 8: 30}
    with_star = (2, 3, 4, 5, 9)

    def star_row(d: int) -> NbaPlayerLine:
        if d == 6:
            return star(d, True)
        if d in absent:
            return line(STAR, status="ACTIVE", reason="DNP_COACH")
        return started(STAR, "C", 32)

    def newcomer(d: int) -> NbaPlayerLine:
        return started(5, "C", absent[d]) if d in absent else line(5, 10)

    def other(d: int) -> NbaPlayerLine:
        if d in with_star:
            return started(OTHER, "C", 30)
        return line(OTHER, 5 if d < 2 else 10)

    this = [game(d, star_row(d), newcomer(d), other(d)) for d in range(10)]
    (entry, *_), _ = standing_map(this, settings=FLAT)
    assert (entry.player, entry.missed, entry.found.basis) == ("Star", 1, "position")
    assert [(b.name, b.minutes) for b in entry.found.backups] == [("Newcomer", 17.5)]


def test_a_two_family_listing_matches_either_and_at_most_two_backups_show():
    this = [game(d, *backups_season(d)) for d in range(6)]
    this = [
        replace(b, players=(*b.players, line(OTHER, 18), line(5, 15))) for b in this
    ]  # Other (F-C) and Newcomer (C), both from starts last season elsewhere; Center third
    last = last_season(
        [game(d, started(OTHER, "F-C"), started(5, "C"), team="BBB") for d in range(3)]
    )
    (star_, *_), _ = standing_map(this, last, settings=FLAT)
    assert MAP_BACKUPS == 2
    assert [(b.name, b.position) for b in star_.found.backups] == [
        ("Other", "F-C"),
        ("Newcomer", "C"),
    ]


def test_a_teammate_who_joined_since_his_absences_is_a_backup_after_the_learned_gains():
    """Last season Star missed 4 games, Backup filling in; Center joined this season, and
    Star has missed none since: Center has no game without him."""
    this = [
        game(
            d,
            replace(started(STAR, "C", 32), points=20),
            line(BACKUP, 10),
            started(CENTER, "C", 14) if d == 0 else line(CENTER, 14),
            line(WING, 30, points=10),
            line(BENCH, status="ACTIVE", reason="DNP_COACH"),  # never played: no backup
            line(ROOKIE, 7.9),  # under 8 minutes a game: no backup
            line(OTHER, 8),
        )
        for d in range(8)
    ]
    last = last_season(
        [
            game(
                d,
                star(d, d >= 6),
                line(BACKUP, 25 if d >= 6 else 10, points=9 if d >= 6 else 3),
                line(WING, 30),
            )
            for d in range(10)
        ]
    )
    entries, _ = standing_map(this, last, settings=FLAT)
    star_ = next(e for e in entries if e.player == "Star")
    assert [g.name for g in star_.found.gains] == ["Backup"]  # Wing: +0, not listed
    assert star_.found.backups == (
        Backup(CENTER, "Center", "C", 14.0, 0, 0),
        Backup(OTHER, "Other", None, 8.0, 0, 0),
    )
    # Backup's gain, from 4 games at half weight, is of low confidence: backups first.
    # Other, with no known position, stays after the learned gains.
    assert star_.found.backups_first
    assert [line.split(" (")[0] for line in star_.found.lines()] == ["Center", "Backup", "Other"]
    assert star_.found.lines()[0] == (
        "Center (position, C): 14.0 min per game this season, no games without Star yet"
    )
    assert ImpactSettings().backup_min_minutes == 8.0
    fewer = ImpactSettings(half_life_days=1e9, backup_min_minutes=8.5)
    entries, _ = standing_map(this, last, settings=fewer)
    star_ = next(e for e in entries if e.player == "Star")
    assert [b.name for b in star_.found.backups] == ["Center"]  # fewer than 2 is fine


def test_a_backup_with_too_few_games_on_a_side_says_how_many_he_had():
    """Star (C) misses days 5-7 of 10; Rookie (C) arrives on day 6: 2 games without him and
    2 with, 4 played."""

    def rookie(d: int) -> NbaPlayerLine | None:
        if d < 6:
            return None
        return started(ROOKIE, "C", 18) if d == 6 else line(ROOKIE, 18)

    this = starting(season(range(5, 8), 10, rookie), STAR, "C")
    (star_, *_), _ = standing_map(this, settings=FLAT)
    (rookie,) = (b for b in star_.found.backups if b.name == "Rookie")
    assert (rookie.games_without, rookie.past_without) == (2, 0)
    # Wing's weighted means differ only by float noise, a value just above 0: not listed.
    # Backup's gain, the only one left, is of low confidence: the backups come first.
    assert [g.name for g in star_.found.gains] == ["Backup"]
    assert star_.found.backups_first
    assert star_.found.lines()[0] == (
        "Rookie (position, C): 18.0 min per game this season, "
        "no split to learn from: 2 games without Star this season, 0 last season"
    )
    # Last season Star missed 2 games with Rookie there: too few for a split, but counted.
    last = last_season(season(range(8, 10), 10, lambda d: started(ROOKIE, "C", 18)))
    (star_, *_), _ = standing_map(this, last, settings=FLAT)
    (rookie,) = (b for b in star_.found.backups if b.name == "Rookie")
    assert (rookie.games_without, rookie.past_without) == (2, 2)


def test_shots_combine_across_seasons_like_the_categories():
    """Backup's FGA and FTA: +4 over 3 games without (vs 5 with) this season, +10 over 4
    (vs 6) last season: (3 x 4 + 2 x 10) / 5. The value reads them at his own rates this
    season against the league's 0.5: FG (0.25 - 0.5) x 6.4 / 1, FT (0.75 - 0.5) x 6.4 / 2."""

    def shots(d: int, missed: range, more: int) -> NbaPlayerLine:
        return line(
            BACKUP, 20, fga=2 + more if d in missed else 2, fta=2 + more if d in missed else 2
        )

    this = [game(d, star(d, d >= 5), shots(d, range(5, 8), 4), line(WING, 30)) for d in range(8)]
    last = [game(d, star(d, d >= 6), shots(d, range(6, 10), 10), line(WING, 30)) for d in range(10)]
    spreads = Spreads(fg=1.0, fg_rate=0.5, ft=2.0, ft_rate=0.5, rates={BACKUP: (0.25, 0.75)})
    result = beneficiaries(
        this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last_season(last), spreads=spreads
    )
    backup = by_name(result)["Backup"]
    assert (backup.fga, backup.fta) == pytest.approx((6.4, 6.4))
    assert backup.value == pytest.approx(-0.25 * 6.4 + 0.25 * 6.4 / 2)


def test_a_backup_seen_only_last_season_says_so():
    b = Backup(ROOKIE, "Rookie", "PG", 9.5, 0, 2)
    found = Beneficiaries(("Star",), "position", (), "", backups=(b,))
    assert found.lines() == (
        "Rookie (position, PG): 9.5 min per game this season, no split to learn from: "
        "0 games without Star this season, 2 last season",
    )


def test_a_teammate_with_fewer_than_three_games_this_season_is_left_out():
    """Last season Other gained most when Star was out (+20 min, +15 pts); this season he
    has played 2 games, out hurt the rest: he is listed neither as a gain nor as a backup,
    and Backup moves up. Rookie, a center (from a start last season) who has started none of
    his games and is out hurt as long, is no backup either; with 3 games played each, both
    are listed."""

    def this(played: int) -> list[NbaBoxScore]:
        return [
            game(
                d,
                replace(started(STAR, "C", 32), points=20),
                line(BACKUP, 10),
                line(WING, 30, points=10),
                line(OTHER, 20) if d < played else line(OTHER, status="INACTIVE"),
                line(ROOKIE, 19) if d < played else line(ROOKIE, status="INACTIVE"),
                started(CENTER, "C", 12) if d == 0 else line(CENTER, 12),
            )
            for d in range(8)
        ]

    last = last_season(
        [
            game(
                d,
                star(d, d >= 6),
                line(BACKUP, 25 if d >= 6 else 10, points=9 if d >= 6 else 3),
                line(OTHER, 30 if d >= 6 else 10, points=15 if d >= 6 else 0),
                line(WING, 30),
                *([started(ROOKIE, "C", 5)] if d == 0 else []),
            )
            for d in range(10)
        ]
    )

    def star_entry(played: int):
        entries, _ = standing_map(this(played), last, settings=FLAT)
        return next(e for e in entries if e.player == "Star")

    playing = star_entry(3)
    assert [g.name for g in playing.found.gains] == ["Other", "Backup"]
    assert [b.name for b in playing.found.backups] == ["Rookie", "Center"]
    hurt = star_entry(2)
    assert [g.name for g in hurt.found.gains] == ["Backup"]
    assert [b.name for b in hurt.found.backups] == ["Center"]  # Other has a learned gain


def ordered(last_too: bool) -> tuple[Beneficiaries, Beneficiaries]:
    """Star misses days 5-7 of 8 this season and 6-9 of 10 last. Backup gains +8 pts both
    seasons (3 + 0.5 x 4 = 5 games: medium, or 3 with this season alone: low); Newcomer,
    here this season only, +4 (3 games: low); Other loses 6 pts (a negative value) and Wing
    gains nothing (0). Center (C, as Star) arrives on day 3: 3 games without Star, 2 with,
    so no split."""

    def extra(d: int) -> list[NbaPlayerLine]:
        rows = [
            line(5, 15, points=6 if d >= 5 else 2),
            line(OTHER, 20, points=4 if d >= 5 else 10),
        ]
        center = started(CENTER, "C", 12) if d == 3 else line(CENTER, 12)
        return rows + ([center] if d >= 3 else [])

    missed = starting(season(range(5, 8), 8), STAR, "C")
    this = [game(d, *box.players, *extra(d)) for d, box in enumerate(missed)]
    last = last_season(season(range(6, 10), 10)) if last_too else []
    entries, _ = standing_map(this, last, settings=FLAT)
    star_ = next(e for e in entries if e.player == "Star")
    alone = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT)
    return star_.found, alone


def test_a_gain_of_no_value_or_less_is_not_listed():
    found, alone = ordered(last_too=True)
    assert {"Other", "Wing"} <= {g.name for g in alone.gains}  # learned, but no gain
    assert [g.name for g in found.gains] == ["Backup", "Newcomer"]
    assert all(g.shrunk > 0 for g in found.gains)
    assert [b.name for b in found.backups] == ["Center"]  # Other and Wing have learned gains


def test_mixed_confidence_keeps_the_learned_gains_first():
    found, _ = ordered(last_too=True)
    assert [g.confidence for g in found.gains] == ["medium", "low"]
    assert not found.backups_first
    assert [line.split(" (")[0] for line in found.lines()] == ["Backup", "Newcomer", "Center"]


def test_when_every_listed_gain_is_of_low_confidence_the_backups_come_first():
    found, _ = ordered(last_too=False)
    assert [g.confidence for g in found.gains] == ["low", "low"]
    assert found.backups_first
    assert [line.split(" (")[0] for line in found.lines()] == ["Center", "Backup", "Newcomer"]


def test_listed_keeps_the_gains_the_map_lists_in_their_order():
    # Backup and Wing played all 8 games; Other only 3 (days 0 to 2), Newcomer 2.
    games = season(range(3, 6), 8, lambda d: line(OTHER, 10) if d < 3 else None)
    games[0] = game(0, *games[0].players, line(5, 10))
    games[1] = game(1, *games[1].players, line(5, 10))
    sample = Gain(BACKUP, "Backup", 3, 5, "low", 1.0, None, 0, 0, 0, 0, 0, 0, 0, None, None)
    gains = [
        replace(sample, person_id=WING, name="Wing", shrunk=0.5),
        replace(sample, shrunk=1.0),
        replace(sample, person_id=OTHER, name="Other", shrunk=0.1),
        replace(sample, person_id=5, name="Newcomer", shrunk=2.0),  # 2 games: under 3
        replace(sample, shrunk=1e-12),  # 0 but for float noise
        replace(sample, shrunk=-0.3),
        replace(sample, shrunk=None),  # ranked by minutes: no value
    ]
    assert [(g.name, g.shrunk) for g in listed(gains, games, "AAA")] == [
        ("Wing", 0.5),
        ("Backup", 1.0),
        ("Other", 0.1),
    ]
    assert listed(gains, games, "BBB") == ()  # nobody played for that team
    assert [g.name for g in listed(gains, games, "AAA", ImpactSettings(min_games=4))] == [
        "Wing",
        "Backup",
    ]
