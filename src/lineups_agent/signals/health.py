"""What each source gave a watch pass: one health line per source, per pass (#74).

A post source (``signals/posts.py``) and any later source the add decision reads report one
``SourceHealth`` a pass: ``ok`` with what it gave, ``off`` with why it read nothing on purpose
(no key, a daily cap, the budget spent), ``failed`` with the error's first line, or ``not
configured``. The watch pass records the lines in the night's recording and as an
``adds_sources`` state event; ``lineups status`` and the cockpit show them. Never an alert.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "EVENT",
    "FAILED",
    "NOT_CONFIGURED",
    "OFF",
    "OK",
    "HealthStatus",
    "SourceHealth",
    "first_line",
    "report",
]

EVENT = "adds_sources"  # state event kind: one watch pass's lines
OK, OFF, FAILED, NOT_CONFIGURED = "ok", "off", "failed", "not configured"
HealthStatus = Literal["ok", "off", "failed", "not configured"]
_MAX_REASON = 200


def first_line(error: object) -> str:
    """An error's first line, short enough for a status line."""
    lines = str(error).strip().splitlines()
    return (lines[0] if lines else type(error).__name__)[:_MAX_REASON]


@dataclass(frozen=True)
class SourceHealth:
    """One source in one pass."""

    source: str  # as the owner reads it: "X", "Reddit", "Bluesky"
    status: HealthStatus
    count: int = 0  # posts it gave
    reason: str = ""  # off or failed: why, one line

    @property
    def failing(self) -> bool:
        """Configured, and it gave nothing it should have: ``off`` or ``failed``."""
        return self.status in (OFF, FAILED)

    @property
    def line(self) -> str:
        """``X: 35 posts``, ``Reddit: off: no API key``, ``Bluesky: not configured``."""
        posts = f"{self.count} post{'' if self.count == 1 else 's'}"
        if self.status == OK:
            return f"{self.source}: {posts}"
        if self.status == NOT_CONFIGURED:
            return f"{self.source}: not configured"
        gave = f"{posts}, " if self.count else ""
        return f"{self.source}: {gave}{self.status}: {self.reason}"

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "count": self.count,
            "reason": self.reason,
            "line": self.line,
        }

    @classmethod
    def from_json(cls, raw: Any) -> "SourceHealth | None":
        """A recorded line back; None for a row of another shape."""
        try:
            status = raw["status"]
            if status not in (OK, OFF, FAILED, NOT_CONFIGURED):
                return None
            return cls(str(raw["source"]), status, int(raw.get("count") or 0), str(raw["reason"]))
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
