"""The window an absence's add is judged over (#148): engine/window.py, on synthetic players,
teams and games. Reference: the games and report rows each test writes down."""

from dataclasses import replace
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from helpers import make_league

from lineups_agent.engine.window import (
    SlotPace,
    Window,
    WindowGame,
    counted,
    his_games,
    next_games,
    slot_paces,
    windows,
)
from lineups_agent.models import (
    Event,
    InjuryReport,
    InjuryRow,
    MayMiss,
    MissSource,
    NbaGame,
)

EASTERN = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 6, 6, 0, tzinfo=UTC)  # 01:00 ET on 6 Dec: tonight's games are over
STAR = 9001  # Sam Starman of the Foxes (FOX), made up


def game(gid: str, day: int, home: str = "FOX", away: str = "OWL", hour: int = 0) -> NbaGame:
    """A scheduled game tipping at 19:00 ET on ``day`` December (``hour`` hours later)."""
    tip = datetime(2026, 12, day, 19 + hour, 0, tzinfo=EASTERN).astimezone(UTC)
    return NbaGame(gid, 1, "7:00 pm ET", 0, "", tip, home, away)


SCHEDULE = (
    game("g5", 5),  # tonight's, tipped before NOW
    game("g6", 6, away="BEE"),
    game("g8", 8, home="CAT", away="FOX"),
    game("g9", 9, away="DOG"),
    game("g11", 11, home="EEL", away="FOX"),
    game("g12", 12),
    game("x7", 7, home="CAT", away="DOG"),  # another team's
)
REPORT = InjuryReport(
    datetime(2026, 12, 5, 17, 30, tzinfo=EASTERN),
    "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-05_05_30PM.pdf",
    (),
)
POST = MissSource(
    "post", datetime(2026, 12, 6, 4, 0, tzinfo=UTC), "77", "Starman (ankle) out", "UnderdogNBA"
)


def event(kind: str = "may_miss", person: int = STAR, team: str = "FOX") -> Event:
    return Event(kind, "Sam Starman", person, team, "2026-12-05", "why", ("Ben Backup",))  # type: ignore[arg-type]


def standing(source: MissSource = POST, person: int = STAR) -> MayMiss:
    return MayMiss(person, "Sam Starman", "FOX", source.at, source, False, ())


def report(*rows: tuple[str, str, int, str]) -> InjuryReport:
    return replace(
        REPORT,
        rows=tuple(
            InjuryRow(p, t, date(2026, 12, d), s, "Injury/Illness - Ankle") for p, t, d, s in rows
        ),  # type: ignore[arg-type]
    )


def fox(gid: str, day: int, opponent: str, home: bool) -> WindowGame:
    return WindowGame(gid, date(2026, 12, day), opponent, home)


FOX_NEXT_4 = (
    fox("g6", 6, "BEE", True),
    fox("g8", 8, "CAT", False),
    fox("g9", 9, "DOG", True),
    fox("g11", 11, "EEL", False),
)


def test_each_teams_next_games_after_now_are_kept_by_tip():
    # Next game: FOX and BEE g6, CAT and DOG x7, EEL g11, OWL g12 (its g5 is over).
    assert [g.game_id for g in next_games(SCHEDULE, NOW, 1)] == ["g6", "x7", "g11", "g12"]
    # Two each: FOX's g8 and DOG's g9 join.
    assert [g.game_id for g in next_games(SCHEDULE, NOW, 2)] == [
        "g6",
        "x7",
        "g8",
        "g9",
        "g11",
        "g12",
    ]


def test_a_may_miss_is_judged_over_his_teams_next_games_with_its_own_source():
    found = windows([event()], standing=[standing()], report=None, schedule=SCHEDULE, now=NOW, n=4)
    assert found == {event().key: Window(event().key, "Sam Starman", "FOX", FOX_NEXT_4, POST)}


def test_a_night_absence_with_his_may_miss_behind_it_takes_its_window():
    for kind in ("starter_out", "rostered_out"):
        e = event(kind)
        (w,) = windows(
            [e], standing=[standing()], report=None, schedule=SCHEDULE, now=NOW, n=2
        ).values()
        assert (w.event, w.source, w.games) == (e.key, POST, FOX_NEXT_4[:2])


def test_a_starter_out_the_report_still_lists_out_takes_the_report_as_its_source():
    listed = report(("Sam Starman", "FOX", 8, "Doubtful"))
    (w,) = windows(
        [event("starter_out")], standing=[], report=listed, schedule=SCHEDULE, now=NOW, n=4
    ).values()
    assert w.source == MissSource(
        "report", REPORT.published, REPORT.url, "Doubtful: Injury/Illness - Ankle"
    )
    assert (w.games, w.listed) == (FOX_NEXT_4, True)


def test_no_window_without_a_may_miss_or_the_report_listing_him_out_for_one_of_its_games():
    tonight_only = report(("Sam Starman", "FOX", 5, "Out"))  # a game already over
    questionable = report(("Sam Starman", "FOX", 6, "Questionable"))
    someone_else = report(("Other Guy", "FOX", 6, "Out"))
    for r in (None, tonight_only, questionable, someone_else):
        assert (
            windows([event("starter_out")], standing=[], report=r, schedule=SCHEDULE, now=NOW, n=4)
            == {}
        )
    # A rostered_out (Yahoo's status) has no window of its own, the report aside.
    listed = report(("Sam Starman", "FOX", 6, "Out"))
    assert (
        windows(
            [event("rostered_out")], standing=[], report=listed, schedule=SCHEDULE, now=NOW, n=4
        )
        == {}
    )
    # Nor has an event that is no absence, or a may_miss of another player.
    assert (
        windows(
            [event("breakout")], standing=[standing()], report=None, schedule=SCHEDULE, now=NOW, n=4
        )
        == {}
    )
    assert (
        windows(
            [event()], standing=[standing(person=1)], report=None, schedule=SCHEDULE, now=NOW, n=4
        )
        == {}
    )


def test_the_report_naming_his_return_cuts_the_window_before_that_game():
    back = report(("Sam Starman", "FOX", 6, "Out"), ("Sam Starman", "FOX", 9, "Probable"))
    (w,) = windows(
        [event()], standing=[standing()], report=back, schedule=SCHEDULE, now=NOW, n=4
    ).values()
    assert (w.games, w.returns) == (FOX_NEXT_4[:2], date(2026, 12, 9))
    available = report(("Sam Starman", "FOX", 6, "Available"))
    (w,) = windows(
        [event()], standing=[standing()], report=available, schedule=SCHEDULE, now=NOW, n=4
    ).values()
    assert (w.games, w.returns) == ((), date(2026, 12, 6))


def test_a_return_listed_for_a_game_before_the_window_does_not_cut_it():
    # Probable for last night's game (5 Dec, over before NOW), hurt in it, then a post: the
    # report's row for that game names no return from this absence.
    before = report(("Sam Starman", "FOX", 5, "Probable"))
    (w,) = windows(
        [event()], standing=[standing()], report=before, schedule=SCHEDULE, now=NOW, n=4
    ).values()
    assert (w.games, w.returns) == (FOX_NEXT_4, None)


def test_a_window_is_listed_only_when_the_injury_report_lists_him_out_or_doubtful():
    def one(m: MayMiss, r: InjuryReport | None = None) -> Window:
        (w,) = windows([event()], standing=[m], report=r, schedule=SCHEDULE, now=NOW, n=4).values()
        return w

    said = MissSource("report", REPORT.published, REPORT.url, "Out: Injury/Illness - Ankle")
    # Only a post says it: not listed, even with the report out for a game already over.
    assert one(standing()).listed is False
    assert one(standing(), report(("Sam Starman", "FOX", 5, "Out"))).listed is False
    assert one(standing(), report(("Sam Starman", "FOX", 6, "Questionable"))).listed is False
    # The report its source, a report listing him since it was raised, or the report the
    # pass read listing him Out or Doubtful for one of its games.
    assert one(standing(said)).listed is True
    assert one(replace(standing(), listed=True)).listed is True
    assert one(standing(), report(("Sam Starman", "FOX", 8, "Doubtful"))).listed is True


def test_with_no_schedule_kept_a_window_has_no_game():
    (w,) = windows(
        [event()], standing=[standing()], report=None, schedule=(), now=NOW, n=4
    ).values()
    assert (w.games, w.returns) == ((), None)


def test_a_candidates_games_in_the_window_leave_out_those_the_report_lists_him_out_for():
    w = Window("k", "Sam Starman", "FOX", FOX_NEXT_4, POST)
    hurt = report(("Ben Backup", "FOX", 8, "Out"), ("Ben Backup", "FOX", 9, "Doubtful"))
    assert his_games(w, "Ben Backup", hurt) == (FOX_NEXT_4[0], FOX_NEXT_4[3])
    unsure = report(("Ben Backup", "FOX", 8, "Questionable"), ("Ben Backup", "OWL", 6, "Out"))
    assert his_games(w, "Ben Backup", unsure) == FOX_NEXT_4
    assert his_games(w, "Ben Backup", None) == FOX_NEXT_4


GP = {"PG": (30, 82), "G": (60, 82), "C": (20, 82), "Util": (40, 82)}


def test_each_slot_types_pace_is_the_roto_planners_against_its_max_games():
    league = replace(make_league(), season_start=date(2026, 10, 20), season_end=date(2027, 4, 12))
    fraction = 47 / 174  # 6 Dec: 47 of the season's 174 days
    paces = slot_paces(GP, league, date(2026, 12, 6), 0.03)
    assert paces == (
        SlotPace("PG", 30, 82, round(fraction * 82), True),
        SlotPace("G", 60, 82, round(fraction * 82), True),
        SlotPace("C", 20, 82, round(fraction * 82), False),
        SlotPace("Util", 40, 82, round(fraction * 82), True),
    )
    limit = fraction + 0.03  # by hand: PG's 30 of 82 is over it, C's 20 of 82 is not
    assert (limit < 30 / 82, limit < 20 / 82) == (True, False)
    assert slot_paces({}, league, date(2026, 12, 6), 0.03) == ()
    assert slot_paces(GP, make_league(), date(2026, 12, 6), 0.03) == ()  # no season dates


PACES = (
    SlotPace("PG", 30, 82, 22, True),
    SlotPace("G", 60, 82, 22, True),
    SlotPace("F", 10, 82, 22, False),
    SlotPace("C", 20, 82, 22, False),
    SlotPace("Util", 40, 82, 22, True),
)


def test_his_games_count_only_where_a_slot_type_he_fills_is_within_pace():
    assert counted(3, PACES, ("PG", "SG")) == 0  # PG, G and Util all over pace
    assert counted(3, PACES, ("SG", "SF")) == 3  # F within pace
    assert counted(3, PACES, ("PF",)) == 3
    assert counted(3, PACES, ("C",)) == 3
    assert counted(3, (), ("C",)) is None  # pace not known
