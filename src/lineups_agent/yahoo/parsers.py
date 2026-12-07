"""Pure parsers for saved Yahoo Fantasy NBA pages (adapted from h2h-advisor).

A missing expected element raises ``ParseError``; nothing is guessed.
"""

import re
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from selectolax.lexbor import LexborHTMLParser, LexborNode

from lineups_agent.models import (
    Account,
    AddForm,
    CategoryStanding,
    DropOption,
    FormSnapshot,
    FreeAgent,
    Game,
    LeagueInfo,
    Lineup,
    RosterRow,
    RotoStandings,
    ScoringKind,
    TeamPage,
    TrendPlayer,
)

_ROSTER_ILLEGAL = re.compile(r"roster is (currently )?illegal|exceeds the maximum", re.IGNORECASE)
_LEAGUE_HREF = re.compile(r"/nba/(\d+)")
_TEAM_HREF = re.compile(r"/nba/(\d+)/(\d+)")
_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun") + ("jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_GAME_TEXT = re.compile(r"(\d{1,2}):(\d{2}) (am|pm) (vs|@) ?([A-Za-z]+)", re.IGNORECASE)
# A game that has started: "<clock or period>, <score> vs|@ <opp>", e.g.
# "Q1 5:22, 15-11 @ NYK" or "Half, 55-63 @ TOR".
_GAME_STARTED = re.compile(r"[^,]+, \d+-\d+ (vs|@) ?[A-Za-z]+", re.IGNORECASE)


class ParseError(Exception):
    def __init__(self, page: str, what: str) -> None:
        super().__init__(f"{page}: {what}")
        self.page = page
        self.what = what


def _norm(text: str | None) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def _need(node: LexborNode | None, page: str, what: str) -> LexborNode:
    if node is None:
        raise ParseError(page, f"missing {what}")
    return node


# --- home -------------------------------------------------------------------


def parse_league_list(html: str, account: Account) -> list[tuple[str, str, str]]:
    """(league_id, team_id, league name) for each league on the /nba home page.

    Two layouts: H2H leagues are an ``h3`` league link followed by a matchup item
    whose ``data-target`` carries ``mid1=<my team>``; roto leagues are rows of the
    ``Teams - Rotisserie`` table, each with my team link ``/nba/<L>/<T>`` and the
    league link ``/nba/<L>``.
    """
    page = f"home[{account}]"
    teams = _need(LexborHTMLParser(html).css_first("#gamehome-teams"), page, "#gamehome-teams")
    leagues: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for entry in [*_h2h_leagues(teams, page), *_roto_leagues(teams, page)]:
        if entry[0] not in seen:
            seen.add(entry[0])
            leagues.append(entry)
    if not leagues:
        raise ParseError(page, "no leagues found")
    return leagues


def _h2h_leagues(teams: LexborNode, page: str) -> list[tuple[str, str, str]]:
    leagues: list[tuple[str, str, str]] = []
    for heading in teams.css("h3"):
        link = heading.css_first("a")
        match = _LEAGUE_HREF.fullmatch((link.attributes.get("href") or "") if link else "")
        if link is None or match is None:
            continue  # section heading, not a league
        league_id = match.group(1)
        item = _next_item(heading)
        target = _need(item, page, f"team row of league {league_id}").attributes.get("data-target")
        mine = re.search(r"[?&]mid1=(\d+)", target or "")
        if mine is None:
            raise ParseError(page, f"league {league_id}: no mid1 in the matchup link")
        leagues.append((league_id, mine.group(1), _league_name(link, page, league_id)))
    return leagues


def _roto_leagues(teams: LexborNode, page: str) -> list[tuple[str, str, str]]:
    leagues: list[tuple[str, str, str]] = []
    for tr in teams.css("table tbody tr"):
        league_links = [
            (m.group(1), a)
            for a in tr.css("a[href]")
            if (m := _LEAGUE_HREF.fullmatch(a.attributes.get("href") or ""))
        ]
        if not league_links:
            continue  # not a league row
        league_id, link = league_links[0]
        if any(lid != league_id for lid, _ in league_links):
            raise ParseError(page, f"row of league {league_id} links another league")
        team_ids = {
            m.group(2)
            for a in tr.css("a[href]")
            if (m := _TEAM_HREF.fullmatch(a.attributes.get("href") or ""))
            and m.group(1) == league_id
        }
        if len(team_ids) != 1:
            raise ParseError(page, f"league {league_id}: expected one team link")
        leagues.append((league_id, team_ids.pop(), _league_name(link, page, league_id)))
    return leagues


def _league_name(link: LexborNode, page: str, league_id: str) -> str:
    name = _norm(link.text())
    if not name:
        raise ParseError(page, f"league {league_id}: missing name")
    return name


def _next_item(heading: LexborNode) -> LexborNode | None:
    sibling = heading.next
    while sibling is not None:
        if sibling.tag == "h3":
            return None
        item = sibling.css_first("li.Listitem")
        if item is not None:
            return item
        sibling = sibling.next
    return None


# --- settings ---------------------------------------------------------------


def parse_settings(html: str, league_id: str, team_id: str, account: Account) -> LeagueInfo:
    """League settings from ``/nba/{L}/settings`` (``table#settings-table``)."""
    page = f"settings {league_id}"
    table = _need(
        LexborHTMLParser(html).css_first("table#settings-table"),
        page,
        "table#settings-table",
    )
    rows = _settings_rows(table)

    def need(label: str) -> str:
        value = rows.get(label)
        if value is None:
            raise ParseError(page, f"missing {label!r} row")
        return value

    if need("League ID#") != league_id:
        raise ParseError(page, f"page is for league {rows['League ID#']}")
    name = need("League Name")
    if not name:
        raise ParseError(page, "empty league name")
    # H2H says "Weekly Deadline:", roto "Roster Changes:"
    deadline_text = rows.get("Weekly Deadline", rows.get("Roster Changes"))
    if deadline_text is None:
        raise ParseError(page, "missing 'Weekly Deadline' / 'Roster Changes' row")
    year = _year_anchor(rows.get("Trade End Date"))
    start_text = need("Start Scoring on")
    season_start = (
        None
        if start_text.startswith("Week")  # H2H: "Week 1", no date shown
        else _season_date(start_text, year, page, "Start Scoring on")
    )
    season_end = _season_end(rows, year, page)
    if season_start and season_end and season_start > season_end:
        raise ParseError(page, f"season starts {season_start} after {season_end}")
    return LeagueInfo(
        league_id=league_id,
        team_id=team_id,
        name=name,
        account=account,
        scoring=_scoring(need("Scoring Type"), page),
        deadline=_deadline(deadline_text, page),
        slot_counts=_roster_positions(need("Roster Positions"), page),
        season_start=season_start,
        season_end=season_end,
        week=None,  # the settings page doesn't show the current week
        max_games_played=_max_games(rows.get("Max Games Played"), page),
        num_teams=_num_teams(rows.get("Max Teams"), page),
    )


def _settings_rows(table: LexborNode) -> dict[str, str]:
    """Label (without colon) -> value, from 2-cell rows whose label ends in ':'.

    Keeper leagues nest a ``Team Budget`` table inside a row, so only direct ``td``
    children count and the first row with a label wins.
    """
    rows: dict[str, str] = {}
    for tr in table.css("tr"):
        cells = [c for c in tr.iter() if c.tag == "td"]
        if len(cells) != 2:
            continue
        label = _norm(cells[0].text())
        if label.endswith(":"):
            rows.setdefault(label[:-1].strip(), _norm(cells[1].text()))
    return rows


def _scoring(text: str, page: str) -> ScoringKind:
    if text.startswith("Head-to-Head"):
        return "h2h"
    if text == "Rotisserie":
        return "roto"
    raise ParseError(page, f"unknown scoring type {text!r}")


def _deadline(text: str, page: str) -> Literal["today", "tomorrow", "weekly"]:
    if text == "Daily - Today":
        return "today"
    if text == "Daily - Tomorrow":
        return "tomorrow"
    if re.search(r"\bweekly\b", text, re.IGNORECASE):
        return "weekly"
    raise ParseError(page, f"unknown roster deadline {text!r}")


def _roster_positions(text: str, page: str) -> dict[str, int]:
    """Slot counts from ``Roster Positions``, including IL/IL+ (an empty IL slot has
    no row on the team page)."""
    counts: dict[str, int] = {}
    for slot in (s.strip() for s in text.split(",")):
        if not slot:
            raise ParseError(page, f"bad roster positions {text!r}")
        counts[slot] = counts.get(slot, 0) + 1
    return counts


def _max_games(text: str | None, page: str) -> int | None:
    if text is None:
        return None  # H2H: no games limit
    if text.isdigit():
        return int(text)
    if text.casefold() in {"no maximum", "none", "unlimited"}:
        return None
    raise ParseError(page, f"bad Max Games Played {text!r}")


def _num_teams(text: str | None, page: str) -> int:
    """``Max Teams``: the league size the roto rank floor scales with."""
    if text is None:
        raise ParseError(page, "missing 'Max Teams' row")
    if not text.isdigit() or int(text) < 1:
        raise ParseError(page, f"bad Max Teams {text!r}")
    return int(text)


def _year_anchor(text: str | None) -> int | None:
    """The only year on the page: ``Trade End Date: March 4, 2027``."""
    match = re.search(r"\b(\d{4})\b", text or "")
    return int(match.group(1)) if match else None


def _season_end(rows: dict[str, str], year: int | None, page: str) -> date | None:
    if (end := rows.get("End Scoring on")) is not None:  # roto
        return _season_date(end, year, page, "End Scoring on")
    playoffs = rows.get("Playoffs")  # H2H: "8 teams - Week 19, 20 and 21 (ends ...)"
    match = re.search(r"\(ends ([^)]+)\)", playoffs or "")
    return _season_date(match.group(1), year, page, "Playoffs") if match else None


def _season_date(text: str, year: int | None, page: str, label: str) -> date | None:
    """A yearless ``Tuesday, Oct 20``, placed in the year (of ``year - 1`` and
    ``year``) whose weekday matches. None when the page shows no year anchor."""
    match = re.fullmatch(r"([A-Za-z]+), ([A-Za-z]+) (\d{1,2})", text)
    month = _MONTHS.get(match.group(2)[:3].casefold()) if match else None
    if match is None or month is None:
        raise ParseError(page, f"{label}: unparseable date {text!r}")
    if year is None:
        return None
    weekday = match.group(1)[:3].casefold()
    found: list[date] = []
    for y in (year - 1, year):
        try:
            day = date(y, month, int(match.group(3)))
        except ValueError:
            continue
        if _WEEKDAYS[day.weekday()] == weekday:
            found.append(day)
    if len(found) != 1:
        raise ParseError(page, f"{label}: can't place {text!r} near {year}")
    return found[0]


# --- roto games played ------------------------------------------------------


def parse_games_played(html: str) -> dict[str, tuple[int, int]]:
    """Slot type -> (games played, max) from the team page's Maximum Games box.

    Only roto team pages have ``section#position-caps-roto``; the caller calls this
    for roto leagues only. BN and IL have no row.
    """
    page = "team page (Maximum Games)"
    section = _need(
        LexborHTMLParser(html).css_first("section#position-caps-roto"),
        page,
        "section#position-caps-roto",
    )
    table = _need(section.css_first("table"), page, "Maximum Games table")
    headers = [_norm(th.text()) for th in table.css("thead th")]
    columns = [_column(headers, h) for h in ("Pos", "Played", "Max")]
    if None in columns:
        raise ParseError(page, f"Maximum Games headers {headers!r}")
    pos, played, limit = (c for c in columns if c is not None)
    result: dict[str, tuple[int, int]] = {}
    for tr in table.css("tbody tr"):
        cells = [_norm(td.text()) for td in tr.css("td")]
        if len(cells) <= max(pos, played, limit):
            raise ParseError(page, f"short Maximum Games row {cells!r}")
        if not (cells[pos] and cells[played].isdigit() and cells[limit].isdigit()):
            raise ParseError(page, f"bad Maximum Games row {cells!r}")
        result[cells[pos]] = (int(cells[played]), int(cells[limit]))
    if not result:
        raise ParseError(page, "no Maximum Games rows")
    return result


# --- team page --------------------------------------------------------------


def is_broken_team_page(html: str) -> bool:
    """True for a load that isn't a usable team page.

    Covers Yahoo's anti-adblock page (a body holding only an
    ``iframe src=https://report.error-report.com/...``, see docs/discovery.md) and any
    page missing the roster table or the edit form. The caller reloads once.
    """
    tree = LexborHTMLParser(html)
    return (
        tree.css_first("table#statTable0") is None
        or tree.css_first("form#roster-edit-form") is None
    )


def roster_missing(html: str) -> bool:
    """True for a load without the roster table, as Yahoo's anti-adblock page is (see
    docs/discovery.md): the caller reloads once. A page with the table and no edit form
    (every row locked) is a real page."""
    return LexborHTMLParser(html).css_first("table#statTable0") is None


def not_drafted(html: str) -> bool:
    """True for the team page of a league that hasn't drafted yet: no roster table, and in
    its place Yahoo's pre-draft view (``section#predraft-message``: the roster positions to
    come and the pre-draft rankings link). Not a broken load: there is no lineup to set
    until the draft, so the caller neither reloads it nor fails."""
    tree = LexborHTMLParser(html)
    return (
        tree.css_first("table#statTable0") is None
        and tree.css_first("section#predraft-message") is not None
    )


def parse_team_page(
    html: str, league_id: str, team_id: str, page_date: date, local_tz: ZoneInfo
) -> TeamPage:
    page = f"team {league_id}/{team_id}"
    tree = LexborHTMLParser(html)
    table = _need(tree.css_first("table#statTable0"), page, "table#statTable0")
    headers = [_norm(th.text()) for th in table.css("thead tr:last-child th")]
    rank_pre = _column(headers, "Pre-Season")
    average = _average_columns(table, headers, page)
    rank_cur, rank_l14 = average if average else (_column(headers, "Current"), None)
    body_rows = table.css("tbody tr")
    if not body_rows:
        raise ParseError(page, "no roster rows")
    counts: dict[str, int] = {}
    parsed: list[RosterRow] = []
    for tr in body_rows:
        slot = _norm(_need(tr.css_first("span.pos-label"), page, "slot label").text())
        counts[slot] = counts.get(slot, 0) + 1
        if tr.css_first(".emptyplayer") is not None:
            continue  # unfilled slot: counted, but nobody to move
        parsed.append(_parse_row(tr, page, page_date, local_tz, rank_cur, rank_pre, rank_l14))
    rows = tuple(parsed)
    return TeamPage(
        league_id=league_id,
        team_id=team_id,
        date=page_date,
        rows=rows,
        slot_counts=counts,
        form=_parse_form(tree),
        roster_illegal=_is_roster_illegal(tree),
    )


def _column(headers: list[str], prefix: str) -> int | None:
    for i, header in enumerate(headers):
        if header.startswith(prefix):
            return i
    return None


def _average_columns(
    table: LexborNode, headers: list[str], page: str
) -> tuple[int, int | None] | None:
    """Indexes of the ``Season`` and ``Last 14 Days`` headers under the
    ``Rankings (Average Stats)`` group; None without that group.

    Only the Ranks view (``stat1=K``) has that group. Its first ``Season`` (under
    ``Actual Rankings``) is the season-total rank; the per-game one under
    ``Rankings (Average Stats)`` matches the players page's ``Current``. The group
    is located by walking the group row's colspans, never by a fixed index. A
    missing ``Last 14 Days`` gives None for it (no form rank), not an error.
    """
    group_rows = table.css("thead tr")[:-1]
    for tr in group_rows:
        start = 0
        for th in tr.css("th"):
            span_text = th.attributes.get("colspan") or "1"
            span = int(span_text) if span_text.isdigit() else 1
            if _norm(th.text()).startswith("Rankings (Average Stats)"):
                group = range(start, min(start + span, len(headers)))
                season = next((i for i in group if headers[i].startswith("Season")), None)
                if season is None:
                    raise ParseError(page, "Rankings (Average Stats) without a Season")
                l14 = next((i for i in group if headers[i].startswith("Last 14")), None)
                return season, l14
            start += span
    return None


def _rank(cells: list[LexborNode], index: int | None) -> int | None:
    if index is None or index >= len(cells):
        return None
    text = _norm(cells[index].text())
    return int(text) if text.isdigit() else None


def _is_roster_illegal(tree: LexborHTMLParser) -> bool:
    """Unconfirmed live (docs/discovery.md "Illegal roster warning"): no warning was
    seen. Every page carries ``#Alerts`` with hidden ``div.Alert.Hidden`` templates;
    a server-side warning most likely shows as one of them without ``Hidden``. So
    only visible alerts are searched for the text patterns (the Maximum Games
    legend says "exceed the maximum" in the body of every roto page)."""
    alerts = tree.css_first("#Alerts")
    if alerts is not None:
        texts = [
            _norm(alert.text())
            for alert in alerts.css(".Alert")
            if "Hidden" not in (alert.attributes.get("class") or "").split()
        ]
    else:
        texts = [_norm(tree.body.text())] if tree.body else []
    return any(_ROSTER_ILLEGAL.search(text) for text in texts)


def _parse_form(tree: LexborHTMLParser) -> FormSnapshot | None:
    form = tree.css_first("form#roster-edit-form")
    if form is None:
        return None
    hidden = tuple(
        (i.attributes.get("name") or "", i.attributes.get("value") or "")
        for i in form.css("input[type=hidden]")
        if i.attributes.get("name")
    )
    return FormSnapshot(action=form.attributes.get("action") or "", hidden=hidden)


def _parse_row(
    tr: LexborNode,
    page: str,
    page_date: date,
    local_tz: ZoneInfo,
    rank_cur: int | None,
    rank_pre: int | None,
    rank_l14: int | None = None,
) -> RosterRow:
    label = _need(tr.css_first("span.pos-label"), page, "slot label")
    slot = _norm(label.text())
    link = _need(tr.css_first("a.name"), page, "player name link")
    name = _norm(link.text())
    yahoo_id = link.attributes.get("data-ys-playerid")
    if not name or not yahoo_id:
        raise ParseError(page, "player link without name or data-ys-playerid")
    team_label = _need(tr.css_first("span.D-b > span.Fz-xxs"), page, "team - positions")
    match = re.fullmatch(r"([A-Za-z]+) - ([A-Za-z,]+)", _norm(team_label.text()))
    if match is None:
        raise ParseError(page, f"{name}: bad 'TEAM - POS' {_norm(team_label.text())!r}")
    # Locked = no <select> in the Edit cell (a started player). Unconfirmed live:
    # no locked row has been captured yet (docs/discovery.md, open question 2).
    # A started game locks the row too: Yahoo never lets that player move.
    game, started = _parse_game(tr, name, page, page_date, local_tz)
    select = None if started else tr.css_first("td.edit select")
    allowed = tuple(o.attributes.get("value") or "" for o in select.css("option")) if select else ()
    status_node = tr.css_first("span.ysf-player-status")
    status = _norm(status_node.text()) if status_node else ""
    cells = tr.css("td")
    return RosterRow(
        yahoo_id=yahoo_id,
        name=name,
        nba_team=match.group(1).upper(),
        slot=slot,
        allowed_slots=allowed,
        status=status or None,
        game=game,
        locked=select is None,
        rank_current=_rank(cells, rank_cur),
        rank_preseason=_rank(cells, rank_pre),
        rank_l14=_rank(cells, rank_l14),
    )


def _parse_game(
    tr: LexborNode, name: str, page: str, page_date: date, local_tz: ZoneInfo
) -> tuple[Game | None, bool]:
    """The row's game and whether it has started (then there is no tip to read)."""
    node = _need(
        tr.css_first(".ysf-player-detail .ysf-game-status"),
        page,
        f"{name}: game status",
    )
    text = _norm(node.text())
    if not text:
        return None, False
    if _GAME_STARTED.fullmatch(text):
        return None, True
    match = _GAME_TEXT.fullmatch(text)
    if match is None:
        raise ParseError(page, f"{name}: unparseable game text {text!r}")
    hour, minute, ampm, where, opp = match.groups()
    h = int(hour) % 12 + (12 if ampm.lower() == "pm" else 0)
    day = page_date + timedelta(days=1) if ampm.lower() == "am" else page_date
    tip = datetime(day.year, day.month, day.day, h, int(minute), tzinfo=local_tz)
    return Game(tip=tip, opponent=("@" if where == "@" else "") + opp.upper()), False


def lineup_of(page: TeamPage) -> Lineup:
    return {row.yahoo_id: row.slot for row in page.rows}


def roster_ids(html: str) -> frozenset[str]:
    """The Yahoo ids of every player on a team page's roster table (IL rows too), to
    check an add/drop on the page read after it. A page without the table or without
    a player in it raises: it can't confirm anything."""
    page = "team page"
    table = _need(LexborHTMLParser(html).css_first("table#statTable0"), page, "table#statTable0")
    ids: set[str] = set()
    for link in table.css("tbody tr a.name"):
        yahoo_id = link.attributes.get("data-ys-playerid") or ""
        if not yahoo_id.isdigit():
            raise ParseError(page, f"player link without an id ({yahoo_id!r})")
        ids.add(yahoo_id)
    if not ids:
        raise ParseError(page, "no players on the roster table")
    return frozenset(ids)


# --- available players ------------------------------------------------------

_TEAM_POSITIONS = re.compile(r"([A-Za-z]+) - ([A-Za-z,]+)")
_WAIVER = re.compile(r"W \(([A-Za-z]{3}) (\d{1,2})\)")
# "41%", "41% (-1)", "6% (+1)", "18% (–)": Yahoo writes no change as an en dash.
_ICONS = "".join(chr(c) for c in range(0xE000, 0xF900))  # Unicode private use area
_PERCENT_ROSTERED = re.compile(r"(\d{1,3})%(?: \((?:([+-]\d+)|(–))\))?")


def _player(tr: LexborNode, page: str) -> tuple[str, str, str, tuple[str, ...], str | None]:
    """(yahoo id, name, NBA team, positions, status) from a player row."""
    link = _need(tr.css_first("a.name"), page, "player name link")
    name = _norm(link.text())
    yahoo_id = link.attributes.get("data-ys-playerid") or ""
    if not name or not yahoo_id.isdigit():
        raise ParseError(page, "player link without name or data-ys-playerid")
    label = _need(tr.css_first("span.D-b > span.Fz-xxs"), page, f"{name}: team - positions")
    match = _TEAM_POSITIONS.fullmatch(_norm(label.text()))
    if match is None:
        raise ParseError(page, f"{name}: bad 'TEAM - POS' {_norm(label.text())!r}")
    status_node = tr.css_first("span.ysf-player-status")
    status = _norm(status_node.text()) if status_node else ""
    positions = tuple(match.group(2).split(","))
    return yahoo_id, name, match.group(1).upper(), positions, status or None


def _exact_column(headers: list[str], name: str) -> int | None:
    """Index of the header ``name``, ignoring a trailing icon glyph (Yahoo marks
    the sorted column with a private-use character): ``% Ros`` is not ``% Ros 💎``."""
    for i, header in enumerate(headers):
        if header.rstrip(_ICONS).rstrip() == name:
            return i
    return None


def parse_free_agents(
    html: str, today: date, *, require: tuple[str, ...] = ("% Ros",)
) -> list[FreeAgent]:
    """Rows of ``/nba/{L}/players?status=A`` (see ``urls.free_agents``), in page order.

    Columns are found by header text. ``Players``, ``Roster Status`` and the
    headers in ``require`` must be there: the default is what the Research view
    ``urls.free_agents`` asks for must show. ``% Ros`` and the ``Rankings (Average
    Stats)`` group (Ranks view) are read where the view has them.
    ``today`` places the yearless waiver date. Anything unexpected raises.
    """
    page = "players (available)"
    table = _need(
        LexborHTMLParser(html).css_first("#players-table table"), page, "#players-table table"
    )
    headers = [_norm(th.text()) for th in table.css("thead tr:last-child th")]
    player, roster_status, rostered = (
        _exact_column(headers, h) for h in ("Players", "Roster Status", "% Ros")
    )
    missing = [h for h in require if _exact_column(headers, h) is None]
    if player is None or roster_status is None or missing:
        raise ParseError(page, f"missing Players, Roster Status or {missing!r} in {headers!r}")
    average = _average_columns(table, headers, page)
    rank_season, rank_l14 = average or (None, None)
    rows = table.css("tbody tr")
    if not rows:
        raise ParseError(page, "no player rows")
    agents: list[FreeAgent] = []
    for tr in rows:
        cells = tr.css("td")
        if len(cells) != len(headers):
            raise ParseError(page, f"row has {len(cells)} cells for {len(headers)} headers")
        yahoo_id, name, team, positions, status = _player(cells[player], page)
        availability, waiver_date = _availability(_norm(cells[roster_status].text()), today, page)
        percent, change = _percent_rostered(cells, rostered, page)
        note = tr.css_first(".ysf-player-icon-notes")
        news = note is not None and "playernote-new" in (note.attributes.get("class") or "").split()
        agents.append(
            FreeAgent(
                yahoo_id=yahoo_id,
                name=name,
                nba_team=team,
                positions=positions,
                status=status,
                availability=availability,
                waiver_date=waiver_date,
                news=news,
                percent_rostered=percent,
                percent_rostered_change=change,
                rank_season=_rank(cells, rank_season),
                rank_l14=_rank(cells, rank_l14),
            )
        )
    return agents


def _availability(text: str, today: date, page: str) -> tuple[Literal["FA", "W"], date | None]:
    if text == "FA":
        return "FA", None
    match = _WAIVER.fullmatch(text)
    month = _MONTHS.get(match.group(1).casefold()) if match else None
    if match is None or month is None:
        raise ParseError(page, f"unknown roster status {text!r}")
    day = int(match.group(2))
    # The nearest such day to ``today``: a December page may show a January date.
    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        raise ParseError(page, f"bad waiver date {text!r}")
    return "W", min(candidates, key=lambda d: abs(d - today))


def _percent_rostered(
    cells: list[LexborNode], index: int | None, page: str
) -> tuple[int | None, int | None]:
    if index is None:
        return None, None
    text = _norm(cells[index].text())
    match = _PERCENT_ROSTERED.fullmatch(text)
    if match is None:
        raise ParseError(page, f"bad % rostered {text!r}")
    percent, change, unchanged = match.groups()
    if change is not None:
        return int(percent), int(change)
    return int(percent), 0 if unchanged else None


# --- transaction trends -----------------------------------------------------

_COUNT = re.compile(r"\d{1,3}(?:,\d{3})*|\d+")


def parse_trends(html: str) -> list[TrendPlayer]:
    """Rows of Yahoo's Transaction Trends (``urls.trends``), in page order: each player's
    Yahoo-wide % rostered and today's adds and drops.

    Columns are found by header text: ``Player``, ``% Ros``, ``Adds`` and ``Drops`` must be
    there. Anything unexpected raises.
    """
    page = "transaction trends"
    table = _need(LexborHTMLParser(html).css_first("table.Tst-table"), page, "table.Tst-table")
    headers = [_norm(th.text()) for th in table.css("thead tr:last-child th")]
    player, rostered, adds, drops = (
        _exact_column(headers, h) for h in ("Player", "% Ros", "Adds", "Drops")
    )
    if player is None or rostered is None or adds is None or drops is None:
        raise ParseError(page, f"missing Player, % Ros, Adds or Drops in {headers!r}")
    rows = table.css("tbody tr")
    if not rows:
        raise ParseError(page, "no player rows")
    out: list[TrendPlayer] = []
    for tr in rows:
        cells = tr.css("td")
        if len(cells) != len(headers):
            raise ParseError(page, f"row has {len(cells)} cells for {len(headers)} headers")
        yahoo_id, name, team, positions, status = _player(cells[player], page)
        percent = _norm(cells[rostered].text())
        if not re.fullmatch(r"\d{1,3}%", percent) or int(percent[:-1]) > 100:
            raise ParseError(page, f"{name}: bad % rostered {percent!r}")
        out.append(
            TrendPlayer(
                yahoo_id=yahoo_id,
                name=name,
                nba_team=team,
                positions=positions,
                status=status,
                percent_rostered=int(percent[:-1]),
                adds=_count(cells[adds], page, name),
                drops=_count(cells[drops], page, name),
            )
        )
    return out


def _count(cell: LexborNode, page: str, name: str) -> int:
    text = _norm(cell.text())
    if _COUNT.fullmatch(text) is None:
        raise ParseError(page, f"{name}: bad count {text!r}")
    return int(text.replace(",", ""))


# --- standings (#134) -------------------------------------------------------

STANDINGS = "standings"
_POINTS_TABLE, _STATS_TABLE = "Overall Points", "Overall Stats"
_RANK_CELL = re.compile(r"(\d+)\.?")
_POINTS = re.compile(r"\d+(?:\.\d+)?")
# A total as the stats table shows it: "3,844", "472", ".463" (a tie marked "*").
_STAT = re.compile(r"(\d{1,3}(?:,\d{3})*|\d+)|(\d*\.\d+)\*?")
_NOT_HEADER = re.compile(r"[^\x21-\x7e]")  # Yahoo's sort icon (U+E004) and spaces
# A category as a column names it (FG%, 3PTM, TO, A/T): short, so a header can carry no prose
# into Claude's packet.
_CATEGORY = re.compile(r"[A-Za-z0-9%/]{1,6}")


def parse_standings(html: str, league_id: str, team_id: str) -> RotoStandings:
    """The owner's team (``team_id``) in a roto league's classic standings
    (``urls.standings``): for each category, its total, its points, its rank and the gaps
    to the next team up and down.

    The page's ``section#standings-table`` holds two tables, each after its heading:
    ``Overall Points`` (``Rank``, ``Team``, a column of points per category, ``Total``)
    and ``Overall Stats`` (``Rank``, ``Team``, then a column of totals per category, with
    others such as ``GP``).
    Teams are matched across them by their team link, and a category's direction by its
    points: the next team up has more points in it, whichever way its stat runs (TO). The
    gap is to the nearest total among the teams of that next points level. Anything
    missing or unexpected raises ``ParseError``.
    """
    section = _need(
        LexborHTMLParser(html).css_first("section#standings-table"),
        STANDINGS,
        "section#standings-table",
    )
    points_table = _standings_table(section, _POINTS_TABLE)
    stats_table = _standings_table(section, _STATS_TABLE)
    points_head, points_rows = _standings_rows(points_table, league_id, _POINTS_TABLE)
    stats_head, stats_rows = _standings_rows(stats_table, league_id, _STATS_TABLE)
    if points_head[-1] != "Total":
        raise ParseError(STANDINGS, f"{_POINTS_TABLE}: no Total column in {points_head!r}")
    categories = points_head[:-1]
    bad = [c for c in categories if _CATEGORY.fullmatch(c) is None]
    if not categories or bad or len(set(categories)) != len(categories):
        raise ParseError(STANDINGS, f"{_POINTS_TABLE}: bad categories {points_head!r}")
    missing = [c for c in categories if c not in stats_head]
    if missing:
        raise ParseError(STANDINGS, f"{_STATS_TABLE}: no column for {missing!r}")
    if set(points_rows) != set(stats_rows):
        raise ParseError(STANDINGS, "the two tables list different teams")
    if team_id not in points_rows:
        raise ParseError(STANDINGS, f"no row for team {team_id}")

    points = {
        team: [_standing_number(c, _POINTS, "points") for c in cells[:-1]]
        for team, (_, cells) in points_rows.items()
    }
    values = {
        team: [_stat(cells[stats_head.index(c)]) for c in categories]
        for team, (_, cells) in stats_rows.items()
    }
    rank, own = points_rows[team_id]
    out = []
    for i, category in enumerate(categories):
        mine = points[team_id][i]
        others = [(points[t][i], values[t][i]) for t in points if t != team_id]
        up = [p for p, _ in others if p > mine]
        down = [p for p, _ in others if p < mine]
        out.append(
            CategoryStanding(
                category=category,
                value=values[team_id][i],
                points=mine,
                rank=1 + len(up),
                gap_above=_gap(others, min(up), values[team_id][i]) if up else None,
                gap_below=_gap(others, max(down), values[team_id][i]) if down else None,
            )
        )
    return RotoStandings(
        league_id=league_id,
        team_id=team_id,
        teams=len(points_rows),
        rank=rank,
        points=_standing_number(own[-1], _POINTS, "points"),
        categories=tuple(out),
    )


def _standings_table(section: LexborNode, heading: str) -> LexborNode:
    """The ``table.Tst-table`` right after the ``h4`` reading ``heading``."""
    for h4 in section.css("h4"):
        if _norm(h4.text()) == heading:
            table = h4.next
            while table is not None and table.tag == "-text" and not _norm(table.text()):
                table = table.next
            if (
                table is None
                or table.tag != "table"
                or "Tst-table" not in (table.attributes.get("class") or "")
            ):
                raise ParseError(STANDINGS, f"no table after {heading!r}")
            return table
    raise ParseError(STANDINGS, f"no {heading!r} heading")


def _standings_rows(
    table: LexborNode, league_id: str, name: str
) -> tuple[list[str], dict[str, tuple[int, list[str]]]]:
    """A standings table's columns after ``Rank`` and ``Team``, and per team id its rank
    and those cells' text."""
    headers = [_NOT_HEADER.sub("", th.text()) for th in table.css("thead tr:last-child th")]
    if headers[:2] != ["Rank", "Team"]:
        raise ParseError(STANDINGS, f"{name}: columns {headers!r}")
    team_link = re.compile(rf"(?:https?://[^/]+)?/nba/{re.escape(league_id)}/(\d+)/?")
    rows: dict[str, tuple[int, list[str]]] = {}
    for tr in table.css("tbody tr"):
        cells = tr.css("td")
        if len(cells) != len(headers):
            raise ParseError(STANDINGS, f"{name}: a row has {len(cells)} cells for {headers!r}")
        links = [
            m.group(1)
            for a in cells[1].css("a[href]")
            if (m := team_link.fullmatch(a.attributes.get("href") or ""))
        ]
        if len(links) != 1 or links[0] in rows:
            raise ParseError(STANDINGS, f"{name}: a row without one team of league {league_id}")
        text = [_norm(c.text()) for c in cells[2:]]
        if all(t in ("-", "") for t in text):  # before the league's first games
            raise ParseError(STANDINGS, f"{name}: no standings yet")
        rank = _RANK_CELL.fullmatch(_norm(cells[0].text()))
        if rank is None:
            raise ParseError(STANDINGS, f"{name}: bad rank {_norm(cells[0].text())!r}")
        rows[links[0]] = (int(rank.group(1)), text)
    return headers[2:], rows


def _standing_number(text: str, pattern: re.Pattern[str], what: str) -> float:
    if pattern.fullmatch(text) is None:
        raise ParseError(STANDINGS, f"bad {what} {text!r}")
    return float(text)


def _stat(text: str) -> float:
    """A category total: a count ("3,844") or a percentage (".463", ".460*": tied as shown)."""
    match = _STAT.fullmatch(text)
    if match is None:
        raise ParseError(STANDINGS, f"bad total {text!r}")
    count, fraction = match.groups()
    return float(count.replace(",", "")) if count is not None else float(fraction)


def _gap(others: list[tuple[float, float]], level: float, mine: float) -> float:
    """The nearest total to ``mine`` among the teams with ``level`` points, as far off."""
    return round(min(abs(v - mine) for p, v in others if p == level), 4)


# --- add/drop page ----------------------------------------------------------


def parse_add_form(html: str) -> AddForm:
    """The form of the add/drop confirmation page (``urls.add_player``).

    Reads the action, the hidden fields, the page heading (the add type: "Add Free
    Agent" for an instant add), the player to add and the drop checkboxes (one
    ``dpid`` per roster player). The page's only submit control is inside
    ``<noscript>`` (docs/discovery.md), so it is not read. Anything missing raises.
    """
    page = "add/drop page"
    tree = LexborHTMLParser(html)
    form = _need(tree.css_first("form#add-drop-players-form"), page, "form#add-drop-players-form")
    action = form.attributes.get("action") or ""
    method = (form.attributes.get("method") or "").lower()
    if not re.fullmatch(r"/nba/\d+/\d+/addplayer", action) or method != "post":
        raise ParseError(page, f"unexpected form {method!r} {action!r}")
    hidden = tuple(
        (i.attributes.get("name") or "", i.attributes.get("value") or "")
        for i in form.css("input[type=hidden]")
        if i.attributes.get("name")
    )
    add_ids = [value for name, value in hidden if name == "apid"]
    if len(add_ids) != 1:
        raise ParseError(page, f"expected one apid field, found {len(add_ids)}")
    add_row = _need(form.css_first("#statTable-add tbody tr"), page, "player to add")
    added_id, add_name, *_ = _player(add_row, page)
    if added_id != add_ids[0]:
        raise ParseError(page, f"apid {add_ids[0]} is not the player shown ({added_id})")
    drop_rows = form.css("table.statTable-drop tbody tr")
    drop_names = {
        i.attributes.get("name") for tr in drop_rows for i in tr.css("input[type=checkbox]")
    }
    if len(drop_names) != 1 or None in drop_names:
        raise ParseError(page, f"drop checkboxes named {sorted(map(str, drop_names))!r}")
    drop_field = str(drop_names.pop())
    heading = _norm(_need(form.css_first("h2.F-page-header"), page, "page heading").text())
    return AddForm(
        action=action,
        method=method,
        hidden=hidden,
        add_id=add_ids[0],
        add_name=add_name,
        drop_field=drop_field,
        drop_options=tuple(_drop_option(tr, page) for tr in drop_rows),
        heading=heading,
    )


def _drop_option(tr: LexborNode, page: str) -> DropOption:
    """A drop row. Unconfirmed live: every row seen had an enabled checkbox (no
    game had started); a row without one, or with a disabled one, can't be dropped."""
    yahoo_id, name, team, positions, status = _player(tr, page)
    box = tr.css_first("input[type=checkbox]")
    if box is not None and box.attributes.get("value") != yahoo_id:
        raise ParseError(page, f"{name}: drop checkbox is for {box.attributes.get('value')}")
    droppable = box is not None and "disabled" not in box.attributes
    return DropOption(yahoo_id, name, team, positions, status, droppable)
