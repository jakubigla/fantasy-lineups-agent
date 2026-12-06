"""What each source gave a watch pass: one health line per source, per pass (#74).

A post source (``signals/posts.py``) and Basketball Monster (``bbm/reader.health``) report
one ``SourceHealth`` a pass: ``ok`` with what it gave, ``off`` with why it read nothing on
purpose (no key, a daily cap, the budget spent, a login needed), ``failed`` with the error's
first line, ``not configured``, or (BBM, read only for an add call) ``not read``. The watch
pass records the lines in the night's recording and as an ``adds_sources`` state event;
``lineups status``, the chat's ``status`` and the cockpit show them. Never an alert.

How a source stands, the one rule all three readers use (``standing``):

- Its latest line of the last week's passes (``KEPT``), on any fantasy night, stands until a
  later line takes its place (``supersedes``). A ``not read`` line never takes the place of a
  real read (``ok``, ``off``, ``failed``), so a ``failed`` or ``off`` read on an earlier night
  stands through the nights BBM was not read, counted failing: a needs-login stays shown for
  a week after its last real read, and the next add call records it again with a ``login:bbm``
  alert. It does take the place of ``not configured``: once ``bbm_league_id`` is set, BBM is
  not read until an add call, not unconfigured.
- A failing line is failing since the first of its run of lines of that status, across nights
  (``Standing.since``), so one failure reads the same start every night it is shown.
- A ``failed`` line read before the daemon's latest start (``STARTED``) is shown as ``not read``
  since the restart (``as_of``), since the restart may have fixed it and only the next read can
  say. An ``off`` line (a login needed) stays: it is the owner's to fix.
- A time read on an earlier day or fantasy night names its day and date (``read_when``).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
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
    "KEPT",
    "SourceHealth",
    "Standing",
    "as_of",
    "first_line",
    "read_when",
    "report",
    "standing",
    "started_at",
    "supersedes",
]

EVENT = "adds_sources"  # state event kind: one watch pass's lines
OK, OFF, FAILED, NOT_CONFIGURED, NOT_READ = "ok", "off", "failed", "not configured", "not read"
HealthStatus = Literal["ok", "off", "failed", "not configured", "not read"]
_MAX_REASON = 200
STARTED = "daemon:started"  # state value: when the daemon last started, ISO 8601
SINCE_RESTART = "since the restart"  # a not read line's reason, after a stale failure
KEPT = timedelta(days=7)  # a source's line stands this long after its read, at most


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
    line does, except a ``not read`` after a real read (the pass just did not need it). A
    ``not read`` after ``not configured`` does: the source is configured now."""
    return new != NOT_READ or old in (NOT_READ, NOT_CONFIGURED)


def started_at(value: str | None) -> datetime | None:
    """The daemon's latest start from its state value; None before one was recorded."""
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def read_when(at: datetime, now: datetime, fantasy_tz: tzinfo) -> str:
    """When a line was read, in ``at``'s zone: ``10:16``, or ``Sat 5 Dec, 10:16`` when it was
    read on an earlier day there or an earlier fantasy night than ``now``'s: a weekday alone
    reads as this week's, and a line can stand for a week (``KEPT``) or more."""
    earlier_day = at.date() < now.astimezone(at.tzinfo).date()
    earlier = earlier_day or at.astimezone(fantasy_tz).date() < now.astimezone(fantasy_tz).date()
    return f"{at:%a} {at.day} {at:%b, %H:%M}" if earlier else f"{at:%H:%M}"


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


@dataclass(frozen=True)
class Standing[T]:
    """One source as it stands now: the line that stands, as read and as shown."""

    at: datetime  # when its pass read the line
    read: SourceHealth  # the line as that pass recorded it
    health: SourceHealth  # as it stands now: ``read``, unless ``as_of`` changed it
    tag: T  # the caller's, from that pass
    # Failing: the first of the lines of its status before it, with only ``not read`` between
    # them; None when it is not failing.
    since: datetime | None = None


def standing[T](
    lines: Iterable[tuple[datetime, SourceHealth, T]],
    started: datetime | None,
    now: datetime,
    fantasy_tz: tzinfo,
) -> list[Standing[T]]:
    """Each source as it stands at ``now`` (the module's rule), from its ``lines`` oldest
    first, each with when it was read and the caller's tag: the latest of the last ``KEPT``
    that takes the place of the ones before (``supersedes``), as of the daemon's latest start
    (``as_of``), failing since the first of its run of lines of that status. The most
    recently read first."""
    latest: dict[str, tuple[datetime, SourceHealth, T, datetime]] = {}
    for at, h, tag in lines:
        old = latest.get(h.source)
        if at >= now - KEPT and (old is None or supersedes(h.status, old[1].status)):
            began = old[3] if old is not None and old[1].status == h.status else at
            latest[h.source] = (at, h, tag, began)
    stands = []
    for at, h, tag, began in latest.values():
        stood = as_of(h, at, started, now, fantasy_tz)
        stands.append(Standing(at, h, stood, tag, began if stood.failing else None))
    return sorted(stands, key=lambda s: s.at, reverse=True)
