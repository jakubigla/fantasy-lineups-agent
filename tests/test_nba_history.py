"""The season's box scores: the store and the paced, resumable backfill, on Orlando's
recorded schedule and box scores behind a fake transport that refuses the CDN, as it does
from the owner's network."""

import io
import json
import logging
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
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
    recorded files. ``broken`` names files the origin can't serve; after ``down_after`` box
    scores it serves no more."""

    def __init__(
        self, *broken: str, status: int | None = None, down_after: int | None = None
    ) -> None:
        self.broken = set(broken)
        self.status = status
        self.left = down_after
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
        if self.left is not None:
            if self.left == 0:
                raise urllib.error.URLError("connection reset")
            self.left -= 1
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


def test_one_unreadable_final_is_skipped_and_the_next_run_tries_it_again(store):
    sixth = ORL[5].game.game_id
    result, waits = run(Nba(f"boxscore_{sixth}.json"), store)
    assert result == BackfillResult(
        fetched=18,
        remaining=1,
        error=f"could not read the final box score of {sixth}",
        failed=(sixth,),
    )
    assert len(waits) == 19
    assert store.game_ids() == {b.game.game_id for b in ORL} - {sixth}

    nba = Nba()
    assert run(nba, store)[0] == BackfillResult(fetched=1, remaining=0, error=None)
    assert nba.boxscores() == [sixth]
    assert store.attempts() == {}


def test_failures_in_a_row_end_the_run_and_the_next_one_carries_on(store):
    broken = [b.game.game_id for b in ORL[5:8]]
    result, _ = run(Nba(*(f"boxscore_{g}.json" for g in broken)), store)
    assert (result.fetched, result.remaining, result.failed) == (5, 14, tuple(broken))
    assert result.error == f"could not read the final box score of {broken[-1]}"
    assert store.game_ids() == {b.game.game_id for b in ORL[:5]}

    nba = Nba()
    result, waits = run(nba, store)
    assert result == BackfillResult(fetched=14, remaining=0, error=None)
    assert nba.boxscores() == [b.game.game_id for b in ORL[5:]]
    assert len(waits) == 14


def test_failures_apart_do_not_end_the_run(store):
    broken = [b.game.game_id for b in (ORL[5], ORL[7], ORL[9])]
    result, _ = run(Nba(*(f"boxscore_{g}.json" for g in broken)), store)
    assert (result.fetched, result.remaining, result.failed) == (16, 3, tuple(broken))


def test_a_final_that_never_reads_is_given_up_after_three_runs(store, caplog):
    sixth = ORL[5].game.game_id
    broken = Nba(f"boxscore_{sixth}.json")
    run(broken, store)  # counted: later games read
    assert store.attempts() == {sixth: 1}
    second, waits = run(broken, store)  # counted: a stored game reads, so NBA.com is up
    assert second.remaining == 1 and store.attempts() == {sixth: 2}
    assert len(waits) == 2 and broken.boxscores()[-1] == ORL[-1].game.game_id
    with caplog.at_level(logging.WARNING, logger="lineups_agent.signals.nba_history"):
        third, _ = run(broken, store)
    assert (third.fetched, third.remaining, third.failed) == (0, 0, (sixth,))
    assert f"giving up on box score {sixth} after 3 failed runs" in caplog.text
    assert broken.boxscores().count(sixth) == 6  # 3 runs, each read retried once

    nba = Nba()
    assert run(nba, store)[0] == BackfillResult(fetched=0, remaining=0, error=None)
    assert nba.boxscores() == []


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


def test_a_stored_game_of_an_older_layout_is_dropped_and_fetched_again(tmp_path, caplog):
    store = BoxScoreStore(tmp_path / "history.sqlite3")
    store.add(ORL[0])
    store.add(ORL[1])
    with closing(sqlite3.connect(store._path)) as db, db:
        db.execute(
            "UPDATE boxscores SET layout = 'older' WHERE game_id = ?", (ORL[0].game.game_id,)
        )
    assert store.game_ids() == {ORL[1].game.game_id}
    with caplog.at_level(logging.WARNING, logger="lineups_agent.signals.nba_history"):
        assert store.season() == (ORL[1],)
    assert len(caplog.records) == 1
    assert "dropped 1 stored games of an older or unreadable layout" in caplog.text

    nba = Nba()
    run(nba, store, max_games=1)
    assert nba.boxscores() == [ORL[0].game.game_id]
    assert store.season() == tuple(ORL[:2])


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "{}",
        lambda b: {**b, "fields": b["fields"][:-1], "players": [r[:-1] for r in b["players"]]},
        lambda b: {**b, "game": {**b["game"], "arena": "x"}},
    ],
)
def test_an_unreadable_stored_game_is_dropped_not_raised(store, body):
    store.add(ORL[0])
    store.add(ORL[1])
    with closing(sqlite3.connect(store._path)) as db, db:
        (raw,) = db.execute(
            "SELECT body FROM boxscores WHERE game_id = ?", (ORL[0].game.game_id,)
        ).fetchone()
        new = body if isinstance(body, str) else json.dumps(body(json.loads(raw)))
        db.execute("UPDATE boxscores SET body = ? WHERE game_id = ?", (new, ORL[0].game.game_id))
    assert store.season() == (ORL[1],)
    assert store.game_ids() == {ORL[1].game.game_id}


ALL = [f"boxscore_{b.game.game_id}.json" for b in ORL]


def test_an_outage_gives_up_no_game(store):
    """Box scores fail for 6 runs while the schedule reads; then a healthy run gets all."""
    down = Nba(*ALL)
    for _ in range(6):
        result, _ = run(down, store)
        assert (result.fetched, result.remaining, len(result.failed)) == (0, 19, 3)
    assert store.attempts() == {}
    assert run(Nba(), store)[0] == BackfillResult(fetched=19, remaining=0, error=None)


def test_an_outage_with_games_stored_costs_one_more_read_and_gives_up_none(store):
    run(Nba(), store, max_games=16)
    newest = [b.game.game_id for b in ORL[-3:]]
    down = Nba(*ALL)
    for _ in range(3):
        result, waits = run(down, store)
        assert (result.fetched, result.failed, len(waits)) == (0, tuple(newest), 4)
    assert down.boxscores()[-1] == ORL[15].game.game_id  # the stored game read again
    assert store.attempts() == {}
    assert run(Nba(), store)[0].fetched == 3


def test_failures_that_end_a_run_after_a_success_are_not_counted(store):
    down = Nba(down_after=5)  # NBA.com goes down after the 5th game
    result, waits = run(down, store)
    assert (result.fetched, len(result.failed), len(waits)) == (5, 3, 9)  # 5 + 3 + a re-read
    assert store.attempts() == {}


def test_a_bad_newest_final_is_counted_by_reading_the_game_before_it_again(store):
    newest = ORL[-1].game.game_id
    nba = Nba(f"boxscore_{newest}.json")
    result, waits = run(nba, store)
    assert (result.fetched, result.failed, len(waits)) == (18, (newest,), 20)
    assert nba.boxscores()[-1] == ORL[-2].game.game_id
    assert store.attempts() == {newest: 1}


def test_remaining_leaves_out_a_game_given_up_mid_run(store):
    for box in ORL[:5]:
        store.add(box)
    sixth = ORL[5].game.game_id
    store.failed(sixth)
    store.failed(sixth)  # two runs already failed on it
    result, _ = run(Nba(f"boxscore_{sixth}.json"), store, max_games=5)
    # Games 7 to 10 read, so the sixth's third failure counts and it is given up: the
    # games still to try are the nine after the tenth, not the sixth.
    assert (result.fetched, result.failed, store.attempts()) == (4, (sixth,), {sixth: 3})
    assert result.remaining == len(ORL[10:]) == 9


def test_stop_ends_the_run_before_the_next_box_score(store):
    nba = Nba()
    calls = iter([False, False, True])
    result, waits = run(nba, store, stop=lambda: next(calls))
    assert (result.fetched, result.remaining) == (2, 17)
    assert nba.boxscores() == [b.game.game_id for b in ORL[:2]] and len(waits) == 2
    assert result.stopped


def test_a_run_that_tried_all_it_could_was_not_stopped(store):
    result, _ = run(Nba(), store, max_games=3, stop=lambda: False)
    assert (result.fetched, result.stopped) == (3, False)
