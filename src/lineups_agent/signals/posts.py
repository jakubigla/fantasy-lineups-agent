"""The one seam for posts: every post source (Reddit, X, Bluesky) is a ``PostSource``.

Event linking (``engine.events.link_posts``) and later stories read only ``SocialPost``s, so
the X reader is swapped by registering one class here and naming it in ``[adds] x_source``.
"""

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Protocol

from lineups_agent.config import AddsConfig
from lineups_agent.models import SocialPost
from lineups_agent.signals.x_api import XApi
from lineups_agent.state import StateStore

__all__ = ["X_SOURCES", "PostSource", "XFactory", "collect", "x_source"]


class PostSource(Protocol):
    def latest(self, since: datetime) -> tuple[SocialPost, ...]:
        """Posts at or after ``since``, newest first. Never raises: a failure gives no posts."""
        ...


XFactory = Callable[[AddsConfig, StateStore], PostSource]

# How X is read, by ``[adds] x_source``. A guarded-Chrome reader registers as "chrome".
X_SOURCES: Mapping[str, XFactory] = {"api": XApi.from_config}


def x_source(
    adds: AddsConfig, store: StateStore, sources: Mapping[str, XFactory] = X_SOURCES
) -> PostSource:
    """The X reader the config names."""
    return sources[adds.x_source](adds, store)


def collect(sources: Iterable[PostSource], since: datetime) -> tuple[SocialPost, ...]:
    """Every source's posts at or after ``since``, newest first."""
    posts = [post for source in sources for post in source.latest(since)]
    return tuple(sorted(posts, key=lambda p: p.posted_at, reverse=True))
