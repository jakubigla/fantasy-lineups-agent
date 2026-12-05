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
    MAP_TOP,
    ImpactSettings,
    beneficiaries,
    current_rosters,
    standing_map,
    unavailable,
)
from lineups_agent.models import Beneficiaries, Gain, NbaBoxScore, NbaGame, NbaPlayerLine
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
NAMES = {STAR: "Star", BACKUP: "Backup", WING: "Wing", OTHER: "Other", 5: "Newcomer", 6: "Gone"}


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
    whole = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT, previous=last)
    assert [g.name for g in whole.gains] == ["Backup", "Newcomer", "Wing"]
    assert star_.found == replace(whole, gains=whole.gains[:2])
    assert (wing.found.basis, wing.missed, wing.played, wing.confidence) == (
        "position",
        0,
        8,
        "low",
    )
    assert rosters["AAA"] == {STAR: "Star", BACKUP: "Backup", WING: "Wing", 5: "Newcomer"}


def test_the_map_keeps_the_top_five_by_default():
    def teammate(n: int):
        return lambda d: replace(line(BACKUP, 10 + n if d >= 5 else 10), person_id=10 + n)

    this = season(range(5, 8), 8, *(teammate(n) for n in range(6)))
    (star_, *_), _ = standing_map(this)
    assert MAP_TOP == 5 and len(star_.found.gains) == 5


def test_with_no_last_season_the_map_says_what_this_season_alone_does():
    this = season(range(5, 8))
    (star_, _), _ = standing_map(this, settings=FLAT)
    alone = beneficiaries(this, "AAA", {STAR: "Star"}, settings=FLAT)
    assert star_.found.note == alone.note == "learned from 3 games without Star (vs 5 with)"
    assert [(g.name, g.minutes) for g in star_.found.gains] == [
        (g.name, pytest.approx(g.minutes)) for g in alone.gains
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
