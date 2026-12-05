"""Posts from Bluesky's public AppView (``public.api.bsky.app``): no key, GET only.

``GET /xrpc/app.bsky.feed.getAuthorFeed?actor=<handle>&filter=posts_no_replies&limit=<n>``,
which Bluesky documents as public (no auth) and served best from ``public.api.bsky.app``.
Checked against the lexicon and recorded responses (``tests/fixtures/bluesky/``). Reposts and
replies are skipped, so each post is the account's own. Its time is ``indexedAt``, the
AppView's clock, since ``createdAt`` is whatever the posting client wrote. Any failure logs one
line per account and gives no posts. ``health`` says what the last ``latest`` gave: ``not
configured`` without accounts, else the posts, or the first account's failure.
"""

import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from lineups_agent.models import SocialPost
from lineups_agent.signals.health import (
    FAILED,
    NOT_CONFIGURED,
    HealthStatus,
    SourceHealth,
    first_line,
    report,
)
from lineups_agent.signals.http import SourceError, Transport, get_json

__all__ = ["HOST", "PATH", "Bluesky", "parse_author_feed"]

log = logging.getLogger(__name__)

HOST = "public.api.bsky.app"
PATH = "/xrpc/app.bsky.feed.getAuthorFeed"
LIMIT = 30

# A handle is a domain name: labels of letters, digits and inner hyphens, at least two.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HANDLE = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")


class Bluesky:
    name = "Bluesky"

    def __init__(
        self,
        accounts: Iterable[str],
        *,
        timeout_s: float = 20,
        transport: Transport | None = None,
    ) -> None:
        self._accounts = tuple(accounts)
        self._timeout_s = timeout_s
        self._transport = transport
        self.health: SourceHealth | None = None  # the last ``latest``'s

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        """The accounts' own posts at or after ``since``, newest first."""
        if not self._accounts:
            self.health = SourceHealth(self.name, NOT_CONFIGURED)
            return ()
        posts: list[SocialPost] = []
        problems: list[tuple[HealthStatus, str]] = []
        for actor in self._accounts:
            try:
                if not _HANDLE.fullmatch(actor):
                    raise SourceError("not a Bluesky handle")
                params = {"actor": actor, "filter": "posts_no_replies", "limit": str(LIMIT)}
                data = get_json(
                    f"https://{HOST}{PATH}?{urlencode(params)}",
                    host=HOST,
                    timeout_s=self._timeout_s,
                    transport=self._transport,
                )
                posts += parse_author_feed(data)
            except SourceError as e:
                log.warning("bluesky: could not read %r: %s", actor, e)
                problems.append((FAILED, first_line(f"could not read {actor!r}: {e}")))
        fresh = [p for p in posts if p.posted_at >= since]
        self.health = report(self.name, len(fresh), problems)
        return tuple(sorted(fresh, key=lambda p: p.posted_at, reverse=True))


def parse_author_feed(data: Any) -> list[SocialPost]:
    """The author's own top-level posts from a ``getAuthorFeed`` response."""
    feed = data.get("feed") if isinstance(data, dict) else None
    if not isinstance(feed, list):
        raise SourceError("response layout changed: no 'feed' list")
    out = []
    for item in feed:
        try:
            post = item["post"]
            record = post["record"]
            # A repost carries a reason; a reply carries its parent, in the item and the record.
            if item.get("reason") or item.get("reply") or record.get("reply"):
                continue
            handle = str(post["author"]["handle"])
            rkey = str(post["uri"]).rsplit("/", 1)[-1]
            posted_at = datetime.fromisoformat(str(post["indexedAt"]))
            if posted_at.tzinfo is None:
                continue
            out.append(
                SocialPost(
                    source="bluesky",
                    author=handle,
                    post_id=rkey,
                    text=str(record["text"]),
                    url=f"https://bsky.app/profile/{handle}/post/{rkey}",
                    posted_at=posted_at.astimezone(UTC),
                )
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out
