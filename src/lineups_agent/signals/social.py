"""X and Reddit posts through ScrapeCreators (``api.scrapecreators.com``).

Endpoints, checked against ScrapeCreators' docs and recorded responses
(``tests/fixtures/scrapecreators/``); each costs one credit and takes the key in the
``x-api-key`` header:

- X: ``GET /v1/twitter/search/posts?query=from:<handle>``. ``/v1/twitter/user-tweets`` is
  not used: its docs say it returns a user's popular posts, "not their latest", and the
  recorded call returned posts a year old. Search reads Google-indexed posts, so the newest
  ones can lag by a day or more. Posts by other accounts that mention the handle are dropped.
- Reddit: ``GET /v1/reddit/subreddit?subreddit=<name>&sort=new&trim=true``.

The key is read from ``key_file`` (a bare key, or a ``SCRAPECREATORS_API_KEY=`` line as in a
``.env`` file) and is never logged. Calls are capped per day by the ``scrapecreators``
counter in the state DB, which counts successful calls only. Any failure logs one line and
gives no posts: this source never raises and never alerts.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from lineups_agent.models import SocialPost
from lineups_agent.signals.http import SourceError, Transport, get_json
from lineups_agent.state import StateStore

__all__ = [
    "COUNTER",
    "HOST",
    "KEY_VAR",
    "Social",
    "SocialSettings",
    "parse_reddit",
    "parse_x_search",
    "read_key",
]

log = logging.getLogger(__name__)

HOST = "api.scrapecreators.com"
COUNTER = "scrapecreators"
KEY_VAR = "SCRAPECREATORS_API_KEY"
X_SEARCH_PATH = "/v1/twitter/search/posts"
REDDIT_PATH = "/v1/reddit/subreddit"

_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
_SUBREDDIT = re.compile(r"[A-Za-z0-9_]{2,21}")
_STATUS_URL = re.compile(r"https://(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/\d+")


@dataclass(frozen=True)
class SocialSettings:
    """What to read and the credit cap; ``[adds]`` in config.toml fills it."""

    x_accounts: tuple[str, ...] = ()
    subreddits: tuple[str, ...] = ("fantasybball",)
    key_file: Path | None = None
    daily_calls: int = 200


class _Capped(Exception):
    pass


_Fetch = Callable[[str, str, date], list[SocialPost]]


class Social:
    def __init__(
        self,
        settings: SocialSettings,
        store: StateStore,
        *,
        timeout_s: float = 20,
        transport: Transport | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._timeout_s = timeout_s
        self._transport = transport

    def latest(self, since: datetime, today: date) -> tuple[SocialPost, ...]:
        """Posts from the configured accounts and subreddits at or after ``since``,
        newest first. ``today`` is the day the credit cap counts against."""
        if not self._settings.x_accounts and not self._settings.subreddits:
            return ()
        key = read_key(self._settings.key_file)
        if key is None:
            log.warning("scrapecreators: no API key in the configured key file")
            return ()
        posts: list[SocialPost] = []
        try:
            for handle in self._settings.x_accounts:
                posts += self._read(f"X @{handle}", today, key, handle, self._x)
            for name in self._settings.subreddits:
                posts += self._read(f"r/{name}", today, key, name, self._reddit)
        except _Capped:
            log.warning("scrapecreators: daily cap of %d calls reached", self._settings.daily_calls)
        fresh = [p for p in posts if p.posted_at >= since]
        return tuple(sorted(fresh, key=lambda p: p.posted_at, reverse=True))

    def _read(
        self, label: str, today: date, key: str, name: str, fetch: _Fetch
    ) -> list[SocialPost]:
        try:
            return fetch(name, key, today)
        except SourceError as e:
            log.warning("scrapecreators: could not read %s: %s", label, e)
            return []

    def _x(self, handle: str, key: str, today: date) -> list[SocialPost]:
        if not _HANDLE.fullmatch(handle):
            raise SourceError("not an X handle")
        posts = self._call(X_SEARCH_PATH, {"query": f"from:{handle}"}, key, today, parse_x_search)
        return [p for p in posts if p.author.casefold() == handle.casefold()]

    def _reddit(self, name: str, key: str, today: date) -> list[SocialPost]:
        if not _SUBREDDIT.fullmatch(name):
            raise SourceError("not a subreddit name")
        params = {"subreddit": name, "sort": "new", "trim": "true"}
        return self._call(REDDIT_PATH, params, key, today, parse_reddit)

    def _call(
        self,
        path: str,
        params: dict[str, str],
        key: str,
        today: date,
        parse: Callable[[Any], list[SocialPost]],
    ) -> list[SocialPost]:
        """One paid call. Only a call that parses counts against the daily cap."""
        if self._store.count(COUNTER, today) >= self._settings.daily_calls:
            raise _Capped
        data = get_json(
            f"https://{HOST}{path}?{urlencode(params)}",
            host=HOST,
            headers={"x-api-key": key},
            timeout_s=self._timeout_s,
            transport=self._transport,
        )
        if not isinstance(data, dict) or data.get("success") is not True:
            raise SourceError("response without success")
        posts = parse(data)
        self._store.bump(COUNTER, today)
        return posts


def read_key(path: Path | None) -> str | None:
    """The API key from ``path``: a bare key, or the value of a ``SCRAPECREATORS_API_KEY=``
    line. None when the file or the key is missing."""
    if path is None:
        return None
    try:
        text = Path(path).expanduser().read_text()
    except (OSError, UnicodeDecodeError):
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep:
            return line
        if name.strip().removeprefix("export ").strip() == KEY_VAR:
            return value.strip().strip("'\"") or None
    return None


def parse_x_search(data: Any) -> list[SocialPost]:
    """Posts from a ``/v1/twitter/search/posts`` response. A post whose fields moved is
    skipped; a response without ``posts`` is a layout change."""
    posts = _list(data, "posts")
    out = []
    for raw in posts:
        try:
            m = _STATUS_URL.fullmatch(raw["url"])
            if m is None:
                continue
            legacy = raw["legacy"]
            out.append(
                SocialPost(
                    source="x",
                    author=m.group(1),
                    post_id=str(raw["rest_id"]),
                    text=str(legacy["full_text"]),
                    url=raw["url"],
                    posted_at=parsedate_to_datetime(legacy["created_at"]).astimezone(UTC),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def parse_reddit(data: Any) -> list[SocialPost]:
    """Posts from a ``/v1/reddit/subreddit`` response, title and body as the text."""
    posts = _list(data, "posts")
    out = []
    for raw in posts:
        try:
            sub, post_id = str(raw["subreddit"]), str(raw["id"])
            body = (raw.get("selftext") or "").strip()
            out.append(
                SocialPost(
                    source="reddit",
                    author=f"r/{sub}",
                    post_id=post_id,
                    text=f"{raw['title']}\n\n{body}".strip(),
                    url=f"https://www.reddit.com/r/{sub}/comments/{post_id}/",
                    posted_at=datetime.fromtimestamp(float(raw["created_utc"]), UTC),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _list(data: Any, key: str) -> list:
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, list):
        raise SourceError(f"response layout changed: no {key!r} list")
    return value
