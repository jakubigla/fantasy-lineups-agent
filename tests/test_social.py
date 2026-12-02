"""ScrapeCreators client on recorded responses; no network."""

import io
import json
import logging
import urllib.error
import urllib.parse
from datetime import UTC, date, datetime
from email.message import Message
from pathlib import Path

import pytest

from lineups_agent.signals.http import SourceError, get_json
from lineups_agent.signals.social import (
    COUNTER,
    HOST,
    Social,
    SocialSettings,
    parse_reddit,
    parse_x_search,
    read_key,
)
from lineups_agent.state import StateStore

SC = Path(__file__).parent / "fixtures" / "scrapecreators"
KEY = "fake-key-for-tests"
TODAY = date(2026, 12, 2)
SINCE = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)


def recorded(name: str) -> bytes:
    return (SC / name).read_bytes()


UNDERDOG = recorded("x_search_underdognba_will_start.json")
SHAMS = recorded("x_search_shamscharania.json")
REDDIT = recorded("reddit_fantasybball_new.json")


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
    cfg = {"x_accounts": ("UnderdogNBA",), "subreddits": ("fantasybball",), "key_file": key_file}
    return Social(SocialSettings(**(cfg | settings)), store, transport=transport)


def test_latest_reads_each_account_and_subreddit_newest_first(store, key_file):
    t = Transport(UNDERDOG, REDDIT)
    posts = social(store, key_file, t).latest(SINCE, TODAY)
    assert t.queries() == [
        ("/v1/twitter/search/posts", {"query": "from:UnderdogNBA"}),
        ("/v1/reddit/subreddit", {"subreddit": "fantasybball", "sort": "new", "trim": "true"}),
    ]
    for req in t.requests:
        assert urllib.parse.urlsplit(req.full_url).hostname == HOST
        assert req.get_method() == "GET"
        assert req.get_header("X-api-key") == KEY
    assert [p.posted_at for p in posts] == sorted((p.posted_at for p in posts), reverse=True)
    assert all(p.posted_at >= SINCE for p in posts)
    assert {p.source for p in posts} == {"x", "reddit"}
    robinson = next(p for p in posts if p.text == "Duncan Robinson (quad) will start Monday.")
    assert robinson.author == "UnderdogNBA"
    assert robinson.posted_at == datetime(2026, 11, 30, 23, 44, 40, tzinfo=UTC)
    assert robinson.url.startswith("https://x.com/UnderdogNBA/status/")
    assert store.count(COUNTER, TODAY) == 2


def test_posts_older_than_since_are_dropped(store, key_file):
    t = Transport(UNDERDOG, REDDIT)
    late = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    posts = social(store, key_file, t).latest(late, TODAY)
    assert posts and all(p.source == "reddit" and p.posted_at >= late for p in posts)


def test_x_search_reads_each_posts_author_from_its_url():
    posts = parse_x_search(json.loads(SHAMS))
    assert len(posts) == 10
    # "from:ShamsCharania" also matched a SleeperHQ reply that mentions him.
    assert {p.author for p in posts} == {"ShamsCharania", "SleeperHQ"}


def test_a_mention_by_another_account_is_dropped_by_handle(store, key_file):
    t = Transport(SHAMS)
    since = datetime(2026, 10, 1, tzinfo=UTC)
    posts = social(store, key_file, t, x_accounts=("shamscharania",), subreddits=()).latest(
        since, TODAY
    )
    assert len(posts) == 9 and {p.author for p in posts} == {"ShamsCharania"}
    assert "Cam Thomas" in posts[0].text


def test_reddit_post_text_is_title_then_body():
    posts = parse_reddit(json.loads(REDDIT))
    assert len(posts) == 24
    first = posts[0]
    assert first.author == "r/fantasybball"
    assert first.text.startswith("Fantasy baseball trade\n\n")
    assert first.url == "https://www.reddit.com/r/fantasybball/comments/1yb2a10/"
    assert first.posted_at == datetime.fromtimestamp(1796227052, UTC)


def test_a_malformed_post_is_skipped_and_a_missing_list_is_a_layout_change():
    whole = json.loads(UNDERDOG)["posts"][0]
    elsewhere = whole | {"url": "https://evil.example/UnderdogNBA/status/1"}
    data = {"posts": [{"url": "https://x.com/a/status/1"}, elsewhere]}
    assert parse_x_search(data) == []
    assert parse_reddit({"posts": [{"id": "x"}]}) == []
    with pytest.raises(SourceError, match="no 'posts'"):
        parse_x_search({"tweets": []})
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
        assert social(store, path, t).latest(SINCE, TODAY) == ()
    assert t.requests == []
    assert store.count(COUNTER, TODAY) == 0
    assert len(caplog.records) == 1 and "no API key" in caplog.text


def test_no_key_file_configured_reads_nothing(store):
    t = Transport()
    assert social(store, None, t).latest(SINCE, TODAY) == ()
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
        b'{"success": false, "posts": []}',
        b'{"success": true}',
    ],
)
def test_a_failing_call_gives_no_posts_logs_once_and_leaves_the_counter(
    store, key_file, failure, caplog
):
    t = Transport(failure)
    with caplog.at_level(logging.WARNING):
        posts = social(store, key_file, t, subreddits=()).latest(SINCE, TODAY)
    assert posts == ()
    assert len(t.requests) == 1  # no retry: each call costs a credit
    assert store.count(COUNTER, TODAY) == 0
    assert len(caplog.records) == 1
    assert "could not read X @UnderdogNBA" in caplog.text
    assert KEY not in caplog.text


def test_each_source_fails_alone(store, key_file):
    t = Transport(http_error(429), REDDIT)
    posts = social(store, key_file, t).latest(SINCE, TODAY)
    assert posts and {p.source for p in posts} == {"reddit"}
    assert store.count(COUNTER, TODAY) == 1


def test_the_daily_cap_stops_calls_and_logs_once(store, key_file, caplog):
    for _ in range(2):
        store.bump(COUNTER, TODAY)
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert social(store, key_file, t, daily_calls=2).latest(SINCE, TODAY) == ()
    assert t.requests == []
    assert len(caplog.records) == 1 and "daily cap of 2 calls" in caplog.text
    assert store.count(COUNTER, date(2026, 12, 3)) == 0


def test_the_cap_is_checked_before_each_call(store, key_file):
    t = Transport(UNDERDOG)
    posts = social(store, key_file, t, daily_calls=1).latest(SINCE, TODAY)
    assert len(t.requests) == 1 and {p.source for p in posts} == {"x"}
    assert store.count(COUNTER, TODAY) == 1


@pytest.mark.parametrize(
    ("accounts", "subs"),
    [(("Underdog NBA",), ()), (("../v1/admin",), ()), ((), ("fantasy bball",)), ((), ("x?y=1",))],
)
def test_a_bad_handle_or_subreddit_never_reaches_the_network(store, key_file, accounts, subs):
    t = Transport()
    assert (
        social(store, key_file, t, x_accounts=accounts, subreddits=subs).latest(SINCE, TODAY) == ()
    )
    assert t.requests == []


def test_nothing_configured_reads_no_key_and_calls_nothing(store, tmp_path, caplog):
    t = Transport()
    caplog.set_level(logging.WARNING)
    assert (
        social(store, tmp_path / "absent", t, x_accounts=(), subreddits=()).latest(SINCE, TODAY)
        == ()
    )
    assert t.requests == []
    assert caplog.records == []  # no key was looked for


def test_the_default_subreddit_is_fantasybball():
    assert SocialSettings().subreddits == ("fantasybball",)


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


def test_recorded_responses_hold_no_key_or_credit_fields():
    for path in SC.glob("*.json"):
        data = json.loads(path.read_text())
        assert not {"credits_remaining", "credits_charged"} & set(data), path.name
        assert "x-api-key" not in path.read_text().lower(), path.name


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
