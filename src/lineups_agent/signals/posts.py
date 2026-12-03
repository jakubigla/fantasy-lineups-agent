"""The one seam for posts: every post source (Reddit, X, Bluesky) is a ``PostSource``.

Event linking (``engine.events.link_posts``) and later stories read only ``SocialPost``s, so
the X reader is swapped by registering one class here and naming it in ``[adds] x_source``.
``post_sources`` builds every configured source from ``[adds]``.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Protocol

from lineups_agent.config import AddsConfig
from lineups_agent.models import SocialPost
from lineups_agent.signals.bluesky import Bluesky
from lineups_agent.signals.http import Transport
from lineups_agent.signals.social import Social
from lineups_agent.signals.x_api import XApi
from lineups_agent.state import StateStore

__all__ = ["X_SOURCES", "PostSource", "XFactory", "collect", "post_sources", "x_source"]


class PostSource(Protocol):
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


def collect(sources: Iterable[PostSource], since: datetime) -> tuple[SocialPost, ...]:
    """Every source's posts at or after ``since``, newest first."""
    posts = [post for source in sources for post in source.latest(since)]
    return tuple(sorted(posts, key=lambda p: p.posted_at, reverse=True))
