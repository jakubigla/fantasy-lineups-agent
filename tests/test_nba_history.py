"""The season's box scores: the store and the paced, resumable backfill, on Orlando's
recorded schedule and box scores behind a fake transport that refuses the CDN, as it does
from the owner's network."""

import io
import json
import urllib.error
import urllib.request
from dataclasses import replace
from email.message import Message
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from lineups_agent.models import NbaBoxScore
from lineups_agent.signals.nba_history import (
    BackfillResult,
    BoxScoreStore,
    backfill,
    history_db,
)
from lineups_agent.signals.nba_live import CDN_HOST, ORIGIN_HOST, NbaLive, parse_boxscore

NBA = Path(__file__).parent / "fixtures" / "nba"
SCHEDULE = (NBA / "schedule_orl_2026-27.json").read_bytes()
RAW = {b["game"]["gameId"]: b for b in json.loads((NBA / "boxscores_orl_2026-27.json").read_text())}
ORL = sorted((parse_boxscore(b) for b in RAW.values()), key=lambda b: b.game.tip)


class Nba:
    """NBA.com as the owner's network sees it: the CDN answers 403, the origin serves the
    recorded files. ``broken`` names files the origin can't serve."""

    def __init__(self, *broken: str, status: int | None = None) -> None:
        self.broken = set(broken)
        self.status = status
        self.requests: list[tuple[str, str]] = []

    def __call__(self, req: urllib.request.Request, timeout_s: float) -> bytes:
        self.requests.append((req.get_method(), req.full_url))
        name = req.full_url.rsplit("/", 1)[1]
        if urlsplit(req.full_url).hostname == CDN_HOST:
            raise urllib.error.HTTPError(req.full_url, 403, "no", Message(), io.BytesIO())
        if name in self.broken:
            raise urllib.error.URLError("connection reset")
        if name == "scheduleLeagueV2.json":
            return SCHEDULE
        raw = RAW[name.removeprefix("boxscore_").removesuffix(".json")]
        if self.status is not None:
            raw = {"game": {**raw["game"], "gameStatus": self.status}}
        return json.dumps(raw).encode()

    def boxscores(self) -> list[str]:
        return [
            u.rsplit("_", 1)[1][:-5] for m, u in self.requests if ORIGIN_HOST in u and "box" in u
        ]


@pytest.fixture
def store(tmp_path) -> BoxScoreStore:
    return BoxScoreStore(tmp_path / "history.sqlite3")


def run(nba: Nba, store: BoxScoreStore, **kw) -> tuple[BackfillResult, list[float]]:
    waits: list[float] = []
    result = backfill(NbaLive(transport=nba), store, sleep=waits.append, **kw)
    return result, waits


# --- acceptance: paced, resumable, two hosts only ----------------------------------------------


def test_the_backfill_fetches_every_final_regular_season_game_paced_from_two_hosts(store):
    nba = Nba()
    result, waits = run(nba, store)
    assert result == BackfillResult(fetched=19, remaining=0, error=None)
    assert waits == [1.0] * 19  # one pause before each box score
    assert {urlsplit(u).hostname for _, u in nba.requests} == {CDN_HOST, ORIGIN_HOST}
    assert {m for m, _ in nba.requests} == {"GET"}
    # Oldest first; no preseason (001) or scheduled game is asked for.
    assert nba.boxscores() == [b.game.game_id for b in ORL]
    assert store.season() == tuple(ORL)


def test_a_failure_stops_the_run_and_the_next_one_carries_on(store):
    sixth = ORL[5].game.game_id
    result, _ = run(Nba(f"boxscore_{sixth}.json"), store)
    assert result == BackfillResult(
        fetched=5, remaining=14, error=f"could not read the final box score of {sixth}"
    )
    assert store.game_ids() == {b.game.game_id for b in ORL[:5]}

    nba = Nba()
    result, waits = run(nba, store)
    assert result == BackfillResult(fetched=14, remaining=0, error=None)
    assert nba.boxscores() == [b.game.game_id for b in ORL[5:]]
    assert len(waits) == 14


def test_a_later_run_fetches_only_new_finals(store):
    run(Nba(), store)
    nba = Nba()
    result, waits = run(nba, store)
    assert result == BackfillResult(fetched=0, remaining=0, error=None)
    assert nba.boxscores() == [] and waits == []


def test_max_games_caps_one_run(store):
    nba = Nba()
    result, _ = run(nba, store, max_games=4, pace_s=2.5)
    assert result == BackfillResult(fetched=4, remaining=15, error=None)
    assert len(nba.boxscores()) == 4


def test_no_schedule_means_no_box_score_requests(store):
    nba = Nba("scheduleLeagueV2.json")
    result, waits = run(nba, store)
    assert result == BackfillResult(fetched=0, remaining=0, error="could not read the schedule")
    assert nba.boxscores() == [] and waits == []


def test_a_box_score_that_is_not_final_is_not_kept(store):
    result, _ = run(Nba(status=2), store)
    assert result.fetched == 0 and result.error is not None
    assert store.game_ids() == set()


# --- the store ---------------------------------------------------------------------------------


def test_the_store_lives_in_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    assert history_db() == tmp_path / ".local/share/fantasy-lineups-agent/nba_history.sqlite3"
    BoxScoreStore().add(ORL[0])
    assert history_db().exists()
    assert BoxScoreStore().season() == (ORL[0],)


def last_season(box: NbaBoxScore) -> NbaBoxScore:
    gid = "00225" + box.game.game_id[5:]
    return replace(box, game=replace(box.game, game_id=gid))


def test_the_season_is_the_latest_one_and_teams_filter_it(store):
    for box in [*ORL[:3], last_season(ORL[3])]:
        store.add(box)
    assert store.season() == tuple(ORL[:3])
    assert store.season(["ORL"]) == tuple(ORL[:3])
    assert store.season(["MIN"]) == (ORL[1],)  # MIN at ORL, 23 Oct
    assert store.season(["BOS"]) == ()


def test_an_empty_store_has_no_season(store):
    assert store.season() == () and store.game_ids() == set()


def test_adding_a_game_twice_keeps_one(store):
    store.add(ORL[0])
    store.add(ORL[0])
    assert store.season() == (ORL[0],)
