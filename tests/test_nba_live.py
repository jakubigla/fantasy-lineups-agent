"""NBA.com live client and the pinned GET it uses, on recorded responses only."""

import http.client
import io
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path

import pytest

from lineups_agent.signals import http as pinned
from lineups_agent.signals.http import SourceError, get_json
from lineups_agent.signals.nba_live import (
    CDN_HOST,
    ORIGIN_HOST,
    NbaLive,
    parse_boxscore,
    parse_minutes,
    parse_scoreboard,
)

NBA = Path(__file__).parent / "fixtures" / "nba"
SCOREBOARD_URL = "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json"
BOXSCORE_URL = "https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{game_id}.json"
ORIGIN = "https://nba-prod-us-east-1-mediaops-stats.s3.amazonaws.com/NBA/liveData/"


def recorded(name: str) -> bytes:
    return (NBA / name).read_bytes()


class Transport:
    """Plays back one outcome per call and records each request."""

    def __init__(self, *outcomes: bytes | Exception) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[tuple[urllib.request.Request, float]] = []

    def __call__(self, req: urllib.request.Request, timeout_s: float) -> bytes:
        self.requests.append((req, timeout_s))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://cdn.nba.com/x", code, "err", Message(), io.BytesIO())


def test_scoreboard_reads_the_recorded_night():
    t = Transport(recorded("scoreboard_2026-12-01.json"))
    games = NbaLive(transport=t).scoreboard()
    assert len(games) == 8
    first = games[0]
    assert (first.game_id, first.status, first.status_text) == ("0022600319", 3, "Final")
    assert (first.away, first.home, first.period) == ("IND", "CLE", 4)
    assert first.tip == datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    req, timeout_s = t.requests[0]
    assert req.full_url == SCOREBOARD_URL and req.get_method() == "GET"
    assert timeout_s == 10


def test_boxscore_reads_starters_minutes_and_who_sat():
    t = Transport(recorded("boxscore_0022600300.json"))
    box = NbaLive(transport=t).boxscore("0022600300")
    assert t.requests[0][0].full_url == BOXSCORE_URL.format(game_id="0022600300")
    assert (box.game.away, box.game.home, box.game.status) == ("OKC", "MIL", 3)
    by_name = {p.name: p for p in box.players}
    turner = by_name["Myles Turner"]
    assert (turner.team, turner.starter, turner.position, turner.status) == (
        "MIL",
        True,
        "C",
        "ACTIVE",
    )
    assert turner.minutes == pytest.approx(14.9) and turner.points == 8 and turner.played
    ware = by_name["Kel'el Ware"]
    assert (ware.starter, ware.position, ware.points) == (False, None, 30)
    assert ware.minutes == pytest.approx(30 + 50 / 60) and ware.on_court
    herro = by_name["Tyler Herro"]
    assert herro.status == "INACTIVE" and not herro.played
    assert herro.not_playing_reason == "INACTIVE_INJURY"
    assert herro.not_playing_description == "Right Foot Inflammation / Soreness"
    assert by_name["Shai Gilgeous-Alexander"].team == "OKC"
    # NBA.com sends "Right Knee/ Injury Recovery " with a trailing space.
    assert by_name["Chet Holmgren"].not_playing_description == "Right Knee/ Injury Recovery"
    dieng = by_name["Ousmane Dieng"]
    line = (dieng.points, dieng.rebounds, dieng.assists, dieng.steals, dieng.blocks)
    assert line + (dieng.threes, dieng.turnovers) == (13, 9, 9, 1, 2, 3, 1)
    rollins = by_name["Ryan Rollins"]
    assert (rollins.fouls, rollins.technicals) == (2, 1)
    assert by_name["Kenrich Williams"].fouls == 5
    burries = by_name["Brayden Burries"]
    assert (burries.fgm, burries.fga, burries.ftm, burries.fta) == (6, 15, 7, 9)
    # MIL 119, OKC 111.
    assert (box.home_periods, box.away_periods) == ((27, 31, 34, 27), (26, 38, 18, 29))


def team_with(side: str, **changes) -> dict:
    data = json.loads(recorded("boxscore_0022600300.json"))
    data["game"][side] |= changes
    return data


def unreadable(caplog, data: dict, why: str) -> None:
    with caplog.at_level(logging.WARNING):
        box = parse_boxscore(data)
    assert box.home_periods == () and box.away_periods == (26, 38, 18, 29)
    assert len(box.players) == len(parse_boxscore(boxscore_with()).players)
    assert caplog.messages == [
        f"nba.com: could not read MIL's points by period in box score 0022600300 ({why})"
    ]


@pytest.mark.parametrize(
    ("periods", "why"),
    [
        ([{"period": 1}], "KeyError: 'score'"),
        ([{"period": 1, "score": "x"}], "ValueError: invalid literal for int() with base 10: 'x'"),
        ([None], "TypeError: 'NoneType' object is not subscriptable"),
        (7, "TypeError: 'int' object is not iterable"),
        (None, "TypeError: periods is null"),
    ],
)
def test_points_by_period_that_cannot_be_read_are_left_out_with_one_line(periods, why, caplog):
    unreadable(caplog, team_with("homeTeam", periods=periods), why)


def test_a_box_score_without_points_by_period_is_left_out_with_one_line(caplog):
    # NBA.com renaming or dropping the key: every recorded box score has it on both teams.
    del (data := team_with("homeTeam"))["game"]["homeTeam"]["periods"]
    unreadable(caplog, data, "KeyError: 'periods'")


def test_no_points_by_period_listed_is_none_and_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING):
        box = parse_boxscore(team_with("homeTeam", periods=[]))
    assert box.home_periods == () and caplog.messages == []


SCHEDULE_URL = "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2.json"


def test_the_schedule_is_read_from_the_origin_after_the_cdn_refuses(caplog):
    t = Transport(http_error(403), recorded("schedule_orl_2026-27.json"))
    with caplog.at_level(logging.WARNING):
        games = NbaLive(transport=t).schedule()
    assert urls(t) == [
        SCHEDULE_URL,
        ORIGIN.removesuffix("liveData/") + "staticData/scheduleLeagueV2.json",
    ]
    assert caplog.records == []
    # Every Orlando game but the Cup semifinals and final, whose teams aren't known yet.
    assert len(games) == 86
    first = games[0]
    assert (first.game_id, first.status, first.status_text) == ("0012600031", 3, "Final")
    regular = [g for g in games if g.game_id.startswith("002")]
    assert len(regular) == 82 and sum(g.status == 3 for g in regular) == 19
    opener = next(g for g in games if g.game_id == "0022600085")
    assert (opener.away, opener.home, opener.period, opener.clock) == ("ATL", "ORL", 0, "")
    assert opener.tip == datetime(2026, 10, 21, 23, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"leagueSchedule": {"gameDates": [{"games": [{"gameId": "1"}]}]}},
        {"leagueSchedule": {"gameDates": "x"}},
    ],
)
def test_a_changed_schedule_gives_no_games_and_logs_once(data, caplog):
    t = Transport(json.dumps(data).encode())
    with caplog.at_level(logging.WARNING):
        assert NbaLive(transport=t).schedule() == ()
    assert len(caplog.records) == 1
    assert "could not read the schedule: schedule layout changed" in caplog.text


def test_parse_minutes():
    assert parse_minutes("PT14M54.00S") == pytest.approx(14.9)
    assert parse_minutes("PT00M24.00S") == pytest.approx(0.4)
    assert parse_minutes("PT1H02M00.00S") == pytest.approx(62)
    assert parse_minutes("") == 0
    with pytest.raises(SourceError):
        parse_minutes("14:54")


def scoreboard_with(**changes) -> dict:
    data = json.loads(recorded("scoreboard_2026-12-01.json"))
    data["scoreboard"]["games"][0] |= changes
    return data


def boxscore_with(**changes) -> dict:
    data = json.loads(recorded("boxscore_0022600300.json"))
    data["game"] |= changes
    return data


@pytest.mark.parametrize(
    "data",
    [
        scoreboard_with(gameStatus="Final"),
        scoreboard_with(gameTimeUTC="tonight"),
        scoreboard_with(gameTimeUTC=1796227052),
        scoreboard_with(homeTeam=[]),
    ],
)
def test_a_changed_scoreboard_field_is_a_source_error(data):
    with pytest.raises(SourceError, match="scoreboard layout"):
        parse_scoreboard(data)


@pytest.mark.parametrize(
    "data",
    [
        boxscore_with(awayTeam=[]),
        boxscore_with(period="fourth"),
        boxscore_with(homeTeam={"teamTricode": "MIL", "players": [{"personId": "x"}]}),
    ],
)
def test_a_changed_box_score_field_is_a_source_error(data):
    with pytest.raises(SourceError, match="box score layout"):
        parse_boxscore(data)


def test_a_changed_layout_is_a_source_error_not_a_crash():
    with pytest.raises(SourceError, match="scoreboard layout"):
        parse_scoreboard({"games": []})
    with pytest.raises(SourceError, match="box score layout"):
        parse_boxscore({"game": {"gameId": "1"}})


@pytest.mark.parametrize(
    "outcome",
    [
        http_error(403),
        http_error(429),
        TimeoutError("timed out"),
        urllib.error.URLError(TimeoutError("timed out")),
        b"<html>Access Denied</html>",
        json.dumps({"scoreboard": {}}).encode(),
    ],
)
def test_a_failing_scoreboard_gives_no_games_and_logs_once(outcome, caplog):
    t = Transport(outcome, outcome)
    with caplog.at_level(logging.WARNING):
        assert NbaLive(transport=t).scoreboard() == ()
    assert len(caplog.records) == 1
    assert "could not read the scoreboard" in caplog.records[0].getMessage()


def test_a_failing_boxscore_gives_none_and_logs_once(caplog):
    t = Transport(http_error(404))
    with caplog.at_level(logging.WARNING):
        assert NbaLive(transport=t).boxscore("0022600300") is None
    assert len(caplog.records) == 1
    assert "box score 0022600300" in caplog.records[0].getMessage()


def test_a_bad_game_id_never_reaches_the_network(caplog):
    t = Transport()
    with caplog.at_level(logging.WARNING):
        assert NbaLive(transport=t).boxscore("../../other") is None
    assert t.requests == []
    assert "bad game id" in caplog.text


def test_a_timeout_is_retried_once():
    t = Transport(TimeoutError("timed out"), recorded("scoreboard_2026-12-01.json"))
    assert len(NbaLive(transport=t).scoreboard()) == 8
    assert len(t.requests) == 2


def test_a_5xx_is_retried_once_then_given_up():
    t = Transport(http_error(503), http_error(503))
    assert NbaLive(transport=t).scoreboard() == ()
    assert len(t.requests) == 2


def test_a_4xx_is_not_retried():
    t = Transport(http_error(404))
    assert NbaLive(transport=t).scoreboard() == ()
    assert len(t.requests) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://stats.nba.com/stats/boxscore",
        "https://cdn.nba.com.evil.example/x.json",
        "https://evil.example/cdn.nba.com/x.json",
        "http://cdn.nba.com/static/json/x.json",
        "https://cdn.nba.com:8443/x.json",
        "https://user@cdn.nba.com/x.json",
        "https://:pw@cdn.nba.com/x.json",
        "https://api.scrapecreators.com/v1/reddit/subreddit",
        "file:///etc/passwd",
    ],
)
def test_the_client_refuses_any_other_host_before_sending(url):
    t = Transport(b"{}")
    with pytest.raises(SourceError, match="refused"):
        get_json(url, host="cdn.nba.com", timeout_s=1, transport=t)
    assert t.requests == []


def test_get_json_sends_a_plain_get_with_no_cookie():
    t = Transport(b'{"ok": 1}')
    assert get_json(SCOREBOARD_URL, host="cdn.nba.com", timeout_s=3, transport=t) == {"ok": 1}
    req, _ = t.requests[0]
    assert req.get_method() == "GET" and req.data is None
    assert req.get_header("User-agent") == pinned.USER_AGENT
    assert not req.has_header("Cookie")


def test_the_real_opener_follows_no_redirect_and_keeps_no_cookies():
    handlers = {type(h) for h in pinned._OPENER.handlers}
    assert urllib.request.HTTPCookieProcessor not in handlers
    assert urllib.request.HTTPRedirectHandler not in handlers
    req = urllib.request.Request(SCOREBOARD_URL)
    with pytest.raises(urllib.error.HTTPError, match="redirect refused"):
        pinned._NoRedirect().redirect_request(
            req, None, 302, "Found", Message(), "https://evil.example/"
        )


def test_the_real_opener_ignores_proxy_settings(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    assert urllib.request.ProxyHandler().proxies.get("https") == "http://127.0.0.1:9"
    for opener in (pinned._build_opener(), pinned._OPENER):
        assert not any(isinstance(h, urllib.request.ProxyHandler) for h in opener.handlers)


def test_the_real_transport_reads_the_body(monkeypatch):
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    seen = {}

    def fake_open(req, timeout):
        seen["timeout"] = timeout
        return Resp(b'{"a": 1}')

    monkeypatch.setattr(pinned._OPENER, "open", fake_open)
    assert get_json(SCOREBOARD_URL, host="cdn.nba.com", timeout_s=7) == {"a": 1}
    assert seen["timeout"] == 7


@pytest.mark.parametrize(
    "error", [TimeoutError("read timed out"), urllib.error.URLError(TimeoutError("x"))]
)
def test_a_timeout_is_described_as_one(error):
    t = Transport(error)
    with pytest.raises(SourceError, match="^timed out$"):
        get_json(SCOREBOARD_URL, host="cdn.nba.com", timeout_s=1, transport=t)


def test_an_oserror_is_described_without_a_trace():
    t = Transport(ConnectionResetError("reset by peer"))
    with pytest.raises(SourceError, match="ConnectionResetError: reset by peer"):
        get_json(SCOREBOARD_URL, host="cdn.nba.com", timeout_s=1, transport=t)


# --- the origin fallback -----------------------------------------------------------------


def urls(t: Transport) -> list[str]:
    return [req.full_url for req, _ in t.requests]


def test_the_origin_is_read_after_the_cdn_refuses():
    t = Transport(http_error(403), recorded("scoreboard_2026-12-01.json"))
    assert len(NbaLive(transport=t).scoreboard()) == 8
    assert urls(t) == [SCOREBOARD_URL, ORIGIN + "scoreboard/todaysScoreboard_00.json"]


def test_a_box_score_falls_back_to_the_same_file_on_the_origin(caplog):
    t = Transport(http_error(403), recorded("boxscore_0022600300.json"))
    with caplog.at_level(logging.WARNING):
        box = NbaLive(transport=t).boxscore("0022600300")
    assert box is not None and box.game.game_id == "0022600300"
    assert urls(t) == [
        BOXSCORE_URL.format(game_id="0022600300"),
        ORIGIN + "boxscore/boxscore_0022600300.json",
    ]
    assert caplog.records == []  # a refused CDN is expected on some networks


def test_the_origin_is_not_read_when_the_cdn_answers():
    t = Transport(recorded("scoreboard_2026-12-01.json"))
    NbaLive(transport=t).scoreboard()
    assert urls(t) == [SCOREBOARD_URL]


@pytest.mark.parametrize(
    "failure", [http_error(404), http_error(429), TimeoutError("timed out"), b"<html>"]
)
def test_the_origin_is_read_only_after_a_refusal(failure):
    t = Transport(failure, failure)
    assert NbaLive(transport=t).scoreboard() == ()
    assert all(urllib.parse.urlsplit(u).hostname == CDN_HOST for u in urls(t))


def test_both_hosts_failing_logs_once_with_both_reasons(caplog):
    t = Transport(http_error(403), http_error(503), http_error(503))
    with caplog.at_level(logging.WARNING):
        assert NbaLive(transport=t).scoreboard() == ()
    assert [urllib.parse.urlsplit(u).hostname for u in urls(t)] == [
        CDN_HOST,
        ORIGIN_HOST,
        ORIGIN_HOST,  # the origin retries once too
    ]
    assert len(caplog.records) == 1
    assert "cdn HTTP 403, origin HTTP 503" in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "https://nba-prod-us-east-1-mediaops-stats.s3.amazonaws.com/NBA/x.json",
        "https://s3.amazonaws.com/nba-prod-us-east-1-mediaops-stats/NBA/x.json",
        "https://other-bucket.s3.amazonaws.com/NBA/x.json",
    ],
)
def test_the_cdn_pin_refuses_the_origin_and_the_origin_pin_refuses_the_rest(url):
    t = Transport(b"{}")
    with pytest.raises(SourceError, match="refused"):
        get_json(url, host=CDN_HOST, timeout_s=1, transport=t)
    if urllib.parse.urlsplit(url).hostname != ORIGIN_HOST:
        with pytest.raises(SourceError, match="refused"):
            get_json(url, host=ORIGIN_HOST, timeout_s=1, transport=t)
    assert t.requests == []


@pytest.mark.parametrize(
    "error",
    [
        http.client.IncompleteRead(b'{"scoreb', 486),
        http.client.BadStatusLine("NOT-HTTP"),
        http.client.LineTooLong("header line"),
        http.client.InvalidURL("bad"),
        ValueError("unknown url type"),
    ],
)
def test_a_broken_response_is_a_source_failure_not_a_crash(error, caplog):
    t = Transport(error, error)
    with caplog.at_level(logging.WARNING):
        assert NbaLive(transport=t).scoreboard() == ()
    assert len(t.requests) == 2  # retried once, like a dropped connection
    t = Transport(error, error)
    assert NbaLive(transport=t).boxscore("0022600300") is None
    assert len(caplog.records) == 2


def test_after_the_cdns_first_refusal_one_client_reads_only_the_origin():
    t = Transport(
        http_error(403),
        recorded("scoreboard_2026-12-01.json"),
        recorded("boxscore_0022600300.json"),
    )
    live = NbaLive(transport=t)
    assert live.scoreboard() and live.boxscore("0022600300") is not None
    hosts = [urllib.parse.urlsplit(req.full_url).hostname for req, _ in t.requests]
    assert hosts == [CDN_HOST, ORIGIN_HOST, ORIGIN_HOST]
    assert NbaLive(transport=Transport(recorded("scoreboard_2026-12-01.json"))).scoreboard()


def test_a_recording_transport_logs_each_request_before_sending_it():
    seen: list[tuple[str, str]] = []
    t = Transport(b'{"ok": true}')
    send = pinned.recording(lambda m, u: seen.append((m, u)), t)
    assert get_json(SCOREBOARD_URL, host=CDN_HOST, timeout_s=1, transport=send) == {"ok": True}
    assert seen == [("GET", SCOREBOARD_URL)] and len(t.requests) == 1


def test_a_recording_transport_defaults_to_the_network(monkeypatch):
    sent = []
    monkeypatch.setattr(pinned, "_urlopen", lambda req, timeout_s: sent.append(req) or b"{}")
    send = pinned.recording(lambda m, u: None)
    assert get_json(SCOREBOARD_URL, host=CDN_HOST, timeout_s=1, transport=send) == {}
    assert len(sent) == 1
