"""Shared test builders."""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from lineups_agent.models import (
    FreeAgent,
    Game,
    LeagueInfo,
    NbaBoxScore,
    NbaGame,
    NbaPlayerLine,
    RosterRow,
    TeamPage,
)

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


# --- NBA box scores for who gains --------------------------------------------------------------

ORL_TIP = datetime(2026, 10, 21, 23, 0, tzinfo=UTC)
WCJ, BITADZE, VUCEVIC, FRANZ, ISAAC, MORITZ = 1628976, 1629048, 202696, 1630532, 1628371, 1629021
ORL_NAMES = {
    WCJ: "Wendell Carter Jr.",
    BITADZE: "Goga Bitadze",
    VUCEVIC: "Nikola Vučević",
    FRANZ: "Franz Wagner",
    ISAAC: "Jonathan Isaac",
    MORITZ: "Moritz Wagner",
}


def nba_line(pid: int, minutes: float, team: str = "ORL", *, out: bool = False) -> NbaPlayerLine:
    """A player's row: ``minutes`` played with a point a minute, or inactive (``out``)."""
    return NbaPlayerLine(
        person_id=pid,
        name=ORL_NAMES[pid],
        team=team,
        starter=False,
        position=None,
        status="INACTIVE" if out else "ACTIVE",
        not_playing_reason="INACTIVE_INJURY" if out else None,
        not_playing_description=None,
        on_court=False,
        played=not out and minutes > 0,
        minutes=0.0 if out else minutes,
        points=0 if out else round(minutes),
        rebounds=0,
        assists=0,
        steals=0,
        blocks=0,
        threes=0,
        turnovers=0,
        fouls=0,
        technicals=0,
        fgm=0,
        fga=0,
        ftm=0,
        fta=0,
    )


def nba_game(season: str, n: int, *rows: NbaPlayerLine) -> NbaBoxScore:
    """Game ``n`` of ``season`` ("26"), Orlando at home, two days apart."""
    tip = ORL_TIP - timedelta(days=365 * (26 - int(season))) + timedelta(days=2 * n)
    game = NbaGame(f"002{season}{n + 1:05d}", 3, "Final", 4, "", tip, "ORL", "CHI")
    return NbaBoxScore(game=game, players=rows)


def orlando_seasons(rows_when_out: bool = True) -> tuple[list[NbaBoxScore], list[NbaBoxScore]]:
    """A constructed history: this season Wendell Carter Jr. plays games 0-5 and misses 6-9,
    and Goga Bitadze (+16 minutes), Nikola Vučević (+8) and Franz Wagner (+1) fill in; last season he misses
    7-9, Bitadze gains 12 and Moritz Wagner, since gone, 20. Vučević joined this season.
    ``rows_when_out`` False leaves Carter's row out of this season's games he missed."""

    def this(n: int) -> NbaBoxScore:
        out = n >= 6
        carter = () if out and not rows_when_out else (nba_line(WCJ, 30, out=out),)
        return nba_game(
            "26",
            n,
            *carter,
            nba_line(BITADZE, 28 if out else 12),
            nba_line(VUCEVIC, 32 if out else 24),
            nba_line(FRANZ, 35 if out else 34),
            nba_line(ISAAC, 8),
        )

    def last(n: int) -> NbaBoxScore:
        out = n >= 7
        return nba_game(
            "25",
            n,
            nba_line(WCJ, 30, out=out),
            nba_line(BITADZE, 26 if out else 14),
            nba_line(MORITZ, 30 if out else 10),
            nba_line(FRANZ, 34 if out else 33),
        )

    return [this(n) for n in range(10)], [last(n) for n in range(10)]
