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


def team(league: str, team_id: str, date: date | None = None) -> str:
    params: list[tuple[str, str]] = []
    if date is not None:
        params.append(("date", date.isoformat()))
    params.append(("stat1", RANKS_STAT))
    return f"{BASE}/nba/{league}/{team_id}?{urlencode(params)}"
