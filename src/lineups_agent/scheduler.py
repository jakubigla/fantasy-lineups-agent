"""When to run: day passes, pre-game checks, the night summary and the adds watch passes.

Pure planning over aware datetimes. Wall-clock times (day passes, the 08:00
fallback summary) are built in ``cfg.local_tz``; offsets from a tip are
subtracted in UTC, so a DST change never stretches or shrinks them.
"""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from lineups_agent.config import Config
from lineups_agent.models import LeagueInfo
from lineups_agent.paths import Account

__all__ = [
    "Event",
    "EventKind",
    "Slate",
    "effective_date",
    "evening",
    "fantasy_date",
    "next_watch",
    "night_of",
    "plan_events",
]

EventKind = Literal["day_pass", "pregame", "summary"]
Tips = dict[tuple[Account, str], list[tuple[date, datetime]]]

SUMMARY_AFTER_LAST_TIP = timedelta(minutes=15)
SUMMARY_FALLBACK = time(8, 0)  # no tips known: the next morning
_DEFAULT_EVENING = time(20, 0)
_ORDER = {"day_pass": 0, "pregame": 1, "summary": 2}

# Watch passes (overnight roto adds): every WATCH_EVERY from WATCH_LEAD before the first tip
# until WATCH_TAIL after the last final. A game is taken as final FINAL_BY after its tip at
# the latest, so a game that never reads final (postponed) can't hold the window open.
WATCH_EVERY = timedelta(minutes=15)
WATCH_LEAD = timedelta(hours=1)
WATCH_TAIL = timedelta(hours=1)
FINAL_BY = timedelta(hours=3)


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


def effective_date(league: LeagueInfo, fdate: date) -> date | None:
    """The fantasy date an add made on ``fdate`` shows on the roster: that day in a
    league whose roster changes take effect today, the next in one where they take
    effect tomorrow. None for a weekly league (not supported)."""
    if league.deadline == "today":
        return fdate
    if league.deadline == "tomorrow":
        return fdate + timedelta(days=1)
    return None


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
        events.append(Event(at, "summary", None, frozenset(), fantasy_date(at, cfg.fantasy_day_tz)))

    return sorted((e for e in events if e.at > now), key=_sort_key)


@dataclass(frozen=True)
class Slate:
    """The NBA night a watch pass read on the scoreboard."""

    game_ids: frozenset[str]
    first_tip: datetime | None  # None: no games
    last_tip: datetime | None
    all_final_at: datetime | None = None  # when a pass first saw every game final

    def after(self, previous: "Slate | None") -> "Slate":
        """This slate, keeping when ``previous`` (the same games) first saw them all final."""
        if (
            previous is not None
            and previous.game_ids == self.game_ids
            and previous.all_final_at is not None
            and self.all_final_at is not None
        ):
            return replace(self, all_final_at=min(previous.all_final_at, self.all_final_at))
        return self


def next_watch(now: datetime, slate: Slate | None) -> datetime | None:
    """The next watch pass after one at ``now``: in ``WATCH_EVERY``, or at the window's
    start, while the window lasts; at its end once more; then None until a new slate."""
    if slate is None or slate.first_tip is None or slate.last_tip is None:
        return None
    final = slate.last_tip + FINAL_BY
    if slate.all_final_at is not None:
        final = min(final, slate.all_final_at)
    end = final + WATCH_TAIL
    at = max(now + WATCH_EVERY, slate.first_tip - WATCH_LEAD)
    if at <= end:
        return at
    return end if now < end else None
