import json
from datetime import date, timedelta

import pytest

from lineups_agent.engine.notes import NotesStore

TODAY = date(2026, 11, 26)


def test_league_scoped_note_does_not_leak(tmp_path):
    s = NotesStore(tmp_path / "n.json")
    s.add("bench", "Danny Wolf", "57007", "bench him", TODAY)
    assert s.benched(TODAY, "57007") == {"danny wolf"}
    assert s.benched(TODAY, "51006") == set()


def test_global_note_applies_everywhere(tmp_path):
    s = NotesStore(tmp_path / "n.json")
    s.add("start", "Jaren Jackson Jr.", None, "start", TODAY)
    assert s.forced_start(TODAY, "1") == {"jaren jackson jr"}
    assert s.forced_start(TODAY, "2") == {"jaren jackson jr"}
    assert s.benched(TODAY, "1") == set()


def test_tonight_note_expires_today(tmp_path):
    s = NotesStore(tmp_path / "n.json")
    n = s.add("bench", "X Y", "1", "Bench him TONIGHT", TODAY)
    assert n.until == TODAY
    assert s.active(TODAY, "1")
    assert not s.active(TODAY + timedelta(days=1), "1")


def test_default_expiry_two_weeks(tmp_path):
    s = NotesStore(tmp_path / "n.json")
    assert s.add("bench", "X Y", "1", "rest him", TODAY).until == TODAY + timedelta(days=14)
    assert s.add("guidance", None, None, "today is fun", TODAY).until == TODAY + timedelta(days=14)
    assert s.add("start", "X Y", "1", "mistoday", TODAY).until == TODAY + timedelta(days=14)


def test_explicit_until(tmp_path):
    s = NotesStore(tmp_path / "n.json")
    u = TODAY + timedelta(days=3)
    assert s.add("bench", "X Y", "1", "tonight", TODAY, until=u).until == u


def test_remove_and_ids_increase(tmp_path):
    p = tmp_path / "n.json"
    s = NotesStore(p)
    a = s.add("bench", "A", "1", "x", TODAY)
    b = s.add("bench", "B", "1", "x", TODAY)
    assert b.id > a.id
    assert s.remove(b.id) is True
    assert s.remove(b.id) is False
    c = NotesStore(p).add("bench", "C", "1", "x", TODAY)
    assert c.id > b.id
    assert json.loads(p.read_text())["notes"]
    assert not list(tmp_path.glob("*.tmp"))


def test_validation(tmp_path):
    s = NotesStore(tmp_path / "n.json")
    with pytest.raises(ValueError):
        s.add("nope", "A", None, "x", TODAY)
    with pytest.raises(ValueError):
        s.add("bench", None, None, "x", TODAY)
    with pytest.raises(ValueError):
        s.add("start", None, None, "x", TODAY)


def test_all_returns_unexpired_notes_ignoring_league_and_created(tmp_path):
    from datetime import date

    store = NotesStore(tmp_path / "notes.json")
    today = date(2026, 11, 26)
    a = store.add("bench", "A B", "111", "x", today, until=today)
    b = store.add("guidance", None, None, "g", today, until=date(2026, 12, 1))
    store.add("bench", "C D", None, "old", date(2026, 11, 1), until=date(2026, 11, 2))
    future = store.add("bench", "E F", "222", "later", date(2026, 11, 30), until=date(2026, 12, 5))
    assert [n.id for n in store.all(today)] == [a.id, b.id, future.id]
