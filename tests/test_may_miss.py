"""The may_miss event (engine/may_miss.py, events.may_miss_events): raised by the injury report
or a post, standing across nights until he plays, the report clears him, or 14 days pass.
Players and backups are made up; the teams are NBA tricodes, as the report and box scores
give them."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.engine import may_miss
from lineups_agent.engine.events import may_miss_events
from lineups_agent.engine.hints import Hint
from lineups_agent.models import (
    Backup,
    Beneficiaries,
    Gain,
    InjuryReport,
    InjuryRow,
    MayMiss,
    MissSource,
    NbaBoxScore,
    NbaGame,
    NbaPlayerLine,
    SocialPost,
    WhoGains,
)

ET = ZoneInfo("America/New_York")
ALEX, BEN = 9001, 9002
PUBLISHED = datetime(2026, 12, 6, 7, 30, tzinfo=ET)
ACCOUNTS = ("UnderdogNBA", "ShamsCharania", "redrock_bball")
URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-06_07_30AM.pdf"


def gain(name: str) -> Gain:
    return Gain(
        9100, name, 5, 9, "medium", 9.5, 0.03, 6.0, 2.0, 1.5, 0.4, 0.2, 1.1, 0.8, 0.04, None
    )


def entry(pid: int = ALEX, player: str = "Alex Fakename", team: str = "MIL") -> WhoGains:
    found = Beneficiaries(
        (player,),
        "learned",
        (gain("Carl Backupson"),),
        "learned from 5 games",
        backups=(Backup(9200, "Dan Benchley", "C", 12.0, 0, 0),),
    )
    return WhoGains(pid, player, team, found, 5, 9, 4, 20, "medium")


REGULARS = (entry(), entry(BEN, "Ben Madeup", "DAL"))


def row(player="Alex Fakename", team="MIL", status="Out", day=6, reason="Injury - Ankle"):
    return InjuryRow(player, team, date(2026, 12, day), status, reason)


def report(*rows: InjuryRow, at: datetime = PUBLISHED) -> InjuryReport:
    return InjuryReport(at, URL, rows)


def post(text: str, at: datetime, author: str = "UnderdogNBA", source: str = "x") -> SocialPost:
    return SocialPost(source, author, "2129087793553117328", text, "https://x.com/p", at)


def line(pid: int, minutes: float, team: str = "MIL") -> NbaPlayerLine:
    played = minutes > 0
    return NbaPlayerLine(
        pid, "x", team, True, None, "ACTIVE" if played else "INACTIVE", None, None, False,
        played, minutes, *([0] * 13),
    )  # fmt: skip


def box(gid: str, tip: datetime, *players: NbaPlayerLine, status: int = 3) -> NbaBoxScore:
    game = NbaGame(gid, status, "Final", 4, "", tip.astimezone(UTC), "MIL", "BOS")
    return NbaBoxScore(game, players)


def update(standing=(), *, rep=None, posts=(), games=(), now=PUBLISHED, regulars=REGULARS):
    return may_miss.update(
        standing, regulars, report=rep, posts=posts, accounts=ACCOUNTS, games=games, now=now
    )


NIGHT1 = PUBLISHED + timedelta(hours=12)  # his team's next game tips the evening after
NIGHT2 = NIGHT1 + timedelta(days=1)


# --- raised -------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["Out", "Doubtful"])
def test_the_report_listing_a_regular_out_or_doubtful_for_his_next_game_raises_it(status):
    (m,) = update(rep=report(row(status=status, reason="Injury/Illness - Right MCL Sprain")))
    assert (m.person_id, m.player, m.team) == (ALEX, "Alex Fakename", "MIL")
    assert m.source == MissSource(
        "report", PUBLISHED, URL, f"{status}: Injury/Illness - Right MCL Sprain"
    )
    assert m.since == PUBLISHED and m.listed and m.missed == ()


@pytest.mark.parametrize("status", ["Questionable", "Probable", "Available"])
def test_a_report_status_that_does_not_say_he_misses_raises_nothing(status):
    assert update(rep=report(row(status=status))) == ()


def test_only_his_teams_next_game_counts_and_only_a_regular_of_that_team():
    rep = report(
        row(status="Out", day=7),  # a later game, listed first
        row(status="Questionable", day=6),
        row(player="Ben Madeup", team="MIL"),  # a regular of DAL, not MIL
        row(player="Ed Nobody", team="MIL"),  # no regular at all
        row(player="Ben Madeup", team="DAL", day=8),  # DAL's next game, out
    )
    (m,) = update(rep=rep)
    assert (m.player, m.team) == ("Ben Madeup", "DAL")


IRVINGLIKE = (
    "May: Ben Madeup suffered a back contusion after diving into the stands for a loose ball. "
    "Madeup had 16 PTS on 6-19 FG in 30 MIN tonight."
)


def test_a_post_from_a_read_account_naming_a_regular_with_an_injury_word_raises_it():
    at = datetime(2026, 12, 5, 5, 37, tzinfo=UTC)
    (m,) = update(posts=(post(IRVINGLIKE, at),), now=at)
    assert (m.player, m.team, m.listed) == ("Ben Madeup", "DAL", False)
    assert m.source == MissSource("post", at, "2129087793553117328", IRVINGLIKE, "UnderdogNBA")


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename (ankle) is OUT tonight",
        "Alex Fakename won’t return with a hamstring issue",
        "Alex Fakename left the game",
        "Alex Fakename is day-to-day",
        "Alex Fakename will get an MRI",
        "Alex Fakename sprained his ankle",
    ],
)
def test_each_injury_word_raises_it_whole_and_in_any_case(text):
    assert [m.player for m in update(posts=(post(text, PUBLISHED),))] == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename is questionable tonight",
        "Alex Fakename will play and is available",
        "Alex Fakename worked out-of-position minutes",  # out only inside a word
        "Alex Fakename: workout went well",
        "Alex Fakename strainer",
    ],
)
def test_a_post_without_an_injury_word_raises_nothing(text):
    assert update(posts=(post(text, PUBLISHED),)) == ()


@pytest.mark.parametrize(
    "author, source",
    [("someone_else", "x"), ("UnderdogNBA", "bluesky"), ("r/fantasybball", "reddit")],
)
def test_a_post_from_another_account_or_source_raises_nothing(author, source):
    assert update(posts=(post("Alex Fakename (ankle) is out", PUBLISHED, author, source),)) == ()


def test_a_read_account_matches_in_any_case():
    text = "Alex Fakename (ankle) is out"
    assert len(update(posts=(post(text, PUBLISHED, "underdognba"),))) == 1


def test_news_he_has_already_played_through_raises_nothing():
    played = box("g1", PUBLISHED + timedelta(hours=12), line(ALEX, 30))
    assert update(rep=report(row()), games=(played,), now=NIGHT2) == ()
    # A game that tipped before the news is not playing through it.
    before = box("g0", PUBLISHED - timedelta(hours=8), line(ALEX, 30))
    assert len(update(rep=report(row()), games=(before,))) == 1


# --- standing -----------------------------------------------------------------------------------


def raised() -> MayMiss:
    (m,) = update(rep=report(row()))
    return m


def test_it_stands_the_next_night_with_each_game_he_missed_counted_once():
    m = raised()
    missed = box("g1", NIGHT1, line(ALEX, 0), line(9100, 34))
    absent = replace(box("g2", NIGHT2), players=(line(9100, 30),))  # not in the box at all
    earlier = box("g0", PUBLISHED - timedelta(hours=8), line(9100, 20))  # before it was raised
    live = box("g3", NIGHT2 + timedelta(days=1), status=2)  # not final yet
    other = replace(missed, game=replace(missed.game, game_id="g4", home="NYK", away="BOS"))
    (after,) = update((m,), games=(missed, earlier, live, other), now=NIGHT1 + timedelta(hours=4))
    assert after.missed == ("g1",) and after.source == m.source and after.since == m.since
    (later,) = update((after,), games=(absent,), now=NIGHT2 + timedelta(hours=4))
    assert later.missed == ("g1", "g2")  # counted over the nights, once each


def test_a_game_he_played_before_a_later_source_raised_it_again_is_no_game_missed():
    at = PUBLISHED - timedelta(days=2)
    (m,) = update(posts=(post("Alex Fakename (ankle) is out", at),), now=at)
    played = box("g1", at + timedelta(hours=12), line(ALEX, 28))  # read only now
    (again,) = update((m,), rep=report(row()), games=(played,))
    assert again.since == at and again.source.kind == "report" and again.missed == ()


def test_a_night_he_plays_ends_it():
    m = raised()
    played = box("g1", NIGHT1, line(ALEX, 24))
    assert update((m,), games=(played,), now=NIGHT1 + timedelta(hours=4)) == ()
    dnp = box("g1", NIGHT1, replace(line(ALEX, 0), played=True))  # no minutes: not played
    assert len(update((m,), games=(dnp,), now=NIGHT1 + timedelta(hours=4))) == 1


def test_fourteen_days_without_a_source_or_a_game_end_it():
    m = raised()
    assert len(update((m,), now=PUBLISHED + timedelta(days=14) - timedelta(seconds=1))) == 1
    assert update((m,), now=PUBLISHED + timedelta(days=14)) == ()


def test_a_later_source_keeps_it_standing_from_its_own_time_with_its_first_time_kept():
    m = raised()
    later = PUBLISHED + timedelta(days=10)
    (again,) = update((m,), rep=report(row(day=16), at=later), now=later)
    assert again.since == PUBLISHED and again.source.at == later
    assert len(update((again,), now=PUBLISHED + timedelta(days=20))) == 1
    assert update((again,), now=later + timedelta(days=14)) == ()


def test_a_later_post_keeps_it_listed_by_the_report():
    later = PUBLISHED + timedelta(hours=3)
    (m,) = update((raised(),), posts=(post("Alex Fakename (ankle) is out", later),), now=later)
    assert m.listed and m.source.kind == "post"


def test_an_older_source_than_the_one_it_stands_on_changes_nothing():
    m = raised()
    old = post("Alex Fakename (ankle) is out", PUBLISHED - timedelta(hours=2))
    assert update((m,), posts=(old,)) == (m,)


def test_a_report_after_a_post_marks_it_listed_and_keeps_it():
    at = PUBLISHED - timedelta(hours=6)
    (m,) = update(posts=(post("Alex Fakename (ankle) is out", at),), now=at)
    assert not m.listed
    (listed,) = update((m,), rep=report(row()))
    assert listed.listed and listed.since == at and listed.source.kind == "report"


@pytest.mark.parametrize("status", ["Available", "Probable"])
def test_a_later_report_that_clears_him_ends_it(status):
    m = raised()
    later = PUBLISHED + timedelta(days=1)
    (ended,) = update((m,), rep=report(row(status=status, day=7), at=later), now=later)
    assert ended.ended == later and may_miss.still_standing((ended,)) == ()


def test_a_later_report_that_still_has_him_questionable_keeps_it():
    m = raised()
    later = PUBLISHED + timedelta(days=1)
    assert (
        len(
            may_miss.still_standing(
                update((m,), rep=report(row(status="Questionable", day=7), at=later), now=later)
            )
        )
        == 1
    )


def test_a_later_report_that_drops_him_after_listing_him_ends_it():
    m = raised()
    later = PUBLISHED + timedelta(days=1)
    teammate = row(player="Fred Other", day=7)
    (ended,) = update((m,), rep=report(teammate, at=later), now=later)
    assert ended.ended == later and may_miss.still_standing((ended,)) == ()
    # A report with no line of his team's says nothing of him.
    elsewhere = row(player="Fred Other", team="BOS", day=7)
    assert (
        len(may_miss.still_standing(update((m,), rep=report(elsewhere, at=later), now=later))) == 1
    )


def test_a_report_that_never_listed_him_does_not_end_a_posts_may_miss():
    at = PUBLISHED - timedelta(hours=6)
    (m,) = update(posts=(post("Alex Fakename (ankle) is out", at),), now=at)
    teammate = row(player="Fred Other")
    assert update((m,), rep=report(teammate)) == (m,)


def test_a_report_no_later_than_its_source_clears_nothing():
    later = PUBLISHED + timedelta(hours=1)
    (m,) = update(posts=(post("Alex Fakename (ankle) is out", later),), now=later)
    assert update((m,), rep=report(row(status="Available")), now=later) == (m,)


def test_one_no_longer_a_regular_of_that_team_ends():
    m = raised()
    assert update((m,), regulars=(entry(BEN, "Ben Madeup", "DAL"),)) == ()
    traded = (entry(team="BOS"),)
    assert update((m,), regulars=traded) == ()


def test_the_standing_come_back_by_team_then_name():
    rep = report(row(), row(player="Ben Madeup", team="DAL"))
    assert [m.team for m in update(rep=rep)] == ["DAL", "MIL"]


# --- kept in state ------------------------------------------------------------------------------


def test_one_reads_back_from_its_json_as_it_was():
    at = datetime(2026, 12, 5, 5, 37, tzinfo=UTC)
    (m,) = update(posts=(post(IRVINGLIKE, at),), now=at)
    m = replace(m, missed=("g1",))
    assert may_miss.from_json(may_miss.to_json(m)) == m
    assert may_miss.from_json(may_miss.to_json(raised())) == raised()


def test_a_json_of_another_shape_is_refused():
    raw = may_miss.to_json(raised())
    with pytest.raises(ValueError):
        may_miss.from_json({**raw, "source": {**raw["source"], "kind": "tweet"}})
    with pytest.raises(KeyError):
        may_miss.from_json({k: v for k, v in raw.items() if k != "listed"})


# --- as events ----------------------------------------------------------------------------------


def test_its_event_has_the_maps_backups_then_the_owners_hints_and_its_source():
    m = replace(raised(), missed=("g1", "g2"))
    hint = Hint(1, "Alex Fakename", "Gus Hinted", team="MIL")
    other = Hint(2, "Alex Fakename", "Hal Elsewhere", team="BOS")
    (e,) = may_miss_events((m,), REGULARS, (hint, other))
    assert (e.kind, e.player, e.person_id, e.team) == ("may_miss", "Alex Fakename", ALEX, "MIL")
    assert e.key == f"may_miss:{ALEX}:2026-12-06"
    assert e.beneficiaries == ("Carl Backupson", "Dan Benchley", "Gus Hinted")
    assert e.hinted == ("Gus Hinted",) and e.gains == REGULARS[0].found
    assert e.reason == (
        "may miss his team's next games, 2 games missed; NBA injury report of 06 Dec 07:30 ET: "
        "Out: Injury - Ankle"
    )


def test_a_posts_event_names_the_post_and_a_first_game_missed():
    at = datetime(2026, 12, 5, 5, 37, tzinfo=UTC)
    (m,) = update(posts=(post("Ben Madeup (back)  is\tout", at),), now=at)
    (e,) = may_miss_events((replace(m, missed=("g1",)),), REGULARS, ())
    assert e.reason == (
        "may miss his team's next games, 1 game missed; post 2129087793553117328 by "
        'UnderdogNBA (05 Dec 05:37 UTC): "Ben Madeup (back) is out"'
    )
    (fresh,) = may_miss_events((m,), REGULARS, ())
    assert fresh.reason.startswith("may miss his team's next games, no game missed yet; ")


def test_one_with_no_entry_in_the_map_is_no_event():
    assert may_miss_events((raised(),), (entry(BEN, "Ben Madeup", "DAL"),), ()) == ()


# --- fix round 1 (#157) -------------------------------------------------------------------------


def test_one_pass_with_the_report_and_a_later_post_keeps_the_first_time_and_listed():
    """One pass's sources count in time order, whatever order they come in."""
    p = post("Alex Fakename (ankle) is out", PUBLISHED + timedelta(hours=2))
    (m,) = update(rep=report(row()), posts=(p,), now=PUBLISHED + timedelta(hours=2))
    assert m.since == PUBLISHED and m.listed and m.source.kind == "post"


def test_its_event_keeps_its_key_while_a_later_source_stands_it_on_the_next_night():
    m = raised()
    (first,) = may_miss_events((m,), REGULARS, ())
    later = PUBLISHED + timedelta(days=1, hours=2)
    (m2,) = update((m,), posts=(post("Alex Fakename (ankle) is out again", later),), now=later)
    (second,) = may_miss_events((m2,), REGULARS, ())
    assert m2.source.at == later and second.key == first.key == f"may_miss:{ALEX}:2026-12-06"


def test_a_kept_post_does_not_bring_back_one_a_report_dropped():
    """R1 lists him Out; a post after it; R2 drops him. The night's passes still hold the post
    and the cached R2: it stays ended. A post after R2 raises it afresh."""
    m = raised()
    p = post("Alex Fakename (ankle) is out tonight", PUBLISHED + timedelta(hours=1))
    (m,) = update((m,), posts=(p,), now=PUBLISHED + timedelta(hours=1))
    assert m.listed and m.source.kind == "post"
    r2 = report(row(player="Fred Other"), at=PUBLISHED + timedelta(hours=6))
    now = PUBLISHED + timedelta(hours=6)
    found = update((m,), rep=r2, posts=(p,), now=now)
    assert may_miss.still_standing(found) == ()
    later = now + timedelta(minutes=30)
    again = update(found, rep=r2, posts=(p,), now=later)
    assert may_miss.still_standing(again) == () and again == found
    fresh = post("Alex Fakename re-aggravated it, out", now + timedelta(hours=1))
    (back,) = update(again, rep=r2, posts=(p, fresh), now=later + timedelta(hours=1))
    assert back.ended is None and back.since == fresh.posted_at and not back.listed


def test_an_ended_one_is_forgotten_after_fourteen_days():
    later = PUBLISHED + timedelta(hours=6)
    found = update((raised(),), rep=report(row(status="Available"), at=later), now=later)
    assert len(update(found, now=later + timedelta(days=14) - timedelta(seconds=1))) == 1
    assert update(found, now=later + timedelta(days=14)) == ()


def test_an_ended_one_reads_back_from_its_json_as_it_was():
    later = PUBLISHED + timedelta(hours=6)
    (ended,) = update((raised(),), rep=report(row(status="Available"), at=later), now=later)
    assert may_miss.from_json(may_miss.to_json(ended)) == ended
    (e,) = may_miss_events(may_miss.still_standing((raised(), ended)), REGULARS, ())
    assert e.reason.startswith("may miss")


@pytest.mark.parametrize(
    "text",
    [
        "Bucks starters: Alex Fakename, Ben Madeup. Fred Other out.",
        "Alex Fakename (ankle sprain) will play Saturday.",
        "Alex Fakename (ankle sprain) is available tonight",
        "Alex Fakename (soreness) has been upgraded",
        "Bucks starters:\nAlex Fakename\nBen Madeup\n\nOut: Fred Other",
    ],
)
def test_a_post_raises_only_a_regular_its_own_sentence_says_is_hurt_and_not_playing(text):
    regs = (*REGULARS[:1], entry(BEN, "Ben Madeup", "MIL"))
    assert update(posts=(post(text, PUBLISHED),), regulars=regs) == ()


@pytest.mark.parametrize(
    "text, raised_",
    [
        ("Bucks starters: Ben Madeup. Alex Fakename out.", ["Alex Fakename"]),
        ("Bucks: Alex Fakename will play! Ben Madeup is out.", ["Ben Madeup"]),
        ("Bucks: Alex Fakename starts; Ben Madeup (ankle) out", ["Ben Madeup"]),
        ("Bucks news. Fakename (ankle) out vs. Boston. Madeup plays.", ["Alex Fakename"]),
        ("Out vs. Boston: Alex Fakename (ankle)", ["Alex Fakename"]),
        ("Ben Madeup Jr. (knee) out", ["Ben Madeup Jr."]),
        ("Ben Madeup Jr. is questionable. Madeup (knee) out", ["Ben Madeup Jr."]),
        ("Out: A. Fakename (ankle)", ["Alex Fakename"]),
        ("B. Madeup Jr. (knee) out", ["Ben Madeup Jr."]),
    ],
)
def test_a_post_raises_a_regular_named_in_a_sentence_saying_he_is_out(text, raised_):
    suffix = "Jr." in text
    ben = entry(BEN, "Ben Madeup Jr." if suffix else "Ben Madeup", "MIL")
    found = update(posts=(post(text, PUBLISHED),), regulars=(REGULARS[0], ben))
    assert [m.player for m in found] == raised_


def test_a_source_at_the_time_of_the_report_that_ended_it_stays_ended():
    later = PUBLISHED + timedelta(hours=6)
    found = update((raised(),), rep=report(row(status="Available"), at=later), now=later)
    same = post("Alex Fakename (ankle) is out", later)
    assert may_miss.still_standing(update(found, posts=(same,), now=later)) == ()


# --- the sentence rule: whose sentence, and what it says ----------------------------------------

MIL2 = (REGULARS[0], entry(BEN, "Ben Madeup", "MIL"))


def said(text: str, regulars=MIL2) -> list[str]:
    return [m.player for m in update(posts=(post(text, PUBLISHED),), regulars=regulars)]


@pytest.mark.parametrize(
    "word",
    [
        "will play",
        "is playing",
        "expected to play",
        "cleared to play",
        "available",
        "probable",
        "upgraded",
    ],
)
def test_each_plays_word_says_he_plays_whatever_injury_the_sentence_names(word):
    assert said(f"Alex Fakename (ankle sprain) {word} Saturday") == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename (calf strain) is not available tonight.",
        "Alex Fakename (calf) will not be available Saturday.",
        "Alex Fakename won't play Saturday",
        "Alex Fakename will not play Saturday",
        "Alex Fakename can't play tonight",
        "Alex Fakename cannot play tonight",
        "Alex Fakename isn't playing tonight",
        "Alex Fakename is never expected to play again this season",
    ],
)
def test_a_negated_plays_word_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "phrase",
    [
        "not listed on injury report",
        "not on injury report",
        "not on the injury report",
        "off the injury report",
        "removed from the injury report",
    ],
)
def test_off_the_injury_report_he_plays(phrase):
    assert said(f"Alex Fakename (ankle sprain) {phrase} for Sunday.") == []


def test_the_injury_reports_name_names_no_injury():
    assert said("Bucks injury report: Alex Fakename (ankle) questionable") == []


@pytest.mark.parametrize(
    "idiom",
    [
        "fouled out",
        "foul out",
        "fouls out",
        "fouling out",
        "time out",
        "plays out",
        "busted out",
        "broke out",
        "out of his",
        "streamed out",
        "stretching it out",
    ],
)
def test_an_idioms_out_says_nothing(idiom):
    assert said(f"Alex Fakename {idiom} again") == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename is in danger of fouling out",
        "Alex Fakename hasn't played a game without fouling out",
    ],
)
def test_fouling_out_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename will play tonight. Bo Fakename (ankle) is out.",  # another Fakename
        "Alex Fakename will play. Alan Fakename (ankle) is out.",  # his first name's initial
        "Alex Fakename will play. Smith-Fakename (ankle) is out",  # a longer surname
    ],
)
def test_a_sentence_naming_another_player_of_his_surname_is_not_his(text):
    assert said(text, REGULARS) == []


def test_a_possessive_names_him():
    assert said("Alex Fakename's ankle sprain will keep him out Saturday.") == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text", ["BEN MADEUP JR. OUT TONIGHT (KNEE)", "Ben Madeup jr. (knee) is out"]
)
def test_a_suffix_in_any_case_does_not_end_his_sentence(text):
    regulars = (REGULARS[0], entry(BEN, "Ben Madeup Jr.", "MIL"))
    assert said(text, regulars) == ["Ben Madeup Jr."]


@pytest.mark.parametrize(
    "text, raised_",
    [
        ("Bucks: Alex Fakename (ankle) out, Ben Madeup (knee) probable.", ["Alex Fakename"]),
        ("Bucks: Alex Fakename (ankle) - OUT, Ben Madeup (knee) - available", ["Alex Fakename"]),
        ("Alex Fakename is out, Ben Madeup is a fringe stream", ["Alex Fakename"]),
        ("Out tonight: Alex Fakename, Ben Madeup", ["Alex Fakename", "Ben Madeup"]),
        ("Out: Fred Other, Alex Fakename and Ben Madeup", ["Alex Fakename", "Ben Madeup"]),
        ("Out: Fred Other (knee), Alex Fakename (ankle)", ["Alex Fakename"]),
        ("Out: Ben Madeup (knee), Alex Fakename", ["Alex Fakename", "Ben Madeup"]),
        ("With a sprained ankle, Alex Fakename sits Saturday", ["Alex Fakename"]),
        ("Alex Fakename, who sprained his ankle Friday, will sit", ["Alex Fakename"]),
        ("sidelined again, Alex Fakename (ankle) misses Saturday", ["Alex Fakename"]),
        ("Alex Fakename (ankle) out, Fred Other (knee) probable", ["Alex Fakename"]),
        ("Ben Madeup gets a boost if Fred Other is out", []),
        ("Maybe Ben Madeup with Alex Fakename out", ["Alex Fakename"]),
        ("Bucks play Saturday with Alex Fakename (ankle) ruled out", ["Alex Fakename"]),
        ("Alex Fakename will sit, with an ankle sprain", ["Alex Fakename"]),
    ],
)
def test_each_player_of_a_sentence_has_his_own_part_of_it(text, raised_):
    assert said(text) == raised_


def test_a_suffix_in_lower_case_still_leaves_his_part_only_his_name():
    regulars = (REGULARS[0], entry(BEN, "Ben Madeup Jr.", "MIL"))
    assert said("Out: Fred Other, Ben Madeup jr.", regulars) == ["Ben Madeup Jr."]


@pytest.mark.parametrize(
    "word",
    [
        "with",
        "while",
        "so",
        "if",
        "when",
        "after",
        "but",
        "because",
        "since",
        "until",
        "though",
        "although",
    ],
)
def test_a_part_starting_with_a_word_of_its_own_is_the_player_it_names(word):
    assert said(f"Ben Madeup is a hold {word} Alex Fakename (ankle) is out") == ["Alex Fakename"]


def test_a_record_kept_before_ended_was_reads_back():
    raw = may_miss.to_json(raised())
    del raw["ended"]
    assert may_miss.from_json(raw) == raised()


# --- #158: lists with statuses, form talk, capitalised words that name nobody ------------------


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename (ankle) - Out, Ben Madeup (knee) - Questionable",
        "Ben Madeup (knee) - Questionable, Alex Fakename (ankle) - Out",
        "Out: Alex Fakename, Questionable: Ben Madeup",
        "Alex Fakename: Out, Ben Madeup: Questionable",
        "Alex Fakename (ankle) out, Ben Madeup (knee) GTD",
        "ALEX FAKENAME (ANKLE) - OUT, BEN MADEUP (KNEE) - QUESTIONABLE",
        "Alex Fakename (ankle) - out, Ben Madeup (knee) - Questionable",
    ],
)
def test_a_teammate_listed_questionable_or_gtd_in_the_same_list_is_not_raised(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename isn't playing well lately, sell high",
        "Alex Fakename can't play center, Ben Madeup starts",
        "Alex Fakename is not playing like a top-50 guy",
    ],
)
def test_a_negated_play_about_how_he_plays_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename will not play in tonight's game vs. Boston, sources say",
        "Alex Fakename won't play in Sunday's game",
        "Alex Fakename won't play for at least two weeks",
        "Alex Fakename won't play the rest of the season",
        "Alex Fakename will not play in Game 3",
        "Alex Fakename won't be playing on the second night of the back-to-back",
        "Alex Fakename won't play at Boston",
        "Alex Fakename won't play tonight vs. Boston",
        "Alex Fakename won't play until after the break",
        "Alex Fakename won't play\nBen Madeup starts",
        "Alex Fakename won't play wellness-protocol games",
    ],
)
def test_a_negated_play_says_he_is_out_whatever_game_words_follow(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename (knee, Achilles) out Saturday, Ben Madeup starts",
        "Alex Fakename (ankle, MRI pending) out Saturday, Ben Madeup starts",
        "Alex Fakename will miss Sunday's game with Achilles soreness, Ben Madeup starts",
        "Alex Fakename will miss Sunday's game with ACL soreness, Ben Madeup starts",
        "Alex Fakename will miss Sunday's game with MCL soreness, Ben Madeup starts",
        "Ruled out Saturday, Alex Fakename (ankle) will be re-evaluated, Ben Madeup starts",
        "Sidelined with a sprained ankle, Alex Fakename will miss Saturday, Ben Madeup starts",
        "Sidelined with MCL soreness, Alex Fakename will miss Saturday, Ben Madeup starts",
        "Ruled out Saturday (MCL sprain), Alex Fakename re-evaluated next week",
        "Out Saturday, Alex Fakename will be re-evaluated, Ben Madeup starts",
        "Doubtful Saturday, Alex Fakename will be re-evaluated, Ben Madeup starts",
        "Out officially, Alex Fakename (ankle) misses Saturday, Ben Madeup starts",
        "Alex Fakename (knee, Grade 2 sprain) out Saturday, Ben Madeup starts",
        "Alex Fakename exits, Achilles tightness, will not return",
        "Alex Fakename (knee, Achilles Tendon) out Saturday, Ben Madeup starts",
        "Alex Fakename (ankle, MRI Monday) out Saturday, Ben Madeup starts",
    ],
)
def test_his_injury_after_a_capitalised_word_that_names_nobody_raises_him(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "day", ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
)
def test_a_day_after_his_injury_word_names_nobody(day):
    assert said(f"Ruled out {day}, Alex Fakename (ankle) re-evaluated next week") == [
        "Alex Fakename"
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Ben Madeup starts, Out tonight: Fred Other",
        "Out tonight: Fred Other, Ben Madeup starts",
        "Ben Madeup starts, Doubtful for Saturday: Fred Other",
        "Ruled out: Fred Other, Ben Madeup starts",
        "Ben Madeup starts, Fridayson (knee) out",
        "Ben Madeup starts, Saturday: Fred Other out",
        "Outlaw (knee) out, Ben Madeup starts",
    ],
)
def test_a_status_starting_a_part_about_another_player_is_not_the_regulars(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "X-rays negative, Alex Fakename (ankle) questionable",
        "Alex Fakename (knee) questionable, MRI clean",
    ],
)
def test_a_test_result_opening_a_part_says_nothing_of_him(text):
    assert said(text) == []


def test_a_surname_ending_in_a_part_word_is_not_cut():
    regs = (REGULARS[0], entry(9003, "Rico Peraso", "OKC"))
    assert said("Rico Peraso (ankle) out Saturday", regs) == ["Rico Peraso"]


def test_a_name_with_an_apostrophe_is_a_bare_list_item():
    regs = (REGULARS[0], entry(9003, "Dal'on Testerly", "MIA"))
    assert said("Out tonight: Fred Other, Dal'on Testerly", regs) == ["Dal'on Testerly"]


def test_a_list_item_whose_next_item_starts_with_a_part_word_keeps_the_rest():
    regs = (REGULARS[0], entry(9003, "Jeremy Sotester", "SAS"))
    assert said("Alex Fakename, Sotester out tonight", regs) == ["Alex Fakename", "Jeremy Sotester"]


def test_a_regular_the_post_never_linked_is_never_raised():
    regs = (REGULARS[0], entry(9003, "Ned Holiday", "POR"))
    assert said("Holiday slate: Alex Fakename (ankle) out", regs) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename out, Ben Madeup starts :)",
        "Alex Fakename (ankle) out, 2) Ben Madeup starts",
        "Alex Fakename (ankle out, Ben Madeup starts",
    ],
)
def test_a_parenthesis_that_closes_nothing_opened_before_the_comma_still_cuts(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Ben Madeup starts, Saturday vs Boston: Fred Other (knee) out",
        "Ben Madeup scored 30, Sunday night Fred Other (ankle) was ruled out",
        "Ben Madeup will start Saturday, Achilles soreness rules Fred Other out",
        "Ben Madeup starts, ACL tear for Fred Other, out for the season",
    ],
)
def test_a_word_that_names_nobody_opening_a_part_about_another_is_not_the_regulars(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Out of nowhere, Alex Fakename dropped 40 on Boston",
        "Out of the break, Alex Fakename is averaging 25 a night",
    ],
)
def test_out_of_opening_a_sentence_says_nothing_of_the_player_after_it(text):
    assert said(text) == []


def test_a_lead_word_after_the_sentence_opens_is_a_capital():
    assert said("Ben Madeup starts tonight, Doubtful he sees 30 minutes") == []


@pytest.mark.parametrize(
    "text",
    [
        "Bucks injury report: Alex Fakename (out), Ben Madeup (questionable)",
        "Alex Fakename (ankle) out, Ben Madeup (GTD)",
        "Alex Fakename (ankle) - Out, Ben Madeup (knee) - Game Time Decision",
        "ALEX FAKENAME (ANKLE) - OUT, BEN MADEUP (KNEE) - GAME-TIME DECISION",
    ],
)
def test_a_teammates_status_in_parentheses_or_spelled_out_is_not_raised(text):
    assert said(text) == ["Alex Fakename"]


# --- #161: form talk, split negations, lists in parentheses ------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename can't play against bigger centers",
        "Alex Fakename can't play vs size",
        "Alex Fakename can't play vs. size, Ben Madeup closes",
        "Alex Fakename can't play versus length",
        "Alex Fakename can't play against the bigger teams",
        "Alex Fakename can't play this way",
        "Alex Fakename can't play today's style",
        "Alex Fakename can't play defense",
        "Alex Fakename can't play defence",
        "Alex Fakename can't play offense",
        "Alex Fakename isn't playing great",
        "Alex Fakename isn't playing good basketball",
        "Alex Fakename can't play the 5",
        "Alex Fakename can't play the four",
        "Alex Fakename isn't playing hard",
        "Alex Fakename won't play centre",
        "Alex Fakename can't play point",
        "Alex Fakename isn't expected to play well",
        "Alex Fakename isn't playing very well",
        "Alex Fakename doesn't play much",
        "Alex Fakename doesn't play big minutes",
        "Alex Fakename isn't playing badly",
        "Alex Fakename isn't playing poorly",
        "Alex Fakename won't really play like a starter",
    ],
)
def test_a_negated_play_about_his_form_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename won't play against the Celtics",
        "Alex Fakename won't play against Boston",
        "Alex Fakename won't play vs Boston",
        "Alex Fakename won't play vs. the Celtics",
        "Alex Fakename won't play versus Boston",
        "Alex Fakename won't play this week",
        "Alex Fakename won't play today's game",
        "Alex Fakename won't play at all",
        "Alex Fakename won't play Game 5",
        "Alex Fakename won't play the 2nd night",
    ],
)
def test_a_negated_play_before_a_game_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename won't really play Saturday",
        "Alex Fakename will not be able to play",
        "Alex Fakename is not going to be able to play Saturday",
        "Alex Fakename doesn't play tonight",
        "Alex Fakename doesn't play",
        "Alex Fakename has not played since",
        "Alex Fakename has not played since the break",
        "Alex Fakename hasn't played in a week",
        "Alex Fakename won't suit up Saturday",
        "Alex Fakename doesn't play Saturday",
        "Alex Fakename does not play on Saturday",
        "Alex Fakename didn't play in tonight's game",
        "Alex Fakename did not play in Game 3",
        "Alex Fakename wasn't playing tomorrow",
        "Alex Fakename never played today",
        "Alex Fakename doesn't play, sources say",
        "Alex Fakename (ankle) does not play",
        "Alex Fakename couldn't play Saturday",
        "Alex Fakename hadn't played Saturday",
        "Alex Fakename weren't playing tonight",
        "Alex Fakename wouldn't play tonight",
        "ALEX FAKENAME IS NEVER EXPECTED TO PLAY AGAIN",
        "Alex Fakename isn't suiting up tonight",
        "Alex Fakename is not expected to suit up Saturday",
        "Alex Fakename has not been able to play",
        "Alex Fakename won't even play Saturday",
        "Alex Fakename won't ever play again",
        "Alex Fakename is not set to play Saturday",
        "Alex Fakename is not slated to play Saturday",
        "Alex Fakename is not likely to play",
        "Alex Fakename is not yet cleared to play",
        "Alex Fakename won't be available",
    ],
)
def test_a_negation_words_before_the_play_still_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename won't miss and will play Saturday",
        "Alex Fakename is not only playing Saturday",
        "Not a lot to like, Alex Fakename to play Saturday",
        "Alex Fakename is not hurt so he can play",
    ],
)
def test_a_negation_of_something_else_before_a_play_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Bucks injury update (Alex Fakename out, Ben Madeup questionable)",
        "Bucks injury update (Alex Fakename: out, Ben Madeup: probable)",
        "Alex Fakename out (ankle, Ben Madeup starts :)",
        "Bucks update (Alex Fakename out, Fred Other probable)",
        "Bucks update (Fakename out, Madeup probable)",
    ],
)
def test_a_list_of_players_inside_parentheses_is_one_part_each(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Out of the lineup tonight, Alex Fakename will rest",
        "Out of action Saturday, Alex Fakename will rest",
        "Out of the lineup, Alex Fakename sits",
    ],
)
def test_out_of_the_lineup_opening_a_sentence_is_his(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename never played better",
        "Alex Fakename has never played better",
        "Alex Fakename hasn't played better all season",
        "Alex Fakename hasn't played worse all year",
        "Alex Fakename won't play heavy minutes Saturday",
        "Alex Fakename never played worse",
        "Alex Fakename isn't playing his best",
        "Alex Fakename never played so well",
        "Alex Fakename has never played at this level",
        "Alex Fakename doesn't play scared",
        "Alex Fakename isn't playing scared",
        "Alex Fakename doesn't play with energy",
        "Alex Fakename does not play with energy",
        "Alex Fakename didn't play when it mattered",
        "Alex Fakename didn't play until the 2nd quarter",
        "Alex Fakename didn't play because of foul trouble",
        "Alex Fakename didn't play the final 8 minutes",
        "Alex Fakename didn't play down the stretch",
        "Alex Fakename didn't play in OT",
        "Alex Fakename wasn't playing in crunch time",
        "Alex Fakename wouldn't play the 4th",
        "Alex Fakename didn't play after halftime",
        "Alex Fakename never played a minute in the 4th",
        "Alex Fakename didn't even play in the 4th",
        "Alex Fakename didn't really play in the 2nd half",
        "Alex Fakename didn't play in the second half",
        "Alex Fakename did not play in the 4th quarter",
        "Alex Fakename was not playing in crunch time",
        "Alex Fakename were not playing in Game",
        "Alex Fakename would not play the 4th",
        "Alex Fakename could not play through it",
        "Alex Fakename couldn't play through it",
        "Alex Fakename weren't playing in OT",
        "Alex Fakename hadn't played in OT",
        "Alex Fakename had not played in OT",
        "Alex Fakename didn't play last night",
        "Alex Fakename didn't play.",
        "Alex Fakename never played",
        "Alex Fakename shouldn't play tonight",
        "Alex Fakename should not play tonight",
    ],
)
def test_a_past_or_habitual_report_of_how_he_played_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename is never expected to play again",
        "Alex Fakename is never going to play again",
        "Alex Fakename will never be able to play again",
        "Alex Fakename is never set to play again",
        "Alex Fakename is never slated to play again",
        "Alex Fakename aren't playing again",
        "Alex Fakename haven't played since the break",
    ],
)
def test_a_negation_of_the_games_to_come_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text, raised_",
    [
        ("Alex Fakename (knee, Doc Rivers said) will not play Saturday", ["Alex Fakename"]),
        ("Alex Fakename (ankle, Ben Madeup starts) out tonight", ["Alex Fakename"]),
        ("Alex Fakename (ankle, per Ben Madeup) out tonight", ["Alex Fakename"]),
        ("Alex Fakename (ankle sprain, Ben Madeup to start) will play", []),
        ("Alex Fakename (knee, Head Coach) out", ["Alex Fakename"]),
        ("Bucks update (Fred Other out, Alex Fakename probable, Ben Madeup out)", ["Ben Madeup"]),
        ("Bucks update (Alex Fakename out, De'Aaron Other probable)", ["Alex Fakename"]),
        ("Sidelined (ankle, Fred Other said), Alex Fakename misses Saturday", ["Alex Fakename"]),
        ("Bucks update (Fred Other out, Ben Madeup out), Alex Fakename starts", ["Ben Madeup"]),
        (
            "Alex Fakename (knee, MRI Monday showed a sprain) will be re-evaluated",
            ["Alex Fakename"],
        ),
        ("Alex Fakename (knee, Achilles Tendon sprain) will be re-evaluated", ["Alex Fakename"]),
        (
            "Alex Fakename (knee, Grade 2 sprain per team doctor Fred Other) re-evaluated soon",
            ["Alex Fakename"],
        ),
    ],
)
def test_a_cut_inside_parentheses_leaves_what_follows_them_to_the_part_before(text, raised_):
    assert said(text) == raised_


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename won't play against his former team",
        "Alex Fakename won't play against his old team Saturday",
        "Alex Fakename won't play vs his former team",
        "Alex Fakename won't play against her former team",
        "Alex Fakename won't play against their rivals",
        "Alex Fakename won't play against any team this week",
        "Alex Fakename won't play against either Boston or New York",
        "Alex Fakename won't play any minutes Saturday",
        "Alex Fakename won't play much longer this season",
        "Alex Fakename won't play much this week",
        "Alex Fakename won't play much next week",
        "Alex Fakename won't play much tonight",
        "Alex Fakename will not play much this week",
        "Alex Fakename is not going to play much this week",
        "Alex Fakename won't play any more this season",
        "Alex Fakename can't play any more minutes",
        "Alex Fakename won't play either way",
        "Alex Fakename won't play any way Saturday",
        "Alex Fakename won't play against the",
        "Alex Fakename won't play the rest of the way",
    ],
)
def test_a_negated_play_before_a_team_or_a_time_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename can't play the way he used to",
        "Alex Fakename isn't playing much lately",
        "Alex Fakename can't play any better",
        "Alex Fakename can't play any worse",
        "Alex Fakename can't play any defense",
        "Alex Fakename won't play much",
        "Alex Fakename can't play pick-and-roll defense",
        "Alex Fakename isn't playing much this season",
        "Alex Fakename isn't playing much tonight",
        "Alex Fakename can't play much longer",
        "Alex Fakename can't play well.",
    ],
)
def test_a_negated_play_about_form_after_the_or_much_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename (ankle) doesn't play.",
        "Alex Fakename (ankle) does not play.",
        "Alex Fakename (ankle) doesn't play #Bucks",
        "Alex Fakename (ankle) doesn't play @UnderdogNBA",
        "Alex Fakename (ankle) doesn't play https://t.co/abc",
        "Alex Fakename (ankle) doesn't play 🙁",
        "Alex Fakename doesn't play - ankle",
        "Alex Fakename doesn't play — ankle",
        "Alex Fakename doesn't play – ankle",
        "Alex Fakename doesn't play tonight…",
        "Alex Fakename doesn't play…",
        'Alex Fakename doesn\'t play "tonight"',
        "Alex Fakename doesn't play (ankle)",
        "Alex Fakename doesn't play this weekend",
        "Alex Fakename didn't play on Saturday",
        "Alex Fakename didn't play the Saturday game",
        "Alex Fakename didn't play in Saturday's game",
        "Alex Fakename didn't play tonight's game.",
        "Alex Fakename didn't play Game 7",
        "Alex Fakename didn't play Saturday's game",
        "Alex Fakename didn't play in Game 7",
    ],
)
def test_a_habit_or_past_negation_with_its_stop_or_a_day_later_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename didn't play in tonight's fourth quarter",
        "Alex Fakename didn't play in Saturday's second half",
        "Alex Fakename didn't play tonight after halftime",
        "Alex Fakename didn't play in overtime Saturday",
        "Alex Fakename didn't play in OT tonight",
        "Alex Fakename didn't play the final minutes tonight",
        "Alex Fakename didn't play down the stretch tonight",
        "Alex Fakename didn't play much tonight",
        "Alex Fakename doesn't play back-to-backs - ankle",
        "Alex Fakename didn't play in Game",
        "Alex Fakename didn't play in the fourth tonight",
        "Alex Fakename didn't play in the 4th tonight",
        "Alex Fakename didn't play in garbage time tonight",
        "Alex Fakename didn't play in crunch time tonight",
        "Alex Fakename didn't play the final period Saturday",
        "Alex Fakename didn't play with energy tonight",
        "Alex Fakename didn't play up to his standard tonight",
        "Alex Fakename didn't play aggressively Saturday",
        "Alex Fakename didn't play to his potential tonight",
        "Alex Fakename didn't play the 4 tonight",
        "Alex Fakename doesn't play the 5 tonight",
        "Alex Fakename didn't play in the clutch tonight",
        "Alex Fakename doesn't play again until Friday",
        "Alex Fakename didn't play in in Game 7",
        "Alex Fakename didn't play this 4th tonight",
        "Alex Fakename didn't play tonight's second unit minutes",
        "Alex Fakename didn't play tonight until the final fourth quarter",
    ],
)
def test_a_past_negation_before_part_of_a_game_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played much this season",
        "Alex Fakename hasn't played much this season but should see minutes",
        "Alex Fakename hasn't played much this week",
        "Alex Fakename hasn't played up to his contract",
        "Alex Fakename hasn't played at this level before",
        "Alex Fakename hasn't played at an All-Star level",
        "Alex Fakename hasn't been playing at his best",
        "Alex Fakename and Ben Madeup haven't played together this season",
        "Alex Fakename has not played in the clutch",
        "Alex Fakename have not played for the fans",
        "Alex Fakename hasn't played this well",
        "Alex Fakename hasn't played a minute of defense",
        "Alex Fakename hasn't played this.",
        "Alex Fakename hasn't played in.",
    ],
)
def test_a_perfect_negation_about_how_he_plays_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played since",
        "Alex Fakename hasn't played.",
        "Alex Fakename has not played since Dec 1",
        "Alex Fakename hasn't played in 3 games",
        "Alex Fakename hasn't played in a month",
        "Alex Fakename hasn't played in an NBA game",
        "Alex Fakename hasn't played in over a week",
        "Alex Fakename hasn't played for two weeks",
        "Alex Fakename hasn't played in three games",
        "Alex Fakename hasn't played in four games",
        "Alex Fakename hasn't played in five games",
        "Alex Fakename hasn't played a game since November",
        "Alex Fakename hasn't played again",
        "Alex Fakename hasn't played yet",
        "Alex Fakename hasn't played this season",
        "Alex Fakename hasn't played this year",
        "Alex Fakename hasn't played this week",
        "Alex Fakename hasn't played this month",
        "Alex Fakename haven't played this series",
        "Alex Fakename have not played since",
    ],
)
def test_a_perfect_negation_of_his_games_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename will never play again",
        "Alex Fakename may never play again",
        "Alex Fakename might never play again",
        "Alex Fakename could never play again",
        "Alex Fakename won't play the.",
        "Alex Fakename won't play vs 76ers",
    ],
)
def test_a_forward_never_or_a_bare_the_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


def test_never_played_again_is_his_past():
    assert said("Alex Fakename never played again") == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played in weeks",
        "Alex Fakename hasn't played all season",
        "Alex Fakename hasn't played at all this season",
        "Alex Fakename hasn't played a single game this season",
        "Alex Fakename hasn't played in six games",
        "Alex Fakename hasn't played in ten straight games",
        "Alex Fakename hasn't played in 10 straight games",
        "Alex Fakename hasn't played in three consecutive games",
        "Alex Fakename hasn't played in the last five games",
        "Alex Fakename hasn't played in nearly two weeks",
        "Alex Fakename hasn't played in a long time",
        "Alex Fakename hasn't played for a while",
        "Alex Fakename hasn't played in a couple of weeks",
        "Alex Fakename hasn't played in a few weeks",
        "Alex Fakename hasn't played in the past 10 days",
    ],
)
def test_a_perfect_negation_over_a_span_of_games_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played in a back-to-back this season",
        "Alex Fakename hasn't played for a contender before",
        "Alex Fakename hasn't played this season like a star",
        "Alex Fakename hasn't played in two games like himself",
        "Alex Fakename hasn't played in two games this season like himself",
        "Alex Fakename hasn't played in a",
        "Alex Fakename hasn't played in 3",
        "Alex Fakename hasn't played in 3 straight",
        "Alex Fakename hasn't played in 2+ weeks",
        "Alex Fakename hasn't played in the 4th in three straight games",
        "Alex Fakename hasn't played in the 4th in 3 games",
        "Alex Fakename hasn't played at the 5 in weeks",
        "Alex Fakename hasn't played the 5 this season",
        "Alex Fakename hasn't played 30 in a game since November",
        "Alex Fakename hasn't played 30 all season",
        "Alex Fakename hasn't played in the 1st in a week",
        "Alex Fakename hasn't played over 30 minutes in two weeks",
        "Alex Fakename hasn't played while Smith was on the floor",
        "Alex Fakename hasn't played time",
        "Alex Fakename hasn't played while",
        "Alex Fakename hasn't played games like this in years",
        "Alex Fakename hasn't played all season like he did tonight",
        "Alex Fakename hasn't played a single minute in the 4th this season",
        "Alex Fakename hasn't played in a pinch",
        "Alex Fakename hasn't played in a Game 7 all season",
    ],
)
def test_a_perfect_negation_of_a_kind_of_game_or_part_of_one_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename didn't play tonight in the 4th",
        "Alex Fakename didn't play tonight in the fourth",
        "Alex Fakename didn't play tonight in garbage time",
        "Alex Fakename didn't play Saturday in crunch time",
        "Alex Fakename didn't play tonight with any energy",
        "Alex Fakename didn't play in Saturday's game in the 4th",
        "Alex Fakename didn't play tonight in the final minutes",
        "Alex Fakename didn't play tonight in the clutch",
        "Alex Fakename didn't play tonight like himself",
        "Alex Fakename didn't play Game 7 in the 4th",
        "Alex Fakename didn't play tonight until garbage time",
        "Alex Fakename didn't play tonight during the run",
        "Alex Fakename didn't play Saturday down 20",
        "Alex Fakename didn't play tonight in",
        "Alex Fakename didn't play the game the right way",
        "Alex Fakename didn't play the coach's game",
        "Alex Fakename didn't play the game 100%",
        "Alex Fakename didn't play vs size tonight",
        "Alex Fakename didn't play against his former team tonight",
        "Alex Fakename didn't play again",
        "Alex Fakename didn't play again in the 4th tonight",
        "Alex Fakename didn't play in Saturday's",
        "Alex Fakename doesn't play -10 every night",
        "Alex Fakename didn't play tonight aggressively",
        "Alex Fakename didn't play tonight the final minutes",
        "Alex Fakename didn't play tonight off the bench",
        "Alex Fakename didn't play Saturday for the final 8 minutes",
        "Alex Fakename didn't play again tonight up to his standard",
        "Alex Fakename didn't play against Boston tonight the final minutes",
        "Alex Fakename didn't play in Saturday's loss aggressively",
        "Alex Fakename didn't play the Saturday game at the 5",
        "Alex Fakename didn't play Saturday night with energy",
        "Alex Fakename didn't play tonight in OT",
        "Alex Fakename didn't play against the Celtics in Saturday's game in the 4th",
        "Alex Fakename didn't play tonight so Ben Madeup started the second half",
        "Alex Fakename didn't play tonight as well as he did Saturday",
        "Alex Fakename didn't play in Saturday's loss as well as he did Friday",
        "Alex Fakename didn't play in tonight's win as much as expected",
        "Alex Fakename didn't play again tonight as hard as he can",
        "Alex Fakename didn't play tonight with a sense of urgency",
        "Alex Fakename didn't play tonight with a minutes restriction",
        "Alex Fakename didn't play tonight because of foul trouble",
        "Alex Fakename didn't play tonight due to foul trouble",
        "Alex Fakename didn't play tonight following the break",
        "Alex Fakename didn't play Saturday for the rest of the game",
        "Alex Fakename didn't play tonight while Smith was in",
        "Alex Fakename didn't play tonight and still scored 20",
        "Alex Fakename didn't play tonight but scored 20 off the bench",
        "Alex Fakename didn't play tonight in Kerr's closing lineup",
        "Alex Fakename didn't play tonight to Kerr's liking",
        "Alex Fakename didn't play tonight at PF",
        "Alex Fakename didn't play tonight in Q4",
        "Alex Fakename didn't play tonight in the loss in the 4th",
        "Alex Fakename didn't play tonight in a blowout win until the 4th",
        "Alex Fakename didn't play tonight per usual in the 4th",
        "Alex Fakename didn't play tonight either way",
        "Alex Fakename didn't play vs Boston tonight in the 4th",
        "Alex Fakename didn't play at all tonight in the 4th",
        "Alex Fakename didn't play tonight in Boston",
        "Alex Fakename didn't play tonight in a 118-102 loss",
        "Alex Fakename didn't play tonight because of the rest",
        "Alex Fakename didn't play vs LeBron tonight",
        "Alex Fakename didn't play tonight looking sore",
        "Alex Fakename hasn't played in the last of the season",
        "Alex Fakename didn't play against Smith tonight",
    ],
)
def test_a_past_negation_with_part_of_a_game_or_form_after_its_day_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename doesn't play against the Boston Celtics on Saturday",
        "Alex Fakename doesn't play against the Celtics tomorrow",
        "Alex Fakename didn't play in Saturday's loss",
        "Alex Fakename didn't play in tonight's win over Boston",
        "Alex Fakename did not play in Sunday's loss to the Celtics",
        "Alex Fakename didn't play again tonight",
        "Alex Fakename didn't play at all tonight",
        "Alex Fakename did not play vs. Boston on Saturday",
        "Alex Fakename didn't play against Boston tonight",
        "Alex Fakename (ankle) didn't play in Saturday's loss",
        "Alex Fakename doesn't play vs Boston tonight",
        "Alex Fakename doesn't play vs 76ers Saturday",
        "Alex Fakename didn't play in tonight's matchup",
        "Alex Fakename didn't play in Saturday's contest",
        "Alex Fakename didn't play in tonight's win over the Celtics",
        "Alex Fakename didn't play tonight with an illness",
        "Alex Fakename didn't play tonight with illness",
        "Alex Fakename didn't play tonight with a sore ankle",
        "Alex Fakename didn't play tonight because of rest",
        "Alex Fakename didn't play tonight due to rest",
        "Alex Fakename didn't play tonight for a personal matter",
        "Alex Fakename didn't play tonight following a rest day",
        "Alex Fakename didn't play tonight for rest",
        "Alex Fakename didn't play tonight for personal reasons",
        "Alex Fakename didn't play tonight for load management",
        "Alex Fakename didn't play tonight because he was sick",
        "Alex Fakename didn't play tonight due to being ill",
        "Alex Fakename didn't play tonight either",
        "Alex Fakename didn't play Saturday night",
        "Alex Fakename didn't play tonight vs. the Celtics",
        "Alex Fakename didn't play tonight against the Celtics due to rest",
        "Alex Fakename didn't play again vs Boston tonight",
        "Alex Fakename didn't play tonight due to illness the team said",
        "Alex Fakename didn't play Saturday due to rest but played well Sunday",
        "Alex Fakename didn't play tonight vs boston",
        "Alex Fakename didn't play vs BOS tonight",
        "Alex Fakename didn't play against the Portland Trail Blazers on Saturday",
        "Alex Fakename doesn't play “tonight”",
    ],
)
def test_a_past_negation_of_a_games_day_after_a_team_or_before_a_reason_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "slot",
    ["in", "for", "at", "all", "the", "this", "last", "past", "nearly", "almost", "over", "a",
     "an", "single", "long", "couple", "nba", "of"],
)  # fmt: skip
def test_each_span_slot_word_before_a_span_of_games_says_he_is_out(slot):
    assert said(f"Alex Fakename hasn't played {slot} games") == ["Alex Fakename"]


@pytest.mark.parametrize(
    "count", ["two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "few", "11"]
)
def test_each_count_before_a_span_word_says_he_is_out(count):
    assert said(f"Alex Fakename hasn't played in {count} games") == ["Alex Fakename"]


@pytest.mark.parametrize("streak", ["straight", "consecutive"])
def test_each_streak_word_before_a_span_word_says_he_is_out(streak):
    assert said(f"Alex Fakename hasn't played in 4 {streak} games") == ["Alex Fakename"]


@pytest.mark.parametrize(
    "span",
    ["game", "games", "day", "days", "week", "weeks", "month", "months", "season", "year",
     "series", "while", "time"],
)  # fmt: skip
def test_each_span_word_after_a_perfect_negation_says_he_is_out(span):
    assert said(f"Alex Fakename hasn't played in a {span}") == ["Alex Fakename"]


@pytest.mark.parametrize("word", ["because", "due", "with", "for", "following"])
def test_each_reason_word_before_a_rest_word_says_he_is_out(word):
    assert said(f"Alex Fakename didn't play tonight {word} of rest") == ["Alex Fakename"]


@pytest.mark.parametrize(
    "rest", ["rest", "illness", "ill", "sick", "sore", "personal reasons", "load management"]
)
def test_each_rest_word_after_a_reason_word_says_he_is_out(rest):
    assert said(f"Alex Fakename didn't play tonight due to {rest}") == ["Alex Fakename"]


def test_a_rest_word_past_the_three_after_a_reason_word_says_nothing():
    assert said("Alex Fakename didn't play tonight due to his rest") == ["Alex Fakename"]
    assert said("Alex Fakename didn't play tonight due to his own rest") == []


@pytest.mark.parametrize(
    "part", ["3rd quarter", "first half", "halftime", "overtime", "OT", "stretch"]
)
def test_each_part_of_a_game_after_a_reason_says_nothing(part):
    assert said(f"Alex Fakename didn't play tonight due to rest in the {part}") == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename doesn't play against the weekend",
        "Alex Fakename didn't play at times tonight",
        "Alex Fakename didn't play in tonight's rotation",
    ],
)
def test_a_versus_without_a_team_or_a_possessive_without_a_game_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played a single game off the bench this season",
        "Alex Fakename hasn't played all season without pain",
        "Alex Fakename has not played in the last five games without scoring 20",
        "Alex Fakename hasn't played in 10 straight games off the bench",
        "Alex Fakename hasn't played an NBA game at full health",
        "Alex Fakename hasn't played in weeks in Boston",
        "Alex Fakename hasn't played a game as a starter this season",
        "Alex Fakename hasn't played a game with Smith in the lineup",
        "Alex Fakename hasn't played in two weeks with a heavy load",
        "Alex Fakename hasn't played a game against the Celtics this season",
    ],
)
def test_a_perfect_negation_with_how_he_played_after_its_span_says_nothing(text):
    assert said(text) == []


def test_two_regulars_who_have_not_played_a_game_together_are_not_raised():
    text = "Alex Fakename and Ben Madeup haven't played a single game together this season"
    assert said(text) == []
    assert said("Alex Fakename hasn't played a single game without Ben Madeup this season") == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played a game this season",
        "Alex Fakename hasn't played in a game since Nov. 20",
        "Alex Fakename hasn't played in five games in a row",
        "Alex Fakename hasn't played in two weeks now",
        "Alex Fakename hasn't played in two weeks yet",
        "Alex Fakename hasn't played in two weeks with a sore knee",
        "Alex Fakename hasn't played over the last five games",
        "Alex Fakename hasn't played in five games in a row this season",
    ],
)
def test_a_perfect_negation_with_a_span_then_another_or_a_reason_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename didn't play tonight with five personal fouls",
        "Alex Fakename didn't play tonight for rest of the 4th",
        "Alex Fakename didn't play tonight with a heavy load",
        "Alex Fakename didn't play in Saturday's loss with a heavy load",
        "Alex Fakename didn't play tonight for personal stats",
        "Alex Fakename didn't play tonight with sick handles",
        "Alex Fakename didn't play tonight with ill intent",
        "Alex Fakename didn't play tonight for load",
        "Alex Fakename didn't play tonight for personal",
    ],
)
def test_a_rest_word_in_another_sense_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename didn't play tonight and looked sore",
        "Alex Fakename didn't play tonight but was sore",
        "Alex Fakename didn't play tonight so he could rest",
        "Alex Fakename didn't play tonight while sore",
        "Alex Fakename didn't play tonight as rest days piled up",
        "Alex Fakename didn't play tonight on a rest day",
        "Alex Fakename didn't play tonight after a rest day",
        "Alex Fakename didn't play tonight at Boston",
        "Alex Fakename didn't play tonight for the Bucks",
    ],
)
def test_a_clause_place_or_other_word_before_a_rest_word_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played a single game yet at the 5",
        "Alex Fakename hasn't played in weeks now like he did in November",
        "Alex Fakename hasn't played a game yet in which he shot well",
        "Alex Fakename hasn't played a single game yet this season in which he shot under 40 percent",
        "Alex Fakename hasn't played all season yet off the bench",
        "Alex Fakename hasn't played yet in the second half",
        "Alex Fakename hasn't played again at the 5",
        "Alex Fakename hasn't played now off the bench",
        "Alex Fakename hasn't played now",
        "Alex Fakename hasn't played in a row",
        "Alex Fakename hasn't played yet this season now off the bench",
    ],
)
def test_a_perfect_negation_with_how_he_played_after_yet_again_or_now_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "lead",
    ["without Bo Smithname", "off the bench", "at the 5", "in which he shot well",
     "where he shot well", "that he enjoyed", "as a starter", "as an All-Star",
     "like himself", "together", "alongside Bo Smithname", "behind Bo Smithname",
     "outside the starting lineup", "with fewer than 10 rebounds", "next to Bo Smithname",
     "with more than 20 points", "under 30 minutes", "above 40 percent", "below 30 percent",
     "with 20 points", "with 30 minutes", "shooting 40 percent", "in the clutch",
     "at the rim", "at the end that he enjoyed", "that was a win", "with more than 20",
     "under 30", "shooting above his average", "shooting below his average"],
)  # fmt: skip
def test_a_perfect_negation_with_how_he_played_after_since_its_object_says_nothing(lead):
    assert said(f"Alex Fakename hasn't played a single game since the trade {lead}") == []
    assert said(f"Alex Fakename hasn't played since November {lead}") == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played yet this season",
        "Alex Fakename hasn't played again this season",
        "Alex Fakename hasn't played yet since the trade",
        "Alex Fakename hasn't played yet with a sore knee",
        "Alex Fakename hasn't played since the trade",
        "Alex Fakename hasn't played since spraining his ankle in Boston",
        "Alex Fakename hasn't played a single game since the trade now",
        "Alex Fakename hasn't played in two weeks now this season",
        "Alex Fakename hasn't played since the break as of today",
        "Alex Fakename hasn't played since November at Boston",
        "Alex Fakename hasn't played since the trade next week",
        "Alex Fakename hasn't played since the trade which sent him to Boston",
    ],
)
def test_a_perfect_negation_with_since_yet_again_or_now_and_no_how_he_played_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


def test_a_long_run_of_spans_is_read_to_its_end():
    spans = "in a game this season " * 2500
    assert said(f"Alex Fakename hasn't played {spans}") == ["Alex Fakename"]
    assert said(f"Alex Fakename hasn't played {spans}off the bench") == []
    assert said(f"Alex Fakename hasn't played {'games ' * 5000}") == ["Alex Fakename"]
    assert said(f"Alex Fakename hasn't played {'yet ' * 5000}at the 5") == []


def test_how_he_played_anywhere_after_since_says_nothing():
    text = "Alex Fakename hasn't played a single game since the trade to Boston last month"
    assert said(text) == ["Alex Fakename"]
    assert said(f"{text} without Bo Smithname") == []
    assert said("Alex Fakename hasn't played a single game since without Bo Smithname") == []


def test_a_cause_word_after_a_lead_of_no_cause_says_nothing():
    text = "Alex Fakename hasn't played a single game since the trade with minutes kept in check"
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played since spraining his ankle at the end of November",
        "Alex Fakename hasn't played since the trade at the deadline",
        "Alex Fakename hasn't played since the birth of his child at the start of the week",
        "Alex Fakename hasn't played since the beginning of the month at the beginning",
        "Alex Fakename hasn't played since the trade that sent him to Milwaukee",
        "Alex Fakename hasn't played a game since the deal that brought him to Milwaukee",
        "Alex Fakename hasn't played since the trade that shipped him to Boston",
        "Alex Fakename hasn't played since the deal that landed him in Milwaukee",
        "Alex Fakename hasn't played since the trade that moved him to Milwaukee",
        "Alex Fakename hasn't played since the illness that kept him home",
    ],
)
def test_a_cause_after_since_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played yet for the Bucks",
        "Alex Fakename hasn't played a game yet for his new team",
        "Alex Fakename hasn't played again for Milwaukee",
        "Alex Fakename hasn't played again after the trade",
        "Alex Fakename hasn't played yet following the trade to the Bucks",
        "Alex Fakename hasn't played yet for the Bucks this season",
        "Alex Fakename hasn't played yet this postseason",
    ],
)
def test_a_new_team_or_the_postseason_after_yet_or_again_says_he_is_out(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played a game for the Heat",
        "Alex Fakename hasn't played now for the Bucks",
        "Alex Fakename hasn't played in weeks now for the Bucks",
        "Alex Fakename hasn't played a game this season for the Heat",
        "Alex Fakename hasn't played yet for the Bucks without Bo Smithname",
        "Alex Fakename hasn't played yet this postseason off the bench",
        "Alex Fakename hasn't played again this postseason without Bo Smithname",
        "Alex Fakename hasn't played yet for his new coach",
        "Alex Fakename hasn't played yet for his team",
        "Alex Fakename hasn't played yet for",
        "Alex Fakename hasn't played again after the trade off the bench",
        "Alex Fakename hasn't played again after the break",
        "Alex Fakename hasn't played again after",
        "Alex Fakename hasn't played yet following the trade without Bo Smithname",
        "Alex Fakename hasn't played well this postseason",
        "Alex Fakename hasn't played again in Boston",
        "Alex Fakename hasn't played yet with the Bucks",
        "Alex Fakename hasn't played yet against Boston",
        "Alex Fakename hasn't played again vs the Celtics",
        "Alex Fakename hasn't played again after the trade vs Boston",
        "Alex Fakename hasn't played yet following the trade against the Celtics",
    ],
)
def test_a_team_or_the_trade_after_anything_but_yet_or_again_says_nothing(text):
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename, who hasn't played in the postseason since 2021, will start tonight",
        "Alex Fakename hasn't played in the postseason since 2021",
        "Alex Fakename hasn't played a postseason game yet",
        "Alex Fakename hasn't played a postseason game since 2019",
        "Alex Fakename hasn't played in the postseason yet",
        "Alex Fakename hasn't played a single postseason game since the trade",
        "Alex Fakename hasn't played in the playoffs since 2021",
        "Alex Fakename hasn't played a playoff game yet",
        "Alex Fakename hasn't played in a postseason since 2020",
        "Alex Fakename hasn't played this postseason since 2021",
        "Alex Fakename hasn't played yet a postseason game",
        "Alex Fakename hasn't played yet this well",
        "Alex Fakename hasn't played again this way",
    ],
)
def test_a_postseason_but_this_one_after_yet_or_again_is_a_career_fact(text):
    assert said(text) == []


@pytest.mark.parametrize("month", ["Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep",
                                   "Sept", "Oct", "Nov", "Dec", "NOV", "SEPT"])  # fmt: skip
def test_a_month_before_a_day_does_not_end_his_sentence(month):
    assert said(f"Alex Fakename hasn't played since {month}. 20") == ["Alex Fakename"]
    assert said(f"Alex Fakename hasn't played since {month}. 20 without Bo Smithname") == []


@pytest.mark.parametrize(
    "date", ["1", "9", "10", "19", "20", "29", "30", "31", "3rd", "21st", "22nd", "4th", "2025"]
)
def test_a_month_before_a_day_or_a_year_does_not_end_his_sentence(date):
    text = f"Alex Fakename hasn't played since Nov. {date} without Bo Smithname"
    assert said(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename hasn't played since Nov. Without Bo Smithname the Bucks are 2-5",
        "Alex Fakename hasn't played since Nov. 20? Without Bo Smithname the Bucks are 2-5",
        "Alex Fakename hasn't played since the trade. Nov. 20 without Bo Smithname was a win",
        "Alex Fakename hasn't played since Nov.\n20 without Bo Smithname",
        "Alex Fakename hasn't played since Denov. 20 without Bo Smithname",
        "Alex Fakename hasn't played since Nov. 32 without Bo Smithname",
        "Alex Fakename hasn't played since Nov. 0 without Bo Smithname",
        "Alex Fakename hasn't played since Nov. 202 without Bo Smithname",
        "Alex Fakename hasn't played since Nov. 20000 without Bo Smithname",
        "Alex Fakename hasn't played since Nov. 76ers without Bo Smithname",
        "Alex Fakename hasn't played since Nov. 20s without Bo Smithname",
        "Alex Fakename hasn't played since Xsept. 20 without Bo Smithname",
    ],
)
def test_a_month_before_anything_but_a_day_still_ends_his_sentence(text):
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "unit", ["day", "days", "week", "weeks", "game", "games", "player", "players", "minute",
             "minutes", "month", "months", "year", "years", "point", "points", "straight", "DAYS",
             "starter", "starters", "other", "others", "rebound", "rebounds", "assist",
             "assists", "team", "teams", "Bucks", "Milwaukee", "MIL"]
)  # fmt: skip
def test_a_month_before_a_count_of_something_still_ends_his_sentence(unit):
    text = f"Alex Fakename hasn't played since Feb. 2 {unit} without Bo Smithname"
    assert said(text) == ["Alex Fakename"]
    assert said(text.replace(" 2 ", " 2\t")) == ["Alex Fakename"]


@pytest.mark.parametrize("word", ["gameday", "pointers", "yearly", "weekend"])
def test_a_month_before_a_day_and_a_word_a_unit_opens_does_not_end_his_sentence(word):
    text = f"Alex Fakename hasn't played since Nov. 20 {word} without Bo Smithname"
    assert said(text) == []


@pytest.mark.parametrize("mark", ["!", "?", ";"])
def test_another_mark_after_a_month_still_ends_his_sentence(mark):
    assert said(f"Alex Fakename was traded in Nov{mark} 2 players are out tonight") == []
    text = f"Alex Fakename has been great since nov{mark} 20 of his teammates are out tonight"
    assert said(text) == []


@pytest.mark.parametrize("date", ["20", "2025"])
@pytest.mark.parametrize("month", ["nov", "sept", "nOV", "dEC"])
def test_a_month_in_lower_case_right_after_since_ends_his_sentence(month, date):
    text = f"Alex Fakename hasn't played since {month}. {date} without Bo Smithname"
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize("lead", ["", "early ", "late ", "mid ", "mid-", "EARLY ", "Mid-", "MID-"])
@pytest.mark.parametrize("month", ["Nov", "Sept"])
def test_a_month_after_since_and_before_a_year_does_not_end_his_sentence(lead, month):
    text = f"Alex Fakename hasn't played since {lead}{month}. 2025 without Bo Smithname"
    assert said(text) == []
    assert said(text.replace("since", "SINCE")) == []


@pytest.mark.parametrize("lead", ["early ", "late ", "mid ", "mid-", "EARLY ", "MID-"])
@pytest.mark.parametrize("month", ["nov", "NOV", "nOV", "sept", "SEPT"])
def test_a_month_in_any_case_after_since_and_a_lead_before_a_year_does_not_end_his_sentence(
    lead, month
):
    text = f"Alex Fakename hasn't played since {lead}{month}. 2025 without Bo Smithname"
    assert said(text) == []


@pytest.mark.parametrize(
    "after",
    [
        "2025 games",
        # "was" is Washington's team word, so it reads as a count of the Wizards, not a year.
        pytest.param("2025 was", id="2025-was-is-Washington-team-word"),
        "20000",
        "2025s",
    ],
)
def test_a_month_after_since_and_a_lead_before_a_count_or_no_year_ends_his_sentence(after):
    text = f"Alex Fakename hasn't played since mid-Dec. {after} without Bo Smithname"
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize("after", ["2025 felt", "2025 is", "2025 and"])
def test_a_month_after_a_lead_before_a_year_and_a_word_no_team_has_does_not_end_his_sentence(after):
    text = f"Alex Fakename hasn't played since mid-Dec. {after} without Bo Smithname"
    assert said(text) == []


@pytest.mark.parametrize("month", ["Nov", "Sept"])
def test_a_month_right_after_since_and_before_a_day_does_not_end_his_sentence(month):
    text = f"Alex Fakename hasn't played since {month}. 20 without Bo Smithname"
    assert said(text) == []
    assert said(text.replace("since", "SINCE")) == []


@pytest.mark.parametrize("lead", ["early ", "late ", "mid ", "mid-", "EARLY ", "Mid-"])
@pytest.mark.parametrize("month", ["Nov", "Sept"])
def test_a_month_after_since_and_a_lead_before_a_day_ends_his_sentence(lead, month):
    text = f"Alex Fakename hasn't played since {lead}{month}. 20 without Bo Smithname"
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename has been great since mid-Nov. 3 of them sat out tonight",
        "Alex Fakename has averaged 25 points since early Jan. 2 more players are out tonight",
        "Alex Fakename has been great since nov. 3 of them sat out tonight",
    ],
)
def test_a_month_after_a_lead_or_in_lower_case_ends_his_sentence_before_a_count(text):
    assert said(text) == []


def test_a_month_after_a_lead_ends_a_sentence_saying_he_is_out():
    text = "Alex Fakename has been out since mid-Nov. 3 of them are available tonight"
    assert said(text) == ["Alex Fakename"]


def test_a_real_date_after_since_still_says_he_is_out():
    text = "Alex Fakename has been out since Nov. 20 with a sprained ankle"
    assert said(text) == ["Alex Fakename"]


@pytest.mark.parametrize(
    "text",
    [
        "Alex Fakename was traded in Feb. 3 nights later Bo Smithname was ruled out",
        "Alex Fakename returned in Jan. 2 more players are out tonight",
        "Alex Fakename was great in Dec. 3 of them sat out tonight",
        "Alex Fakename was great in Jan. 3 of them sat out tonight",
        "Alex Fakename signed with the Bucks in Nov. 4 teammates are out tonight",
        "Alex Fakename was great on Nov. 20 of them are out tonight",
        "Alex Fakename has been great since then in Nov. 3 of them sat out tonight",
        "Alex Fakename has been great sincere Nov. 3 of them sat out tonight",
        "Alex Fakename has been great since early-ish Nov. 3 of them sat out tonight",
        "Alex Fakename has been great xsince Nov. 3 of them sat out tonight",
    ],
)
def test_a_month_not_after_since_ends_his_sentence(text):
    assert said(text) == []


def test_a_month_not_after_since_ends_a_sentence_saying_he_is_out():
    text = "Alex Fakename sprained his ankle in Nov. 3 of them are available"
    assert said(text) == ["Alex Fakename"]
