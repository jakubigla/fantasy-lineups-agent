"""New Reddit posts through ScrapeCreators (``api.scrapecreators.com``).

Endpoint, checked against ScrapeCreators' docs and a recorded response
(``tests/fixtures/scrapecreators/``): ``GET /v1/reddit/subreddit?subreddit=<name>&sort=new
&trim=true``, one credit per call, the key in the ``x-api-key`` header. X is not read here:
ScrapeCreators' X endpoints run hours to days behind (#24), so X comes from ``x_api``.

The key is read from ``scrapecreators_key_file`` (a bare key, or a ``SCRAPECREATORS_API_KEY=``
line as in a ``.env`` file) and is never logged. Calls are capped per day by the ``scrapecreators``
counter in the state DB, which counts successful calls only. Any failure logs one line and
gives no posts: this source never raises and never alerts. ``health`` says what the last
``latest`` gave: ``not configured`` without subreddits or a key file, ``off`` with no key in
the file or the daily cap reached, else the posts, or the first subreddit's failure.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from lineups_agent.config import AddsConfig
from lineups_agent.models import SocialPost
from lineups_agent.signals.health import (
    FAILED,
    NOT_CONFIGURED,
    OFF,
    HealthStatus,
    SourceHealth,
    first_line,
    report,
)
from lineups_agent.signals.http import SourceError, Transport, get_json
from lineups_agent.state import StateStore

__all__ = [
    "COUNTER",
    "HOST",
    "KEY_VAR",
    "Social",
    "SocialSettings",
    "parse_reddit",
    "read_key",
]

log = logging.getLogger(__name__)

HOST = "api.scrapecreators.com"
COUNTER = "scrapecreators"
KEY_VAR = "SCRAPECREATORS_API_KEY"
REDDIT_PATH = "/v1/reddit/subreddit"

_SUBREDDIT = re.compile(r"[A-Za-z0-9_]{2,21}")


@dataclass(frozen=True)
class SocialSettings:
    """What to read and the credit cap, under ``[adds]``'s names. Its defaults are
    ``AddsConfig``'s: build it with ``from_config``."""

    subreddits: tuple[str, ...]
    scrapecreators_key_file: Path | None
    social_daily_calls: int

    @classmethod
    def from_config(cls, adds: AddsConfig) -> "SocialSettings":
        key_file = adds.scrapecreators_key_file
        return cls(
            subreddits=tuple(adds.subreddits),
            scrapecreators_key_file=Path(key_file).expanduser() if key_file else None,
            social_daily_calls=adds.social_daily_calls,
        )


class _Capped(Exception):
    pass


class Social:
    name = "Reddit"

    def __init__(
        self,
        settings: SocialSettings,
        store: StateStore,
        *,
        timeout_s: float = 20,
        transport: Transport | None = None,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._settings = settings
        self._store = store
        self._timeout_s = timeout_s
        self._transport = transport
        self._today = today  # the day the credit cap counts against
        self.health: SourceHealth | None = None  # the last ``latest``'s

    @classmethod
    def from_config(
        cls, adds: AddsConfig, store: StateStore, transport: Transport | None = None
    ) -> "Social":
        return cls(SocialSettings.from_config(adds), store, transport=transport)

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        """Posts in the configured subreddits at or after ``since``, newest first."""
        if not self._settings.subreddits:
            self.health = SourceHealth(self.name, NOT_CONFIGURED)
            return ()
        key_file = self._settings.scrapecreators_key_file
        key = read_key(key_file)
        if key is None:
            log.warning("scrapecreators: no API key in the configured key file")
            # A key file named and no key in it is off; no key file at all, never set up.
            self.health = (
                SourceHealth(self.name, OFF, reason="no API key")
                if key_file
                else SourceHealth(self.name, NOT_CONFIGURED)
            )
            return ()
        today = self._today()
        posts: list[SocialPost] = []
        problems: list[tuple[HealthStatus, str]] = []
        try:
            for name in self._settings.subreddits:
                try:
                    posts += self._reddit(name, key, today)
                except SourceError as e:
                    log.warning("scrapecreators: could not read r/%s: %s", name, e)
                    problems.append((FAILED, first_line(f"could not read r/{name}: {e}")))
        except _Capped:
            cap = self._settings.social_daily_calls
            log.warning("scrapecreators: daily cap of %d calls reached", cap)
            problems.append((OFF, f"daily cap of {cap} calls reached"))
        fresh = [p for p in posts if p.posted_at >= since]
        self.health = report(self.name, len(fresh), problems)
        return tuple(sorted(fresh, key=lambda p: p.posted_at, reverse=True))

    def _reddit(self, name: str, key: str, today: date) -> list[SocialPost]:
        if not _SUBREDDIT.fullmatch(name):
            raise SourceError("not a subreddit name")
        params = {"subreddit": name, "sort": "new", "trim": "true"}
        # One paid call. Only a call that parses counts against the daily cap.
        if self._store.count(COUNTER, today) >= self._settings.social_daily_calls:
            raise _Capped
        data = get_json(
            f"https://{HOST}{REDDIT_PATH}?{urlencode(params)}",
            host=HOST,
            headers={"x-api-key": key},
            timeout_s=self._timeout_s,
            transport=self._transport,
        )
        if not isinstance(data, dict) or data.get("success") is not True:
            raise SourceError("response without success")
        posts = parse_reddit(data)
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


def parse_reddit(data: Any) -> list[SocialPost]:
    """Posts from a ``/v1/reddit/subreddit`` response, title and body as the text."""
    posts = data.get("posts") if isinstance(data, dict) else None
    if not isinstance(posts, list):
        raise SourceError("response layout changed: no 'posts' list")
    out = []
    for raw in posts:
        try:
            sub, post_id = str(raw["subreddit"]), str(raw["id"])
            body = str(raw.get("selftext") or "").strip()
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
