"""Bluesky source on recorded public author feeds (tests/fixtures/bluesky/, recorded 2026-12-02
and trimmed to the fields the parser reads: no cids, avatars or embeds); no network."""

import copy
import io
import json
import logging
import urllib.error
import urllib.parse
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path

import pytest

from lineups_agent.signals.bluesky import HOST, LIMIT, PATH, Bluesky, parse_author_feed
from lineups_agent.signals.health import SourceHealth
from lineups_agent.signals.http import SourceError, get_json

BSKY = Path(__file__).parent / "fixtures" / "bluesky"
JOSH = (BSKY / "author_feed_joshlloyd.json").read_bytes()
BBM = (BSKY / "author_feed_bbmalerts.json").read_bytes()
SINCE = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)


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


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(f"https://{HOST}{PATH}", code, "err", Message(), io.BytesIO())


def test_recorded_feeds_become_posts_newest_first():
    t = Transport(JOSH, BBM)
    posts = Bluesky(["joshlloyd.bsky.social", "bbmalerts.bsky.social"], transport=t).latest(SINCE)
    queries = [urllib.parse.urlsplit(r.full_url) for r in t.requests]
    assert [(q.hostname, q.path) for q in queries] == [(HOST, PATH)] * 2
    assert [dict(urllib.parse.parse_qsl(q.query)) for q in queries] == [
        {"actor": "joshlloyd.bsky.social", "filter": "posts_no_replies", "limit": str(LIMIT)},
        {"actor": "bbmalerts.bsky.social", "filter": "posts_no_replies", "limit": str(LIMIT)},
    ]
    assert all(r.get_method() == "GET" and not r.has_header("Cookie") for r in t.requests)
    assert all(not r.has_header("Authorization") for r in t.requests)
    assert len(posts) == 40
    assert [p.posted_at for p in posts] == sorted((p.posted_at for p in posts), reverse=True)
    newest = posts[0]
    assert (newest.source, newest.author) == ("bluesky", "bbmalerts.bsky.social")
    assert newest.text.startswith("Paul Reed C DET - Questionable - Wednesday vs MEM")
    assert newest.post_id == "3n3p5ur4mhi2u"
    assert newest.url == "https://bsky.app/profile/bbmalerts.bsky.social/post/3n3p5ur4mhi2u"
    assert newest.posted_at == datetime(2026, 12, 2, 16, 16, 0, 650000, tzinfo=UTC)  # indexedAt


def test_posts_before_since_are_dropped():
    late = datetime(2026, 12, 2, 6, 0, tzinfo=UTC)
    posts = Bluesky(["joshlloyd.bsky.social"], transport=Transport(JOSH)).latest(late)
    assert len(posts) == 3 and all(p.posted_at >= late for p in posts)


def test_replies_and_reposts_are_skipped():
    data = json.loads(BBM)
    own = data["feed"][0]
    reply = copy.deepcopy(own) | {"reply": {"root": {}, "parent": {}}}
    record_reply = copy.deepcopy(own)
    record_reply["post"]["record"]["reply"] = {"root": {}, "parent": {}}
    repost = copy.deepcopy(own) | {"reason": {"$type": "app.bsky.feed.defs#reasonRepost"}}
    posts = parse_author_feed({"feed": [reply, record_reply, repost, own]})
    assert [p.post_id for p in posts] == ["3n3p5ur4mhi2u"]


def test_a_malformed_item_is_skipped_and_a_missing_feed_is_a_layout_change():
    own = json.loads(BBM)["feed"][0]
    naive = copy.deepcopy(own)
    naive["post"]["indexedAt"] = "2026-12-02T16:16:00"
    later = copy.deepcopy(own)
    later["post"]["indexedAt"] = "soon"
    posts = parse_author_feed({"feed": ["x", {"post": {}}, naive, later, own]})
    assert len(posts) == 1
    for bad in ({"posts": []}, [], {"feed": {}}):
        with pytest.raises(SourceError, match="no 'feed'"):
            parse_author_feed(bad)


@pytest.mark.parametrize(
    "failure", [http_error(400), http_error(500), TimeoutError("timed out"), b"nope", b"{}"]
)
def test_each_account_fails_alone_and_logs_once(failure, caplog):
    t = Transport(failure, BBM)
    with caplog.at_level(logging.WARNING):
        posts = Bluesky(["joshlloyd.bsky.social", "bbmalerts.bsky.social"], transport=t).latest(
            SINCE
        )
    assert len(posts) == 20
    assert len(caplog.records) == 1 and "could not read 'joshlloyd.bsky.social'" in caplog.text


@pytest.mark.parametrize(
    "actor", ["joshlloyd", "@joshlloyd.bsky.social", "a b.social", "x.y?z=1", "-a.social", ""]
)
def test_a_bad_handle_never_reaches_the_network(actor, caplog):
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert Bluesky([actor], transport=t).latest(SINCE) == ()
    assert t.requests == []
    assert "not a Bluesky handle" in caplog.text


def test_no_accounts_calls_nothing():
    t = Transport()
    assert Bluesky([], transport=t).latest(SINCE) == ()
    assert t.requests == []


@pytest.mark.parametrize(
    "url",
    [
        f"https://bsky.social{PATH}",
        f"http://{HOST}{PATH}",
        f"https://api.bsky.app{PATH}",
        f"https://{HOST}:8443{PATH}",
    ],
)
def test_the_bluesky_host_is_pinned(url):
    t = Transport(b"{}")
    with pytest.raises(SourceError, match="refused"):
        get_json(url, host=HOST, timeout_s=1, transport=t)
    assert t.requests == []


# --- health (#74) ------------------------------------------------------------------------


def test_bluesky_reports_its_posts_and_its_first_failure():
    ok = Bluesky(["bbmalerts.bsky.social"], transport=Transport(BBM))
    assert ok.health is None
    n = len(ok.latest(SINCE))
    assert ok.health == SourceHealth("Bluesky", "ok", n) and n > 0
    one_down = Bluesky(["joshlloyd.bsky.social", "bbmalerts.bsky.social"],
                       transport=Transport(http_error(500), BBM))  # fmt: skip
    assert len(one_down.latest(SINCE)) == n
    assert one_down.health == SourceHealth(
        "Bluesky", "failed", n, "could not read 'joshlloyd.bsky.social': HTTP 500"
    )


def test_bluesky_without_accounts_is_not_configured():
    t = Transport()
    source = Bluesky([], transport=t)
    assert source.latest(SINCE) == ()
    assert source.health == SourceHealth("Bluesky", "not configured")
    assert source.health.line == "Bluesky: not configured"
    assert t.requests == []
