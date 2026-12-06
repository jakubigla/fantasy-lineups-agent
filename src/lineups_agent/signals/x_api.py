"""Posts from X through the official X API v2 (``api.x.com``): GET only, app-only Bearer token.

Two read modes, chosen per account in ``[adds]``, both checked against docs.x.com and
recorded responses (``tests/fixtures/x/``):

- **Whole timeline** (``x_accounts``, the analysts): ``GET /2/users/{id}/tweets
  ?exclude=replies,retweets&tweet.fields=created_at,note_tweet``, one call per account.
- **Filtered** (``x_filtered_accounts``, the news accounts): ``GET /2/tweets/search/recent``
  with ``query=(from:A OR from:B) (<keywords>) -is:retweet -is:reply``, so only posts about a
  player out, hurt, returning or starting are returned, and X bills per post returned. The
  keywords (and, past that, the accounts) are split over as many queries as X's
  ``QUERY_LIMIT`` needs (``search_queries``), each read with its own cursor and billed as any.

Both poll with ``since_id`` (the last ``newest_id``, kept in the state DB) once they have one,
else with ``start_time``. Recent search covers only the last 7 days, so a search ``since_id``
posted before that window (read from the id itself) is replaced by ``start_time``, and a 400
from search clears its cursor. User ids are looked up once (``GET /2/users/by``) and kept in the
state DB too.

Budget: X bills per resource returned (a post, a user), so this source counts what each call
returned per calendar month (UTC) and prices it with ``[adds]``'s prices. A call whose worst
case would pass ``x_monthly_budget_usd`` is not made, and X is not called again that month. X
deduplicates a resource within a UTC day, so the local count only overstates the bill. The
owner sets the same limit in X's console, so X refuses calls (402) even if this count is wrong.

The token is read from ``x_bearer_token_file`` and goes only into the Authorization header: it
is never logged and never in an error. Any failure logs one line and gives no posts.

``health`` says what the last ``latest`` gave: ``not configured`` without accounts or a token
file, ``off`` with no token in the file or the budget reached, else the posts, or the first
failure: a configured account that is not a handle, one X has no user id for, or a call.
"""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from lineups_agent.config import AddsConfig
from lineups_agent.models import SocialPost
from lineups_agent.notify import Alerts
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
    "HOST",
    "MAX_RESULTS",
    "POSTS",
    "QUERY_LIMIT",
    "USERS",
    "XApi",
    "XSettings",
    "parse_posts",
    "read_token",
    "search_queries",
    "spend",
]

log = logging.getLogger(__name__)

HOST = "api.x.com"
# Posts asked for per call. X bills only what it returns, but the budget check reserves this.
MAX_RESULTS = 25
QUERY_LIMIT = 512  # recent search, self-serve access (docs.x.com, "Build a query")
SEARCH_WINDOW = timedelta(days=7)  # recent search's start_time must fall within it
# A search since_id must be this much younger than the window's start, else start_time is sent.
SINCE_ID_MARGIN = timedelta(hours=1)
# X ids are snowflakes: milliseconds since this epoch, shifted left 22 bits.
_SNOWFLAKE_EPOCH_MS = 1288834974657
BUDGET_OFF = "monthly budget reached"  # the health line's reason
BUDGET_REACHED = "x:budget_reached"  # the state DB key holding the month the budget ran out
# Monthly counters in the state DB, keyed by the month's first day.
POSTS = "x_posts"
USERS = "x_users"

_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
_WORD = re.compile(r"[A-Za-z0-9_]+")  # a keyword X reads as is; any other is quoted
_ID = re.compile(r"[0-9]{1,19}")
# Answers that will repeat for every call this poll: the token, the console limit, the rate.
_STOP = frozenset({401, 402, 403, 429})


@dataclass(frozen=True)
class XSettings:
    timeline_accounts: tuple[str, ...] = ()
    filtered_accounts: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    token_file: Path | None = None
    monthly_budget_usd: float = 20.0
    post_price_usd: float = 0.005
    user_price_usd: float = 0.010


class _Stop(Exception):
    """No more X calls this poll; already logged."""


class XApi:
    name = "X"

    def __init__(
        self,
        settings: XSettings,
        store: StateStore,
        *,
        timeout_s: float = 20,
        transport: Transport | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._store = store
        self._timeout_s = timeout_s
        self._transport = transport
        self._now = now
        self.health: SourceHealth | None = None  # the last ``latest``'s

    @classmethod
    def from_config(
        cls, adds: AddsConfig, store: StateStore, transport: Transport | None = None
    ) -> "XApi":
        settings = XSettings(
            timeline_accounts=tuple(adds.x_accounts),
            filtered_accounts=tuple(adds.x_filtered_accounts),
            keywords=tuple(adds.x_filter_keywords),
            token_file=Path(adds.x_bearer_token_file),
            monthly_budget_usd=adds.x_monthly_budget_usd,
            post_price_usd=adds.x_post_price_usd,
            user_price_usd=adds.x_user_price_usd,
        )
        return cls(settings, store, transport=transport)

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        """Posts at or after ``since`` from the configured accounts, newest first."""
        timeline = _valid(self._settings.timeline_accounts)
        filtered = _valid(self._settings.filtered_accounts)
        configured = self._settings.timeline_accounts + self._settings.filtered_accounts
        problems: list[tuple[HealthStatus, str]] = []
        if bad := [h for h in configured if not _HANDLE.fullmatch(h)]:
            problems.append((FAILED, first_line(f"not an X handle: {', '.join(map(repr, bad))}")))
        if not (timeline or filtered):
            # Accounts configured, none of them a handle: that is a failure, not "not configured".
            self.health = (
                report(self.name, 0, problems) if bad else SourceHealth(self.name, NOT_CONFIGURED)
            )
            return ()
        now = self._now().astimezone(UTC)
        if self._store.value(BUDGET_REACHED) == now.date().replace(day=1).isoformat():
            log.warning("x: monthly budget reached; X waits for next month")
            self.health = SourceHealth(self.name, OFF, reason=BUDGET_OFF)
            return ()
        token_file = self._settings.token_file
        token = read_token(token_file)
        if token is None:
            log.warning("x: no bearer token in the configured file")
            # A token file without a token is off; no file at all (the default path names
            # one), X was never set up.
            there = token_file is not None and token_file.expanduser().exists()
            self.health = (
                SourceHealth(self.name, OFF, reason="no bearer token")
                if there
                else SourceHealth(self.name, NOT_CONFIGURED)
            )
            return ()
        poll = _Poll(self, token, now)
        poll.problems += problems
        posts: list[SocialPost] = []
        try:
            ids = poll.user_ids(timeline + filtered)
            if filtered:
                authors = {ids[h.lower()]: h for h in filtered if h.lower() in ids}
                poll.search(filtered, since, authors, posts)
            for handle in timeline:
                if handle.lower() in ids:
                    posts += poll.timeline(handle, ids[handle.lower()], since)
        except _Stop:
            pass
        fresh = [p for p in posts if p.posted_at >= since]
        self.health = report(self.name, len(fresh), poll.problems)
        return tuple(sorted(fresh, key=lambda p: p.posted_at, reverse=True))


class _Poll:
    """One ``latest`` call: the token, the clock and the month it bills against."""

    def __init__(self, source: XApi, token: str, now: datetime) -> None:
        self.s = source._settings
        self.store = source._store
        self.source = source
        self.token = token
        self.now = now
        self.month = now.date().replace(day=1)
        self.problems: list[tuple[HealthStatus, str]] = []  # for ``XApi.health``

    # --- calls ---------------------------------------------------------------------------

    def user_ids(self, handles: list[str]) -> dict[str, str]:
        """Lower-case handle -> user id, looking up only the handles not yet in the state DB."""
        ids: dict[str, str] = {}
        missing = []
        for handle in dict.fromkeys(h.lower() for h in handles):
            cached = self.store.value(f"x:user:{handle}")
            if cached:
                ids[handle] = cached
            else:
                missing.append(handle)
        if not missing:
            return ids
        self.afford(len(missing) * self.s.user_price_usd)
        try:
            users = self.get("/2/users/by", {"usernames": ",".join(missing)}).get("data") or []
            if not isinstance(users, list):
                raise SourceError("response layout changed: 'data' is not a list")
        except SourceError as e:
            self.failed("look up accounts", e)
            return ids
        self.store.bump(USERS, self.month, len(users))
        for user in users:
            if not isinstance(user, dict):
                continue
            handle, uid = str(user.get("username", "")).lower(), str(user.get("id", ""))
            if handle in missing and _ID.fullmatch(uid):
                self.store.set_value(f"x:user:{handle}", uid)
                ids[handle] = uid
        if unknown := [h for h in missing if h not in ids]:
            log.warning("x: no user id for %s", ", ".join(unknown))
            self.problems.append((FAILED, first_line(f"no user id for {', '.join(unknown)}")))
        return ids

    def search(
        self,
        handles: list[str],
        since: datetime,
        authors: Mapping[str, str],
        posts: list[SocialPost],
    ) -> None:
        """Every query's posts into ``posts``, each post once, as each query is read: a stop
        after the first (the budget) keeps what was read and billed."""
        try:
            queries = search_queries(handles, self.s.keywords)
        except SourceError as e:
            self.failed("search the news accounts", e)
            return
        for query in queries:
            seen = {p.post_id for p in posts}
            posts += [p for p in self.search_one(query, since, authors) if p.post_id not in seen]

    def search_one(
        self, query: str, since: datetime, authors: Mapping[str, str]
    ) -> list[SocialPost]:
        params = {
            "query": query,
            "max_results": str(MAX_RESULTS),
            "tweet.fields": "created_at,author_id,note_tweet",
        }
        window = self.now - SEARCH_WINDOW
        key = f"x:since:search:{query}"
        start = max(since, window + timedelta(minutes=1))
        try:
            data = self.read(
                "/2/tweets/search/recent",
                params,
                key,
                start,
                since_id_after=window + SINCE_ID_MARGIN,
            )
            return parse_posts(data, authors=authors)
        except SourceError as e:
            if e.status == 400:
                # Most likely a cursor X no longer takes: the next poll starts from start_time.
                self.store.clear_value(key)
                self.failed("search the news accounts", e, "; its cursor is cleared")
            else:
                self.failed("search the news accounts", e)
            return []

    def timeline(self, handle: str, uid: str, since: datetime) -> list[SocialPost]:
        params = {
            "max_results": str(MAX_RESULTS),
            "exclude": "replies,retweets",
            "tweet.fields": "created_at,note_tweet",
        }
        try:
            data = self.read(f"/2/users/{uid}/tweets", params, f"x:since:user:{uid}", since)
            return parse_posts(data, author=handle)
        except SourceError as e:
            self.failed(f"read @{handle}", e)
            return []

    def read(
        self,
        path: str,
        params: dict[str, str],
        key: str,
        start: datetime,
        since_id_after: datetime | None = None,
    ) -> dict:
        """One paid read of posts: after the ``newest_id`` kept under ``key``, else from
        ``start``. A kept id posted before ``since_id_after`` is not sent: ``start`` is.
        Counts the posts returned and keeps the new ``newest_id``."""
        since_id = self.store.value(key)
        if since_id and (since_id_after is None or _posted(since_id) >= since_id_after):
            params["since_id"] = since_id
        else:
            params["start_time"] = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.afford(MAX_RESULTS * self.s.post_price_usd)
        data = self.get(path, params)
        raw = data.get("data") or []
        self.store.bump(POSTS, self.month, len(raw) if isinstance(raw, list) else 0)
        meta = data.get("meta")
        if not isinstance(meta, dict):
            raise SourceError("response layout changed: no 'meta'")
        newest = meta.get("newest_id")
        if isinstance(newest, str) and _ID.fullmatch(newest):
            self.store.set_value(key, newest)
        return data

    def get(self, path: str, params: dict[str, str]) -> dict:
        data = get_json(
            f"https://{HOST}{path}?{urlencode(params)}",
            host=HOST,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout_s=self.source._timeout_s,
            transport=self.source._transport,
        )
        if not isinstance(data, dict):
            raise SourceError("response is not an object")
        return data

    # --- budget and failures -------------------------------------------------------------

    def spent(self) -> float:
        posts = self.store.count(POSTS, self.month) * self.s.post_price_usd
        return posts + self.store.count(USERS, self.month) * self.s.user_price_usd

    def afford(self, cost: float) -> None:
        """Stop unless a call costing up to ``cost`` keeps this month within the budget."""
        spent = self.spent()
        if spent + cost <= self.s.monthly_budget_usd + 1e-9:
            return
        budget = self.s.monthly_budget_usd
        log.warning(
            "x: monthly budget $%.2f reached ($%.2f spent); X waits for next month", budget, spent
        )
        self.problems.append((OFF, BUDGET_OFF))
        # Once per month: from now on ``latest`` returns before any call until the 1st.
        month = self.month.isoformat()
        self.store.set_value(BUDGET_REACHED, month)
        Alerts(self.store).alert(
            f"x-budget:{month[:7]}",
            "X budget reached",
            f"${spent:.2f} of ${budget:.2f} spent; X is not read again until next month.",
            self.now,
        )
        raise _Stop

    def failed(self, what: str, e: SourceError, note: str = "") -> None:
        log.warning("x: could not %s: %s%s", what, e, note)
        self.problems.append((FAILED, first_line(f"could not {what}: {e}")))
        if e.status in _STOP:
            raise _Stop from None


def _posted(post_id: str) -> datetime:
    """When an X id was made, from its snowflake timestamp."""
    return datetime.fromtimestamp(((int(post_id) >> 22) + _SNOWFLAKE_EPOCH_MS) / 1000, UTC)


def _valid(handles: tuple[str, ...]) -> list[str]:
    good = [h for h in handles if _HANDLE.fullmatch(h)]
    if bad := [h for h in handles if not _HANDLE.fullmatch(h)]:
        log.warning("x: not an X handle: %s", ", ".join(repr(h) for h in bad))
    return good


def search_queries(handles: list[str], keywords: tuple[str, ...]) -> list[str]:
    """``(from:A OR from:B) (k1 OR "k 2") -is:retweet -is:reply``, as few as keep each within
    ``QUERY_LIMIT``: every keyword in one query, else the keywords split in order over several,
    and the accounts too when one keyword can't fit with all of them. A keyword that is not a
    plain word is quoted, so X reads "X-rays" or "won't return" as written."""
    words = []
    for raw in keywords:
        word = " ".join(raw.replace('"', " ").split())
        if word:
            words.append(word if _WORD.fullmatch(word) else f'"{word}"')
    if not words:
        raise SourceError("no filter keywords configured")
    longest = max(words, key=len)
    froms = _pack([f"from:{h}" for h in handles], lambda run: _query(run, [longest]))
    return [_query(run, ws) for run in froms for ws in _pack(words, partial(_query, run))]


def _query(froms: list[str], words: list[str]) -> str:
    return f"({' OR '.join(froms)}) ({' OR '.join(words)}) -is:retweet -is:reply"


def _pack(items: list[str], query: Callable[[list[str]], str]) -> list[list[str]]:
    """``items`` in order, in as few runs as keep ``query(run)`` within ``QUERY_LIMIT``."""
    runs: list[list[str]] = []
    for item in items:
        if runs and len(query([*runs[-1], item])) <= QUERY_LIMIT:
            runs[-1].append(item)
        else:
            runs.append([item])
    for run in runs:
        if len(text := query(run)) > QUERY_LIMIT:
            raise SourceError(f"search query is {len(text)} characters, over {QUERY_LIMIT}")
    return runs


def spend(store: StateStore, adds: AddsConfig, now: datetime) -> dict[str, Any]:
    """This month's (UTC) X reads as the budget counts them: the posts returned, the accounts
    looked up, what they cost at ``[adds]``'s prices and the budget, for ``lineups status``."""
    month = now.astimezone(UTC).date().replace(day=1)
    posts, users = store.count(POSTS, month), store.count(USERS, month)
    return {
        "month": f"{month:%Y-%m}",
        "posts": posts,
        "users": users,
        "spent_usd": round(posts * adds.x_post_price_usd + users * adds.x_user_price_usd, 2),
        "budget_usd": adds.x_monthly_budget_usd,
    }


def read_token(path: Path | None) -> str | None:
    """The Bearer token: the file's first line that is not blank or a comment."""
    if path is None:
        return None
    try:
        text = Path(path).expanduser().read_text()
    except (OSError, UnicodeDecodeError):
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            return line
    return None


def parse_posts(
    data: Any, *, authors: Mapping[str, str] | None = None, author: str | None = None
) -> list[SocialPost]:
    """Posts from a timeline or search response. ``author`` names a timeline's owner; a
    search names each post's author by its ``author_id`` through ``authors``."""
    if not isinstance(data, dict) or not isinstance(data.get("meta"), dict):
        raise SourceError("response layout changed: no 'meta'")
    raw_posts = data.get("data") or []
    if not isinstance(raw_posts, list):
        raise SourceError("response layout changed: 'data' is not a list")
    out = []
    for raw in raw_posts:
        try:
            post_id = str(raw["id"])
            note = raw.get("note_tweet")
            text = note.get("text") if isinstance(note, dict) else None
            author_id = str(raw.get("author_id", ""))
            handle = author or (authors or {}).get(author_id) or author_id
            posted_at = datetime.fromisoformat(raw["created_at"])
            if posted_at.tzinfo is None or not _ID.fullmatch(post_id) or not handle:
                continue
            out.append(
                SocialPost(
                    source="x",
                    author=handle,
                    post_id=post_id,
                    text=str(text or raw["text"]),
                    url=f"https://x.com/{handle}/status/{post_id}",
                    posted_at=posted_at.astimezone(UTC),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out
