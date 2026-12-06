"""The NBA's official injury report (#87): who is out, doubtful, questionable, probable or
available for each team's next games, as the teams report it to the league.

The NBA publishes it only as a PDF, every 15 minutes, at
``https://ak-static.cms.nba.com/referee/injury/Injury-Report_<YYYY-MM-DD>_<HH>_<MM><AM|PM>.pdf``
(the date and time Eastern; nba.com/players/injury-report lists the day's links). A report not
published (yet) answers 403. ``NbaInjuries.read`` asks for the latest: the 15-minute slot at or
before now, then the ones before it, ``LOOKBACK`` at most, with GETs only on that one pinned host
(``signals/http``). It reads at most once an hour (``EVERY``), a failed read too: what the last
read gave, the report or why it failed, is kept in the state DB, and a pass within the hour after
that read gets it back without a request. A failure kept from before the daemon's latest start
(``health.STARTED``) is read again: the restart may have brought the code that reads it.

``parse_report`` is pure: bytes in, an ``InjuryReport`` out. pypdf gives each piece of text with
where it is drawn; the page's table header (``Game Date`` … ``Reason``, on the first page) says
which column each piece falls in, and pieces drawn on one line make one table line. The date,
time, matchup and team cells are written once, on the first line they cover (the team's first
player, or ``NOT YET SUBMITTED`` for a team that has not reported), so each carries down to the
lines after it, across pages too. A reason that wraps is drawn above and below its player's
line, so each of its lines goes with the player line nearest it. Anything else is a layout this
parser can't read: ``SourceError``, never a guess. That is a header line whose words are not
exactly the published labels (``Game Date``, ``Game Time``, ``Matchup``, ``Team``,
``Player Name``, ``Current Status``, ``Reason``: a column added, dropped or renamed), a status
that is not one of the five, a team that is not an NBA team or not in its matchup, a player
before any team.

``read`` gives the report with its source-health line: ``NBA report: 41 players``, or
``failed`` with why ("could not read the injury report: …"). Never an alert.
"""

import io
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from pypdf import PdfReader

from lineups_agent.models import InjuryReport, InjuryRow, InjuryStatus
from lineups_agent.signals.health import FAILED, OK, STARTED, SourceHealth, first_line, started_at
from lineups_agent.signals.http import SourceError, Transport, get_bytes
from lineups_agent.state import StateStore

__all__ = [
    "CACHE",
    "EVERY",
    "HOST",
    "LOOKBACK",
    "NAME",
    "NbaInjuries",
    "STATUSES",
    "TEAMS",
    "parse_report",
    "report_from",
    "report_url",
    "slots",
]

log = logging.getLogger(__name__)

HOST = "ak-static.cms.nba.com"
NAME = "NBA report"  # its source-health line, as the owner reads it
EASTERN = ZoneInfo("America/New_York")
SLOT = timedelta(minutes=15)  # the NBA publishes a report every quarter hour
LOOKBACK = 4  # slots asked for, the latest first: the last hour's reports
EVERY = timedelta(hours=1)  # a read is kept this long
CACHE = "nba_report:last"  # the state DB key holding the last read report
STATUSES: tuple[InjuryStatus, ...] = ("Out", "Doubtful", "Questionable", "Probable", "Available")
NOT_SUBMITTED = "NOT YET SUBMITTED"
UNREADABLE = "could not read the injury report"

# The report's team names (as it spells them) to NBA.com's tricodes.
TEAMS = {
    "Atlanta Hawks": "ATL",
    "Boston Celtics": "BOS",
    "Brooklyn Nets": "BKN",
    "Charlotte Hornets": "CHA",
    "Chicago Bulls": "CHI",
    "Cleveland Cavaliers": "CLE",
    "Dallas Mavericks": "DAL",
    "Denver Nuggets": "DEN",
    "Detroit Pistons": "DET",
    "Golden State Warriors": "GSW",
    "Houston Rockets": "HOU",
    "Indiana Pacers": "IND",
    "LA Clippers": "LAC",
    "Los Angeles Lakers": "LAL",
    "Memphis Grizzlies": "MEM",
    "Miami Heat": "MIA",
    "Milwaukee Bucks": "MIL",
    "Minnesota Timberwolves": "MIN",
    "New Orleans Pelicans": "NOP",
    "New York Knicks": "NYK",
    "Oklahoma City Thunder": "OKC",
    "Orlando Magic": "ORL",
    "Philadelphia 76ers": "PHI",
    "Phoenix Suns": "PHX",
    "Portland Trail Blazers": "POR",
    "Sacramento Kings": "SAC",
    "San Antonio Spurs": "SAS",
    "Toronto Raptors": "TOR",
    "Utah Jazz": "UTA",
    "Washington Wizards": "WAS",
}
# Spaces dropped, so a name drawn in pieces split anywhere ("Oklahoma CityThunder") still reads.
_TEAM_KEYS = {"".join(name.split()): code for name, code in TEAMS.items()}

# The header's labels, in order, each naming one column by its first word's position.
_COLUMNS = ("date", "time", "matchup", "team", "player", "status", "reason")
_HEADER = ("Game Date", "Game Time", "Matchup", "Team", "Player Name", "Current Status", "Reason")
_HEADER_WORDS = " ".join(_HEADER).split()
_HEADER_FIRSTS = [len(" ".join(_HEADER[:i]).split()) for i in range(len(_HEADER))]
_TITLE = re.compile(r"Injury Report:\s*(\d\d/\d\d/\d\d)\s+(\d\d:\d\d)\s*([AP]M)")
_FOOTER = re.compile(r"Page\s*\d+\s*of\s*\d+")
_MATCHUP = re.compile(r"([A-Z]{3})@([A-Z]{3})")
_LINE_GAP = 1.5  # points: pieces drawn closer than this vertically are one line
_COLUMN_SLACK = 3.0  # points: a cell's text starts just right of its header label


def report_url(slot: datetime) -> str:
    """The URL of the report published at ``slot`` (aware; read in Eastern time)."""
    at = slot.astimezone(EASTERN)
    hour = at.hour % 12 or 12
    half = "AM" if at.hour < 12 else "PM"
    return f"https://{HOST}/referee/injury/Injury-Report_{at:%Y-%m-%d}_{hour:02d}_{at:%M}{half}.pdf"


def slots(now: datetime, count: int = LOOKBACK) -> list[datetime]:
    """The ``count`` latest quarter hours at or before ``now``, Eastern, the latest first."""
    at = now.astimezone(EASTERN).replace(second=0, microsecond=0)
    at -= timedelta(minutes=at.minute % 15)
    return [at - i * SLOT for i in range(count)]


# --- the parser ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Piece:
    x: float
    y: float
    text: str


@dataclass
class _Row:
    y: float
    player: str
    team: str
    game_date: date
    status: InjuryStatus
    reason: list[tuple[float, str]] = field(default_factory=list)  # (y, text) lines


@dataclass
class _Context:
    """The cells written once and carried down: the last date, matchup and team read."""

    game_date: date | None = None
    matchup: tuple[str, str] | None = None
    team: str | None = None


def _pieces(page: Any) -> list[_Piece]:
    """Each piece of text on ``page`` with where it is drawn (its text matrix, then the
    page's current matrix: pypdf's ``tm`` and ``cm``)."""
    out: list[_Piece] = []

    def visit(text: str, cm: Sequence[float], tm: Sequence[float], *_: Any) -> None:
        words = " ".join(text.split())
        if words:
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            out.append(_Piece(x, y, words))

    page.extract_text(visitor_text=visit)
    return out


def _lines(pieces: Sequence[_Piece]) -> list[list[_Piece]]:
    """The pieces in lines, the top line first, each left to right."""
    lines: list[list[_Piece]] = []
    for p in sorted(pieces, key=lambda p: -p.y):
        if lines and lines[-1][0].y - p.y < _LINE_GAP:
            lines[-1].append(p)
        else:
            lines.append([p])
    return [sorted(line, key=lambda p: p.x) for line in lines]


def _text(pieces: Sequence[_Piece]) -> str:
    """Pieces joined, a word broken at its hyphen ("Two-" "Way") joined back."""
    return re.sub(r"(\w)- (\w)", r"\1-\2", " ".join(p.text for p in pieces))


def _header(line: Sequence[_Piece]) -> list[float] | None:
    """Where each column starts, from a header line: its pieces exactly the labels' words, as
    the report draws them. None for any other line."""
    if [p.text for p in line] != _HEADER_WORDS:
        return None
    return [line[i].x for i in _HEADER_FIRSTS]


def _cells(line: Sequence[_Piece], starts: Sequence[float]) -> dict[str, str]:
    by: dict[str, list[_Piece]] = {}
    for p in line:
        col = sum(1 for s in starts if s <= p.x + _COLUMN_SLACK) - 1
        by.setdefault(_COLUMNS[max(col, 0)], []).append(p)
    return {col: _text(ps) for col, ps in by.items()}


def _name(cell: str) -> str:
    """ "Jackson Jr., Jaren" as "Jaren Jackson Jr."; a name with no comma as it is."""
    last, comma, first = cell.partition(",")
    return " ".join(f"{first} {last}".split()) if comma else cell


def _published(line: str) -> datetime | None:
    m = _TITLE.search(line)
    if m is None:
        return None
    day, clock, half = m.groups()
    try:  # by hand: strptime's %p follows the locale
        at = datetime.strptime(f"{day} {clock}", "%m/%d/%y %I:%M")
    except ValueError:
        raise SourceError(f"{UNREADABLE}: report time {m[0]!r}") from None
    return at.replace(hour=at.hour % 12 + (12 if half == "PM" else 0), tzinfo=EASTERN)


def _team(cell: str, ctx: _Context) -> str:
    code = _TEAM_KEYS.get("".join(cell.split()))
    if code is None:
        raise SourceError(f"{UNREADABLE}: unknown team {cell!r}")
    if ctx.matchup is None or code not in ctx.matchup:
        raise SourceError(f"{UNREADABLE}: {cell} is not in its matchup")
    return code


def _read_line(cells: dict[str, str], y: float, ctx: _Context) -> _Row | tuple[float, str] | None:
    """One table line: a player's row, a reason's wrapped line (its y and text), or None
    (a team that has not reported, or only cells to carry down)."""
    if "date" in cells:
        try:
            ctx.game_date = datetime.strptime(cells["date"], "%m/%d/%Y").date()
        except ValueError:
            raise SourceError(f"{UNREADABLE}: game date {cells['date']!r}") from None
    if "matchup" in cells:
        m = _MATCHUP.fullmatch(cells["matchup"])
        if m is None:
            raise SourceError(f"{UNREADABLE}: matchup {cells['matchup']!r}")
        ctx.matchup = (m[1], m[2])
    if "team" in cells:
        ctx.team = _team(cells["team"], ctx)
    reason = cells.get("reason", "")
    if "player" not in cells:
        if "status" in cells:
            raise SourceError(f"{UNREADABLE}: a status with no player")
        if not reason or reason == NOT_SUBMITTED:
            return None
        return (y, reason)
    status = cells.get("status")
    if status not in STATUSES:
        raise SourceError(f"{UNREADABLE}: status {status!r} for {cells['player']}")
    if ctx.team is None or ctx.game_date is None:
        raise SourceError(f"{UNREADABLE}: {cells['player']} with no team or game date")
    row = _Row(y, _name(cells["player"]), ctx.team, ctx.game_date, cast(InjuryStatus, status))
    if reason:
        row.reason.append((y, reason))
    return row


def parse_report(data: bytes, url: str) -> InjuryReport:
    """The report in ``data`` (the PDF as published at ``url``), or ``SourceError``."""
    try:
        pages = [_pieces(page) for page in PdfReader(io.BytesIO(data)).pages]
    except Exception as e:  # noqa: BLE001 - pypdf raises many kinds on a broken file
        raise SourceError(f"{UNREADABLE}: {first_line(e)}") from None
    published: datetime | None = None
    starts: list[float] | None = None
    ctx = _Context()
    rows: list[_Row] = []
    for pieces in pages:
        page_rows: list[_Row] = []
        wrapped: list[tuple[float, str]] = []
        for line in _lines(pieces):
            joined = _text(line)
            if (at := _published(joined)) is not None:
                published = at  # every page's title names the same time
                continue
            if _FOOTER.fullmatch(joined):
                continue
            if (header := _header(line)) is not None:
                starts = header
                continue
            if starts is None:
                raise SourceError(f"{UNREADABLE}: no table header")
            got = _read_line(_cells(line, starts), line[0].y, ctx)
            if isinstance(got, _Row):
                page_rows.append(got)
            elif got is not None:
                wrapped.append(got)
        for y, text in wrapped:
            if not page_rows:
                raise SourceError(f"{UNREADABLE}: a reason with no player")
            min(page_rows, key=lambda r: abs(r.y - y)).reason.append((y, text))
        rows += page_rows
    if published is None:
        raise SourceError(f"{UNREADABLE}: no report time")
    return InjuryReport(
        published=published,
        url=url,
        rows=tuple(
            InjuryRow(
                r.player,
                r.team,
                r.game_date,
                r.status,
                " ".join(text for _, text in sorted(r.reason, key=lambda t: -t[0])),
            )
            for r in rows
        ),
    )


# --- the source ------------------------------------------------------------------------------


def report_from(raw: Any) -> InjuryReport | None:
    """A report kept (``NbaInjuries``) or recorded (a watch pass's inputs, ``asdict``) back;
    None for none or one of another shape."""
    try:
        return InjuryReport(
            published=datetime.fromisoformat(raw["published"]).astimezone(EASTERN),
            url=str(raw["url"]),
            rows=tuple(
                InjuryRow(
                    str(r["player"]),
                    str(r["team"]),
                    date.fromisoformat(r["game_date"]),
                    _status(r["status"]),
                    str(r["reason"]),
                )
                for r in raw["rows"]
            ),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _status(value: Any) -> InjuryStatus:
    if value not in STATUSES:
        raise ValueError(f"not a report status: {value!r}")
    return cast(InjuryStatus, value)


class NbaInjuries:
    """The latest report, read at most once an hour, a failed read too."""

    def __init__(
        self,
        store: StateStore,
        *,
        timeout_s: float = 20,
        transport: Transport | None = None,
    ) -> None:
        self._store = store
        self._timeout_s = timeout_s
        self._transport = transport

    def read(self, now: datetime) -> tuple[InjuryReport | None, SourceHealth]:
        """The latest report at ``now`` and its health line: what a read within ``EVERY``
        gave (the report, or None with its ``failed`` line), else the newest of the last
        ``LOOKBACK`` slots; None, with a ``failed`` line, when none could be read. Never
        raises."""
        if (kept := self._kept(now)) is not None:
            return (None, _failed(kept)) if isinstance(kept, str) else (kept, _line(kept))
        try:
            report = self._fetch(now)
        except Exception as e:  # noqa: BLE001 - a layout not foreseen must not cost the pass
            log.warning("nba report: %s", first_line(e))
            self._keep(now, failed=first_line(e))
            return None, _failed(first_line(e))
        self._keep(now, report=asdict(report))
        return report, _line(report)

    def _keep(self, now: datetime, **got: Any) -> None:
        record = {"at": now.astimezone(UTC), **got}
        self._store.set_value(CACHE, json.dumps(record, default=_iso))

    def _kept(self, now: datetime) -> InjuryReport | str | None:
        """What the read within ``EVERY`` gave: its report, or why it failed (in this run of
        the daemon); None: read."""
        try:
            raw = json.loads(self._store.value(CACHE) or "null")
            at = datetime.fromisoformat(raw["at"])
        except (TypeError, KeyError, ValueError):
            return None
        if not timedelta(0) <= now - at < EVERY:
            return None
        if isinstance(raw.get("failed"), str):
            started = started_at(self._store.value(STARTED))
            if started is not None and at < started:
                return None  # failed before the restart: this code may read it
            return raw["failed"]
        return report_from(raw.get("report"))

    def _fetch(self, now: datetime) -> InjuryReport:
        tried = slots(now)
        for slot in tried:
            url = report_url(slot)
            try:
                data = get_bytes(
                    url, host=HOST, timeout_s=self._timeout_s, transport=self._transport
                )
            except SourceError as e:
                if e.status in (403, 404):  # not published: the slot before
                    continue
                raise SourceError(f"could not fetch the injury report: {e}") from None
            return parse_report(data, url)
        raise SourceError(f"no injury report published since {tried[-1]:%H:%M} ET")


def _iso(value: date) -> str:
    """A kept report's dates and times: the only values ``json`` can't write itself."""
    return value.isoformat()


def _line(report: InjuryReport) -> SourceHealth:
    return SourceHealth(NAME, OK, report.players, unit="player")


def _failed(reason: str) -> SourceHealth:
    return SourceHealth(NAME, FAILED, reason=reason, unit="player")
