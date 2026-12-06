"""The post-source seam: X readers swap by config, and every source feeds link_posts alike."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.config import AddsConfig
from lineups_agent.engine.events import link_posts
from lineups_agent.models import SocialPost
from lineups_agent.signals.bluesky import Bluesky
from lineups_agent.signals.health import (
    SourceHealth,
    as_of,
    first_line,
    read_when,
    report,
    standing,
    started_at,
    supersedes,
)
from lineups_agent.signals.posts import X_SOURCES, PostSource, collect, x_source
from lineups_agent.signals.social import Social, SocialSettings
from lineups_agent.signals.x_api import XApi, XSettings
from lineups_agent.state import StateStore

FIX = Path(__file__).parent / "fixtures"
SINCE = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
PLAYERS = ["Cade Cunningham", "Tyrese Haliburton", "Deni Avdija", "Stephen Curry", "Paul Reed"]


class Replay:
    def __init__(self, *bodies: bytes) -> None:
        self.bodies = list(bodies)

    def __call__(self, req, timeout_s):
        return self.bodies.pop(0)


class Stub:
    """A post source that is not the X API: what a guarded-Chrome reader would be."""

    def __init__(self, posts: tuple[SocialPost, ...]) -> None:
        self.posts = posts

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        return tuple(p for p in self.posts if p.posted_at >= since)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


def recorded_x(store, tmp_path) -> XApi:
    token = tmp_path / "x-token.txt"
    token.write_text("fake-token\n")
    store.set_value("x:user:underdognba", "1448762998840074240")
    settings = XSettings(timeline_accounts=("UnderdogNBA",), token_file=token)
    body = (FIX / "x" / "user_tweets_underdognba.json").read_bytes()
    return XApi(settings, store, transport=Replay(body), now=lambda: SINCE)


def test_the_config_names_the_x_api_by_default(store):
    adds = AddsConfig()
    assert adds.x_source == "api"
    assert isinstance(x_source(adds, store), XApi)
    assert set(X_SOURCES) == {"api"}


def test_a_stub_replaces_the_x_api_by_config_alone_and_links_the_same(store, tmp_path):
    api_posts = recorded_x(store, tmp_path).latest(SINCE)
    sources = {**X_SOURCES, "stub": lambda adds, store, transport=None: Stub(api_posts)}
    swapped = x_source(replace(AddsConfig(), x_source="stub"), store, sources)
    assert isinstance(swapped, Stub)
    assert swapped.latest(SINCE) == api_posts
    linked = link_posts(swapped.latest(SINCE), PLAYERS)
    assert linked == link_posts(api_posts, PLAYERS)
    assert {name for lp in linked for name in lp.players} == set(PLAYERS)


def test_collect_reads_every_kind_of_source_newest_first(store, tmp_path):
    reddit_key = tmp_path / ".env"
    reddit_key.write_text("fake-key\n")
    reddit = Social(
        SocialSettings(("fantasybball",), reddit_key, 50),
        store,
        transport=Replay((FIX / "scrapecreators" / "reddit_fantasybball_new.json").read_bytes()),
        today=lambda: date(2026, 12, 2),
    )
    bluesky = Bluesky(
        ["bbmalerts.bsky.social"],
        transport=Replay((FIX / "bluesky" / "author_feed_bbmalerts.json").read_bytes()),
    )
    sources: list[PostSource] = [recorded_x(store, tmp_path), bluesky, reddit]
    posts, health, stopped = collect(sources, SINCE)
    assert {p.source for p in posts} == {"x", "bluesky", "reddit"}
    assert [(h.source, h.status) for h in health] == [
        ("X", "ok"),
        ("Bluesky", "ok"),
        ("Reddit", "ok"),
    ]
    assert sum(h.count for h in health) == len(posts) and not stopped
    assert [p.posted_at for p in posts] == sorted((p.posted_at for p in posts), reverse=True)
    linked = link_posts(posts, PLAYERS)
    assert {lp.post.source for lp in linked} == {"x", "bluesky", "reddit"}


# --- health (#74) ------------------------------------------------------------------------


class Raising:
    name = "Bluesky"

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        raise RuntimeError("broke its promise\nwith a traceback below")


def test_collect_returns_each_sources_health_with_the_posts(store, tmp_path):
    no_key = tmp_path / ".env"
    no_key.write_text("OTHER=1\n")
    reddit = Social(SocialSettings(("fantasybball",), no_key, 50), store)
    posts, health, stopped = collect([recorded_x(store, tmp_path), reddit, Raising()], SINCE)
    assert len(posts) == 5 and {p.source for p in posts} == {"x"}
    assert [h.line for h in health] == [
        "X: 5 posts",
        "Reddit: off: no API key",
        "Bluesky: failed: broke its promise",
    ]
    assert not stopped


def test_a_source_without_health_gives_posts_and_no_line(store, tmp_path):
    api_posts = recorded_x(store, tmp_path).latest(SINCE)
    got = collect([Stub(api_posts), Raising()], SINCE)
    assert got.posts == api_posts
    assert got.health == (SourceHealth("Bluesky", "failed", reason="broke its promise"),)
    nameless = collect([type("Nameless", (), {"latest": Raising.latest})()], SINCE)
    assert nameless.health == (SourceHealth("Nameless", "failed", reason="broke its promise"),)


def test_collect_stops_before_a_source_once_asked(store, tmp_path):
    asked = []

    def stop() -> bool:
        asked.append(1)
        return len(asked) > 1

    got = collect([recorded_x(store, tmp_path), Raising()], SINCE, stop)
    assert got.stopped and [h.source for h in got.health] == ["X"] and len(got.posts) == 5


@pytest.mark.parametrize(
    ("health", "line"),
    [
        (SourceHealth("X", "ok", 35), "X: 35 posts"),
        (SourceHealth("X", "ok", 1), "X: 1 post"),
        (SourceHealth("Reddit", "off", 0, "no API key"), "Reddit: off: no API key"),
        (SourceHealth("X", "failed", 2, "HTTP 503"), "X: 2 posts, failed: HTTP 503"),
        (SourceHealth("Bluesky", "not configured"), "Bluesky: not configured"),
        (SourceHealth("BBM", "ok", 2, unit="player"), "BBM: 2 players"),
        (SourceHealth("BBM", "ok", 1, unit="player"), "BBM: 1 player"),
        (SourceHealth("BBM", "not read", reason="no add call"), "BBM: not read: no add call"),
    ],
)
def test_a_health_line_reads_as_the_owner_reads_it(health, line):
    assert health.line == line
    assert health.failing == (health.status in ("off", "failed"))
    assert SourceHealth.from_json(health.to_json()) == health


@pytest.mark.parametrize(
    "raw", [None, [], {"status": "ok"}, {"source": "X", "status": "broken", "reason": ""},
            {"source": "X", "status": "ok", "count": "many", "reason": ""}],
)  # fmt: skip
def test_a_recorded_line_of_another_shape_reads_as_none(raw):
    assert SourceHealth.from_json(raw) is None


def test_an_errors_first_line_is_short_and_never_empty():
    assert first_line(ValueError("")) == "ValueError"
    assert first_line("a\nb") == "a"
    assert len(first_line("x" * 500)) == 200


def test_a_failure_wins_over_an_off_whatever_came_first():
    problems = [("off", "daily cap"), ("failed", "HTTP 500"), ("failed", "HTTP 404")]
    assert report("Reddit", 3, problems) == SourceHealth("Reddit", "failed", 3, "HTTP 500")
    assert report("Reddit", 3, [("off", "daily cap")]).status == "off"
    assert report("Reddit", 3, []) == SourceHealth("Reddit", "ok", 3)


def test_a_line_recorded_before_units_counts_posts():
    raw = {"source": "X", "status": "ok", "count": 3, "reason": ""}
    assert SourceHealth.from_json(raw) == SourceHealth("X", "ok", 3, unit="post")


@pytest.mark.parametrize(
    ("new", "old", "takes_its_place"),
    [
        ("ok", "failed", True),
        ("failed", "ok", True),
        ("not read", "ok", False),
        ("not read", "failed", False),
        ("not read", "not read", True),
        ("ok", "not read", True),
        ("not read", None, False),
        ("not read", "not configured", True),  # #86: configured since, just not read yet
        ("not configured", "ok", True),
    ],
)
def test_a_not_read_line_never_takes_the_place_of_a_real_read(new, old, takes_its_place):
    assert supersedes(new, old) is takes_its_place


# -- a failure from before the daemon's restart (#105) ----------------------------------------

WARSAW, LA = ZoneInfo("Europe/Warsaw"), ZoneInfo("America/Los_Angeles")
FAILED_AT = datetime(2026, 12, 5, 10, 16, tzinfo=WARSAW)  # fantasy date 5 Dec in LA
STARTED = datetime(2026, 12, 5, 21, 0, 23, tzinfo=WARSAW)
LATER = datetime(2026, 12, 6, 0, 45, tzinfo=WARSAW)  # still 5 Dec in LA
BBM_DOWN = SourceHealth("BBM", "failed", 0, "Playwright Sync API inside the asyncio loop", "player")


def test_a_failure_read_before_the_daemons_latest_start_is_not_read_since_the_restart():
    stood = as_of(BBM_DOWN, FAILED_AT, STARTED, LATER, LA)
    assert stood == SourceHealth(
        "BBM",
        "not read",
        0,
        "since the restart (last read failed at Sat 5 Dec, 10:16: Playwright Sync API inside the "
        "asyncio loop)",
        "player",
    )
    assert stood.line == (
        "BBM: not read since the restart (last read failed at Sat 5 Dec, 10:16: Playwright Sync API "
        "inside the asyncio loop)"
    )
    assert not stood.failing
    gave = replace(BBM_DOWN, count=3)  # what a failed read gave is not what it gives now
    assert as_of(gave, FAILED_AT, STARTED, LATER, LA).count == 0


def test_a_failure_read_since_the_start_or_with_no_start_recorded_stays_failing():
    assert as_of(BBM_DOWN, STARTED, STARTED, LATER, LA) is BBM_DOWN  # read as it started
    assert as_of(BBM_DOWN, LATER, STARTED, LATER, LA) is BBM_DOWN
    assert as_of(BBM_DOWN, FAILED_AT, None, LATER, LA) is BBM_DOWN


@pytest.mark.parametrize(
    "h",
    [
        SourceHealth("BBM", "off", 0, "needs login"),  # an owner step whatever the start
        SourceHealth("X", "ok", 3),
        SourceHealth("BBM", "not read", 0, "no add call"),
    ],
)
def test_only_a_failed_line_from_before_the_start_changes(h):
    assert as_of(h, FAILED_AT, STARTED, LATER, LA) is h


def test_a_line_read_on_an_earlier_local_day_or_fantasy_night_names_its_day_and_date():
    assert read_when(FAILED_AT, STARTED, LA) == "10:16"  # the same day and night
    # Sun 01:17 in Warsaw is still 5 Dec in LA: the local day alone names it (verifier, F1)
    assert (
        read_when(FAILED_AT, datetime(2026, 12, 6, 1, 17, tzinfo=WARSAW), LA) == "Sat 5 Dec, 10:16"
    )
    # the chat's now is UTC: 23:30 on Sat in UTC is already Sun 00:30 in Warsaw
    assert read_when(FAILED_AT, datetime(2026, 12, 5, 23, 30, tzinfo=UTC), LA) == "Sat 5 Dec, 10:16"
    # Sat 08:30 in Warsaw is 4 Dec in LA, seen Sat 10:00 (5 Dec there): the night alone names it
    early = datetime(2026, 12, 5, 8, 30, tzinfo=WARSAW)
    assert read_when(early, datetime(2026, 12, 5, 10, 0, tzinfo=WARSAW), LA) == "Sat 5 Dec, 08:30"
    stood = as_of(BBM_DOWN, FAILED_AT, STARTED, datetime(2026, 12, 5, 22, 0, tzinfo=WARSAW), LA)
    assert stood.reason.startswith("since the restart (last read failed at 10:16: ")


def test_a_line_read_a_week_ago_names_its_date_not_only_a_weekday_that_reads_as_this_weeks():
    """#108: the last night before the All-Star break, seen a week later."""
    thu = datetime(2027, 2, 11, 22, 10, tzinfo=WARSAW)
    assert read_when(thu, datetime(2027, 2, 18, 23, 0, tzinfo=WARSAW), LA) == "Thu 11 Feb, 22:10"


@pytest.mark.parametrize(
    ("value", "start"),
    [(None, None), ("", None), ("someday", None), (STARTED.isoformat(), STARTED)],
)
def test_the_daemons_start_reads_back_from_its_state_value(value, start):
    assert started_at(value) == start


# -- how a source stands: one rule for status, the chat and the cockpit (#86, #107) --------

IDLE = SourceHealth("BBM", "not read", 0, "no add call")
LOGIN = SourceHealth("BBM", "off", 0, "needs login")


def stands(*lines: tuple[datetime, SourceHealth], started: datetime | None = None) -> list:
    tagged = [(at, h, f"pass {i}") for i, (at, h) in enumerate(lines)]
    return [(s.at, s.health, s.tag) for s in standing(tagged, started, LATER, LA)]


def test_a_real_read_on_an_earlier_night_stands_over_later_not_read_lines():
    nights_ago = LATER - timedelta(days=3)
    got = stands((nights_ago, LOGIN), (LATER - timedelta(days=1), IDLE), (LATER, IDLE))
    assert got == [(nights_ago, LOGIN, "pass 0")] and got[0][1].failing


def test_the_latest_real_read_stands_not_the_first():
    got = stands((FAILED_AT, BBM_DOWN), (STARTED, LOGIN), (LATER, IDLE))
    assert got == [(STARTED, LOGIN, "pass 1")]


def test_not_read_takes_the_place_of_not_configured():
    got = stands((FAILED_AT, SourceHealth("BBM", "not configured")), (LATER, IDLE))
    assert got == [(LATER, IDLE, "pass 1")]


def test_a_line_older_than_a_week_no_longer_stands():
    week_ago = LATER - timedelta(days=7)
    assert stands((week_ago - timedelta(seconds=1), LOGIN), (LATER, IDLE)) == [
        (LATER, IDLE, "pass 1")
    ]
    assert stands((week_ago, LOGIN), (LATER, IDLE)) == [(week_ago, LOGIN, "pass 0")]


def test_a_failure_before_the_daemons_start_stands_as_not_read_and_keeps_its_read_line():
    (s,) = standing([(FAILED_AT, BBM_DOWN, None), (LATER, IDLE, None)], STARTED, LATER, LA)
    assert s.read is BBM_DOWN and s.at == FAILED_AT
    assert s.health == as_of(BBM_DOWN, FAILED_AT, STARTED, LATER, LA) and not s.health.failing


def test_each_source_stands_on_its_own_the_most_recently_read_first():
    x = SourceHealth("X", "ok", 3)
    got = stands((FAILED_AT, x), (FAILED_AT, LOGIN), (STARTED, IDLE), (LATER, x))
    assert got == [(LATER, x, "pass 3"), (FAILED_AT, LOGIN, "pass 1")]


def since(*lines: tuple[datetime, SourceHealth], started: datetime | None = None):
    tagged = [(at, h, None) for at, h in lines]
    return [(s.read.source, s.since) for s in standing(tagged, started, LATER, LA)]


def hours(n: int) -> datetime:
    return LATER - timedelta(hours=n)


def test_a_failure_is_failing_since_the_first_of_its_run_across_nights_and_not_read_lines():
    """PR #113 F2: one failure reads the same start every night it is shown."""
    got = since((hours(30), LOGIN), (hours(28), IDLE), (hours(26), LOGIN), (hours(2), IDLE))
    assert got == [("BBM", hours(30))]


def test_a_run_of_failures_begins_again_after_an_ok_read_or_another_status():
    ok = SourceHealth("BBM", "ok", 2)
    assert since((hours(9), LOGIN), (hours(8), ok), (hours(7), LOGIN)) == [("BBM", hours(7))]
    assert since((hours(9), BBM_DOWN), (hours(8), LOGIN), (hours(7), IDLE)) == [("BBM", hours(8))]


def test_a_source_not_failing_now_has_no_since():
    assert since((hours(9), SourceHealth("X", "ok", 1))) == [("X", None)]
    assert since((hours(9), IDLE)) == [("BBM", None)]
    # a failure from before the daemon's start stands as not read since the restart
    assert since((hours(9), BBM_DOWN), (hours(8), BBM_DOWN), started=hours(1)) == [("BBM", None)]
