from datetime import date

from helpers import at, make_page, make_row

from lineups_agent.engine.h2h import plan_h2h
from lineups_agent.engine.manual import (
    KeptChoices,
    fills_for,
    kept_choices,
    user_starters,
)
from lineups_agent.engine.notes import NotesStore
from lineups_agent.models import Fills

NOW = at("00:00")
TODAY = date(2026, 11, 26)
UTIL = ("Util", "BN")


def plan(rows, slot_counts, saved, tmp_path, **kw):
    notes = NotesStore(tmp_path / "notes.json")
    return plan_h2h(make_page(rows, slot_counts), NOW, notes, TODAY, saved, **kw)


def test_kept_choices_benched_and_started():
    saved = {"A": "Util", "B": "BN", "C": "PG", "D": "BN"}
    current = {"A": "BN", "B": "Util", "C": "PG", "D": "BN"}
    kept = kept_choices(saved, current, {"A", "B", "C", "D"})
    assert kept == KeptChoices(benched=frozenset({"A"}), started=frozenset({"B"}))


def test_kept_choices_need_playable():
    saved = {"A": "Util", "B": "BN"}
    current = {"A": "BN", "B": "Util"}
    assert kept_choices(saved, current, set()) == KeptChoices(frozenset(), frozenset())


def test_kept_choices_without_saved_lineup_are_empty():
    kept = kept_choices(None, {"A": "BN", "B": "Util"}, {"A", "B"})
    assert kept == KeptChoices(frozenset(), frozenset())


def test_kept_choices_ignore_players_new_to_the_roster():
    kept = kept_choices({"A": "Util"}, {"A": "Util", "N": "BN"}, {"A", "N"})
    assert kept == KeptChoices(frozenset(), frozenset())


def test_manual_bench_kept(tmp_path):
    rows = [
        make_row("A", UTIL, slot="BN", tip="02:00", rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=2),
    ]
    saved = {"A": "Util", "B": "BN"}
    p = plan(rows, {"Util": 1, "BN": 1}, saved, tmp_path)
    assert p.kept.benched == {"A"}
    assert p.lineup == {"A": "BN", "B": "Util"}
    assert p.choice is None


def test_manual_start_kept(tmp_path):
    # The user started B (worse rank) over A; the agent does not undo it.
    rows = [
        make_row("A", UTIL, slot="BN", tip="02:00", rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=50),
    ]
    saved = {"A": "Util", "B": "BN"}
    p = plan(rows, {"Util": 1, "BN": 1}, saved, tmp_path)
    assert p.kept.started == {"B"}
    assert p.lineup == {"A": "BN", "B": "Util"}


def test_manual_start_kept_until_scratch(tmp_path):
    # The user put B into the place of X (no game) over C; then B goes O.
    saved = {"X": "Util", "B": "BN", "C": "BN"}
    current = [
        make_row("X", UTIL, slot="BN", tip=None, rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=50),
        make_row("C", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(current, {"Util": 1, "BN": 2}, saved, tmp_path)
    assert p.kept.started == {"B"} and p.kept.benched == frozenset()
    assert p.lineup == {"X": "BN", "B": "Util", "C": "BN"}
    assert p.choice is None  # B must start, so no place is open for C

    scratched = [
        make_row("X", UTIL, slot="BN", tip=None, rank=1),
        make_row("B", UTIL, slot="Util", status="O", tip="02:00", rank=50),
        make_row("C", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(scratched, {"Util": 1, "BN": 2}, saved, tmp_path)
    assert p.kept.started == frozenset()
    assert p.lineup == {"X": "BN", "B": "BN", "C": "Util"}
    assert p.choice is None


def test_manual_start_without_game_is_fixed(tmp_path):
    saved = {"X": "Util", "B": "BN", "C": "BN"}
    rows = [
        make_row("X", UTIL, slot="BN", tip=None, rank=1),
        make_row("B", UTIL, slot="Util", tip=None, rank=50),  # game postponed
        make_row("C", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 2}, saved, tmp_path)
    assert p.kept.started == frozenset()
    assert p.lineup["B"] == "BN" and p.lineup["C"] == "Util"


def test_manual_rule_still_fills_empty_slot(tmp_path):
    # The user benched A and left Util empty: A stays benched, B fills Util.
    rows = [
        make_row("A", UTIL, slot="BN", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    saved = {"A": "Util", "B": "BN"}
    p = plan(rows, {"Util": 1, "BN": 2}, saved, tmp_path)
    assert p.kept.benched == {"A"}
    assert p.lineup == {"A": "BN", "B": "Util"}


def test_no_saved_lineup_keeps_nothing_and_the_starter_stays(tmp_path):
    rows = [
        make_row("A", UTIL, slot="BN", tip="02:00", rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=50),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, None, tmp_path)
    assert p.kept == KeptChoices(frozenset(), frozenset())
    assert p.lineup == {"A": "BN", "B": "Util"}
    assert p.choice is None


def test_claude_cannot_bench_a_manual_start(tmp_path):
    notes = NotesStore(tmp_path / "notes.json")
    notes.add("guidance", "B", None, "B may sit if minutes are low", TODAY)
    rows = [
        make_row("X", UTIL, slot="BN", tip=None, rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=50),
        make_row("C", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    saved = {"X": "Util", "B": "BN", "C": "BN"}
    p = plan_h2h(make_page(rows, {"Util": 1, "BN": 2}), NOW, notes, TODAY, saved,
                 claude_bench=["B"])
    assert p.lineup["B"] == "Util"
    assert p.notes_applied == ()


def _chain_rows():
    # The user started "big" (C/Util) in Util by hand; wemby (C) turns O.
    return [
        make_row("wemby", ("C", "Util", "BN"), slot="C", status="O", tip="02:00"),
        make_row("big", ("C", "Util", "BN"), slot="Util", tip="02:00", rank=30),
        make_row("wing", ("SF", "Util", "BN"), slot="BN", tip="03:00", rank=5),
        make_row("x", ("SF", "Util", "BN"), slot="BN", tip=None),
    ]


CHAIN_SAVED = {"wemby": "C", "big": "BN", "wing": "BN", "x": "Util"}


def test_manual_start_moves_to_cover_scratch_day_pass(tmp_path):
    p = plan(_chain_rows(), {"C": 1, "Util": 1, "BN": 2}, CHAIN_SAVED, tmp_path)
    assert p.kept.started == {"big"}
    assert p.lineup == {"wemby": "BN", "big": "C", "wing": "Util", "x": "BN"}
    assert p.choice is None


def test_manual_start_moves_to_cover_scratch_pregame(tmp_path):
    p = plan(_chain_rows(), {"C": 1, "Util": 1, "BN": 2}, CHAIN_SAVED, tmp_path,
             pregame=True)
    assert p.kept.started == {"big"}
    assert p.lineup == {"wemby": "BN", "big": "C", "wing": "Util", "x": "BN"}
    assert p.choice is None


def test_manual_start_is_not_a_candidate(tmp_path):
    # B (kept start) must start; A and C compete for the one other place.
    rows = [
        make_row("A", UTIL, slot="BN", tip="02:00", rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=50),
        make_row("C", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    saved = {"A": "BN", "B": "BN", "C": "Util"}
    p = plan(rows, {"Util": 2, "BN": 2}, saved, tmp_path)
    assert p.kept.started == {"B"} and p.kept.benched == {"C"}
    assert p.lineup == {"A": "Util", "B": "Util", "C": "BN"}
    assert p.choice is None  # C is kept on BN: only A is left to start


# --- the user's starters -------------------------------------------------------


def test_user_starters_without_fills_are_the_active_lineup():
    current = {"A": "PG", "B": "BN", "C": "Util", "D": "IL"}
    assert user_starters(current, None) == frozenset({"A", "C"})


def test_user_starters_undo_the_agents_own_fills():
    # The agent benched R for F; Yahoo still shows that. X was benched by the
    # agent too but is gone from the roster; Y is active again by hand.
    current = {"R": "BN", "F": "PG", "A": "Util", "Y": "C"}
    fills = Fills(started=frozenset({"F"}), benched=frozenset({"R", "X", "Y"}))
    assert user_starters(current, fills) == frozenset({"R", "A", "Y"})


def test_fills_for_records_the_agents_changes():
    lineup = {"R": "BN", "F": "PG", "A": "Util", "N": "BN", "I": "IL"}
    fills = fills_for({"R", "A", "I"}, lineup)
    assert fills == Fills(started=frozenset({"F"}), benched=frozenset({"R"}))
