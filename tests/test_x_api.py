"""X API source on recorded responses (tests/fixtures/x/, recorded 2026-12-02: bodies only,
no headers, pagination tokens removed); no network."""

import io
import json
import logging
import urllib.error
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest

from lineups_agent.config import AddsConfig
from lineups_agent.signals.health import SourceHealth
from lineups_agent.signals.http import SourceError, get_json
from lineups_agent.signals.x_api import (
    HOST,
    MAX_RESULTS,
    POSTS,
    QUERY_LIMIT,
    USERS,
    XApi,
    XSettings,
    parse_posts,
    read_token,
    search_query,
)
from lineups_agent.state import StateStore

FIX = Path(__file__).parent / "fixtures"
X = FIX / "x"
USERS_BY = (X / "users_by.json").read_bytes()
TIMELINE = (X / "user_tweets_underdognba.json").read_bytes()
SEARCH = (X / "search_recent_news.json").read_bytes()
EMPTY = b'{"meta": {"result_count": 0}}'  # docs.x.com: no "data" when nothing matched
TOKEN = "AAAAAAAAAAAAAAAAAAAAAfake-token-for-tests"
NOW = datetime(2026, 12, 2, 17, 29, tzinfo=UTC)
SINCE = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
DEC = date(2026, 12, 1)
UNDERDOG = "1448762998840074240"
NEWEST = "2128143406496976957"
KEYWORDS = ("out", "questionable", "will play", 'say "return"', "  ")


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

    def calls(self) -> list[tuple[str, dict]]:
        out = []
        for req in self.requests:
            parts = urllib.parse.urlsplit(req.full_url)
            out.append((parts.path, dict(urllib.parse.parse_qsl(parts.query))))
        return out


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(f"https://{HOST}/2", code, "err", Message(), io.BytesIO())


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


@pytest.fixture
def token_file(tmp_path):
    p = tmp_path / "x-token.txt"
    p.write_text(f"# the X app's bearer token\n\n{TOKEN}\n")
    return p


def x_api(store, token_file, transport, now=NOW, **settings) -> XApi:
    cfg = {"token_file": token_file, "keywords": KEYWORDS} | settings
    return XApi(XSettings(**cfg), store, transport=transport, now=lambda: now)


def known(store, **ids) -> None:
    for handle, uid in ids.items():
        store.set_value(f"x:user:{handle.lower()}", uid)


# --- whole timeline ----------------------------------------------------------------------


def test_a_recorded_timeline_becomes_posts_and_advances_since_id(store, token_file):
    t = Transport(USERS_BY, TIMELINE)
    posts = x_api(store, token_file, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE)
    assert t.calls() == [
        ("/2/users/by", {"usernames": "underdognba"}),
        (
            f"/2/users/{UNDERDOG}/tweets",
            {
                "max_results": str(MAX_RESULTS),
                "exclude": "replies,retweets",
                "tweet.fields": "created_at,note_tweet",
                "start_time": "2026-12-01T00:00:00Z",
            },
        ),
    ]
    for req in t.requests:
        assert urllib.parse.urlsplit(req.full_url).hostname == HOST
        assert req.get_method() == "GET"
        assert req.get_header("Authorization") == f"Bearer {TOKEN}"
        assert not req.has_header("Cookie")
    assert len(posts) == 5
    first = posts[0]
    assert (first.source, first.author, first.post_id) == ("x", "UnderdogNBA", NEWEST)
    assert first.posted_at == datetime(2026, 12, 2, 15, 5, 1, tzinfo=UTC)
    assert first.url == f"https://x.com/UnderdogNBA/status/{NEWEST}"
    # A long post's whole text comes from note_tweet, past the 280-character cut.
    assert first.text.startswith("Injuries 12/2") and first.text.endswith(
        "LAC:\nYet to submit (b2b)"
    )
    assert posts[3].text.startswith("Kerr: Stephen Curry (oblique) will scrimmage")
    assert [p.posted_at for p in posts] == sorted((p.posted_at for p in posts), reverse=True)
    assert store.value(f"x:since:user:{UNDERDOG}") == NEWEST
    assert (store.count(POSTS, DEC), store.count(USERS, DEC)) == (5, 5)


def test_a_second_poll_with_nothing_new_returns_nothing(store, token_file):
    source = x_api(store, token_file, t := Transport(USERS_BY, TIMELINE, EMPTY),
                   timeline_accounts=("UnderdogNBA",))  # fmt: skip
    source.latest(SINCE)
    assert source.latest(SINCE) == ()
    path, params = t.calls()[2]
    assert path == f"/2/users/{UNDERDOG}/tweets"
    assert params["since_id"] == NEWEST and "start_time" not in params
    assert store.value(f"x:since:user:{UNDERDOG}") == NEWEST
    assert store.count(USERS, DEC) == 5  # the id came from the state DB


@pytest.mark.parametrize("newest", ["12x", 2128143406496976957, ""])
def test_a_newest_id_that_is_not_an_id_is_not_kept(store, token_file, newest):
    known(store, UnderdogNBA=UNDERDOG)
    body = json.dumps({"meta": {"result_count": 0, "newest_id": newest}}).encode()
    x_api(store, token_file, Transport(body), timeline_accounts=("UnderdogNBA",)).latest(SINCE)
    assert store.value(f"x:since:user:{UNDERDOG}") is None


def test_posts_before_since_are_dropped(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    late = datetime(2026, 12, 2, 7, 5, tzinfo=UTC)
    posts = x_api(store, token_file, Transport(TIMELINE), timeline_accounts=("UnderdogNBA",))
    assert [p.posted_at.hour for p in posts.latest(late)] == [15, 7]


# --- filtered search ---------------------------------------------------------------------


def test_search_query_holds_the_accounts_and_the_keywords():
    assert search_query(["ShamsCharania", "UnderdogNBA"], KEYWORDS) == (
        '(from:ShamsCharania OR from:UnderdogNBA) (out OR questionable OR "will play" OR '
        '"say return") -is:retweet -is:reply'
    )


def test_search_query_refuses_no_keywords_and_a_query_over_the_limit():
    with pytest.raises(SourceError, match="no filter keywords"):
        search_query(["UnderdogNBA"], ("", ' " '))
    many = tuple(f"keyword{n}" for n in range(60))
    with pytest.raises(SourceError, match=f"over {QUERY_LIMIT}"):
        search_query(["UnderdogNBA"], many)


def test_the_news_accounts_are_read_through_one_filtered_search(store, token_file):
    known(store, ShamsCharania="178580925", UnderdogNBA=UNDERDOG)
    t = Transport(SEARCH)
    source = x_api(
        store,
        token_file,
        t,
        filtered_accounts=("ShamsCharania", "UnderdogNBA"),
        keywords=("out", "questionable", "doubtful", "injured", "return", "start", "available"),
    )
    posts = source.latest(SINCE)
    [(path, params)] = t.calls()
    assert path == "/2/tweets/search/recent"
    assert params == {
        "query": "(from:ShamsCharania OR from:UnderdogNBA) (out OR questionable OR doubtful OR "
        "injured OR return OR start OR available) -is:retweet -is:reply",
        "max_results": str(MAX_RESULTS),
        "tweet.fields": "created_at,author_id,note_tweet",
        "start_time": "2026-12-01T00:00:00Z",
    }
    assert len(posts) == 10
    assert {p.author for p in posts} == {"UnderdogNBA"}
    # X matched on the keywords: each post returned (and billed) holds one.
    words = ("out", "questionable", "doubtful", "injur", "return", "start", "available")
    assert all(any(w in p.text.lower() for w in words) for p in posts)
    assert store.value(f"x:since:search:{params['query']}") == NEWEST
    assert store.count(POSTS, DEC) == 10


NEWEST_AT = datetime(2026, 12, 2, 15, 5, 1, 758000, tzinfo=UTC)  # from NEWEST's snowflake
NEWS_QUERY = "(from:UnderdogNBA) (out) -is:retweet -is:reply"


def news(store, token_file, transport, now) -> XApi:
    known(store, UnderdogNBA=UNDERDOG)
    return x_api(
        store, token_file, transport, now=now, filtered_accounts=("UnderdogNBA",), keywords=("out",)
    )


def test_a_search_since_id_older_than_the_window_is_not_sent(store, token_file):
    """Verifier V1's repro: the search sits idle 8 days (a break, the off-season, the Mac off),
    and its kept since_id is from before recent search's 7-day window."""
    news(store, token_file, Transport(SEARCH), NOW).latest(NOW - timedelta(hours=3))
    assert store.value(f"x:since:search:{NEWS_QUERY}") == NEWEST
    later = NOW + timedelta(days=8)
    t = Transport(EMPTY)
    news(store, token_file, t, later).latest(later - timedelta(days=30))
    [(_, params)] = t.calls()
    assert "since_id" not in params
    assert params["start_time"] == "2026-12-03T17:30:00Z"  # later - 7 days + 1 minute


@pytest.mark.parametrize(
    ("after_window_start", "sent"),
    [
        (timedelta(hours=1), True),  # posted exactly the margin inside the window
        (timedelta(hours=1) - timedelta(milliseconds=1), False),
        (timedelta(days=6), True),
    ],
)
def test_a_search_since_id_is_sent_only_with_a_margin_inside_the_window(
    store, token_file, after_window_start, sent
):
    store.set_value(f"x:since:search:{NEWS_QUERY}", NEWEST)
    now = NEWEST_AT + timedelta(days=7) - after_window_start
    t = Transport(EMPTY)
    news(store, token_file, t, now).latest(now - timedelta(hours=3))
    [(_, params)] = t.calls()
    assert ("since_id" in params) is sent
    assert ("start_time" in params) is not sent


def test_a_timeline_since_id_has_no_window(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    store.set_value(f"x:since:user:{UNDERDOG}", NEWEST)
    later = NOW + timedelta(days=60)
    t = Transport(EMPTY)
    x_api(store, token_file, t, now=later, timeline_accounts=("UnderdogNBA",)).latest(later)
    assert t.calls()[0][1]["since_id"] == NEWEST


def test_a_400_from_search_clears_its_cursor_logged_once(store, token_file, caplog):
    key = f"x:since:search:{NEWS_QUERY}"
    store.set_value(key, NEWEST)
    t = Transport(http_error(400), EMPTY)
    source = news(store, token_file, t, NOW)
    with caplog.at_level(logging.WARNING):
        assert source.latest(SINCE) == ()
    assert len(caplog.records) == 1
    assert "could not search the news accounts: HTTP 400; its cursor is cleared" in caplog.text
    assert store.value(key) is None
    source.latest(SINCE)  # the next poll heals: start_time, no since_id
    assert "since_id" not in t.calls()[1][1] and "start_time" in t.calls()[1][1]


@pytest.mark.parametrize("failure", [http_error(503), http_error(404), b"[]"])
def test_other_search_failures_keep_the_cursor(store, token_file, failure):
    key = f"x:since:search:{NEWS_QUERY}"
    store.set_value(key, NEWEST)
    news(store, token_file, Transport(failure), NOW).latest(SINCE)
    assert store.value(key) == NEWEST


def test_a_400_from_a_timeline_keeps_its_cursor(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    store.set_value(f"x:since:user:{UNDERDOG}", NEWEST)
    t = Transport(http_error(400))
    x_api(store, token_file, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE)
    assert store.value(f"x:since:user:{UNDERDOG}") == NEWEST


def test_a_first_search_starts_inside_the_seven_day_window(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    t = Transport(EMPTY)
    x_api(store, token_file, t, filtered_accounts=("UnderdogNBA",)).latest(NOW - timedelta(days=30))
    assert t.calls()[0][1]["start_time"] == "2026-11-25T17:30:00Z"


def test_a_search_author_unknown_to_the_cache_keeps_its_id(store, token_file):
    data = json.loads(SEARCH)
    posts = parse_posts(data, authors={})
    assert {p.author for p in posts} == {UNDERDOG}


def test_a_query_too_long_is_logged_and_never_sent(store, token_file, caplog):
    known(store, UnderdogNBA=UNDERDOG)
    t = Transport()
    many = tuple(f"keyword{n}" for n in range(60))
    with caplog.at_level(logging.WARNING):
        posts = x_api(store, token_file, t, filtered_accounts=("UnderdogNBA",), keywords=many)
        assert posts.latest(SINCE) == ()
    assert t.requests == []
    assert len(caplog.records) == 1 and "over 512" in caplog.text


# --- user ids ----------------------------------------------------------------------------


def test_user_ids_are_looked_up_once_in_one_call(store, token_file):
    handles = ("ShamsCharania", "UnderdogNBA", "redrock_bball", "MS_NBAFantasy", "DanBesbris")
    empty = [EMPTY] * 3
    t = Transport(USERS_BY, EMPTY, *empty, EMPTY, *empty)
    source = x_api(
        store, token_file, t, filtered_accounts=handles[:2], timeline_accounts=handles[2:]
    )
    source.latest(SINCE)
    source.latest(SINCE)
    paths = [path for path, _ in t.calls()]
    assert paths.count("/2/users/by") == 1
    order = handles[2:] + handles[:2]  # timeline accounts, then the news accounts
    assert t.calls()[0][1] == {"usernames": ",".join(h.lower() for h in order)}
    assert store.value("x:user:redrock_bball") == "2148717062"
    assert len(paths) == 9 and store.count(USERS, DEC) == 5


def test_an_account_x_does_not_know_is_skipped_and_logged(store, token_file, caplog):
    body = json.dumps({"errors": [{"value": "nobody_here", "title": "Not Found Error"}]})
    t = Transport(body.encode())
    with caplog.at_level(logging.WARNING):
        assert x_api(store, token_file, t, timeline_accounts=("nobody_here",)).latest(SINCE) == ()
    assert len(t.requests) == 1
    assert "no user id for nobody_here" in caplog.text
    assert store.value("x:user:nobody_here") is None


def test_a_bad_user_lookup_reads_only_the_cached_accounts(store, token_file, caplog):
    known(store, UnderdogNBA=UNDERDOG)
    for bad in (b'{"data": {"id": "1"}}', b"[]"):
        caplog.clear()
        t = Transport(bad, EMPTY)
        with caplog.at_level(logging.WARNING):
            source = x_api(store, token_file, t, timeline_accounts=("UnderdogNBA", "DanBesbris"))
            assert source.latest(SINCE) == ()
        assert [path for path, _ in t.calls()][1] == f"/2/users/{UNDERDOG}/tweets"
        assert len(caplog.records) == 1 and "could not look up accounts" in caplog.text
    assert store.count(USERS, DEC) == 0


def test_user_rows_that_are_not_requested_or_well_formed_are_not_kept(store, token_file):
    data = {
        "data": [
            "not a user",
            {"id": "12x", "username": "UnderdogNBA"},
            {"id": "99", "username": "someone_else"},
        ]
    }
    t = Transport(json.dumps(data).encode())
    assert x_api(store, token_file, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE) == ()
    assert store.value("x:user:underdognba") is None
    assert store.value("x:user:someone_else") is None


@pytest.mark.parametrize("handle", ["@UnderdogNBA", "a b", "x?y=1", "../2/users", "a" * 16, ""])
def test_a_bad_handle_never_reaches_the_network(store, token_file, handle, caplog):
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert x_api(store, token_file, t, timeline_accounts=(handle,)).latest(SINCE) == ()
    assert t.requests == []
    assert "not an X handle" in caplog.text


def test_nothing_configured_reads_no_token_and_calls_nothing(store, tmp_path, caplog):
    t = Transport()
    caplog.set_level(logging.WARNING)
    assert x_api(store, tmp_path / "absent", t).latest(SINCE) == ()
    assert t.requests == [] and caplog.records == []


# --- budget ------------------------------------------------------------------------------


def test_with_1999_spent_no_call_is_made_and_the_1st_resumes(store, token_file, caplog):
    known(store, UnderdogNBA=UNDERDOG)
    store.bump(POSTS, DEC, by=3998)  # 3998 * $0.005 = $19.99
    end = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    t = Transport()
    source = x_api(store, token_file, t, now=end, timeline_accounts=("UnderdogNBA",))
    with caplog.at_level(logging.WARNING):
        assert source.latest(SINCE) == ()
        assert source.latest(SINCE) == ()
    assert t.requests == []
    assert len(caplog.records) == 2 and "monthly budget $20.00 reached ($19.99" in caplog.text
    # status shows it once, quietly: one alert for the month, however many polls.
    alerts = store.events(end - timedelta(hours=1), ["alert"])
    assert [a["payload"]["key"] for a in alerts] == ["x-budget:2026-12"]
    assert alerts[0]["payload"]["notified"] is False
    t = Transport(TIMELINE)
    jan = x_api(store, token_file, t, now=datetime(2027, 1, 1, 0, 1, tzinfo=UTC),
                timeline_accounts=("UnderdogNBA",))  # fmt: skip
    assert len(jan.latest(SINCE)) == 5
    assert store.count(POSTS, date(2027, 1, 1)) == 5


def test_once_the_budget_is_reached_x_is_not_called_until_the_1st(store, token_file, caplog):
    """Verifier V2's repro: after a read is refused, a newly configured account's user lookup
    ($0.010, which would still fit) is not sent either."""
    known(store, UnderdogNBA=UNDERDOG)
    store.bump(POSTS, DEC, by=3980)  # $19.90: room for a lookup, not for a page of posts
    now = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
    t = Transport()
    x_api(store, token_file, t, now=now, timeline_accounts=("UnderdogNBA",)).latest(SINCE)
    assert t.requests == [] and store.value("x:budget_reached") == "2026-12-01"
    both = ("UnderdogNBA", "redrock_bball")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert x_api(store, token_file, t, now=now, timeline_accounts=both).latest(SINCE) == ()
    assert t.requests == []
    assert len(caplog.records) == 1 and "monthly budget reached" in caplog.text
    jan = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    t = Transport(USERS_BY, EMPTY, EMPTY)
    x_api(store, token_file, t, now=jan, timeline_accounts=both).latest(SINCE)
    assert [path for path, _ in t.calls()][0] == "/2/users/by"


def test_a_call_that_fits_the_budget_is_made(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    store.bump(POSTS, DEC, by=4000 - MAX_RESULTS)  # exactly room for one full page
    t = Transport(EMPTY)
    x_api(store, token_file, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE)
    assert len(t.requests) == 1


@pytest.mark.parametrize(
    ("posts", "calls"),
    [
        (3999, []),  # $19.995: no room for a $0.010 user
        # $19.985: room for the user; the five users returned leave no room for a timeline.
        (3997, ["/2/users/by"]),
    ],
)
def test_user_lookups_count_against_the_budget_at_their_price(store, token_file, posts, calls):
    store.bump(POSTS, DEC, by=posts)
    t = Transport(USERS_BY)
    x_api(store, token_file, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE)
    assert [path for path, _ in t.calls()] == calls


def test_the_budget_and_prices_come_from_config(store, tmp_path):
    adds = AddsConfig(
        x_accounts=["redrock_bball"],
        x_filtered_accounts=["UnderdogNBA"],
        x_filter_keywords=["out"],
        x_bearer_token_file=str(tmp_path / "t.txt"),
        x_monthly_budget_usd=5,
        x_post_price_usd=0.01,
        x_user_price_usd=0.02,
    )
    s = XApi.from_config(adds, store)._settings
    assert s == XSettings(
        timeline_accounts=("redrock_bball",),
        filtered_accounts=("UnderdogNBA",),
        keywords=("out",),
        token_file=tmp_path / "t.txt",
        monthly_budget_usd=5,
        post_price_usd=0.01,
        user_price_usd=0.02,
    )


# --- failures ----------------------------------------------------------------------------


@pytest.mark.parametrize("code", [401, 402, 403, 429])
def test_an_account_wide_refusal_stops_the_poll_logged_once(store, token_file, code, caplog):
    known(store, UnderdogNBA=UNDERDOG, DanBesbris="727391744", ShamsCharania="178580925")
    t = Transport(http_error(code))
    source = x_api(
        store,
        token_file,
        t,
        filtered_accounts=("ShamsCharania",),
        timeline_accounts=("UnderdogNBA", "DanBesbris"),
    )
    with caplog.at_level(logging.WARNING):
        assert source.latest(SINCE) == ()
    assert len(t.requests) == 1
    assert len(caplog.records) == 1 and f"HTTP {code}" in caplog.text
    assert TOKEN not in caplog.text


def test_a_402_on_the_user_lookup_stops_the_poll(store, token_file, caplog):
    t = Transport(http_error(402))
    with caplog.at_level(logging.WARNING):
        assert x_api(store, token_file, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE) == ()
    assert len(t.requests) == 1 and len(caplog.records) == 1


@pytest.mark.parametrize(
    "failure",
    [
        http_error(500),
        http_error(400),
        TimeoutError("timed out"),
        b"not json",
        b"[]",
        b'{"data": []}',
        b'{"data": {"id": "1"}, "meta": {}}',
        b'{"meta": "none"}',
    ],
)
def test_one_failing_account_does_not_stop_the_others(store, token_file, failure, caplog):
    known(store, UnderdogNBA=UNDERDOG, DanBesbris="727391744")
    t = Transport(failure, TIMELINE)
    source = x_api(store, token_file, t, timeline_accounts=("DanBesbris", "UnderdogNBA"))
    with caplog.at_level(logging.WARNING):
        posts = source.latest(SINCE)
    assert len(posts) == 5 and len(t.requests) == 2
    assert len(caplog.records) == 1 and "could not read @DanBesbris" in caplog.text
    assert store.value("x:since:user:727391744") is None
    assert TOKEN not in caplog.text


def test_a_failing_search_does_not_stop_the_timelines(store, token_file, caplog):
    known(store, UnderdogNBA=UNDERDOG, DanBesbris="727391744")
    t = Transport(http_error(503), TIMELINE)
    source = x_api(
        store, token_file, t, filtered_accounts=("UnderdogNBA",), timeline_accounts=("DanBesbris",)
    )
    with caplog.at_level(logging.WARNING):
        assert len(source.latest(SINCE)) == 5
    assert "could not search the news accounts: HTTP 503" in caplog.text


def test_a_post_that_does_not_parse_is_skipped():
    whole = json.loads(TIMELINE)["data"][1]
    rows = [
        {"id": "1"},
        whole | {"created_at": "soon"},
        whole | {"created_at": "2026-12-02T07:11:44"},  # no zone
        whole | {"id": "12x"},
        whole | {"note_tweet": "not an object"},
    ]
    posts = parse_posts({"data": rows, "meta": {}}, author="UnderdogNBA")
    assert [p.text for p in posts] == [whole["text"]]
    with pytest.raises(SourceError, match="no 'meta'"):
        parse_posts({"data": []})
    with pytest.raises(SourceError, match="not a list"):
        parse_posts({"data": {"id": "1"}, "meta": {}})


# --- the token ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", [None, "", "# only a comment\n\n"])
def test_a_missing_token_reads_nothing_and_logs_once(store, tmp_path, content, caplog):
    path = tmp_path / "x-token.txt"
    if content is not None:
        path.write_text(content)
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert x_api(store, path, t, timeline_accounts=("UnderdogNBA",)).latest(SINCE) == ()
    assert t.requests == []
    assert len(caplog.records) == 1 and "no bearer token" in caplog.text


def test_read_token(tmp_path):
    assert read_token(None) is None
    assert read_token(tmp_path) is None  # a directory
    binary = tmp_path / "bin"
    binary.write_bytes(b"\xff\xfe\x00")
    assert read_token(binary) is None
    p = tmp_path / "t"
    p.write_text(f"  {TOKEN}  \nsecond line\n")
    assert read_token(p) == TOKEN


def test_the_recorded_responses_hold_no_token_or_headers():
    for path in sorted((FIX / "x").glob("*.json")) + sorted((FIX / "bluesky").glob("*.json")):
        text = path.read_text().lower()
        assert "bearer" not in text and "authorization" not in text, path
        assert "a" * 20 not in text, path  # X bearer tokens open with a run of A's
        json.loads(text)  # bodies only


def test_a_token_file_name_is_ignored_by_git():
    ignore = (Path(__file__).parents[1] / ".gitignore").read_text().splitlines()
    assert "*token*.txt" in ignore


# --- the host ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.twitter.com/2/users/by?usernames=a",
        "http://api.x.com/2/users/by?usernames=a",
        "https://api.x.com.evil.example/2/users/by",
        "https://x.com/2/users/by",
    ],
)
def test_the_x_host_is_pinned(url):
    t = Transport(b"{}")
    with pytest.raises(SourceError, match="refused"):
        get_json(url, host=HOST, timeout_s=1, transport=t)
    assert t.requests == []


# --- health (#74) ------------------------------------------------------------------------


def test_x_reports_its_posts_as_an_ok_health_line(store, token_file):
    source = x_api(store, token_file, Transport(USERS_BY, TIMELINE),
                   timeline_accounts=("UnderdogNBA",))  # fmt: skip
    assert source.health is None
    source.latest(SINCE)
    assert source.health == SourceHealth("X", "ok", 5)
    assert source.health.line == "X: 5 posts"


def test_x_without_accounts_or_a_token_file_is_not_configured(store, token_file, tmp_path):
    t = Transport()
    nobody = x_api(store, token_file, t)
    nobody.latest(SINCE)
    assert nobody.health == SourceHealth("X", "not configured")
    no_file = x_api(store, tmp_path / "none.txt", t, timeline_accounts=("UnderdogNBA",))
    no_file.latest(SINCE)
    assert no_file.health == SourceHealth("X", "not configured")
    unset = x_api(store, None, t, timeline_accounts=("UnderdogNBA",))
    unset.latest(SINCE)
    assert unset.health == SourceHealth("X", "not configured")
    assert t.requests == []


def test_x_with_a_token_file_but_no_token_is_off(store, tmp_path):
    empty = tmp_path / "x-token.txt"
    empty.write_text("# no token yet\n")
    source = x_api(store, empty, Transport(), timeline_accounts=("UnderdogNBA",))
    source.latest(SINCE)
    assert source.health == SourceHealth("X", "off", reason="no bearer token")
    assert source.health.line == "X: off: no bearer token"


def test_x_with_its_budget_reached_is_off_in_the_poll_and_after(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    store.bump(POSTS, DEC, by=3998)
    source = x_api(store, token_file, Transport(), timeline_accounts=("UnderdogNBA",))
    source.latest(SINCE)
    assert source.health == SourceHealth("X", "off", reason="monthly budget reached")
    later = x_api(store, token_file, Transport(), timeline_accounts=("UnderdogNBA",))
    later.latest(SINCE)  # the month's stored stop, before any call
    assert later.health == SourceHealth("X", "off", reason="monthly budget reached")


def test_x_reports_its_first_failure_with_the_posts_it_still_read(store, token_file):
    known(store, UnderdogNBA=UNDERDOG, redrock_bball="2148717062")
    t = Transport(http_error(503), TIMELINE)
    source = x_api(store, token_file, t, timeline_accounts=("redrock_bball", "UnderdogNBA"))
    assert len(source.latest(SINCE)) == 5
    assert source.health == SourceHealth(
        "X", "failed", 5, "could not read @redrock_bball: HTTP 503"
    )
    assert source.health.line == "X: 5 posts, failed: could not read @redrock_bball: HTTP 503"


def test_x_with_no_account_it_knows_is_not_ok(store, token_file):
    """V1-3: every configured account unknown to X (renamed, suspended, a typo)."""
    body = json.dumps({"errors": [{"value": "nobody_here", "title": "Not Found Error"}]})
    source = x_api(store, token_file, Transport(body.encode()), timeline_accounts=("nobody_here",))
    assert source.latest(SINCE) == ()
    assert source.health == SourceHealth("X", "failed", 0, "no user id for nobody_here")


def test_x_names_an_unknown_account_beside_the_posts_of_the_others(store, token_file):
    known(store, UnderdogNBA=UNDERDOG)
    body = json.dumps({"errors": [{"value": "nobody_here", "title": "Not Found Error"}]})
    t = Transport(body.encode(), TIMELINE)
    source = x_api(store, token_file, t, timeline_accounts=("UnderdogNBA", "nobody_here"))
    assert len(source.latest(SINCE)) == 5
    assert source.health.line == "X: 5 posts, failed: no user id for nobody_here"


def test_x_accounts_that_are_not_handles_say_so_rather_than_not_configured(store, token_file):
    t = Transport()
    bad = x_api(store, token_file, t, timeline_accounts=("not a handle",))
    assert bad.latest(SINCE) == ()
    assert bad.health == SourceHealth("X", "failed", 0, "not an X handle: 'not a handle'")
    assert t.requests == []
    known(store, UnderdogNBA=UNDERDOG)
    some = x_api(store, token_file, Transport(TIMELINE),
                 timeline_accounts=("UnderdogNBA", "@bad"))  # fmt: skip
    assert len(some.latest(SINCE)) == 5
    assert some.health.line == "X: 5 posts, failed: not an X handle: '@bad'"


def test_x_news_accounts_that_are_not_handles_say_so_rather_than_not_configured(store, token_file):
    """V2-1: every news account mistyped (with the @), and no timeline accounts."""
    t = Transport()
    news = x_api(store, token_file, t, filtered_accounts=("@ShamsCharania",))
    assert news.latest(SINCE) == ()
    assert news.health.line == "X: failed: not an X handle: '@ShamsCharania'"
    assert t.requests == []
