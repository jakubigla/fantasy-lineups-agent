"""Basketball Monster page addresses and control names (docs/discovery.md, Basketball
Monster).

BBM is an ASP.NET WebForms site: every control change is a postback to the same page, so
there is no URL per date, league or filter. These are the page paths and the form-control
names and values the session drives.
"""

from lineups_agent.models import BbmScope

BASE = "https://basketballmonster.com"
LOGIN = f"{BASE}/login.aspx"

# Daily projections for one date, and rest-of-season projections.
PROJECTIONS_PAGE: dict[BbmScope, str] = {
    "day": f"{BASE}/dailyprojections.aspx",
    "ros": f"{BASE}/Projections.aspx",
}

# Date input on the daily page (ISO yyyy-mm-dd); set it and post back to load that day.
DATE_FIELD = "GAMEDATE"
# Row filter select; its postback reloads the table.
FILTER_CONTROL = "PlayerFilterControl"
# League select; switching it posts back, and BBM then remembers that league.
LEAGUE_CONTROL = "pageTitleRowLeague"

# The row filter's option that lists every player, whoever holds him.
FILTER_ALL = "AllPlayers"
