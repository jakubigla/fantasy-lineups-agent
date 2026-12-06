"""Yahoo Fantasy NBA page URLs."""

from datetime import date
from urllib.parse import urlencode

BASE = "https://basketball.fantasysports.yahoo.com"
# Ranks view: its second "Season" column (under "Rankings (Average Stats)") is the
# current rank; it still carries the form, the selects and the game status.
RANKS_STAT = "K"


def home() -> str:
    return f"{BASE}/nba"


def settings(league: str) -> str:
    return f"{BASE}/nba/{league}/settings"


def standings(league: str) -> str:
    """The league's classic standings: in a roto league, each team's category totals and
    ranks. Plain ``/standings`` serves Live Standings, drawn by a script the guard denies;
    ``?opt_out=1`` serves them server-rendered and saves no setting: the one shape
    ``[standings_get]`` lets out (#134)."""
    return f"{BASE}/nba/{league}/standings?opt_out=1"


def team(league: str, team_id: str, date: date | None = None) -> str:
    params: list[tuple[str, str]] = []
    if date is not None:
        params.append(("date", date.isoformat()))
    params.append(("stat1", RANKS_STAT))
    return f"{BASE}/nba/{league}/{team_id}?{urlencode(params)}"


def free_agents(league: str) -> str:
    """Available players (FA and W), Research view, most rostered first: it shows
    availability, status, the news icon and % rostered with its change."""
    params = [("status", "A"), ("pos", "P"), ("stat1", "R_O"), ("sort", "R_PO"), ("sdir", "1")]
    return f"{BASE}/nba/{league}/players?{urlencode(params)}"


def add_player(league: str, yahoo_id: str) -> str:
    """The add/drop confirmation page: the one shape ``[add_page_get]`` lets out."""
    return f"{BASE}/nba/{league}/addplayer?{urlencode([('apid', yahoo_id)])}"


def trends() -> str:
    """Transaction Trends ("Buzz Index"): today's adds and drops across all Yahoo leagues,
    every position and player, most added first. A plain read: no league, no team."""
    params = [
        ("sort", "BI_A"),
        ("sdir", "1"),
        ("pos", "ALL"),
        ("src", "combined"),
        ("bimtab", "A"),
        ("trendtab", "O"),
    ]
    return f"{BASE}/nba/buzzindex?{urlencode(params)}"
