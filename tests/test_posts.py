"""The post-source seam: X readers swap by config, and every source feeds link_posts alike."""

from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from lineups_agent.config import AddsConfig
from lineups_agent.engine.events import link_posts
from lineups_agent.models import SocialPost
from lineups_agent.signals.bluesky import Bluesky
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
    posts = collect(sources, SINCE)
    assert {p.source for p in posts} == {"x", "bluesky", "reddit"}
    assert [p.posted_at for p in posts] == sorted((p.posted_at for p in posts), reverse=True)
    linked = link_posts(posts, PLAYERS)
    assert {lp.post.source for lp in linked} == {"x", "bluesky", "reddit"}
