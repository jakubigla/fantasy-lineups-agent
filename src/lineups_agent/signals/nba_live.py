"""NBA.com live data: the day's scoreboard, each game's box score and the season schedule.

Public JSON on ``cdn.nba.com``, read with GETs only, no cookies, a timeout and one retry.
When the CDN refuses (HTTP 403, as Akamai does from some networks), the same file is read
from NBA.com's origin storage, ``nba-prod-us-east-1-mediaops-stats.s3.amazonaws.com``, and
only then; after the first refusal one client reads the origin only, so a network the CDN
refuses costs one request per file, not two. Those are the only two hosts. Any failure, a changed layout included, logs one
line and returns nothing: this source never raises and never alerts.

Shapes, from recorded responses (``tests/fixtures/nba/``): the scoreboard is
``{"scoreboard": {"games": [...]}}``; a box score is ``{"game": {...}}`` with
``homeTeam``/``awayTeam`` each holding ``teamTricode`` and ``players``. A player row has
``starter`` ("1"/"0"), ``status`` ("ACTIVE"/"INACTIVE"), ``oncourt``/``played`` ("1"/"0"),
``position`` (starters only), ``notPlayingReason``/``notPlayingDescription`` when he sits,
and ``statistics`` with ``minutes`` as an ISO 8601 duration ("PT14M54.00S"). A box score's
team also has ``periods``, each with its ``score``; periods that can't be read are left out
with one log line, not an error. A final box score read days later can leave out the players who were
inactive. The schedule is ``{"leagueSchedule": {"gameDates": [{"games": [...]}]}}``; a game
there has ``gameDateTimeUTC`` for its tip, and no team tricodes until its teams are known.
"""

import logging
import re
from datetime import UTC, datetime
from typing import Any

from lineups_agent.models import NbaBoxScore, NbaGame, NbaPlayerLine
from lineups_agent.signals.http import SourceError, Transport, get_json

__all__ = [
    "BOXSCORE_PATH",
    "CDN_HOST",
    "ORIGIN_HOST",
    "SCHEDULE_PATH",
    "SCOREBOARD_PATH",
    "NbaLive",
    "parse_boxscore",
    "parse_minutes",
    "parse_schedule",
    "parse_scoreboard",
]

log = logging.getLogger(__name__)

CDN_HOST = "cdn.nba.com"
ORIGIN_HOST = "nba-prod-us-east-1-mediaops-stats.s3.amazonaws.com"
_CDN_PREFIX = f"https://{CDN_HOST}/static/json/"
_ORIGIN_PREFIX = f"https://{ORIGIN_HOST}/NBA/"
SCOREBOARD_PATH = "liveData/scoreboard/todaysScoreboard_00.json"
BOXSCORE_PATH = "liveData/boxscore/boxscore_{game_id}.json"
SCHEDULE_PATH = "staticData/scheduleLeagueV2.json"
_CDN_REFUSED = 403

_GAME_ID = re.compile(r"\d{10}")
_MINUTES = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?")


class NbaLive:
    """The NBA.com live-data client. Each method returns nothing on any failure."""

    def __init__(self, *, timeout_s: float = 10, transport: Transport | None = None) -> None:
        self._timeout_s = timeout_s
        self._transport = transport
        self._origin_only = False  # set at the CDN's first 403

    def scoreboard(self) -> tuple[NbaGame, ...]:
        try:
            return parse_scoreboard(self._get(SCOREBOARD_PATH))
        except SourceError as e:
            log.warning("nba.com: could not read the scoreboard: %s", e)
            return ()

    def schedule(self) -> tuple[NbaGame, ...]:
        """The season's games whose teams are known, with no period or clock."""
        try:
            return parse_schedule(self._get(SCHEDULE_PATH))
        except SourceError as e:
            log.warning("nba.com: could not read the schedule: %s", e)
            return ()

    def boxscore(self, game_id: str) -> NbaBoxScore | None:
        try:
            if not _GAME_ID.fullmatch(game_id):
                raise SourceError(f"bad game id {game_id!r}")
            return parse_boxscore(self._get(BOXSCORE_PATH.format(game_id=game_id)))
        except SourceError as e:
            log.warning("nba.com: could not read box score %s: %s", game_id, e)
            return None

    def _get(self, path: str) -> Any:
        if not self._origin_only:
            try:
                return self._read(_CDN_PREFIX + path, CDN_HOST)
            except SourceError as e:
                if e.status != _CDN_REFUSED:
                    raise
            self._origin_only = True
        try:
            return self._read(_ORIGIN_PREFIX + path, ORIGIN_HOST)
        except SourceError as e:
            raise SourceError(f"cdn HTTP 403, origin {e}", status=e.status) from None

    def _read(self, url: str, host: str) -> Any:
        return get_json(
            url, host=host, timeout_s=self._timeout_s, retries=1, transport=self._transport
        )


def parse_minutes(value: str) -> float:
    """Minutes from NBA.com's duration: "PT14M54.00S" -> 14.9; "" (not played) -> 0."""
    if not value:
        return 0.0
    m = _MINUTES.fullmatch(value)
    if m is None:
        raise SourceError(f"unreadable minutes {value!r}")
    hours, minutes, seconds = (float(g) if g else 0.0 for g in m.groups())
    return hours * 60 + minutes + seconds / 60


def _game(raw: dict) -> NbaGame:
    return NbaGame(
        game_id=str(raw["gameId"]),
        status=int(raw["gameStatus"]),
        status_text=str(raw["gameStatusText"]).strip(),
        period=int(raw["period"]),
        clock=str(raw.get("gameClock") or ""),
        tip=datetime.fromisoformat(raw["gameTimeUTC"]).astimezone(UTC),
        home=str(raw["homeTeam"]["teamTricode"]),
        away=str(raw["awayTeam"]["teamTricode"]),
    )


def parse_scoreboard(data: Any) -> tuple[NbaGame, ...]:
    try:
        return tuple(_game(g) for g in data["scoreboard"]["games"])
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError(f"scoreboard layout changed ({type(e).__name__}: {e})") from None


def _scheduled(raw: dict) -> NbaGame | None:
    home, away = raw["homeTeam"]["teamTricode"], raw["awayTeam"]["teamTricode"]
    if not home or not away:
        return None
    return NbaGame(
        game_id=str(raw["gameId"]),
        status=int(raw["gameStatus"]),
        status_text=str(raw["gameStatusText"]).strip(),
        period=0,
        clock="",
        tip=datetime.fromisoformat(raw["gameDateTimeUTC"]).astimezone(UTC),
        home=str(home),
        away=str(away),
    )


def parse_schedule(data: Any) -> tuple[NbaGame, ...]:
    try:
        games = (_scheduled(g) for day in data["leagueSchedule"]["gameDates"] for g in day["games"])
        return tuple(g for g in games if g is not None)
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError(f"schedule layout changed ({type(e).__name__}: {e})") from None


def _player(raw: dict, team: str) -> NbaPlayerLine:
    stats = raw.get("statistics") or {}
    return NbaPlayerLine(
        person_id=int(raw["personId"]),
        name=str(raw["name"]),
        team=team,
        starter=raw.get("starter") == "1",
        position=raw.get("position") or None,
        status=str(raw["status"]),
        not_playing_reason=raw.get("notPlayingReason") or None,
        not_playing_description=(raw.get("notPlayingDescription") or "").strip() or None,
        on_court=raw.get("oncourt") == "1",
        played=raw.get("played") == "1",
        minutes=parse_minutes(stats.get("minutes", "")),
        points=int(stats.get("points", 0)),
        rebounds=int(stats.get("reboundsTotal", 0)),
        assists=int(stats.get("assists", 0)),
        steals=int(stats.get("steals", 0)),
        blocks=int(stats.get("blocks", 0)),
        threes=int(stats.get("threePointersMade", 0)),
        turnovers=int(stats.get("turnovers", 0)),
        fouls=int(stats.get("foulsPersonal", 0)),
        technicals=int(stats.get("foulsTechnical", 0)),
        fgm=int(stats.get("fieldGoalsMade", 0)),
        fga=int(stats.get("fieldGoalsAttempted", 0)),
        ftm=int(stats.get("freeThrowsMade", 0)),
        fta=int(stats.get("freeThrowsAttempted", 0)),
    )


def _periods(team: dict, game_id: str) -> tuple[int, ...]:
    """A team's points by period; () when NBA.com lists none, or when they are missing or
    can't be read, which logs one line."""
    try:
        periods = team["periods"]
        if periods is None:
            raise TypeError("periods is null")
        return tuple(int(p["score"]) for p in periods)
    except (KeyError, TypeError, ValueError) as e:
        log.warning(
            "nba.com: could not read %s's points by period in box score %s (%s: %s)",
            team.get("teamTricode"),
            game_id,
            type(e).__name__,
            e,
        )
        return ()


def parse_boxscore(data: Any) -> NbaBoxScore:
    try:
        raw = data["game"]
        players = tuple(
            _player(p, raw[side]["teamTricode"])
            for side in ("awayTeam", "homeTeam")
            for p in raw[side].get("players", [])
        )
        return NbaBoxScore(
            game=_game(raw),
            players=players,
            home_periods=_periods(raw["homeTeam"], str(raw["gameId"])),
            away_periods=_periods(raw["awayTeam"], str(raw["gameId"])),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise SourceError(f"box score layout changed ({type(e).__name__}: {e})") from None
