"""The who-gains map in the history store's file: built from two seasons, replaced whole, and
left as it was by a rebuild that fails."""

import json
import sqlite3
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta

import pytest
from helpers import (
    BITADZE,
    FRANZ,
    ISAAC,
    VUCEVIC,
    WCJ,
    nba_game,
    nba_line,
    orlando_seasons,
)

from lineups_agent import gains_map
from lineups_agent.engine.hints import HintStore
from lineups_agent.gains_map import GainsMap, rebuild
from lineups_agent.models import Backup
from lineups_agent.signals.nba_history import BoxScoreStore

AT = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)


@pytest.fixture
def stores(tmp_path):
    history = BoxScoreStore(tmp_path / "nba_history.sqlite3")
    return history, GainsMap(history.path)


def fill(history: BoxScoreStore, *seasons) -> None:
    for games in seasons:
        for box in games:
            history.add(box)


def test_the_map_is_built_from_both_seasons_and_read_by_name(stores):
    history, built = stores
    this, last = orlando_seasons()
    fill(history, this, last)
    assert built.empty()
    assert rebuild(history, built, AT) == 3  # Carter, Vučević, Franz Wagner
    assert not built.empty()

    (row,) = built.find("wendell carter jr")
    assert row.computed_at == AT
    e = row.entry
    assert (e.player, e.team, e.missed, e.played, e.past_missed, e.past_played) == (
        "Wendell Carter Jr.",
        "ORL",
        4,
        6,
        3,
        7,
    )
    assert e.confidence == "medium"  # 4 + 0.5 x 3
    assert [g.name for g in e.found.gains] == [
        "Goga Bitadze",
        "Nikola Vučević",
        "Franz Wagner",
    ]  # Moritz Wagner has left; Jonathan Isaac gained nothing (value 0): neither is listed
    bitadze, vucevic = e.found.gains[:2]
    assert (bitadze.past_without, bitadze.past_with) == (3, 7)
    # Vučević joined this season: no last-season sample.
    assert (vucevic.games_without, vucevic.past_without, vucevic.past_with) == (4, 0, 0)
    assert e.found.lines()[0].startswith("Goga Bitadze (learned): value +")
    assert (bitadze.shrunk, bitadze.value) == pytest.approx(
        (bitadze.value * 5.5 / 10.5, bitadze.value)
    )  # 4 + 0.5 x 3 games
    assert e.found.backups == ()  # every teammate has a learned gain
    assert built.rosters()["goga bitadze"] == {"ORL"}
    # Franz Wagner never missed a game, and no one started in this history: with no position
    # of his own, no teammate is known to be at it.
    (franz,) = built.find("Franz Wagner")
    assert (franz.entry.position, franz.entry.found.backups) == (None, ())
    assert built.find("Moritz Wagner") == [] and built.find("Goga Bitadze") == []


def test_a_rebuild_after_new_finals_replaces_the_map_whole(stores):
    history, built = stores
    this, last = orlando_seasons()
    fill(history, this, last)
    rebuild(history, built, AT)
    assert built.find("Nikola Vucevic")

    # Vučević is traded: his newest row is for Chicago.
    history.add(
        nba_game(
            "26",
            10,
            nba_line(WCJ, 30),
            nba_line(BITADZE, 12),
            nba_line(FRANZ, 34),
            nba_line(VUCEVIC, 20, "CHI"),
        )
    )
    later = AT + timedelta(days=1)
    assert rebuild(history, built, later) == 2
    assert built.find("Nikola Vucevic") == []
    (row,) = built.find("Wendell Carter Jr.")
    assert row.computed_at == later
    # Isaac has no row in the newest final either, but his latest row is still Orlando's: he
    # stays on the roster, though, gaining nothing, he is not listed.
    assert [g.name for g in row.entry.found.gains] == ["Goga Bitadze", "Franz Wagner"]
    assert built.rosters()["jonathan isaac"] == {"ORL"}
    assert built.rosters()["nikola vucevic"] == {"CHI"}


def test_a_rebuild_that_fails_leaves_the_old_map_readable(stores, monkeypatch):
    history, built = stores
    this, last = orlando_seasons()
    fill(history, this, last)
    rebuild(history, built, AT)
    before = built.find("Wendell Carter Jr.")

    def broken(*a, **kw):
        raise ZeroDivisionError("a bug")

    with monkeypatch.context() as m:
        m.setattr(gains_map, "standing_map", broken)
        with pytest.raises(ZeroDivisionError):
            rebuild(history, built, AT + timedelta(days=1))
    assert built.find("Wendell Carter Jr.") == before

    # A write that fails halfway (two rows for one player) is rolled back whole.
    entry = before[0].entry
    with pytest.raises(sqlite3.IntegrityError):
        built.replace([entry, entry], {"ORL": {ISAAC: "Jonathan Isaac"}}, AT + timedelta(days=2))
    assert built.find("Wendell Carter Jr.") == before
    assert built.rosters()["franz wagner"] == {"ORL"}


def test_rows_of_another_layout_or_unreadable_read_as_absent(stores, monkeypatch):
    history, built = stores
    fill(history, *orlando_seasons())
    rebuild(history, built, AT)
    with sqlite3.connect(history.path) as db:
        db.execute("UPDATE who_gains SET body = '{}' WHERE person_id = ?", (WCJ,))
    assert built.find("Wendell Carter Jr.") == []
    assert built.find("Franz Wagner")
    assert [r.entry.player for r in built.all()] == ["Franz Wagner", "Nikola Vučević"]
    # The stamp names every stored field, the value's and the position backups' among them,
    # so a map written before them reads as absent and is rebuilt.
    assert all(f'"{f}"' in gains_map._LAYOUT for f in ("shrunk", "backups", "position"))
    assert json.dumps([f.name for f in fields(Backup)], separators=(",", ":")) in gains_map._LAYOUT
    monkeypatch.setattr(gains_map, "_LAYOUT", "an older layout")
    assert built.empty() and built.find("Franz Wagner") == [] and built.all() == []


def test_the_whole_map_reads_by_team_then_name(stores):
    history, built = stores
    fill(history, *orlando_seasons())
    rebuild(history, built, AT)
    chicago = replace(
        built.find("Franz Wagner")[0].entry, person_id=1, player="Zack Zed", team="CHI"
    )
    later = AT + timedelta(hours=1)
    built.replace([*(r.entry for r in built.all()), chicago], {}, later)
    rows = built.all()
    assert [(r.entry.team, r.entry.player) for r in rows] == [
        ("CHI", "Zack Zed"),
        ("ORL", "Franz Wagner"),
        ("ORL", "Nikola Vučević"),
        ("ORL", "Wendell Carter Jr."),
    ]
    assert {r.computed_at for r in rows} == {later}


def test_only_the_season_before_counts_as_last_season(stores):
    history, built = stores
    this, last = orlando_seasons()
    older = [
        nba_game("24", n, nba_line(WCJ, 30, out=n >= 5), nba_line(BITADZE, 20)) for n in range(10)
    ]
    fill(history, this, older)
    rebuild(history, built, AT)
    (row,) = built.find("Wendell Carter Jr.")
    assert (row.entry.past_missed, row.entry.past_played) == (0, 0)
    assert row.entry.found.note == "learned from 4 games without Wendell Carter Jr. (vs 6 with)"


def test_an_empty_store_builds_an_empty_map(stores):
    history, built = stores
    assert rebuild(history, built, AT) == 0
    assert built.empty() and built.rosters() == {} and built.find("Anyone") == []


def test_the_map_lives_in_the_history_file_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    history = BoxScoreStore()
    fill(history, *orlando_seasons())
    rebuild(history, GainsMap(), AT)
    assert GainsMap(history.path).find("Goga Bitadze") == []  # not a regular
    assert GainsMap(history.path).find("Franz Wagner")[0].entry.person_id == FRANZ
    assert history.path.name == "nba_history.sqlite3"


def test_a_regular_left_out_of_the_latest_box_scores_keeps_his_entry(stores):
    """Inactive in his games out, and no row at all in the latest, read late without the
    inactive players."""
    history, built = stores
    fill(history, *orlando_seasons(late_read=True))
    rebuild(history, built, AT)
    (row,) = built.find("Wendell Carter Jr.")
    assert (row.entry.team, row.entry.missed, row.entry.played) == ("ORL", 4, 6)
    bitadze = row.entry.found.gains[0]
    assert (bitadze.name, bitadze.games_without, bitadze.past_without) == ("Goga Bitadze", 4, 3)
    assert built.rosters()["wendell carter jr"] == {"ORL"}


def test_a_hint_naming_a_player_waived_since_is_retired(stores, tmp_path):
    """Isaac's rows stop after game 5 (waived): the map's rosters no longer have him."""
    history, built = stores
    this, last = orlando_seasons()
    fill(history, this, last)
    rebuild(history, built, AT)
    hints = HintStore(tmp_path / "hints.json")
    hint = hints.add("Wendell Carter Jr.", "Jonathan Isaac", AT.date(), built.rosters())
    assert hint.team == "ORL"
    for box in this[6:]:
        history.add(replace(box, players=tuple(p for p in box.players if p.person_id != ISAAC)))
    rebuild(history, built, AT)
    assert "jonathan isaac" not in built.rosters()
    assert hints.retire(built.rosters()) == [hint]
    (row,) = built.find("Wendell Carter Jr.")
    assert "Jonathan Isaac" not in [g.name for g in row.entry.found.gains]


def test_the_order_of_backups_and_learned_gains_is_kept_in_the_store(stores):
    history, built = stores
    fill(history, *orlando_seasons())
    rebuild(history, built, AT)
    (row,) = built.find("Wendell Carter Jr.")
    assert not row.entry.found.backups_first
    flipped = replace(row.entry, found=replace(row.entry.found, backups_first=True))
    built.replace([flipped], {"ORL": {WCJ: "Wendell Carter Jr."}}, AT)
    (row,) = built.find("Wendell Carter Jr.")
    assert row.entry == flipped
