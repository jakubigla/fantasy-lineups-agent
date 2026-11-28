"""When to run: day passes, pre-game checks and the night summary.

Pure planning over aware datetimes. Wall-clock times (day passes, the 08:00
fallback summary) are built in ``cfg.local_tz``; offsets from a tip are
subtracted in UTC, so a DST change never stretches or shrinks them.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from lineups_agent.config import Config
from lineups_agent.paths import Account

__all__ = [
    "Event",
    "EventKind",
    "evening",
    "fantasy_date",
    "night_of",
    "plan_events",
]

EventKind = Literal["day_pass", "pregame", "summary"]
Tips = dict[tuple[Account, str], list[tuple[date, datetime]]]

SUMMARY_AFTER_LAST_TIP = timedelta(minutes=15)
SUMMARY_FALLBACK = time(8, 0)  # no tips known: the next morning
_DEFAULT_EVENING = time(20, 0)
_ORDER = {"day_pass": 0, "pregame": 1, "summary": 2}


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: EventKind
    account: Account | None  # None: every account (day pass) or none (summary)
    leagues: frozenset[str]
    fdate: date
    tip: datetime | None = None  # pregame only: stale once it has passed


def fantasy_date(now: datetime, tz: str) -> date:
    """Yahoo's fantasy date: the calendar date in ``tz`` (Pacific by default)."""
    return now.astimezone(ZoneInfo(tz)).date()


def evening(cfg: Config) -> time:
    """The evening pass (the last day pass): it starts the night."""
    return max(cfg.schedule.day_passes, default=_DEFAULT_EVENING)


def night_of(moment: datetime, cfg: Config) -> date:
    """The local date of the most recent evening pass at or before ``moment``."""
    local = moment.astimezone(ZoneInfo(cfg.local_tz))
    day = local.date()
    return day if local.time() >= evening(cfg) else day - timedelta(days=1)


def _next_wall(now: datetime, at: time, tz: ZoneInfo) -> datetime:
    """The first ``at`` on the local clock strictly after ``now``."""
    local = now.astimezone(tz)
    for days in range(3):
        candidate = datetime.combine(local.date() + timedelta(days=days), at, tzinfo=tz)
        if candidate > now:
            return candidate
    raise AssertionError("unreachable: a wall time recurs within two days")


def _sort_key(e: Event) -> tuple:
    return (e.at.astimezone(UTC), _ORDER[e.kind], e.account or "", sorted(e.leagues))


def plan_events(now: datetime, tips: Tips, cfg: Config) -> list[Event]:
    """Every event after ``now``, sorted by time.

    - a day pass at the next occurrence of each ``cfg.schedule.day_passes`` time;
    - per distinct ``(account, fdate, tip)``, a pre-game check at tip minus each
      offset, covering the account's leagues with a player at that tip;
    - one summary at the last tip + 15 min, or at 08:00 local when no tip is known.
    """
    tz = ZoneInfo(cfg.local_tz)
    events = [
        Event(at, "day_pass", None, frozenset(), fantasy_date(at, cfg.fantasy_day_tz))
        for at in (_next_wall(now, t, tz) for t in cfg.schedule.day_passes)
    ]

    by_tip: dict[tuple[Account, date, datetime], set[str]] = {}
    for (account, league), entries in tips.items():
        for fdate, tip in entries:
            by_tip.setdefault((account, fdate, tip.astimezone(UTC)), set()).add(league)
    for (account, fdate, tip), leagues in by_tip.items():
        for offset in cfg.schedule.pregame_offsets_min:
            at = (tip - timedelta(minutes=offset)).astimezone(tz)
            events.append(
                Event(
                    at,
                    "pregame",
                    account,
                    frozenset(leagues),
                    fdate,
                    tip.astimezone(tz),
                )
            )

    if by_tip:
        _, fdate, last = max(by_tip, key=lambda k: k[2])
        at = (last + SUMMARY_AFTER_LAST_TIP).astimezone(tz)
        events.append(Event(at, "summary", None, frozenset(), fdate))
    else:
        at = _next_wall(now, SUMMARY_FALLBACK, tz)
        events.append(
            Event(
                at, "summary", None, frozenset(), fantasy_date(at, cfg.fantasy_day_tz)
            )
        )

    return sorted((e for e in events if e.at > now), key=_sort_key)
