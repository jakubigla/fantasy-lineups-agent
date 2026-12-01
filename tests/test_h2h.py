from datetime import date

from helpers import at, make_page, make_row

from lineups_agent.engine.h2h import plan_h2h
from lineups_agent.engine.notes import NotesStore
from lineups_agent.models import BENCH, IL_SLOTS, ChoicePoint

NOW = at("00:00")
TODAY = date(2026, 11, 26)
ALL = ("PG", "SG", "G", "SF", "PF", "F", "C", "Util", "BN")
TEN = {"PG": 1, "SG": 1, "G": 1, "SF": 1, "PF": 1, "F": 1, "C": 2, "Util": 2, "BN": 4}
UTIL = ("Util", "BN")


def store(tmp_path):
    return NotesStore(tmp_path / "notes.json")


def plan(rows, slot_counts, notes, **kw):
    return plan_h2h(make_page(rows, slot_counts), NOW, notes, TODAY, None, **kw)


def starters(lineup):
    return {pid for pid, s in lineup.items() if s != BENCH and s not in IL_SLOTS}


def twelve():
    return [make_row(f"p{i:02d}", ALL, tip="02:00", rank=i) for i in range(1, 13)]


def test_overflow_choice_point(tmp_path):
    p = plan(twelve(), TEN, store(tmp_path))
    assert p.choice is not None
    assert p.choice.kind == "overflow" and p.choice.open_slots == 10
    assert len(p.choice.candidates) == 12
    assert p.choice.candidates == tuple(f"p{i:02d}" for i in range(1, 13))
    assert p.choice.league_id == "L1" and p.league_id == "L1"
    assert starters(p.lineup) == {f"p{i:02d}" for i in range(1, 11)}


def test_overflow_in_pregame_is_late_swap(tmp_path):
    p = plan(twelve(), TEN, store(tmp_path), pregame=True)
    assert p.choice == ChoicePoint("late_swap", "L1", tuple(f"p{i:02d}" for i in range(1, 13)), 10)


def test_no_overflow_no_choice(tmp_path):
    rows = twelve()[:10] + [make_row("idle", ALL, tip=None, rank=1)]
    p = plan(rows, TEN, store(tmp_path))
    assert p.choice is None
    assert starters(p.lineup) == {f"p{i:02d}" for i in range(1, 11)}


def test_pregame_scratch_single_candidate_no_choice(tmp_path):
    # Wembanyama turns O before tip; the one eligible bench player (later
    # game) takes his place, no Claude call needed, though "pgx" can also play.
    rows = [
        make_row("wemby", ("C", "Util", "BN"), slot="C", status="O", tip="02:00"),
        make_row("guard", ("PG", "Util", "BN"), slot="PG", tip="02:00"),
        make_row("util", ("SF", "Util", "BN"), slot="Util", tip="02:00"),
        make_row("backup", ("C", "BN"), slot="BN", tip="03:30"),
        make_row("pgx", ("PG", "BN"), slot="BN", tip="03:00", rank=1),
        make_row("idle", ("PG", "BN"), slot="BN", tip=None),
    ]
    p = plan(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 3}, store(tmp_path), pregame=True)
    assert p.choice is None
    assert p.lineup == {
        "wemby": "BN",
        "guard": "PG",
        "util": "Util",
        "backup": "C",
        "pgx": "BN",
        "idle": "BN",
    }


def test_pregame_no_needed_change_no_choice(tmp_path):
    # 12 can play for 10 places, but every starter can still play: the day
    # pass decision stands, even with better-ranked players on the bench.
    slots = ["PG", "SG", "G", "SF", "PF", "F", "C", "C", "Util", "Util"]
    rows = [make_row("p01", ALL, tip="02:00", rank=1), make_row("p02", ALL, tip="02:00", rank=2)]
    rows += [
        make_row(f"p{i:02d}", ALL, slot=slots[i - 3], tip="02:00", rank=i) for i in range(3, 13)
    ]
    p = plan(rows, TEN, store(tmp_path), pregame=True)
    assert p.choice is None
    assert p.lineup == {r.yahoo_id: r.slot for r in rows}


def test_pregame_scratch_two_eligible_is_late_swap(tmp_path):
    rows = [
        make_row("wemby", ("C", "Util", "BN"), slot="C", status="O", tip="02:00"),
        make_row("guard", ("PG", "Util", "BN"), slot="PG", tip="02:00"),
        make_row("util", ("SF", "Util", "BN"), slot="Util", tip="02:00"),
        make_row("c2", ("C", "BN"), slot="BN", tip="03:30", rank=20),
        make_row("c1", ("C", "Util", "BN"), slot="BN", tip="03:30", rank=10),
        make_row("pgx", ("PG", "BN"), slot="BN", tip="03:00", rank=1),
        make_row("idle", ("C", "BN"), slot="BN", tip=None),
    ]
    p = plan(rows, {"PG": 1, "C": 1, "Util": 1, "BN": 4}, store(tmp_path), pregame=True)
    assert p.choice == ChoicePoint("late_swap", "L1", ("c1", "c2"), 1)
    # The rule-based fallback is already applied: best-ranked eligible player.
    assert p.lineup["c1"] == "C" and p.lineup["wemby"] == "BN"
    assert p.lineup["guard"] == "PG" and p.lineup["util"] == "Util"


def test_pregame_candidate_via_chain_of_moves(tmp_path):
    # "wing" can't play C, but "big" can move Util -> C to make room for him.
    rows = [
        make_row("wemby", ("C", "Util", "BN"), slot="C", status="INJ", tip="02:00"),
        make_row("big", ("C", "Util", "BN"), slot="Util", tip="02:00"),
        make_row("wing", ("SF", "Util", "BN"), slot="BN", tip="03:00", rank=5),
        make_row("c2", ("C", "BN"), slot="BN", tip="03:00", rank=9),
    ]
    p = plan(rows, {"C": 1, "Util": 1, "BN": 2}, store(tmp_path), pregame=True)
    assert p.choice == ChoicePoint("late_swap", "L1", ("wing", "c2"), 1)


def test_pregame_given_priority_keeps_healthy_starters(tmp_path):
    # Claude's late-swap answer picks among the candidates; starters who can
    # still play keep their places whatever order the answer lists.
    rows = [
        make_row("wemby", ("C", "BN"), slot="C", status="O", tip="02:00"),
        make_row("u1", ("C", "Util", "BN"), slot="Util", tip="02:00", rank=50),
        make_row("c1", ("C", "Util", "BN"), slot="BN", tip="03:30", rank=10),
        make_row("c2", ("C", "Util", "BN"), slot="BN", tip="03:30", rank=20),
    ]
    p = plan(
        rows, {"C": 1, "Util": 1, "BN": 2}, store(tmp_path), pregame=True, priority=["c2", "c1"]
    )
    assert starters(p.lineup) == {"u1", "c2"}


def test_claude_bench_ignored_without_note_in_h2h(tmp_path):
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="Util", tip="02:00", rank=2),
        make_row("D", UTIL, slot="BN", tip="02:00", rank=3),  # would take A's place
    ]
    p = plan(rows, {"Util": 2, "BN": 1}, store(tmp_path), claude_bench=["A", "nobody"])
    assert p.lineup == {"A": "Util", "B": "Util", "D": "BN"}
    assert p.notes_applied == ()


def test_claude_bench_ignored_with_note_for_other_player(tmp_path):
    notes = store(tmp_path)
    notes.add("guidance", "B", None, "B is fine", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes, claude_bench=["A"])
    assert p.lineup == {"A": "Util", "B": "BN"}


def test_claude_bench_honoured_with_guidance_note(tmp_path):
    notes = store(tmp_path)
    n = notes.add("guidance", "a", "L1", "A is on a minutes limit, sit him", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes, claude_bench=["A"])
    assert p.lineup == {"A": "BN", "B": "Util"}
    assert p.notes_applied == (str(n.id),)


def test_bench_note_respected(tmp_path):
    notes = store(tmp_path)
    n = notes.add("bench", "A", "L1", "rest A", TODAY)
    notes.add("bench", "B", "other-league", "rest B", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=2),
        make_row("C", UTIL, slot="BN", tip="02:00", rank=3),
    ]
    p = plan(rows, {"Util": 1, "BN": 2}, notes)
    assert p.lineup == {"A": "BN", "B": "Util", "C": "BN"}
    assert p.notes_applied == (str(n.id),)
    assert p.choice is not None and "A" not in p.choice.candidates


def test_bench_note_for_non_playing_player_not_applied(tmp_path):
    notes = store(tmp_path)
    notes.add("bench", "A", None, "rest A", TODAY)
    rows = [
        make_row("A", UTIL, slot="BN", tip=None, rank=1),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes)
    assert p.lineup == {"A": "BN", "B": "Util"}
    assert p.notes_applied == ()


def test_forced_start_note_first(tmp_path):
    notes = store(tmp_path)
    n = notes.add("start", "C", None, "start C", TODAY)
    rows = [
        make_row(i, UTIL, slot="BN", tip="02:00", rank=r)
        for i, r in (("A", 1), ("B", 2), ("C", 3), ("D", 4))
    ]
    p = plan(rows, {"Util": 2, "BN": 4}, notes, priority=["B", "A", "D", "C"])
    assert starters(p.lineup) == {"B", "C"}
    assert p.notes_applied == (str(n.id),)
    assert p.choice is not None and p.choice.candidates == ("C", "A", "B", "D")


def test_forced_start_filling_the_only_place_is_no_choice(tmp_path):
    notes = store(tmp_path)
    notes.add("start", "C", None, "start C", TODAY)
    rows = [
        make_row(i, UTIL, slot="BN", tip="02:00", rank=r) for i, r in (("A", 1), ("B", 2), ("C", 3))
    ]
    p = plan(rows, {"Util": 1, "BN": 3}, notes)
    assert p.lineup == {"A": "BN", "B": "BN", "C": "Util"}
    assert p.choice is None


def test_forced_start_already_starting_not_applied(tmp_path):
    notes = store(tmp_path)
    notes.add("start", "A", None, "start A", TODAY)
    rows = [make_row(i, UTIL, slot="BN", tip="02:00", rank=r) for i, r in (("A", 1), ("B", 2))]
    p = plan(rows, {"Util": 1, "BN": 2}, notes)
    assert p.lineup == {"A": "Util", "B": "BN"}
    assert p.notes_applied == ()


def test_given_priority_used_and_unknown_ids_ignored(tmp_path):
    rows = [
        make_row(i, UTIL, slot="BN", tip="02:00", rank=r) for i, r in (("A", 1), ("B", 2), ("C", 3))
    ]
    p = plan(rows, {"Util": 1, "BN": 3}, store(tmp_path), priority=["ghost", "C"])
    assert p.lineup == {"A": "BN", "B": "BN", "C": "Util"}


def test_fallback_rank_then_preseason_then_name(tmp_path):
    rows = [
        make_row("zed", UTIL, tip="02:00", rank=None, rank_preseason=None),
        make_row("amy", UTIL, tip="02:00", rank=None, rank_preseason=None),
        make_row("pre", UTIL, tip="02:00", rank=None, rank_preseason=5),
        make_row("cur9", UTIL, tip="02:00", rank=9, rank_preseason=None),
        make_row("cur9p1", UTIL, tip="02:00", rank=9, rank_preseason=1),
        make_row("cur2", UTIL, tip="02:00", rank=2, rank_preseason=300),
    ]
    p = plan(rows, {"Util": 1, "BN": 6}, store(tmp_path))
    assert p.choice is not None
    assert p.choice.candidates == ("cur2", "cur9p1", "cur9", "pre", "amy", "zed")
    assert p.lineup["cur2"] == "Util"


def test_locked_and_il_players_fixed_and_not_candidates(tmp_path):
    rows = [
        make_row("L", ALL, slot="PG", tip="23:00", locked=True, rank=50),
        make_row("H", ALL + ("IL",), slot="IL", tip="02:00", rank=1),
        make_row("A", ALL, slot="BN", tip="02:00", rank=2),
        make_row("B", ALL, slot="BN", tip="02:00", rank=3),
        make_row("C", ALL, slot="BN", tip="02:00", rank=4),
    ]
    p = plan(rows, {"PG": 1, "Util": 2, "BN": 3, "IL": 1}, store(tmp_path))
    assert p.lineup["L"] == "PG" and p.lineup["H"] == "IL"
    assert starters(p.lineup) == {"L", "A", "B"}
    assert p.choice is not None
    assert p.choice.candidates == ("A", "B", "C") and p.choice.open_slots == 2


def test_bench_note_moves_starter_to_bench_without_replacement(tmp_path):
    notes = store(tmp_path)
    notes.add("bench", "A", None, "rest A", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip=None, rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 2}, notes)
    assert p.lineup == {"A": "BN", "B": "BN"}


def test_honoured_claude_bench_moves_starter_to_bench(tmp_path):
    notes = store(tmp_path)
    notes.add("guidance", "A", None, "A may sit", TODAY)
    rows = [make_row("A", UTIL, slot="Util", tip="02:00", rank=1)]
    p = plan(rows, {"Util": 1, "BN": 1}, notes, claude_bench=["A"])
    assert p.lineup == {"A": "BN"}


def test_benched_player_takes_bench_place_from_player_without_game(tmp_path):
    notes = store(tmp_path)
    notes.add("bench", "A", None, "rest A", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip=None, rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes)
    assert p.lineup == {"A": "BN", "B": "Util"}


def test_benched_players_beyond_bench_capacity_stay_active(tmp_path):
    # BN capacity wins over the bench note; no ValueError.
    notes = store(tmp_path)
    notes.add("bench", "A", None, "rest A", TODAY)
    notes.add("bench", "B", None, "rest B", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=2),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes)
    assert sorted(p.lineup.values()) == ["BN", "Util"]


def test_bench_pin_that_overfills_bench_is_dropped(tmp_path):
    # A (C only) can't leave C: G (no game) would have no place. The plan must
    # not raise, A stays, and his note changed nothing.
    notes = store(tmp_path)
    notes.add("bench", "A", None, "rest A", TODAY)
    rows = [
        make_row("A", ("C", "BN"), slot="C", tip="02:00"),
        make_row("P", ("PG", "BN"), slot="PG", tip="02:00"),
        make_row("G", ("PG", "BN"), slot="BN", tip=None),
    ]
    for pregame in (False, True):
        p = plan(rows, {"C": 1, "PG": 1, "BN": 1}, notes, pregame=pregame)
        assert p.lineup == {"A": "C", "P": "PG", "G": "BN"}
        assert p.notes_applied == ()
        assert p.choice is None


def test_bench_note_on_player_who_would_sit_anyway_not_applied(tmp_path):
    notes = store(tmp_path)
    notes.add("bench", "Z", None, "rest Z", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("Z", UTIL, slot="BN", tip="02:00", rank=99),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes)
    assert p.lineup == {"A": "Util", "Z": "BN"}
    assert p.notes_applied == ()


def test_honoured_claude_bench_on_player_who_would_sit_anyway_not_applied(tmp_path):
    notes = store(tmp_path)
    notes.add("guidance", "Z", None, "Z may sit", TODAY)
    rows = [
        make_row("A", UTIL, slot="Util", tip="02:00", rank=1),
        make_row("Z", UTIL, slot="BN", tip="02:00", rank=99),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, notes, claude_bench=["Z"])
    assert p.lineup == {"A": "Util", "Z": "BN"}
    assert p.notes_applied == ()


def test_overflow_without_open_place_for_bench_player_is_no_choice(tmp_path):
    rows = [
        make_row("c1", ("C", "BN"), slot="BN", tip="02:00"),
        make_row("pg", ("PG", "BN"), slot="BN", tip="02:00"),
    ]
    p = plan(rows, {"C": 1, "BN": 1}, store(tmp_path))
    assert p.lineup == {"c1": "C", "pg": "BN"}
    assert p.choice is None


def test_pregame_two_freed_two_eligible_is_no_choice(tmp_path):
    rows = [
        make_row("s1", ("C", "Util", "BN"), slot="C", status="O", tip="02:00"),
        make_row("s2", ("C", "Util", "BN"), slot="Util", status="INJ", tip="02:00"),
        make_row("b1", ("C", "Util", "BN"), slot="BN", tip="03:00", rank=5),
        make_row("b2", ("C", "Util", "BN"), slot="BN", tip="03:00", rank=6),
    ]
    p = plan(rows, {"C": 1, "Util": 1, "BN": 2}, store(tmp_path), pregame=True)
    assert starters(p.lineup) == {"b1", "b2"}
    assert p.choice is None


# --- fix-13-1 item 4: a hand-benched player as the last resort ----------------


def _scratch_rows(extra=()):
    # The user swapped k (agent's starter) to BN for s; s is now Out.
    return [
        make_row("s", ("PG", "BN"), slot="PG", status="O", tip="02:00", rank=5),
        make_row("k", ("PG", "BN"), slot="BN", tip="02:00", rank=20),
        *extra,
    ]


SCRATCH_SAVED = {"s": "BN", "k": "PG"}


def test_kept_bench_used_as_last_resort(tmp_path):
    p = plan_h2h(
        make_page(_scratch_rows(), {"PG": 1, "BN": 2}),
        NOW,
        store(tmp_path),
        TODAY,
        SCRATCH_SAVED,
    )
    assert p.kept.benched == frozenset({"k"})
    assert p.lineup == {"s": "BN", "k": "PG"}
    assert p.warnings == ("kept_override:k",)


def test_kept_bench_stays_when_another_player_fits(tmp_path):
    other = make_row("o", ("PG", "BN"), slot="BN", tip="02:00", rank=50)
    p = plan_h2h(
        make_page(_scratch_rows([other]), {"PG": 1, "BN": 3}),
        NOW,
        store(tmp_path),
        TODAY,
        {**SCRATCH_SAVED, "o": "BN"},
    )
    assert p.lineup == {"s": "BN", "k": "BN", "o": "PG"}
    assert p.warnings == ()


def test_kept_bench_best_one_only(tmp_path):
    # The user benched k and k2 for s and u; s is now Out, one place is free.
    rows = [
        make_row("s", ("PG", "Util", "BN"), slot="PG", status="O", tip="02:00", rank=5),
        make_row("u", ("Util", "BN"), slot="Util", tip="02:00", rank=1),
        make_row("k", ("PG", "Util", "BN"), slot="BN", tip="02:00", rank=20),
        make_row("k2", ("PG", "Util", "BN"), slot="BN", tip="02:00", rank=10),
    ]
    saved = {"k": "PG", "k2": "Util", "s": "BN", "u": "BN"}
    p = plan_h2h(
        make_page(rows, {"PG": 1, "Util": 1, "BN": 2}),
        NOW,
        store(tmp_path),
        TODAY,
        saved,
    )
    assert p.kept.benched == frozenset({"k", "k2"})
    assert p.lineup == {"s": "BN", "u": "Util", "k": "BN", "k2": "PG"}
    assert p.warnings == ("kept_override:k2",)


def test_note_benched_player_never_last_resort(tmp_path):
    notes = store(tmp_path)
    notes.add("bench", "k", None, "rest k", TODAY)
    p = plan_h2h(make_page(_scratch_rows(), {"PG": 1, "BN": 2}), NOW, notes, TODAY, None)
    assert p.lineup["k"] == "BN"
    assert p.warnings == ()


# --- keep the user's starters ---------------------------------------------------


def test_healthy_starter_kept_over_better_ranked_bench_player(tmp_path):
    rows = [
        make_row("S", UTIL, slot="Util", tip="02:00", rank=200),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=50),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, store(tmp_path))
    assert p.lineup == {"S": "Util", "B": "BN"}
    assert p.choice is None


def test_claude_priority_cannot_bench_a_starter(tmp_path):
    rows = [
        make_row("S", UTIL, slot="Util", tip="02:00", rank=200),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=50),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, store(tmp_path), priority=["B"])
    assert p.lineup == {"S": "Util", "B": "BN"}


def test_starter_without_game_replaced_by_best_bench_player(tmp_path):
    rows = [
        make_row("S", UTIL, slot="Util", tip=None, rank=5),
        make_row("B1", UTIL, slot="BN", tip="02:00", rank=80),
        make_row("B2", UTIL, slot="BN", tip="02:00", rank=40),
    ]
    p = plan(rows, {"Util": 1, "BN": 2}, store(tmp_path))
    assert p.lineup == {"S": "BN", "B1": "BN", "B2": "Util"}


def test_starter_moves_slot_to_let_a_bench_player_cover(tmp_path):
    rows = [
        make_row("A", ("PG", "SG", "BN"), slot="PG", tip="02:00", rank=90),
        make_row("out", ("SG", "BN"), slot="SG", status="O", tip="02:00", rank=1),
        make_row("C", ("PG", "BN"), slot="BN", tip="02:00", rank=50),
    ]
    p = plan(rows, {"PG": 1, "SG": 1, "BN": 1}, store(tmp_path))
    assert p.lineup == {"A": "SG", "out": "BN", "C": "PG"}


def test_overflow_candidates_are_bench_players_for_open_slots(tmp_path):
    rows = [
        make_row("S", UTIL, slot="Util", tip="02:00", rank=200),
        make_row("B1", UTIL, slot="BN", tip="02:00", rank=50),
        make_row("B2", UTIL, slot="BN", tip="02:00", rank=60),
    ]
    p = plan(rows, {"Util": 2, "BN": 2}, store(tmp_path))
    assert p.lineup == {"S": "Util", "B1": "Util", "B2": "BN"}
    assert p.choice == ChoicePoint("overflow", "L1", ("B1", "B2"), 1)


def test_agent_fill_gives_the_slot_back_to_the_starter(tmp_path):
    # The agent started F for R; R can play again, so R is the starter.
    rows = [
        make_row("R", UTIL, slot="BN", tip="02:00", rank=200),
        make_row("F", UTIL, slot="Util", tip="02:00", rank=50),
    ]
    p = plan_h2h(
        make_page(rows, {"Util": 1, "BN": 1}),
        NOW,
        store(tmp_path),
        TODAY,
        None,
        starters={"R"},
    )
    assert p.lineup == {"R": "Util", "F": "BN"}


def test_claude_bench_needs_a_note_for_a_starter(tmp_path):
    rows = [
        make_row("S", UTIL, slot="Util", tip="02:00", rank=200),
        make_row("B", UTIL, slot="BN", tip="02:00", rank=50),
    ]
    p = plan(rows, {"Util": 1, "BN": 1}, store(tmp_path), claude_bench=["S"])
    assert p.lineup == {"S": "Util", "B": "BN"}


def test_pregame_returning_starter_beats_the_agents_fill(tmp_path):
    # R was out at the day pass, the agent started F; R is upgraded before tip.
    rows = [
        make_row("R", UTIL, slot="BN", tip="02:00", rank=200),
        make_row("F", UTIL, slot="Util", tip="02:00", rank=50),
    ]
    p = plan_h2h(
        make_page(rows, {"Util": 1, "BN": 1}),
        NOW,
        store(tmp_path),
        TODAY,
        None,
        pregame=True,
        starters={"R"},
    )
    assert p.lineup == {"R": "Util", "F": "BN"}


def test_hand_start_beats_a_returning_starter(tmp_path):
    # The agent benched R (out) for F; the user then put G in for F by hand.
    rows = [
        make_row("R", UTIL, slot="BN", tip="02:00", rank=20),
        make_row("F", UTIL, slot="BN", tip="02:00", rank=50),
        make_row("G", UTIL, slot="Util", tip="02:00", rank=200),
    ]
    p = plan_h2h(
        make_page(rows, {"Util": 1, "BN": 2}),
        NOW,
        store(tmp_path),
        TODAY,
        {"R": "BN", "F": "Util", "G": "BN"},
        starters={"G", "R"},
    )
    assert p.lineup == {"R": "BN", "F": "BN", "G": "Util"}


def test_active_starter_beats_a_returning_starter(tmp_path):
    # A carried-forward date: the user's own pick G holds F's old slot.
    rows = [
        make_row("R", UTIL, slot="BN", tip="02:00", rank=20),
        make_row("G", UTIL, slot="Util", tip="02:00", rank=200),
    ]
    p = plan_h2h(
        make_page(rows, {"Util": 1, "BN": 1}),
        NOW,
        store(tmp_path),
        TODAY,
        None,
        starters={"G", "R"},
    )
    assert p.lineup == {"R": "BN", "G": "Util"}
