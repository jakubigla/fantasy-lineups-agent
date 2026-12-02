"""Who gains when a player is out, on Orlando's recorded 2026-27 box scores and on
constructed seasons.

What the recorded games show (19 finals, 21 Oct to 29 Nov): Jalen Suggs played the first 3
and the last 8 and missed 8 in between, absent from those box scores; Paolo Banchero played
the first 2 and missed the rest; Wendell Carter Jr. played all 19. The pinned numbers below
come from a separate recomputation from NBA.com's full box scores, not from this code.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lineups_agent.engine.impact import ImpactSettings, beneficiaries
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
        "Franz Wagner",
        "Desmond Bane",
        "Anthony Black",
        "Wendell Carter Jr.",
        "Colin Castleton",
        "Nikola Vučević",
        "Tristan da Silva",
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


def line(pid: int, minutes: float = 0.0, *, status: str = "ACTIVE", **stats) -> NbaPlayerLine:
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
        not_playing_reason="INACTIVE_INJURY" if status == "INACTIVE" else None,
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
    """Star misses the days in ``missed``; Backup plays 25 then, 10 otherwise."""
    return [
        game(
            d,
            star(d, d in missed),
            line(BACKUP, 25 if d in missed else 10, points=12 if d in missed else 4),
            line(WING, 30, points=10),
            *(e(d) for e in extra),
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


def test_summed_shares_are_none_when_any_part_has_none():
    games = two_out(range(8, 9))
    result = beneficiaries(games, "AAA", {STAR: "Star", OTHER: "Other"})
    assert {g.fg_pct for g in result.gains} == {None}
    assert {g.usage for g in result.gains} == {0.0}


def test_summed_with_no_teammate_in_every_part_is_position():
    games = [
        game(
            d,
            star(d, d < 4),
            line(OTHER, status="INACTIVE") if 4 <= d < 8 else line(OTHER, 30),
            *((line(BACKUP, 20),) if d < 8 and d >= 2 else ()),
        )
        for d in range(12)
    ]
    result = beneficiaries(games, "AAA", {STAR: "Star", OTHER: "Other"})
    assert result.basis == "position"
    assert result.note == "no teammate has 3 games on each side of each of Star and Other"


def test_others_out_who_are_not_regulars_are_neither_counted_nor_named():
    games = season(range(5, 8))
    result = beneficiaries(games, "AAA", {STAR: "Star", BACKUP: "Backup", 99: "Stranger"})
    assert (result.basis, result.out) == ("learned", ("Star",))
    assert result.note == "learned from 3 games without Star (vs 5 with)"
    assert "Backup" not in by_name(result)
