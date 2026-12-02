import json
from datetime import date
from pathlib import Path

import pytest

from lineups_agent.engine.droppable import Droppable, DroppableStore

# Fantasy dates (America/Los_Angeles), written by hand.
NOV_30 = date(2026, 11, 30)
DEC_1 = date(2026, 12, 1)
DEC_2 = date(2026, 12, 2)


def test_add_list_remove_round_trip(tmp_path):
    path = tmp_path / "droppable.json"
    store = DroppableStore(path)
    a = store.add("1001", "Danny Wolf", NOV_30)
    b = store.add("1001", "Some Player", NOV_30, until=DEC_1)
    assert a == Droppable(1, "1001", "Danny Wolf", "owner", None)
    assert b == Droppable(2, "1001", "Some Player", "owner", DEC_1)
    assert DroppableStore(path).droppable("1001", NOV_30) == [a, b]
    assert store.remove(a.id) is True
    assert store.remove(a.id) is False
    assert store.droppable("1001", NOV_30) == [b]
    assert store.add("1001", "Third Guy", NOV_30).id == 3  # ids never reused
    assert not list(tmp_path.glob("*.tmp"))


def test_until_lasts_through_its_fantasy_date_and_no_until_never_expires(tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    store.add("1001", "Short Stream", NOV_30, until=DEC_1)
    store.add("1001", "Kept Pick", NOV_30)

    def names(day: date) -> list[str]:
        return [e.player for e in store.droppable("1001", day)]

    assert names(DEC_1) == ["Short Stream", "Kept Pick"]
    assert names(DEC_2) == ["Kept Pick"]
    assert names(date(2027, 4, 1)) == ["Kept Pick"]
    assert [e.player for e in store.all(DEC_2)] == ["Kept Pick"]


def test_until_today_is_allowed_and_a_past_until_is_refused(tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    assert store.add("1001", "A B", DEC_1, until=DEC_1).until == DEC_1
    with pytest.raises(ValueError, match="already past"):
        store.add("1001", "C D", DEC_1, until=NOV_30)


def test_leagues_are_isolated(tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    store.add("1001", "Danny Wolf", NOV_30)
    store.add("2002", "Other Guy", NOV_30)
    assert [e.player for e in store.droppable("1001", NOV_30)] == ["Danny Wolf"]
    assert [e.player for e in store.droppable("2002", NOV_30)] == ["Other Guy"]
    assert store.droppable("3003", NOV_30) == []
    assert [e.league for e in store.all(NOV_30)] == ["1001", "2002"]


def test_agent_added_player_joins_the_list_without_expiry(tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    entry = store.mark_agent_added("1001", "Stream Guy")
    assert entry == Droppable(1, "1001", "Stream Guy", "agent", None)
    assert store.droppable("1001", date(2027, 4, 1)) == [entry]
    assert store.droppable("2002", NOV_30) == []


def test_same_player_in_a_league_is_replaced_in_place_not_duplicated(tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    first = store.add("1001", "Luka Dončić", NOV_30, until=DEC_1)
    store.add("2002", "Luka Doncic", NOV_30)
    again = store.mark_agent_added("1001", "luka doncic")
    assert again.id == first.id and (again.added_by, again.until) == ("agent", None)
    assert store.droppable("1001", DEC_2) == [again]
    assert len(store.all(NOV_30)) == 2
    assert store.add("1001", "Next Guy", NOV_30).id == 3


def test_league_must_be_an_id_and_player_is_required(tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    with pytest.raises(ValueError, match="league"):
        store.add("roto", "A B", NOV_30)
    with pytest.raises(ValueError, match="league"):
        store.mark_agent_added("", "A B")
    with pytest.raises(ValueError, match="player"):
        store.add("1001", "  ", NOV_30)
    assert not (tmp_path / "d.json").exists()


def test_names_are_stored_trimmed_and_the_file_is_plain_json(tmp_path):
    path = tmp_path / "d.json"
    DroppableStore(path).add("1001", "  Danny Wolf ", NOV_30, until=DEC_1)
    assert json.loads(path.read_text()) == {
        "droppable": [
            {
                "id": 1,
                "league": "1001",
                "player": "Danny Wolf",
                "added_by": "owner",
                "until": "2026-12-01",
            }
        ],
        "next_id": 2,
    }


def test_missing_file_is_an_empty_list(tmp_path):
    store = DroppableStore(tmp_path / "none" / "d.json")
    assert store.all(NOV_30) == [] and store.remove(1) is False


def test_a_save_that_fails_midway_leaves_the_previous_list_intact(tmp_path, monkeypatch):
    path = tmp_path / "d.json"
    store = DroppableStore(path)
    kept = store.add("1001", "Danny Wolf", NOV_30)
    real_write = Path.write_text

    def torn_write(self, data, *args, **kwargs):
        real_write(self, data[: len(data) // 2], *args, **kwargs)
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", torn_write)
    with pytest.raises(OSError, match="disk full"):
        store.add("1001", "Some Player", NOV_30)
    monkeypatch.undo()
    assert DroppableStore(path).droppable("1001", NOV_30) == [kept]
