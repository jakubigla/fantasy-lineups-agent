"""ScrapeCreators Reddit client on a recorded response; no network."""

import http.client
import io
import json
import logging
import urllib.error
import urllib.parse
from dataclasses import fields
from datetime import UTC, date, datetime
from email.message import Message
from pathlib import Path

import pytest

from lineups_agent.config import AddsConfig
from lineups_agent.signals.health import SourceHealth
from lineups_agent.signals.http import SourceError, get_json
from lineups_agent.signals.social import (
    COUNTER,
    HOST,
    Social,
    SocialSettings,
    parse_reddit,
    read_key,
)
from lineups_agent.state import StateStore

SC = Path(__file__).parent / "fixtures" / "scrapecreators"
KEY = "fake-key-for-tests"
TODAY = date(2026, 12, 2)
SINCE = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
REDDIT = (SC / "reddit_fantasybball_new.json").read_bytes()


class Transport:
    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, req, timeout_s):
        self.requests.append(req)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def queries(self) -> list[tuple[str, dict]]:
        out = []
        for req in self.requests:
            parts = urllib.parse.urlsplit(req.full_url)
            out.append((parts.path, dict(urllib.parse.parse_qsl(parts.query))))
        return out


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(f"https://{HOST}/v1", code, "err", Message(), io.BytesIO())


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


@pytest.fixture
def key_file(tmp_path):
    p = tmp_path / ".env"
    p.write_text(f"OTHER=1\nSCRAPECREATORS_API_KEY={KEY}\n")
    return p


def social(store, key_file, transport, **settings) -> Social:
    cfg = {
        "subreddits": ("fantasybball",),
        "scrapecreators_key_file": key_file,
        "social_daily_calls": 50,
    }
    return Social(
        SocialSettings(**(cfg | settings)), store, transport=transport, today=lambda: TODAY
    )


def test_latest_reads_new_posts_newest_first(store, key_file):
    t = Transport(REDDIT)
    posts = social(store, key_file, t).latest(SINCE)
    assert t.queries() == [
        ("/v1/reddit/subreddit", {"subreddit": "fantasybball", "sort": "new", "trim": "true"}),
    ]
    req = t.requests[0]
    assert urllib.parse.urlsplit(req.full_url).hostname == HOST
    assert req.get_method() == "GET"
    assert req.get_header("X-api-key") == KEY
    assert not req.has_header("Cookie")
    assert len(posts) == 24
    assert [p.posted_at for p in posts] == sorted((p.posted_at for p in posts), reverse=True)
    assert store.count(COUNTER, TODAY) == 1


def test_posts_older_than_since_are_dropped(store, key_file):
    late = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    posts = social(store, key_file, Transport(REDDIT)).latest(late)
    assert 0 < len(posts) < 24 and all(p.posted_at >= late for p in posts)


def test_each_subreddit_is_read_and_fails_alone(store, key_file):
    t = Transport(http_error(429), REDDIT)
    posts = social(store, key_file, t, subreddits=("nba", "fantasybball")).latest(SINCE)
    assert [q["subreddit"] for _, q in t.queries()] == ["nba", "fantasybball"]
    assert len(posts) == 24
    assert store.count(COUNTER, TODAY) == 1


def test_reddit_post_text_is_title_then_body():
    posts = parse_reddit(json.loads(REDDIT))
    assert len(posts) == 24
    first = posts[0]
    assert (first.source, first.author) == ("reddit", "r/fantasybball")
    assert first.text.startswith("Fantasy baseball trade\n\n")
    assert first.url == "https://www.reddit.com/r/fantasybball/comments/1yb2a10/"
    assert first.posted_at == datetime.fromtimestamp(1796227052, UTC)


def test_a_malformed_post_is_skipped_and_a_missing_list_is_a_layout_change():
    whole = json.loads(REDDIT)["posts"][0]
    posts = [
        {"id": "x"},
        whole | {"created_utc": "soon"},
        whole | {"selftext": 42},
    ]
    parsed = parse_reddit({"posts": posts})
    assert [p.text for p in parsed] == ["Fantasy baseball trade\n\n42"]
    with pytest.raises(SourceError, match="no 'posts'"):
        parse_reddit({"tweets": []})
    with pytest.raises(SourceError):
        parse_reddit([])


# --- failures: no posts, no exception, counter unchanged ---------------------------------


@pytest.mark.parametrize(
    "content", [None, "", "# only a comment\nOTHER=1\n", "SCRAPECREATORS_API_KEY=\n"]
)
def test_a_missing_key_reads_nothing(store, tmp_path, content, caplog):
    path = tmp_path / "key"
    if content is not None:
        path.write_text(content)
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert social(store, path, t).latest(SINCE) == ()
    assert t.requests == []
    assert store.count(COUNTER, TODAY) == 0
    assert len(caplog.records) == 1 and "no API key" in caplog.text


def test_no_key_file_configured_reads_nothing(store):
    t = Transport()
    assert social(store, None, t).latest(SINCE) == ()
    assert t.requests == []


@pytest.mark.parametrize(
    "failure",
    [
        http_error(429),
        http_error(401),
        http_error(500),
        TimeoutError("timed out"),
        urllib.error.URLError(TimeoutError("timed out")),
        b"not json",
        http.client.IncompleteRead(b'{"succ', 900),
        http.client.BadStatusLine("NOT-HTTP"),
        b'{"success": false, "posts": []}',
        b'{"success": true}',
    ],
)
def test_a_failing_call_gives_no_posts_logs_once_and_leaves_the_counter(
    store, key_file, failure, caplog
):
    t = Transport(failure)
    with caplog.at_level(logging.WARNING):
        posts = social(store, key_file, t).latest(SINCE)
    assert posts == ()
    assert len(t.requests) == 1  # no retry: each call costs a credit
    assert store.count(COUNTER, TODAY) == 0
    assert len(caplog.records) == 1
    assert "could not read r/fantasybball" in caplog.text
    assert KEY not in caplog.text


def test_the_daily_cap_stops_calls_and_logs_once(store, key_file, caplog):
    for _ in range(2):
        store.bump(COUNTER, TODAY)
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert social(store, key_file, t, social_daily_calls=2).latest(SINCE) == ()
    assert t.requests == []
    assert len(caplog.records) == 1 and "daily cap of 2 calls" in caplog.text
    assert store.count(COUNTER, date(2026, 12, 3)) == 0


def test_the_cap_is_checked_before_each_call(store, key_file):
    t = Transport(REDDIT)
    subs = ("fantasybball", "nba")
    posts = social(store, key_file, t, subreddits=subs, social_daily_calls=1).latest(SINCE)
    assert len(t.requests) == 1 and len(posts) == 24
    assert store.count(COUNTER, TODAY) == 1


@pytest.mark.parametrize("name", ["fantasy bball", "x?y=1", "../v1/admin", "a"])
def test_a_bad_subreddit_never_reaches_the_network(store, key_file, name):
    t = Transport()
    assert social(store, key_file, t, subreddits=(name,)).latest(SINCE) == ()
    assert t.requests == []


def test_nothing_configured_reads_no_key_and_calls_nothing(store, tmp_path, caplog):
    t = Transport()
    caplog.set_level(logging.WARNING)
    assert social(store, tmp_path / "absent", t, subreddits=()).latest(SINCE) == ()
    assert t.requests == []
    assert caplog.records == []  # no key was looked for


def test_the_settings_come_from_adds_with_one_set_of_names_and_defaults(tmp_path):
    defaults = SocialSettings.from_config(AddsConfig())
    assert defaults == SocialSettings(
        subreddits=("fantasybball",), scrapecreators_key_file=None, social_daily_calls=50
    )
    adds = AddsConfig(
        subreddits=["nba", "fantasybball"],
        scrapecreators_key_file="~/keys/.env",
        social_daily_calls=7,
    )
    s = SocialSettings.from_config(adds)
    assert s.subreddits == ("nba", "fantasybball")
    assert s.scrapecreators_key_file == Path("~/keys/.env").expanduser()
    assert s.social_daily_calls == 7
    assert {f.name for f in fields(SocialSettings)} <= {f.name for f in fields(AddsConfig)}


def test_from_config_reads_through_the_given_transport(store, key_file):
    t = Transport(REDDIT)
    adds = AddsConfig(scrapecreators_key_file=str(key_file))
    posts = Social.from_config(adds, store, t).latest(SINCE)
    assert len(t.requests) == 1 and len(posts) == 24


# --- the key file ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "key"),
    [
        (f"{KEY}\n", KEY),
        (f"# key\n\n  {KEY}  \n", KEY),
        (f"SCRAPECREATORS_API_KEY={KEY}\n", KEY),
        (f'export SCRAPECREATORS_API_KEY="{KEY}"\n', KEY),
        (f"A=1\nSCRAPECREATORS_API_KEY = '{KEY}'\nB=2\n", KEY),
        ("A=1\nB=2\n", None),
        ("", None),
    ],
)
def test_read_key(tmp_path, content, key):
    p = tmp_path / "k"
    p.write_text(content)
    assert read_key(p) == key


def test_read_key_missing_or_unreadable(tmp_path):
    assert read_key(None) is None
    assert read_key(tmp_path / "absent") is None
    binary = tmp_path / "bin"
    binary.write_bytes(b"\xff\xfe\x00")
    assert read_key(binary) is None
    assert read_key(tmp_path) is None  # a directory


def test_the_recorded_response_holds_no_key_credits_or_usernames():
    text = (SC / "reddit_fantasybball_new.json").read_text()
    data = json.loads(text)
    assert not {"credits_remaining", "credits_charged"} & set(data)
    assert "x-api-key" not in text.lower()
    assert {p["author"] for p in data["posts"]} <= {f"redditor{n}" for n in range(1, 25)}
    assert "?a=" not in text  # share-link tracking stripped


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json",
        "https://scrapecreators.com/v1/reddit/subreddit",
        "http://api.scrapecreators.com/v1/reddit/subreddit",
    ],
)
def test_the_social_host_is_pinned(url):
    t = Transport(b"{}")
    with pytest.raises(SourceError, match="refused"):
        get_json(url, host=HOST, timeout_s=1, transport=t)
    assert t.requests == []


# --- health (#74) ------------------------------------------------------------------------


def test_reddit_reports_its_posts_as_an_ok_health_line(store, key_file):
    source = social(store, key_file, Transport(REDDIT))
    assert source.health is None
    source.latest(SINCE)
    assert source.health == SourceHealth("Reddit", "ok", 24)


def test_a_key_file_without_the_key_is_off_no_api_key(store, tmp_path):
    """3 Dec: the key file setting named a file without the key, all night."""
    path = tmp_path / ".env"
    path.write_text("OTHER=1\n")
    source = social(store, path, Transport())
    source.latest(SINCE)
    assert source.health == SourceHealth("Reddit", "off", reason="no API key")
    assert source.health.line == "Reddit: off: no API key"


@pytest.mark.parametrize("settings", [{"subreddits": ()}, {"scrapecreators_key_file": None}])
def test_reddit_without_subreddits_or_a_key_file_is_not_configured(store, key_file, settings):
    source = social(store, key_file, Transport(), **settings)
    source.latest(SINCE)
    assert source.health == SourceHealth("Reddit", "not configured")


def test_the_daily_cap_is_off_and_a_failing_subreddit_wins_over_it(store, key_file):
    store.bump(COUNTER, TODAY)
    capped = social(store, key_file, Transport(), social_daily_calls=1)
    capped.latest(SINCE)
    assert capped.health == SourceHealth("Reddit", "off", reason="daily cap of 1 calls reached")
    # r/nba fails, r/fantasybball reads (the second call), then the cap stops r/nbadiscussion.
    both = social(store, key_file, Transport(http_error(500), REDDIT), social_daily_calls=2,
                  subreddits=("nba", "fantasybball", "nbadiscussion"))  # fmt: skip
    both.latest(SINCE)
    assert both.health == SourceHealth("Reddit", "failed", 24, "could not read r/nba: HTTP 500")
