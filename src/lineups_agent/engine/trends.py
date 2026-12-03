"""Who is trending across Yahoo: a second net for adds, behind the NBA events. Pure.

Two reads feed it, both Yahoo-wide: the Transaction Trends page (``yahoo.parsers
.parse_trends``: today's adds and drops, and % rostered) and the free-agent lists' % rostered
change (``FreeAgent.percent_rostered_change``, Yahoo's own daily change). A player is trending
when either

- his adds pass: at least ``min_adds`` today (absolute) and at least ``min_adds_per_drop``
  adds for each drop (relative), so a player many teams churn is not; and they did not
  already pass at the previous read, so the night's passes ask about a surge once; or
- his rostered % rose: by at least ``min_rise`` points (absolute) and to at least
  ``min_rise_ratio`` times what it was (relative). What it was is the previous read's % on the
  trends page where there is one, else the free-agent list's change.

``events`` turns trends into ``trending`` events with the player himself the beneficiary, so
``engine.adds.candidates`` makes him a candidate wherever he is a free agent (``FA``), with no
NBA event needed. Thresholds are constructor arguments; config (#20) sets them later.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from lineups_agent.models import Event, FreeAgent, TrendPlayer

__all__ = ["Trend", "TrendRule", "events"]


@dataclass(frozen=True)
class Trend:
    """One trending player, with what made him one."""

    yahoo_id: str
    name: str
    nba_team: str
    adds: int | None  # today, Yahoo-wide; None: seen on a free-agent list only
    rostered_before: int | None  # % at the previous read, or before Yahoo's daily change
    rostered: int  # % now

    @property
    def reason(self) -> str:
        """What the event says, e.g. ``+8,154 adds today, 3% → 11% rostered``."""
        parts = [f"+{self.adds:,} adds today"] if self.adds is not None else []
        if self.rostered_before is not None and self.rostered_before != self.rostered:
            parts.append(f"{self.rostered_before}% → {self.rostered}% rostered")
        else:
            parts.append(f"{self.rostered}% rostered")
        return ", ".join(parts)


@dataclass(frozen=True)
class TrendRule:
    """The thresholds a player's adds or rostered-% rise must pass."""

    min_adds: int = 1500
    min_adds_per_drop: float = 5.0
    min_rise: int = 3  # points of % rostered
    min_rise_ratio: float = 1.25

    def trends(
        self,
        now: Sequence[TrendPlayer],
        before: Sequence[TrendPlayer] = (),
        free_agents: Sequence[FreeAgent] = (),
    ) -> tuple[Trend, ...]:
        """The trending players of ``now`` (this read of the trends page), compared with
        ``before`` (the previous read, if any), then those of ``free_agents`` (any league's
        list) not on the page whose daily rostered-% change alone passes; each player once,
        in that order."""
        was = {p.yahoo_id: p for p in before}
        # Free agents whose list shows Yahoo's daily change: (agent, % now, its change).
        daily: dict[str, tuple[FreeAgent, int, int]] = {}
        for a in free_agents:
            if a.percent_rostered is not None and a.percent_rostered_change is not None:
                daily[a.yahoo_id] = (a, a.percent_rostered, a.percent_rostered_change)
        found: dict[str, Trend] = {}
        for p in now:
            prev = was.get(p.yahoo_id)
            then = prev.percent_rostered if prev is not None else None
            if then is None and p.yahoo_id in daily:
                then = p.percent_rostered - daily[p.yahoo_id][2]
            surge = self._adds(p) and not (prev is not None and self._adds(prev))
            if surge or self._rose(then, p.percent_rostered):
                found.setdefault(
                    p.yahoo_id,
                    Trend(p.yahoo_id, p.name, p.nba_team, p.adds, then, p.percent_rostered),
                )
        on_page = {p.yahoo_id for p in now}
        for yid, (a, rostered, rise) in daily.items():
            if yid not in on_page and self._rose(rostered - rise, rostered):
                found[yid] = Trend(yid, a.name, a.nba_team, None, rostered - rise, rostered)
        return tuple(found.values())

    def _adds(self, p: TrendPlayer) -> bool:
        return p.adds >= self.min_adds and p.adds >= self.min_adds_per_drop * p.drops

    def _rose(self, then: int | None, now: int) -> bool:
        if then is None:
            return False
        return now - then >= self.min_rise and now >= self.min_rise_ratio * max(then, 1)


def events(trends: Sequence[Trend]) -> tuple[Event, ...]:
    """One ``trending`` event per trend: the player himself stands to gain."""
    return tuple(
        Event(
            kind="trending",
            player=t.name,
            person_id=int(t.yahoo_id),
            team=t.nba_team,
            game_id="",
            reason=t.reason,
            beneficiaries=(t.name,),
        )
        for t in trends
    )
