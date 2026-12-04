"""The one seam for posts: every post source (Reddit, X, Bluesky) is a ``PostSource``.

Event linking (``engine.events.link_posts``) and later stories read only ``SocialPost``s, so
the X reader is swapped by registering one class here and naming it in ``[adds] x_source``.
``post_sources`` builds every configured source from ``[adds]``. ``collect`` reads them and
returns each source's health line (``signals/health.py``) with the posts.
"""

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import NamedTuple, Protocol

from lineups_agent.config import AddsConfig
from lineups_agent.models import SocialPost
from lineups_agent.signals.bluesky import Bluesky
from lineups_agent.signals.health import FAILED, SourceHealth, first_line
from lineups_agent.signals.http import Transport
from lineups_agent.signals.social import Social
from lineups_agent.signals.x_api import XApi
from lineups_agent.state import StateStore

__all__ = [
    "X_SOURCES",
    "Collected",
    "PostSource",
    "XFactory",
    "collect",
    "post_sources",
    "x_source",
]

log = logging.getLogger(__name__)


class PostSource(Protocol):
    """A source may also carry ``name`` (as the owner reads it) and ``health``, the
    ``SourceHealth`` of its last ``latest``: ``collect`` reports it."""

    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        """Posts at or after ``since``, newest first. Never raises: a failure gives no posts."""
        ...


class XFactory(Protocol):
    def __call__(
        self, adds: AddsConfig, store: StateStore, transport: Transport | None = None
    ) -> PostSource: ...


# How X is read, by ``[adds] x_source``. A guarded-Chrome reader registers as "chrome".
X_SOURCES: Mapping[str, XFactory] = {"api": XApi.from_config}


def x_source(
    adds: AddsConfig,
    store: StateStore,
    sources: Mapping[str, XFactory] = X_SOURCES,
    transport: Transport | None = None,
) -> PostSource:
    """The X reader the config names."""
    return sources[adds.x_source](adds, store, transport)


def post_sources(
    adds: AddsConfig,
    store: StateStore,
    transport: Transport | None = None,
    x_sources: Mapping[str, XFactory] = X_SOURCES,
) -> tuple[PostSource, ...]:
    """Every post source ``[adds]`` configures: X, Bluesky and Reddit. Each reads nothing
    when its accounts, subreddits or key are not set."""
    return (
        x_source(adds, store, x_sources, transport),
        Bluesky(adds.bluesky_accounts, transport=transport),
        Social.from_config(adds, store, transport),
    )


class Collected(NamedTuple):
    posts: tuple[SocialPost, ...]  # newest first
    health: tuple[SourceHealth, ...]  # one per source read that reports it
    stopped: bool = False  # ``stop`` came true before every source was read


def collect(
    sources: Iterable[PostSource],
    since: datetime,
    stop: Callable[[], bool] = lambda: False,
) -> Collected:
    """Every source's posts at or after ``since``, newest first, and each one's health line,
    asking ``stop`` before each source. A source that raises despite its promise gives no
    posts and a ``failed`` line."""
    posts: list[SocialPost] = []
    health: list[SourceHealth] = []
    stopped = False
    for source in sources:
        if stop():
            stopped = True
            break
        name = getattr(source, "name", type(source).__name__)
        try:
            posts += source.latest(since)
        except Exception as e:  # noqa: BLE001 - one source must not cost the others
            log.warning("%s: raised: %s", name, first_line(e))
            health.append(SourceHealth(name, FAILED, reason=first_line(e)))
            continue
        if (line := getattr(source, "health", None)) is not None:
            health.append(line)
    ordered = tuple(sorted(posts, key=lambda p: p.posted_at, reverse=True))
    return Collected(ordered, tuple(health), stopped)
