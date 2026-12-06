"""What each source gave a watch pass: one health line per source, per pass (#74).

A post source (``signals/posts.py``) and Basketball Monster (``bbm/reader.health``) report
one ``SourceHealth`` a pass: ``ok`` with what it gave, ``off`` with why it read nothing on
purpose (no key, a daily cap, the budget spent, a login needed), ``failed`` with the error's
first line, ``not configured``, or (BBM, read only for an add call) ``not read``. A ``not
read`` line never hides an earlier real read of the same source (``supersedes``). The watch
pass records the lines in the night's recording and as an ``adds_sources`` state event;
``lineups status`` and the cockpit show them. Never an alert.

A ``failed`` line read before the daemon's latest start (``STARTED``) is shown as ``not read``
since the restart (``as_of``), since the restart may have fixed it and only the next read can
say: BBM is read only for an add call, so its last failure would otherwise stand for nights.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, Literal

__all__ = [
    "EVENT",
    "FAILED",
    "NOT_CONFIGURED",
    "OFF",
    "NOT_READ",
    "OK",
    "STARTED",
    "HealthStatus",
    "SourceHealth",
    "as_of",
    "first_line",
    "read_when",
    "report",
    "started_at",
    "supersedes",
]

EVENT = "adds_sources"  # state event kind: one watch pass's lines
OK, OFF, FAILED, NOT_CONFIGURED, NOT_READ = "ok", "off", "failed", "not configured", "not read"
HealthStatus = Literal["ok", "off", "failed", "not configured", "not read"]
_MAX_REASON = 200
STARTED = "daemon:started"  # state value: when the daemon last started, ISO 8601
SINCE_RESTART = "since the restart"  # a not read line's reason, after a stale failure


def first_line(error: object) -> str:
    """An error's first line, short enough for a status line."""
    lines = str(error).strip().splitlines()
    return (lines[0] if lines else type(error).__name__)[:_MAX_REASON]


@dataclass(frozen=True)
class SourceHealth:
    """One source in one pass."""

    source: str  # as the owner reads it: "X", "Reddit", "Bluesky", "BBM"
    status: HealthStatus
    count: int = 0  # what it gave, in ``unit``s
    reason: str = ""  # off, failed or not read: why, one line
    unit: str = "post"  # BBM: "player"

    @property
    def failing(self) -> bool:
        """Configured, and it gave nothing it should have: ``off`` or ``failed``."""
        return self.status in (OFF, FAILED)

    @property
    def line(self) -> str:
        """``X: 35 posts``, ``Reddit: off: no API key``, ``Bluesky: not configured``,
        ``BBM: not read: no add call``, ``BBM: not read since the restart (…)``."""
        posts = f"{self.count} {self.unit}{'' if self.count == 1 else 's'}"
        if self.status == OK:
            return f"{self.source}: {posts}"
        if self.status == NOT_CONFIGURED:
            return f"{self.source}: not configured"
        gave = f"{posts}, " if self.count else ""
        joint = " " if self.reason.startswith(SINCE_RESTART) else ": "
        return f"{self.source}: {gave}{self.status}{joint}{self.reason}"

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "count": self.count,
            "reason": self.reason,
            "unit": self.unit,
            "line": self.line,
        }

    @classmethod
    def from_json(cls, raw: Any) -> "SourceHealth | None":
        """A recorded line back; None for a row of another shape."""
        try:
            status = raw["status"]
            if status not in (OK, OFF, FAILED, NOT_CONFIGURED, NOT_READ):
                return None
            count, unit = int(raw.get("count") or 0), str(raw.get("unit") or "post")
            return cls(str(raw["source"]), status, count, str(raw["reason"]), unit)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None


def report(source: str, count: int, problems: Sequence[tuple[HealthStatus, str]]) -> SourceHealth:
    """A read that went through: ``ok`` with ``count`` posts, unless it met a problem. Of
    several, the first failure wins over the first ``off``."""
    for status in (FAILED, OFF):
        for got, reason in problems:
            if got == status:
                return SourceHealth(source, status, count, reason)
    return SourceHealth(source, OK, count)


def supersedes(new: str | None, old: str | None) -> bool:
    """Whether a line of status ``new`` takes the place of an earlier one of ``old``: any
    line does, except a ``not read`` after a real read (the pass just did not need it)."""
    return new != NOT_READ or old == NOT_READ


def started_at(value: str | None) -> datetime | None:
    """The daemon's latest start from its state value; None before one was recorded."""
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def read_when(at: datetime, now: datetime, fantasy_tz: tzinfo) -> str:
    """When a line was read, in ``at``'s zone: ``10:16``, or ``Sat 10:16`` when it was read on
    an earlier day there or an earlier fantasy night than ``now``'s."""
    earlier_day = at.date() < now.astimezone(at.tzinfo).date()
    earlier = earlier_day or at.astimezone(fantasy_tz).date() < now.astimezone(fantasy_tz).date()
    return f"{at:%a %H:%M}" if earlier else f"{at:%H:%M}"


def as_of(
    h: SourceHealth, at: datetime, started: datetime | None, now: datetime, fantasy_tz: tzinfo
) -> SourceHealth:
    """A source's latest real read ``h``, read at ``at``, as it stands now: a ``failed`` one
    from before the daemon's latest start is ``not read`` since the restart, with when and why
    it last failed. Any other line, or a failure read since the start, is ``h``."""
    if h.status != FAILED or started is None or at >= started:
        return h
    why = f"{SINCE_RESTART} (last read failed at {read_when(at, now, fantasy_tz)}: {h.reason})"
    return SourceHealth(h.source, NOT_READ, 0, why, h.unit)
