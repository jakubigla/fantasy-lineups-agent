"""NBA.com live data: the day's scoreboard and each game's box score.

Public JSON on ``cdn.nba.com``, read with GETs only, no cookies, a timeout and one retry.
Any failure, a changed layout included, logs one line and returns nothing: this source
never raises and never alerts.

Shapes, from recorded responses (``tests/fixtures/nba/``): the scoreboard is
``{"scoreboard": {"games": [...]}}``; a box score is ``{"game": {...}}`` with
``homeTeam``/``awayTeam`` each holding ``teamTricode`` and ``players``. A player row has
``starter`` ("1"/"0"), ``status`` ("ACTIVE"/"INACTIVE"), ``oncourt``/``played`` ("1"/"0"),
``position`` (starters only), ``notPlayingReason``/``notPlayingDescription`` when he sits,
and ``statistics`` with ``minutes`` as an ISO 8601 duration ("PT14M54.00S").
"""

import logging
import re
from datetime import UTC, datetime
from typing import Any

from lineups_agent.models import NbaBoxScore, NbaGame, NbaPlayerLine
from lineups_agent.signals.http import SourceError, Transport, get_json

__all__ = [
    "BOXSCORE_URL",
    "HOST",
    "SCOREBOARD_URL",
    "NbaLive",
    "parse_boxscore",
    "parse_minutes",
    "parse_scoreboard",
]

log = logging.getLogger(__name__)

HOST = "cdn.nba.com"
SCOREBOARD_URL = f"https://{HOST}/static/json/liveData/scoreboard/todaysScoreboard_00.json"
BOXSCORE_URL = f"https://{HOST}/static/json/liveData/boxscore/boxscore_{{game_id}}.json"

_GAME_ID = re.compile(r"\d{10}")
_MINUTES = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?")


class NbaLive:
    """The NBA.com live-data client. Each method returns nothing on any failure."""

    def __init__(self, *, timeout_s: float = 10, transport: Transport | None = None) -> None:
        self._timeout_s = timeout_s
        self._transport = transport

    def scoreboard(self) -> tuple[NbaGame, ...]:
        try:
            return parse_scoreboard(self._get(SCOREBOARD_URL))
        except SourceError as e:
            log.warning("nba.com: could not read the scoreboard: %s", e)
            return ()

    def boxscore(self, game_id: str) -> NbaBoxScore | None:
        try:
            if not _GAME_ID.fullmatch(game_id):
                raise SourceError(f"bad game id {game_id!r}")
            return parse_boxscore(self._get(BOXSCORE_URL.format(game_id=game_id)))
        except SourceError as e:
            log.warning("nba.com: could not read box score %s: %s", game_id, e)
            return None

    def _get(self, url: str) -> Any:
        return get_json(
            url, host=HOST, timeout_s=self._timeout_s, retries=1, transport=self._transport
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
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise SourceError(f"scoreboard layout changed ({type(e).__name__}: {e})") from None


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
    )


def parse_boxscore(data: Any) -> NbaBoxScore:
    try:
        raw = data["game"]
        players = tuple(
            _player(p, raw[side]["teamTricode"])
            for side in ("awayTeam", "homeTeam")
            for p in raw[side].get("players", [])
        )
        return NbaBoxScore(game=_game(raw), players=players)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise SourceError(f"box score layout changed ({type(e).__name__}: {e})") from None
