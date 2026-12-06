"""The NBA's official injury report (signals/nba_injuries.py) on a saved report: the 7:30 AM ET
report of 6 Dec 2026 as nba.com published it (a public NBA document: no league data, no
personal data beyond the players the league names), and small PDFs built here for the layouts
it must refuse. No network."""

import io
import json
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.models import InjuryRow
from lineups_agent.signals import health, nba_injuries
from lineups_agent.signals.health import SourceHealth
from lineups_agent.signals.http import USER_AGENT, SourceError, get_bytes
from lineups_agent.signals.nba_injuries import (
    CACHE,
    EASTERN,
    HOST,
    LOOKBACK,
    NbaInjuries,
    parse_report,
    report_from,
    report_url,
    slots,
)
from lineups_agent.state import StateStore

FIX = Path(__file__).parent / "fixtures" / "nba"
REPORT = (FIX / "Injury-Report_2026-12-06_07_30AM.pdf").read_bytes()
URL = f"https://{HOST}/referee/injury/Injury-Report_2026-12-06_07_30AM.pdf"
NOW = datetime(2026, 12, 6, 12, 39, 33, tzinfo=UTC)  # 07:39 ET
WARSAW = ZoneInfo("Europe/Warsaw")  # the daemon's local zone, as it writes its start


# --- the saved report ------------------------------------------------------------------------


def test_the_saved_report_gives_every_row_the_pages_show():
    """The reference is the rendered report (pages 1 to 5), read off by hand."""
    report = parse_report(REPORT, URL)
    assert report.published == datetime(2026, 12, 6, 7, 30, tzinfo=EASTERN)
    assert report.url == URL
    assert len(report.rows) == 65 and report.players == 65
    teams = Counter(r.team for r in report.rows)
    assert teams == {
        **{"PHX": 2, "HOU": 4, "MIL": 5, "UTA": 7, "ORL": 6, "CLE": 4, "WAS": 6},
        **{"NYK": 2, "LAC": 5, "MIN": 4, "LAL": 3, "OKC": 8, "SAC": 5, "DEN": 4},
    }
    assert Counter(r.status for r in report.rows) == {
        "Out": 53,
        "Questionable": 6,
        "Probable": 4,
        "Available": 2,
    }
    assert {r.game_date for r in report.rows} == {date(2026, 12, 6)}  # 7 Dec: none submitted
    by = {r.player: r for r in report.rows}
    day = date(2026, 12, 6)
    # A reason wrapped over two lines, the player's line between them.
    assert by["Dejounte Murray"] == InjuryRow(
        "Dejounte Murray", "PHX", day, "Questionable", "Return to Competition Reconditioning"
    )
    # A team carried over a page break, with no team cell on the new page.
    assert by["Lauri Markkanen"] == InjuryRow(
        "Lauri Markkanen", "UTA", day, "Out", "Injury/Illness - Right Hand Fracture"
    )
    assert by["Jamir Watkins"] == InjuryRow(
        "Jamir Watkins", "WAS", day, "Out", "Injury/Illness - Left ACL Repair / Surgery"
    )
    # "Last, First" with a suffix; a word broken at its hyphen ("Two-" "Way") joined back.
    assert by["Jaren Jackson Jr."].reason == "Injury/Illness - Right MCL Tear"
    assert by["DaRon Holmes II"].reason == "G League - On Assignment"
    assert by["Quadir Copeland"].reason == "G League - Two-Way"
    assert by["Yanic Konan Niederhauser"].team == "LAC"
    assert by["Brooks Barnhizer"].status == "Probable" and by["Brooks Barnhizer"].team == "OKC"
    assert by["Quentin Grimes"].status == "Available"


# --- built reports: what the parser reads and what it refuses --------------------------------

# Where the saved report draws its header labels, and its title.
HEADER = [
    (23.1, "Game"),
    (53.0, "Date"),
    (119.6, "Game"),
    (149.4, "Time"),
    (200.0, "Matchup"),
    (264.2, "Team"),
    (425.0, "Player"),
    (456.9, "Name"),
    (585.7, "Current"),
    (624.1, "Status"),
    (666.1, "Reason"),
]
COLUMN = {"date": 24, "time": 120, "matchup": 201, "team": 265, "player": 426}
COLUMN |= {"status": 587, "reason": 667}


def title(at: str = "12/06/26 07:30 AM") -> list[tuple[float, float, str]]:
    return [(288.1 + 40 * i, 533.3, w) for i, w in enumerate(["Injury", "Report:", *at.split()])]


def header() -> list[tuple[float, float, str]]:
    return [(x, 480.1, w) for x, w in HEADER]


def line(y: float, **cells: str) -> list[tuple[float, float, str]]:
    """A table line: each cell's words drawn from its column's start, as the report does."""
    out = []
    for col, text in cells.items():
        for i, word in enumerate(text.split()):
            out.append((COLUMN[col] + 30 * i, y, word))
    return out


def pdf(*pages: list[tuple[float, float, str]]) -> bytes:
    """A PDF of ``pages``, each piece of text drawn at its (x, y) in Helvetica."""

    def esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    n = len(pages)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids ["
        + b" ".join(f"{4 + 2 * i} 0 R".encode() for i in range(n))
        + f"] /Count {n} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, pieces in enumerate(pages):
        stream = "".join(f"BT /F1 9 Tf 1 0 0 1 {x} {y} Tm ({esc(t)}) Tj ET\n" for x, y, t in pieces)
        body = stream.encode("latin-1")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 842 595] /Contents {5 + 2 * i} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>".encode()
        )
        objects.append(f"<< /Length {len(body)} >>\nstream\n".encode() + body + b"endstream")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode())
    out.write(f"startxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


GAME = {"date": "12/06/2026", "time": "07:30 (ET)", "matchup": "DAL@BOS"}


def one_row(**cells: str) -> bytes:
    row = {**GAME, "team": "Dallas Mavericks", "player": "Irving, Kyrie", "status": "Out"}
    return pdf([*title(), *header(), *line(452, **(row | cells))])


def test_a_built_report_reads_as_the_saved_one_does():
    data = pdf(
        [
            *title("12/06/26 12:15 PM"),
            *header(),
            *line(459, reason="Injury/Illness - Lower"),
            *line(452, **GAME, team="Dallas Mavericks", player="Irving, Kyrie", status="Out"),
            *line(445, reason="Back Contusion"),
            *line(420, player="Nene", status="Doubtful", reason="G League - Two- Way"),
            *line(390, team="Boston Celtics", reason="NOT YET SUBMITTED"),
        ],
        [*title("12/06/26 12:15 PM"), *line(500, player="Brown, Jaylen", status="Probable")],
    )
    report = parse_report(data, "u")
    assert report.published == datetime(2026, 12, 6, 12, 15, tzinfo=EASTERN)
    day = date(2026, 12, 6)
    assert report.rows == (
        InjuryRow("Kyrie Irving", "DAL", day, "Out", "Injury/Illness - Lower Back Contusion"),
        InjuryRow("Nene", "DAL", day, "Doubtful", "G League - Two-Way"),
        # The team that had not reported, then the next page: its team carries on.
        InjuryRow("Jaylen Brown", "BOS", day, "Probable", ""),
    )


def test_cells_drawn_off_their_marks_still_read_where_the_report_means_them():
    data = pdf(
        [
            *title(),
            *header(),
            (20.0, 452, "12/06/2026"),  # left of the first label: the first column
            (201.0, 452, "OKC@DAL"),
            (265.0, 452, "Oklahoma"),  # a team name broken anywhere
            (300.0, 452, "CityThunder"),
            (426.0, 452, "Holmgren,"),
            (466.0, 452, "Chet"),
            (583.7, 452.6, "Out"),  # 2 points left of its label, half a point lower
            (426.0, 420, "Holmgren,"),  # the same player for a later game
            (466.0, 420, "Chet"),
            (587.0, 420, "Out"),
            (24.0, 420, "12/07/2026"),
        ]
    )
    report = parse_report(data, "u")
    assert [(r.player, r.team, r.game_date.day, r.status) for r in report.rows] == [
        ("Chet Holmgren", "OKC", 6, "Out"),
        ("Chet Holmgren", "OKC", 7, "Out"),
    ]
    assert report.players == 1  # one player, two games


@pytest.mark.parametrize(
    ("at", "hour"), [("12/06/26 12:00 AM", 0), ("12/06/26 12:00 PM", 12), ("12/06/26 09:45 PM", 21)]
)
def test_the_report_time_reads_twelve_hour_eastern(at, hour):
    data = pdf([*title(at), *header()])
    assert parse_report(data, "u").published.hour == hour


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"not a pdf", "could not read the injury report: "),
        (pdf([*header()]), "no report time"),
        (pdf([*title("13/45/26 07:30 AM"), *header()]), "report time '"),
        (pdf([*title(), *line(452, **GAME)]), "no table header"),
        (one_row(status="Suspended"), "status 'Suspended' for Irving, Kyrie"),
        (one_row(status=""), "status None for Irving, Kyrie"),
        (one_row(team="Dallas Stars"), "unknown team 'Dallas Stars'"),
        (one_row(team="Miami Heat"), "Miami Heat is not in its matchup"),
        (one_row(team="dallas mavericks"), "unknown team 'dallas mavericks'"),
        (
            pdf([*title(), *header(), *line(452, team="Dallas Mavericks", player="Irving, Kyrie")]),
            "Dallas Mavericks is not in its matchup",  # a team before any matchup
        ),
        (one_row(date="2026-12-06"), "game date '2026-12-06'"),
        (one_row(matchup="DAL vs BOS"), "matchup 'DAL vs BOS'"),
        (pdf([*title(), *header(), *line(452, player="Irving, Kyrie", status="Out")]), "no team"),
        (one_row(date=""), "Irving, Kyrie with no team or game date"),  # a team, no date yet
        (
            pdf([*title(), *header(), *line(452, **GAME, player="Irving, Kyrie", status="Out")]),
            "team",
        ),
        (
            pdf([*title(), *header(), *line(452, **GAME, team="Dallas Mavericks", status="Out")]),
            "no player",
        ),
        (
            pdf([*title(), *header(), *line(452, reason="Back Contusion")]),
            "a reason with no player",
        ),
    ],
)
def test_a_layout_it_cannot_read_raises_and_never_guesses(data, why):
    with pytest.raises(SourceError, match="could not read the injury report") as e:
        parse_report(data, "u")
    assert why in str(e.value)


def header_with(*extra: tuple[float, str], without: str = "") -> list[tuple[float, float, str]]:
    """The header with each label of ``extra`` added at its x, and the label ``without`` dropped."""
    labels = [(x, w) for x, w in HEADER if w not in without.split()] + list(extra)
    return [(x, 480.1, w) for x, w in sorted(labels)]


IRVING = {**GAME, "team": "Dallas Mavericks", "player": "Irving, Kyrie", "status": "Out"}


@pytest.mark.parametrize(
    "labels",
    [
        pytest.param(header_with((540.0, "Pos")), id="between Player Name and Current Status"),
        pytest.param(header_with((760.0, "Expected"), (800.0, "Return")), id="after Reason"),
        pytest.param(header_with((175.0, "Arena")), id="between Game Time and Matchup"),
        pytest.param(header_with((5.0, "Seq")), id="before Game Date"),
        pytest.param(header_with(without="Reason"), id="Reason missing"),
        pytest.param(header_with(without="Current"), id="Current Status renamed Status"),
        pytest.param(
            [(x, y, "ID" if w == "Name" else w) for x, y, w in header()],
            id="Player Name renamed Player ID",  # as many words: still not the header
        ),
    ],
)
def test_a_header_with_a_label_added_or_missing_is_no_table_header(labels):
    # Read past such a header, a new column's cells would fall into the one on its left: a
    # player named "Kyrie G Irving", or a reason with a return date appended.
    row = line(452, **IRVING, reason="Injury/Illness - Back Contusion")
    with pytest.raises(SourceError, match="could not read the injury report: no table header"):
        parse_report(pdf([*title(), *labels, *row]), "u")


def test_a_header_with_a_label_added_on_a_later_page_is_not_read_either():
    row = line(452, **IRVING)
    with pytest.raises(SourceError, match="could not read the injury report: game date 'Game"):
        parse_report(pdf([*title(), *header(), *row], [*header_with((540.0, "Pos")), *row]), "u")


def test_a_header_on_a_later_page_moves_the_columns():
    # Moved far enough right that the first page's columns would read the status as a reason.
    moved = [(x + 100, y, w) for x, y, w in header()]
    row = [(x + 100, y, w) for x, y, w in line(452, **GAME, team="Dallas Mavericks")]
    row += [(COLUMN["player"] + 100, 452, "Irving,"), (COLUMN["player"] + 140, 452, "Kyrie")]
    row += [(COLUMN["status"] + 100, 452, "Out")]
    (r,) = parse_report(pdf([*title(), *header()], [*moved, *row]), "u").rows
    assert (r.player, r.team, r.status) == ("Kyrie Irving", "DAL", "Out")


# --- the URL ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "name"),
    [
        (datetime(2026, 12, 6, 12, 30, tzinfo=UTC), "2026-12-06_07_30AM"),
        (datetime(2026, 12, 6, 5, 0, tzinfo=UTC), "2026-12-06_12_00AM"),  # midnight ET
        (datetime(2026, 12, 6, 17, 15, tzinfo=UTC), "2026-12-06_12_15PM"),  # noon ET
        (datetime(2026, 12, 7, 2, 0, tzinfo=UTC), "2026-12-06_09_00PM"),  # still the 6th, ET
        (datetime(2026, 4, 25, 17, 0, tzinfo=UTC), "2026-04-25_01_00PM"),  # summer time
    ],
)
def test_a_reports_url_names_its_eastern_date_and_time(at, name):
    assert report_url(at) == f"https://{HOST}/referee/injury/Injury-Report_{name}.pdf"


def test_the_slots_are_the_last_quarter_hours_eastern_the_latest_first():
    got = [f"{s:%m-%d %H:%M}" for s in slots(NOW)]
    assert got == ["12-06 07:30", "12-06 07:15", "12-06 07:00", "12-06 06:45"]
    after_midnight = datetime(2026, 12, 7, 5, 5, 59, tzinfo=UTC)  # 00:05 ET
    assert [f"{s:%m-%d %H:%M}" for s in slots(after_midnight, 2)] == ["12-07 00:00", "12-06 23:45"]
    assert len(slots(NOW)) == LOOKBACK == 4
    assert all(s.tzinfo is EASTERN for s in slots(NOW))


# --- the source ------------------------------------------------------------------------------


class Transport:
    """The report's host: ``answers`` by URL, any other slot not published (403)."""

    def __init__(self, answers: dict[str, bytes | Exception] | None = None) -> None:
        self.answers = answers if answers is not None else {URL: REPORT}
        self.requests: list[urllib.request.Request] = []

    def __call__(self, req: urllib.request.Request, timeout_s: float) -> bytes:
        self.requests.append(req)
        got = self.answers.get(req.full_url, http_error(req.full_url, 403))
        if isinstance(got, Exception):
            raise got
        return got

    def urls(self) -> list[str]:
        return [r.full_url for r in self.requests]


def http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "err", Message(), io.BytesIO())


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


def test_the_latest_published_slot_is_read_with_a_plain_get_on_the_pinned_host(store):
    # 07:45 ET: that slot is not published yet (403); 07:30 is.
    t = Transport()
    report, line_ = NbaInjuries(store, transport=t).read(NOW + timedelta(minutes=10))
    assert t.urls() == [URL.replace("07_30AM", "07_45AM"), URL]
    for req in t.requests:
        assert req.get_method() == "GET" and req.data is None
        assert req.host == HOST and req.get_header("User-agent") == USER_AGENT
        assert not req.has_header("Cookie")
    assert report == parse_report(REPORT, URL)
    assert line_ == SourceHealth("NBA report", "ok", 65, unit="player")
    assert line_.line == "NBA report: 65 players"


def test_a_report_read_is_kept_for_the_hour(store):
    t = Transport()
    first, _ = NbaInjuries(store, transport=t).read(NOW)
    again, line_ = NbaInjuries(store, transport=t).read(NOW + timedelta(minutes=59))
    assert len(t.requests) == 1  # the second pass asked nothing
    assert again == first and line_.line == "NBA report: 65 players"
    NbaInjuries(store, transport=t).read(NOW + timedelta(hours=1))  # read again, from 08:30
    assert t.urls()[1] == URL.replace("07_30AM", "08_30AM")


@pytest.mark.parametrize(
    "kept",
    [
        "not json",
        json.dumps({"at": "soon", "report": {}}),
        json.dumps({"report": {}}),
        # Read "later" than now (the clock moved back): not trusted, however well it reads.
        json.dumps(
            {
                "at": (NOW + timedelta(minutes=5)).isoformat(),
                "report": asdict(parse_report(REPORT, URL)),
            },
            default=lambda v: v.isoformat(),
        ),
        json.dumps({"at": NOW.isoformat(), "report": {"published": "x"}}),
        json.dumps({"at": NOW.isoformat(), "failed": 3}),  # a failure kept with no reason
        json.dumps({"at": (NOW - timedelta(hours=1)).isoformat(), "failed": "timed out"}),
    ],
)
def test_a_kept_report_that_does_not_read_or_is_ahead_of_the_clock_is_read_again(store, kept):
    store.set_value(CACHE, kept)
    t = Transport()
    report, _ = NbaInjuries(store, transport=t).read(NOW)
    assert t.urls() == [URL] and report is not None


def test_no_report_in_the_last_hour_is_a_failed_line(store, caplog):
    t = Transport({})
    report, line_ = NbaInjuries(store, transport=t).read(NOW)
    assert report is None and len(t.requests) == LOOKBACK
    assert line_.line == "NBA report: failed: no injury report published since 06:45 ET"
    assert "no injury report published" in caplog.text


def test_a_failed_read_is_kept_for_the_hour_too(store, caplog):
    # Before, each 15-minute pass asked all LOOKBACK slots again: 16 GETs an hour.
    t = Transport({})
    NbaInjuries(store, transport=t).read(NOW)
    caplog.clear()
    report, line_ = NbaInjuries(store, transport=t).read(NOW + timedelta(minutes=59))
    assert len(t.requests) == LOOKBACK  # the second pass asked nothing
    assert report is None
    assert line_.line == "NBA report: failed: no injury report published since 06:45 ET"
    assert caplog.text == ""  # logged once, when it failed
    t.answers = {URL.replace("07_30AM", "08_30AM"): REPORT}
    report, line_ = NbaInjuries(store, transport=t).read(NOW + timedelta(hours=1))
    assert t.urls()[LOOKBACK:] == [URL.replace("07_30AM", "08_30AM")]  # an hour on, read again
    assert report is not None and line_.line == "NBA report: 65 players"


def test_a_failure_kept_from_before_a_restart_is_read_again(store):
    # The owner fixes the parser and restarts the daemon: the next pass tries the fixed code,
    # not the failure kept from the old one. A start before the failure keeps it.
    t = Transport({URL: b"%PDF-1.7 not a report"})
    NbaInjuries(store, transport=t).read(NOW)
    # The daemon writes its start in the local zone and the cache keeps UTC: a start a minute
    # before the failure reads 13:38+01:00 against the failure's 12:39+00:00.
    started = (NOW - timedelta(minutes=1)).astimezone(WARSAW).isoformat()
    store.set_value(health.STARTED, started)
    _, line_ = NbaInjuries(store, transport=t).read(NOW + timedelta(minutes=5))
    assert len(t.requests) == 1 and line_.status == "failed"  # kept: it failed after the start
    store.set_value(health.STARTED, (NOW + timedelta(minutes=10)).astimezone(WARSAW).isoformat())
    t.answers = {URL: REPORT}
    report, line_ = NbaInjuries(store, transport=t).read(NOW + timedelta(minutes=15))
    assert t.urls()[1:] == [URL.replace("07_30AM", "07_45AM"), URL] and report is not None
    assert line_.line == "NBA report: 65 players"


def test_a_report_kept_from_before_a_restart_is_kept(store):
    t = Transport()
    NbaInjuries(store, transport=t).read(NOW)
    store.set_value(health.STARTED, (NOW + timedelta(minutes=10)).isoformat())
    report, _ = NbaInjuries(store, transport=t).read(NOW + timedelta(minutes=15))
    assert len(t.requests) == 1 and report is not None


@pytest.mark.parametrize(
    ("answer", "line"),
    [
        (http_error(URL, 500), "NBA report: failed: could not fetch the injury report: HTTP 500"),
        (http_error(URL, 404), "NBA report: failed: no injury report published since 06:45 ET"),
        (TimeoutError("timed out"), "NBA report: failed: could not fetch the injury report: "),
        (b"<html>maintenance</html>", "NBA report: failed: could not read the injury report: "),
    ],
)
def test_a_report_that_cannot_be_read_is_a_failed_line_never_a_crash(store, answer, line):
    report, got = NbaInjuries(store, transport=Transport({URL: answer})).read(NOW)
    assert report is None and got.status == "failed" and got.line.startswith(line)


def test_a_layout_not_foreseen_is_a_failed_line(store, monkeypatch):
    def broken(data, url):
        raise RuntimeError("no such page")

    monkeypatch.setattr(nba_injuries, "parse_report", broken)
    report, got = NbaInjuries(store, transport=Transport()).read(NOW)
    assert report is None and got.line == "NBA report: failed: no such page"


def test_a_kept_or_recorded_report_reads_back_as_it_was():
    report = parse_report(REPORT, URL)
    raw = json.loads(json.dumps(asdict(report), default=lambda v: v.isoformat()))
    assert report_from(raw) == report
    raw["rows"][0]["status"] = "Suspended"
    assert report_from(raw) is None
    assert report_from(None) is None


# --- the pinned GET --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        f"https://{HOST}.evil.example/referee/injury/x.pdf",
        f"http://{HOST}/referee/injury/x.pdf",
        f"https://{HOST}:8443/referee/injury/x.pdf",
        f"https://user@{HOST}/referee/injury/x.pdf",
        "https://cdn.nba.com/referee/injury/x.pdf",
    ],
)
def test_get_bytes_refuses_any_other_host_before_sending(url):
    t = Transport()
    with pytest.raises(SourceError, match="refused"):
        get_bytes(url, host=HOST, timeout_s=1, transport=t)
    assert t.requests == []


def test_get_bytes_gives_the_body_as_sent_and_retries_only_a_5xx():
    assert get_bytes(URL, host=HOST, timeout_s=1, transport=Transport()) == REPORT
    flaky = [http_error(URL, 503), REPORT]

    def once_down(req, timeout_s):
        got = flaky.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    assert get_bytes(URL, host=HOST, timeout_s=1, retries=1, transport=once_down) == REPORT
    t = Transport()
    with pytest.raises(SourceError, match="HTTP 403") as e:
        get_bytes(URL.replace("07_30", "08_00"), host=HOST, timeout_s=1, retries=3, transport=t)
    assert e.value.status == 403 and len(t.requests) == 1  # a 4xx is not asked again
