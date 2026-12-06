from datetime import date, timedelta

import pytest
from helpers import at, make_page, make_row

from lineups_agent.config import RotoConfig
from lineups_agent.engine.notes import NotesStore
from lineups_agent.engine.roto import (
    MissingRanks,
    is_top,
    plan_roto,
    rank_floor,
    season_fraction,
    slot_pace,
)
from lineups_agent.models import BENCH, IL_SLOTS, LeagueInfo

NOW = at("00:00")
TODAY = date(2026, 11, 26)
CFG = RotoConfig()  # top_n 100, preseason_weeks 3, pace_tolerance 0.03
UTIL = ("Util", "BN")
AHEAD = {"Util": (60, 82)}  # 0.73 > 0.5 + 0.03
ON_PACE = {"Util": (40, 82)}  # 0.49


def league(start_days_ago=60, end_days_ahead=60, week=None, start=..., end=..., teams=None):
    """Fraction 0.5 and week 9 by default; no rank floor unless ``teams``."""
    return LeagueInfo(
        league_id="L1",
        team_id="1",
        name="Roto",
        account="roto",
        scoring="roto",
        deadline="today",
        slot_counts={},
        season_start=TODAY - timedelta(days=start_days_ago) if start is ... else start,
        season_end=TODAY + timedelta(days=end_days_ahead) if end is ... else end,
        week=week,
        max_games_played=82,
        num_teams=teams,
    )


def store(tmp_path):
    return NotesStore(tmp_path / "notes.json")


def plan(tmp_path, rows, slots, gp, lg=None, notes=None, saved=None, **kw):
    return plan_roto(
        make_page(rows, slots),
        lg or league(),
        gp,
        NOW,
        TODAY,
        notes or store(tmp_path),
        saved,
        CFG,
        **kw,
    )


def starters(lineup):
    return {pid for pid, s in lineup.items() if s != BENCH and s not in IL_SLOTS}


# --- pure helpers -----------------------------------------------------------


def test_season_fraction_clamped():
    start, end = date(2026, 10, 1), date(2026, 10, 31)
    assert season_fraction(date(2026, 9, 1), start, end) == 0.0
    assert season_fraction(date(2026, 12, 1), start, end) == 1.0
    assert season_fraction(date(2026, 10, 16), start, end) == 0.5
    assert season_fraction(start, start, start) == 1.0  # degenerate season


def test_slot_pace_uses_tolerance():
    gp = {"Util": (60, 82), "C": (43, 82), "PG": (44, 82), "F": (0, 0)}
    # C 0.524 <= 0.53; PG 0.537 > 0.53; a zero limit leaves no games: ahead
    assert slot_pace(gp, 0.5, 0.03) == {"Util": True, "C": False, "PG": True, "F": True}


def test_is_top_rank_choice_and_missing_rank():
    row = make_row("a", UTIL, rank=150, rank_preseason=80)
    assert is_top(row, 100, use_preseason=True)
    assert not is_top(row, 100, use_preseason=False)
    assert not is_top(make_row("b", UTIL, rank=None, rank_preseason=5), 100, False)
    assert is_top(make_row("c", UTIL, rank=100), 100, False)
    assert not is_top(make_row("d", UTIL, rank=101), 100, False)


# --- brief tests --------------------------------------------------------------


def test_top100_always_starts_even_when_ahead(tmp_path):
    rows = [make_row("star", UTIL, tip="02:00", rank=50)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD)
    assert p.lineup == {"star": "Util"}
    assert p.warnings == ()


def test_non_top_bench_player_cannot_fill_slot_ahead(tmp_path):
    rows = [make_row("depth", UTIL, tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD)
    assert p.lineup == {"depth": "BN"}
    assert p.choice is None


def test_non_top_starter_keeps_slot_ahead_of_pace(tmp_path):
    rows = [make_row("depth", UTIL, slot="Util", tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD)
    assert p.lineup == {"depth": "Util"}


def test_on_pace_non_top_starts(tmp_path):
    rows = [make_row("depth", UTIL, tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE)
    assert p.lineup == {"depth": "Util"}


def test_preseason_rank_first_weeks(tmp_path):
    rows = [make_row("riser", UTIL, tip="02:00", rank=150, rank_preseason=80)]
    # week 2 from the dates
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, lg=league(start_days_ago=8))
    assert p.lineup == {"riser": "Util"}
    # week 4 from the dates: current rank, non-top
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, lg=league(start_days_ago=21))
    assert p.lineup == {"riser": "BN"}
    # an explicit league week wins over the dates
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, lg=league(week=2))
    assert p.lineup == {"riser": "Util"}


def test_roto_margin_choice_point(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("b", UTIL, tip="02:00", rank=130),
        make_row("c", UTIL, tip="02:00", rank=140),
        make_row("pg", ("PG", "BN"), tip="02:00", rank=110),
    ]
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 3}, AHEAD)
    assert starters(p.lineup) == {"pg"}
    assert p.choice is not None
    assert p.choice.kind == "roto_margin" and p.choice.league_id == "L1"
    assert p.choice.candidates == ("a", "b", "c")
    assert p.choice.slot_types == ("Util",)
    assert p.choice.open_slots == 1


def test_one_pace_blocked_candidate_is_no_choice(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("pg", ("PG", "BN"), tip="02:00", rank=110),
    ]
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 2}, AHEAD)
    assert starters(p.lineup) == {"pg"}
    assert p.choice is None


def test_candidates_blocked_by_top_players_not_by_pace_is_no_margin(tmp_path):
    # Util is full of top players: the bench players sit for want of room,
    # not because of pace. The H2H overflow rule has no real choice either.
    rows = [
        make_row("t1", UTIL, tip="02:00", rank=10),
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("b", UTIL, tip="02:00", rank=130),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, AHEAD)
    assert p.lineup == {"t1": "Util", "a": "BN", "b": "BN"}
    assert p.choice is None


def test_overflow_rule_when_on_pace(tmp_path):
    rows = [make_row(f"p{i}", UTIL, tip="02:00", rank=100 + i) for i in range(1, 4)]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 1}, ON_PACE)
    assert starters(p.lineup) == {"p1", "p2"}
    assert p.choice is not None and p.choice.kind == "overflow"
    assert p.choice.candidates == ("p1", "p2", "p3") and p.choice.open_slots == 2


def test_multi_position_non_top_plays_in_on_pace_slot(tmp_path):
    rows = [make_row("f", ("PF", "Util", "BN"), slot="Util", tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"PF": 1, "Util": 1, "BN": 1}, AHEAD)
    assert p.lineup == {"f": "PF"}


def test_top_players_first_in_preseason(tmp_path):
    # Week 2: "riser" is top by preseason rank though "vet" has the better
    # current rank; the one Util place goes to the top player.
    rows = [
        make_row("vet", UTIL, tip="02:00", rank=120, rank_preseason=200),
        make_row("riser", UTIL, tip="02:00", rank=150, rank_preseason=80),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE, lg=league(week=2))
    assert p.lineup == {"riser": "Util", "vet": "BN"}


# --- rulings ----------------------------------------------------------------


def test_missing_current_ranks_raise(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=None, rank_preseason=10),
        make_row("b", UTIL, tip="02:00", rank=None),
        make_row("hurt", ("IL", "BN"), slot="IL", rank=5),
    ]
    with pytest.raises(MissingRanks):
        plan(tmp_path, rows, {"Util": 1, "BN": 1, "IL": 1}, ON_PACE)
    assert issubclass(MissingRanks, ValueError)


def test_missing_current_ranks_fine_in_preseason(tmp_path):
    rows = [make_row("a", UTIL, tip="02:00", rank=None, rank_preseason=10)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, lg=league(week=1))
    assert p.lineup == {"a": "Util"}


def test_pace_unknown_without_season_dates(tmp_path):
    rows = [make_row("depth", UTIL, tip="02:00", rank=150)]
    for lg in (league(start=None), league(end=None)):
        p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, lg=lg)
        assert p.lineup == {"depth": "Util"}
        assert p.warnings == ("pace_unknown",)
        assert p.choice is None


def test_pace_unknown_without_games_played(tmp_path):
    rows = [make_row("depth", UTIL, tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, {})
    assert p.lineup == {"depth": "Util"}
    assert p.warnings == ("pace_unknown",)


def test_unknown_season_start_uses_current_rank(tmp_path):
    # Preseason top, current non-top: with no season start the current rank
    # applies, so Claude's bench list is honoured for him.
    rows = [
        make_row("riser", UTIL, tip="02:00", rank=150, rank_preseason=80),
        make_row("other", UTIL, tip="02:00", rank=160),
    ]
    p = plan(
        tmp_path,
        rows,
        {"Util": 1, "BN": 1},
        AHEAD,
        lg=league(start=None),
        claude_bench=["riser"],
    )
    assert p.lineup == {"riser": "BN", "other": "Util"}


def test_pace_key_not_in_page_ignored_and_slot_without_gp_on_pace(tmp_path):
    rows = [
        make_row("pg", ("PG", "BN"), tip="02:00", rank=150),
        make_row("u", UTIL, tip="02:00", rank=160),
    ]
    gp = {"Util": (60, 82), "C": (82, 82)}  # no PG entry; C not in the page
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 2}, gp)
    assert p.lineup == {"pg": "PG", "u": "BN"}
    assert p.warnings == ()


def test_forced_start_beats_pace(tmp_path):
    notes = store(tmp_path)
    n = notes.add("start", "depth", "L1", "start depth", TODAY)
    rows = [make_row("depth", UTIL, tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, notes=notes)
    assert p.lineup == {"depth": "Util"}
    assert p.notes_applied == (str(n.id),)


def test_bench_note_beats_top(tmp_path):
    notes = store(tmp_path)
    n = notes.add("bench", "star", None, "rest star", TODAY)
    rows = [
        make_row("star", UTIL, slot="Util", tip="02:00", rank=5),
        make_row("other", UTIL, tip="02:00", rank=50),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, notes=notes)
    assert p.lineup == {"star": "BN", "other": "Util"}
    assert p.notes_applied == (str(n.id),)


def test_claude_bench_only_for_non_top(tmp_path):
    rows = [
        make_row("star", UTIL, tip="02:00", rank=5),
        make_row("depth", UTIL, tip="02:00", rank=150),
        make_row("spare", UTIL, tip="02:00", rank=160),
    ]
    p = plan(
        tmp_path,
        rows,
        {"Util": 2, "BN": 1},
        ON_PACE,
        claude_bench=["star", "depth", "nobody"],
    )
    assert p.lineup == {"star": "Util", "depth": "BN", "spare": "Util"}


def test_kept_manual_start_beats_pace(tmp_path):
    rows = [make_row("depth", UTIL, slot="Util", tip="02:00", rank=150)]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, saved={"depth": "BN"})
    assert p.lineup == {"depth": "Util"}
    assert p.kept.started == frozenset({"depth"})


def test_pace_relaxed_when_bench_cannot_hold_everyone(tmp_path):
    # Three non-top Util-only agent fills, BN holds one: someone must stay in Util.
    rows = [
        make_row(f"p{i}", UTIL, slot="Util" if i < 3 else "BN", tip="02:00", rank=100 + i)
        for i in range(1, 4)
    ]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 1}, AHEAD, starters=set())
    assert sum(1 for s in p.lineup.values() if s == BENCH) == 1
    assert "pace_relaxed" in p.warnings


def test_pregame_top_comes_in_for_scratch(tmp_path):
    rows = [
        make_row("out", UTIL, slot="Util", status="O", tip="02:00", rank=20),
        make_row("depth", UTIL, tip="03:00", rank=120),
        make_row("star", UTIL, tip="03:00", rank=60),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, AHEAD, pregame=True)
    assert p.lineup == {"out": "BN", "depth": "BN", "star": "Util"}
    assert p.choice is None


def test_pregame_pace_applies_to_whoever_comes_in(tmp_path):
    rows = [
        make_row("out", UTIL, slot="Util", status="O", tip="02:00", rank=20),
        make_row("d1", UTIL, tip="03:00", rank=120),
        make_row("d2", UTIL, tip="03:00", rank=130),
        make_row("kept", ("PF", "Util", "BN"), slot="Util", tip="03:00", rank=140),
        make_row("pf", ("PF", "BN"), tip="03:00", rank=150),
    ]
    p = plan(tmp_path, rows, {"PF": 1, "Util": 2, "BN": 3}, AHEAD, pregame=True)
    # The healthy non-top starter keeps his Util place; no non-top player
    # replaces "out" in Util (he keeps his place, as nobody may take it);
    # "pf" takes the empty PF place.
    assert p.lineup == {
        "out": "Util",
        "d1": "BN",
        "d2": "BN",
        "kept": "Util",
        "pf": "PF",
    }
    assert p.choice is None


def test_claude_bench_for_top_player_with_guidance_note(tmp_path):
    notes = store(tmp_path)
    n = notes.add("guidance", "star", "L1", "star on a minutes limit", TODAY)
    rows = [
        make_row("star", UTIL, slot="Util", tip="02:00", rank=5),
        make_row("spare", UTIL, tip="02:00", rank=160),
    ]
    p = plan(
        tmp_path,
        rows,
        {"Util": 1, "BN": 1},
        ON_PACE,
        notes=notes,
        claude_bench=["star"],
    )
    assert p.lineup == {"star": "BN", "spare": "Util"}
    assert p.notes_applied == (str(n.id),)


# --- review fixes (fix-9-1) -------------------------------------------------


def test_bench_note_kept_by_relaxing_pace_when_bn_full(tmp_path):
    notes = store(tmp_path)
    n = notes.add("bench", "star", None, "rest star", TODAY)
    rows = [make_row("star", UTIL, slot="Util", tip="02:00", rank=5)] + [
        make_row(x, UTIL, slot="Util" if x == "a" else "BN", tip="02:00", rank=r)
        for x, r in (("a", 120), ("b", 130), ("c", 140))
    ]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 2}, AHEAD, notes=notes)
    assert p.lineup == {"star": "BN", "a": "Util", "b": "Util", "c": "BN"}
    assert p.notes_applied == (str(n.id),)
    assert "pace_relaxed" in p.warnings


def margin_rows():
    return [
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("b", UTIL, tip="02:00", rank=130),
        make_row("c", UTIL, tip="02:00", rank=140),
        make_row("pg", ("PG", "BN"), tip="02:00", rank=110),
    ]


def test_claude_answer_to_roto_margin_starts_its_pick(tmp_path):
    slots = {"PG": 1, "Util": 1, "BN": 3}
    p = plan(tmp_path, margin_rows(), slots, AHEAD, priority=["b"])
    assert p.lineup == {"a": "BN", "b": "Util", "c": "BN", "pg": "PG"}
    # a benched pick is skipped; only open_slots (1) picks are lifted
    p = plan(
        tmp_path,
        margin_rows(),
        slots,
        AHEAD,
        priority=["a", "c", "b"],
        claude_bench=["a"],
    )
    assert p.lineup == {"a": "BN", "b": "BN", "c": "Util", "pg": "PG"}
    # no answer: the pace fallback
    p = plan(tmp_path, margin_rows(), slots, AHEAD)
    assert starters(p.lineup) == {"pg"}


def test_priority_without_roto_margin_keeps_pace(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("pg", ("PG", "BN"), tip="02:00", rank=110),
    ]
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 2}, AHEAD, priority=["a"])
    assert p.lineup == {"a": "BN", "pg": "PG"}


def test_roto_margin_open_slots_excludes_taken_places(tmp_path):
    rows = [make_row("t1", UTIL, slot="Util", tip="02:00", rank=10)] + [
        make_row(x, UTIL, tip="02:00", rank=r) for x, r in (("a", 120), ("b", 130), ("c", 140))
    ]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 3}, AHEAD)
    assert p.choice is not None and p.choice.kind == "roto_margin"
    assert p.choice.candidates == ("a", "b", "c")
    assert p.choice.open_slots == 1


def test_preseason_without_preseason_ranks_uses_current_rank(tmp_path):
    rows = [
        make_row("star", UTIL, tip="02:00", rank=50, rank_preseason=None),
        make_row("hurt", ("IL", "BN"), slot="IL", rank=5, rank_preseason=3),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1, "IL": 1}, AHEAD, lg=league(week=1))
    assert p.lineup == {"star": "Util", "hurt": "IL"}


def test_preseason_without_any_ranks_raises(tmp_path):
    rows = [make_row("a", UTIL, tip="02:00", rank=None, rank_preseason=None)]
    with pytest.raises(MissingRanks):
        plan(tmp_path, rows, {"Util": 1, "BN": 1}, AHEAD, lg=league(week=1))


def test_overflow_candidates_exclude_pace_blocked(tmp_path):
    rows = [
        make_row("pg1", ("PG", "BN"), tip="02:00", rank=110),
        make_row("pg2", ("PG", "BN"), tip="02:00", rank=120),
        make_row("u", UTIL, tip="02:00", rank=130),
    ]
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 2}, AHEAD)
    assert p.lineup == {"pg1": "PG", "pg2": "BN", "u": "BN"}
    assert p.choice is not None and p.choice.kind == "overflow"
    assert p.choice.candidates == ("pg1", "pg2")


# --- fix-13-1 item 4: a hand-benched player as the last resort ----------------


def _scratch(rank):
    # The user swapped k (agent's starter) to BN for s; s is now Out.
    return [
        make_row("s", UTIL, slot="Util", status="O", tip="02:00", rank=5),
        make_row("k", UTIL, slot="BN", tip="02:00", rank=rank),
    ]


SCRATCH_SAVED = {"s": "BN", "k": "Util"}


@pytest.mark.parametrize("rank, gp", [(50, AHEAD), (150, ON_PACE)])
def test_kept_bench_last_resort(tmp_path, rank, gp):
    p = plan(tmp_path, _scratch(rank), {"Util": 1, "BN": 2}, gp, saved=SCRATCH_SAVED)
    assert p.kept.benched == frozenset({"k"})
    assert p.lineup == {"s": "BN", "k": "Util"}
    assert "kept_override:k" in p.warnings


def test_kept_bench_last_resort_still_obeys_pace(tmp_path):
    p = plan(tmp_path, _scratch(150), {"Util": 1, "BN": 2}, AHEAD, saved=SCRATCH_SAVED)
    assert p.lineup["k"] == "BN"
    assert not any(w.startswith("kept_override") for w in p.warnings)


def test_kept_bench_is_not_a_margin_candidate(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("b", UTIL, tip="02:00", rank=130),
        make_row("k", UTIL, tip="02:00", rank=140),
        make_row("pg", ("PG", "BN"), slot="PG", tip="02:00", rank=110),
    ]
    saved = {"a": "BN", "b": "BN", "k": "Util", "pg": "PG"}
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 3}, AHEAD, saved=saved)
    assert p.kept.benched == frozenset({"k"})
    assert p.choice is not None and p.choice.kind == "roto_margin"
    assert "k" not in p.choice.candidates


# --- form rank: season and last-14-days per-game rank ------------------------


def test_form_rank_orders_non_top_players(tmp_path):
    rows = [
        make_row("vet", UTIL, tip="02:00", rank=140, rank_l14=250),
        make_row("hot", UTIL, tip="02:00", rank=160, rank_l14=90),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE)
    assert p.lineup == {"vet": "BN", "hot": "Util"}  # 195 vs 125
    assert p.choice is not None and p.choice.candidates[0] == "hot"


def test_form_rank_never_benches_top_player(tmp_path):
    rows = [
        make_row("star", UTIL, slot="Util", tip="02:00", rank=60, rank_l14=400),
        make_row("hot", UTIL, tip="02:00", rank=120, rank_l14=1),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE)
    assert p.lineup == {"star": "Util", "hot": "BN"}


def test_form_rank_without_last_14_is_season_rank(tmp_path):
    rows = [
        make_row("p1", UTIL, tip="02:00", rank=110),
        make_row("p2", UTIL, tip="02:00", rank=130, rank_l14=100),  # 115
        make_row("p3", UTIL, tip="02:00", rank=120, rank_l14=200),  # 160
    ]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 1}, ON_PACE)
    assert starters(p.lineup) == {"p1", "p2"}


def test_preseason_weeks_ignore_last_14(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=300, rank_preseason=110, rank_l14=300),
        make_row("b", UTIL, tip="02:00", rank=101, rank_preseason=150, rank_l14=101),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE, lg=league(week=2))
    assert p.lineup == {"a": "Util", "b": "BN"}


def test_pace_relax_lifts_best_form_first(tmp_path):
    # Three non-top Util-only agent fills, BN holds two: pace must relax for one,
    # and it is the best in form, not the best by season rank.
    rows = [
        make_row("p1", UTIL, slot="Util", tip="02:00", rank=101, rank_l14=300),
        make_row("p2", UTIL, slot="Util", tip="02:00", rank=102, rank_l14=250),
        make_row("p3", UTIL, tip="02:00", rank=103, rank_l14=103),
    ]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 2}, AHEAD, starters=set())
    assert starters(p.lineup) == {"p3"}
    assert "pace_relaxed" in p.warnings


def test_floor_uses_form_rank(tmp_path):
    rows = [
        make_row("fading", UTIL, tip="02:00", rank=140, rank_l14=300),  # 220
        make_row("rising", UTIL, tip="02:00", rank=190, rank_l14=100),  # 145
    ]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG)
    assert p.lineup == {"fading": "BN", "rising": "Util"}
    assert "floor_sat:fading:150" in p.warnings


# --- rank floor -------------------------------------------------------------

# Two active slots: 0.75 * 100 teams * 2 = floor 150.
FLOOR_SLOTS = {"Util": 2, "BN": 2}
BIG = league(teams=100)
STD_ACTIVE = {"PG": 1, "SG": 1, "G": 1, "SF": 1, "PF": 1, "F": 1, "C": 1, "Util": 3}


@pytest.mark.parametrize(
    ("teams", "floor"),
    [(20, 150), (18, 135), (16, 120), (15, 113), (12, 100), (10, 100), (None, None)],
)
def test_rank_floor_scales_with_league_size(teams, floor):
    slots = {**STD_ACTIVE, "BN": 3, "IL": 1}
    assert rank_floor(teams, slots, CFG) == floor


def test_below_floor_bench_player_never_fills_open_slot(tmp_path):
    rows = [
        make_row("good", UTIL, tip="02:00", rank=140),
        make_row("trash", UTIL, tip="02:00", rank=193),
    ]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG)
    assert p.lineup == {"good": "Util", "trash": "BN"}
    assert "floor_sat:trash:150" in p.warnings


def test_open_slot_filled_by_player_above_floor(tmp_path):
    rows = [
        make_row("out", UTIL, slot="Util", status="O", tip="02:00", rank=60),
        make_row("trash", UTIL, tip="02:00", rank=231),
        make_row("ok", UTIL, tip="02:00", rank=149),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, ON_PACE, lg=league(teams=200))
    assert p.lineup == {"out": "BN", "ok": "Util", "trash": "BN"}


def test_no_rank_is_below_floor_preseason_rank_fills_in(tmp_path):
    rows = [
        make_row("unknown", UTIL, tip="02:00"),
        make_row("back", UTIL, tip="02:00", rank=None, rank_preseason=20),
        make_row("idle", UTIL, rank=50),  # no game
    ]
    p = plan(tmp_path, rows, {"Util": 2, "BN": 3}, ON_PACE, lg=BIG)
    assert p.lineup["unknown"] == "BN" and p.lineup["back"] == "Util"


def test_below_floor_hand_start_keeps_his_slot(tmp_path):
    # The agent saved him on BN, the user started him on Yahoo: on purpose.
    rows = [make_row("mine", UTIL, slot="Util", tip="02:00", rank=266)]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG, saved={"mine": BENCH})
    assert p.lineup == {"mine": "Util"}
    assert not any(w.startswith("floor_sat") for w in p.warnings)


@pytest.mark.parametrize("saved", [None, {"old": "Util"}])
def test_below_floor_agent_fill_goes_back_to_bench(tmp_path, saved):
    # The agent's own fill, not the user's starter: the floor applies.
    rows = [make_row("old", UTIL, slot="Util", tip="02:00", rank=266)]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG, saved=saved, starters=set())
    assert p.lineup == {"old": "BN"}
    assert "floor_sat:old:150" in p.warnings


def test_bench_player_above_floor_replaces_below_floor_agent_fill(tmp_path):
    rows = [
        make_row("trash", UTIL, slot="Util", tip="02:00", rank=266),
        make_row("good", UTIL, tip="02:00", rank=149),
    ]
    p = plan(
        tmp_path,
        rows,
        {"Util": 1, "BN": 2},
        ON_PACE,
        lg=league(teams=200),
        starters=set(),
    )
    assert p.lineup == {"trash": "BN", "good": "Util"}


def test_below_floor_starter_keeps_his_slot(tmp_path):
    # A starter with a game is never benched, however low his rank.
    rows = [
        make_row("keegan", UTIL, slot="Util", tip="02:00", rank=221, rank_l14=230),
        make_row("good", UTIL, tip="02:00", rank=149),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, ON_PACE, lg=league(teams=200))
    assert p.lineup == {"keegan": "Util", "good": "BN"}
    assert not any(w.startswith("floor_sat") for w in p.warnings)


def test_below_floor_starter_cannot_move_to_another_slot(tmp_path):
    rows = [
        make_row("out", ("PG", "BN"), slot="PG", status="O", tip="02:00", rank=60),
        make_row("trash", ("PG", "Util", "BN"), slot="Util", tip="02:00", rank=266),
    ]
    saved = {"out": "PG", "trash": BENCH}  # trash: a hand start
    p = plan(tmp_path, rows, {"PG": 1, "Util": 1, "BN": 2}, ON_PACE, lg=BIG, saved=saved)
    assert p.lineup["trash"] == "Util"  # not moved over to cover PG


def test_start_note_overrides_floor(tmp_path):
    notes = store(tmp_path)
    n = notes.add("start", "trash", "L1", "play him", TODAY)
    rows = [make_row("trash", UTIL, tip="02:00", rank=266)]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG, notes=notes)
    assert p.lineup == {"trash": "Util"}
    assert p.notes_applied == (str(n.id),)
    assert not any(w.startswith("floor_sat") for w in p.warnings)


def test_claude_priority_cannot_start_below_floor(tmp_path):
    rows = [make_row("trash", UTIL, tip="02:00", rank=266)]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG, priority=["trash"])
    assert p.lineup == {"trash": "BN"}


def test_below_floor_not_roto_margin_or_overflow_candidates(tmp_path):
    rows = [
        make_row("a", UTIL, tip="02:00", rank=120),
        make_row("b", UTIL, tip="02:00", rank=130),
        make_row("t1", UTIL, tip="02:00", rank=200),
        make_row("t2", UTIL, tip="02:00", rank=300),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 4}, AHEAD, lg=league(teams=200))
    assert p.choice is not None and p.choice.kind == "roto_margin"
    assert p.choice.candidates == ("a", "b")
    p = plan(tmp_path, rows, {"Util": 1, "BN": 4}, ON_PACE, lg=league(teams=200))
    assert p.choice is not None and p.choice.kind == "overflow"
    assert set(p.choice.candidates) == {"a", "b"}


def test_floor_sat_reports_slot_behind_pace(tmp_path):
    rows = [make_row("trash", UTIL, tip="02:00", rank=266)]
    behind = {"Util": (30, 82)}  # 0.37 < 0.5 - 0.05; 41 expected
    p = plan(tmp_path, rows, FLOOR_SLOTS, behind, lg=BIG)
    assert p.lineup == {"trash": "BN"}
    assert p.warnings == ("floor_sat:trash:150", "pace_behind:Util:30:41:82")
    # Close to pace: only the sit is reported.
    p = plan(tmp_path, rows, FLOOR_SLOTS, {"Util": (39, 82)}, lg=BIG)
    assert p.warnings == ("floor_sat:trash:150",)


def test_floor_sat_not_reported_without_open_slot(tmp_path):
    rows = [
        make_row("a", UTIL, slot="Util", tip="02:00", rank=10),
        make_row("b", UTIL, slot="Util", tip="02:00", rank=20),
        make_row("trash", UTIL, tip="02:00", rank=266),
    ]
    p = plan(tmp_path, rows, FLOOR_SLOTS, {"Util": (10, 82)}, lg=BIG)
    assert p.lineup == {"a": "Util", "b": "Util", "trash": "BN"}
    assert p.warnings == ()


# --- a player the agent added today (#133) ------------------------------------------


def test_agent_added_player_below_floor_fills_an_open_slot(tmp_path):
    # A streamer ranked far below the floor (150), on BN with a game, one Util open.
    rows = [
        make_row("star", UTIL, slot="Util", tip="02:00", rank=40),
        make_row("streamer", UTIL, tip="02:00", rank=266),
    ]
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG, added={"streamer"})
    assert p.lineup == {"star": "Util", "streamer": "Util"}
    assert not any(w.startswith("floor_sat") for w in p.warnings)
    # Not added today: the floor sits him.
    p = plan(tmp_path, rows, FLOOR_SLOTS, ON_PACE, lg=BIG)
    assert p.lineup["streamer"] == "BN"
    assert "floor_sat:streamer:150" in p.warnings


def test_agent_added_player_takes_a_slot_held_by_a_player_who_cannot_play(tmp_path):
    rows = [
        make_row("out", UTIL, slot="Util", status="O", tip="02:00", rank=60),
        make_row("streamer", UTIL, tip="02:00", rank=266),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, ON_PACE, lg=BIG, added={"streamer"})
    assert p.lineup == {"out": "BN", "streamer": "Util"}


def test_agent_added_player_never_takes_a_slot_ahead_of_pace(tmp_path):
    rows = [make_row("streamer", UTIL, tip="02:00", rank=266)]
    p = plan(tmp_path, rows, FLOOR_SLOTS, AHEAD, lg=BIG, added={"streamer"})
    assert p.lineup == {"streamer": "BN"}
    # Pace forbids Util only: an open PG on pace takes him.
    rows = [make_row("streamer", ("PG", "Util", "BN"), tip="02:00", rank=266)]
    slots = {"PG": 1, "Util": 1, "BN": 2}
    gp = {"PG": (40, 82), "Util": (60, 82)}
    p = plan(tmp_path, rows, slots, gp, lg=BIG, added={"streamer"})
    assert p.lineup == {"streamer": "PG"}


def test_agent_added_player_never_benches_a_starter_who_plays(tmp_path):
    # The user's starter, below the floor himself, holds the one Util and plays.
    rows = [
        make_row("keegan", UTIL, slot="Util", tip="02:00", rank=221),
        make_row("streamer", UTIL, tip="02:00", rank=266),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, ON_PACE, lg=BIG, added={"streamer"})
    assert p.lineup == {"keegan": "Util", "streamer": "BN"}


def test_agent_added_player_goes_by_form_among_bench_players(tmp_path):
    # Exempt from the floor only: a better-ranked bench player still fills first.
    rows = [
        make_row("good", UTIL, tip="02:00", rank=140),
        make_row("streamer", UTIL, tip="02:00", rank=266),
    ]
    lg = league(teams=200)  # one active slot: floor 150
    p = plan(tmp_path, rows, {"Util": 1, "BN": 2}, ON_PACE, lg=lg, added={"streamer"})
    assert p.lineup == {"good": "Util", "streamer": "BN"}


def test_floor_relaxed_best_ranked_first_when_bench_is_full(tmp_path):
    rows = [
        make_row("a", UTIL, slot="Util", tip="02:00", rank=266),
        make_row("b", UTIL, slot="Util", tip="02:00", rank=300),
        make_row("c", UTIL, tip="02:00", rank=280),
    ]
    saved = {"a": "Util", "b": "Util", "c": BENCH}  # the agent's own starts
    p = plan(
        tmp_path,
        rows,
        {"Util": 2, "BN": 1},
        ON_PACE,
        lg=BIG,
        saved=saved,
        starters=set(),
    )
    assert p.lineup == {"a": "Util", "c": "Util", "b": "BN"}
    assert p.warnings == ("floor_relaxed",)  # pace was never lifted


# --- keep the user's starters ---------------------------------------------------


def test_top_bench_player_does_not_displace_a_starter(tmp_path):
    rows = [
        make_row("depth", UTIL, slot="Util", tip="02:00", rank=150),
        make_row("star", UTIL, tip="02:00", rank=5),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE)
    assert p.lineup == {"depth": "Util", "star": "BN"}
    assert p.choice is None


def test_claude_bench_needs_a_note_for_a_starter(tmp_path):
    rows = [
        make_row("depth", UTIL, slot="Util", tip="02:00", rank=150),
        make_row("spare", UTIL, tip="02:00", rank=160),
    ]
    p = plan(tmp_path, rows, {"Util": 1, "BN": 1}, ON_PACE, claude_bench=["depth"])
    assert p.lineup == {"depth": "Util", "spare": "BN"}


FA_SLOTS = {"F": 1, "Util": 1, "BN": 2}
F_AHEAD = {"F": (60, 82), "Util": (40, 82)}
FU = ("F", "Util", "BN")


def test_starter_does_not_move_into_slot_ahead_to_make_room(tmp_path):
    rows = [
        make_row("p", FU, slot="Util", tip="02:00", rank=150),
        make_row("x", FU, tip="02:00", rank=160),
    ]
    p = plan(tmp_path, rows, FA_SLOTS, F_AHEAD)
    assert p.lineup == {"p": "Util", "x": "BN"}


def test_returning_starter_takes_slot_ahead_when_nothing_else_fits(tmp_path):
    # The agent benched r (no game) and started f; r can play again.
    rows = [
        make_row("r", ("F", "BN"), tip="02:00", rank=150),
        make_row("f", ("F", "BN"), slot="F", tip="02:00", rank=120),
    ]
    p = plan(tmp_path, rows, FA_SLOTS, F_AHEAD, starters={"r"})
    assert p.lineup == {"r": "F", "f": "BN"}
