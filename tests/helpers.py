"""Shared test builders."""

from collections.abc import Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

from lineups_agent.models import FreeAgent, Game, LeagueInfo, RosterRow, TeamPage

TZ = ZoneInfo("Europe/Warsaw")
DAY = (2026, 11, 26)


def at(hhmm: str) -> datetime:
    """Aware datetime on 2026-11-26 in Europe/Warsaw from "HH:MM"."""
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(*DAY, h, m, tzinfo=TZ)


def make_row(
    yahoo_id: str,
    allowed: tuple[str, ...] | list[str],
    slot: str = "BN",
    status: str | None = None,
    tip: str | None = None,
    locked: bool = False,
    rank: int | None = None,
    rank_preseason: int | None = None,
    rank_l14: int | None = None,
) -> RosterRow:
    return RosterRow(
        yahoo_id=yahoo_id,
        name=yahoo_id,
        nba_team="LAL",
        slot=slot,
        allowed_slots=tuple(allowed),
        status=status,
        game=Game(tip=at(tip), opponent="SAC") if tip is not None else None,
        locked=locked,
        rank_current=rank,
        rank_preseason=rank_preseason,
        rank_l14=rank_l14,
    )


def make_page(
    rows: Sequence[RosterRow],
    slot_counts: dict[str, int],
    league_id: str = "L1",
    team_id: str = "1",
    day: date = date(*DAY),
    roster_illegal: bool = False,
) -> TeamPage:
    return TeamPage(
        league_id=league_id,
        team_id=team_id,
        date=day,
        rows=tuple(rows),
        slot_counts=dict(slot_counts),
        form=None,
        roster_illegal=roster_illegal,
    )


def make_free_agent(
    name: str,
    team: str = "MIL",
    availability: str = "FA",
    status: str | None = None,
    yahoo_id: str | None = None,
) -> FreeAgent:
    """A free-agent row; the id defaults to the name, lower case, spaces as hyphens."""
    return FreeAgent(
        yahoo_id=yahoo_id or name.lower().replace(" ", "-"),
        name=name,
        nba_team=team,
        positions=("C",),
        status=status,
        availability=availability,  # type: ignore[arg-type]
        waiver_date=date(2026, 12, 4) if availability == "W" else None,
        news=False,
        percent_rostered=10,
        percent_rostered_change=3,
        rank_season=150,
        rank_l14=90,
    )


def make_league(league_id: str = "L1", scoring: str = "roto") -> LeagueInfo:
    return LeagueInfo(
        league_id=league_id,
        team_id="1",
        name=f"League {league_id}",
        account="h2h" if scoring == "h2h" else "roto",
        scoring=scoring,  # type: ignore[arg-type]
        deadline="today",
        slot_counts={"C": 1, "BN": 2},
        season_start=None,
        season_end=None,
        week=None,
    )
