"""Why each planned move happens: one reason kind per test, on synthetic rows."""

from dataclasses import replace
from datetime import date

from helpers import DAY, at, make_page, make_row

from lineups_agent.adviser.claude import AdviceAnswer
from lineups_agent.engine.explain import CLAUDE, FIT, Context, detail_rows, reasons
from lineups_agent.engine.notes import Note
from lineups_agent.engine.validate import diff
from lineups_agent.models import ChoicePoint, Game, KeptChoices, Move, Plan

NOW = at("12:00")  # 2026-11-26, a Thursday
NOTHING = KeptChoices(frozenset(), frozenset())
COUNTS = {"PG": 1, "Util": 1, "BN": 3, "IL": 1}
ALL = ("PG", "Util", "BN")


def why(rows, after, *, counts=COUNTS, answer=None, choice=None, warnings=(), **ctx):
    """The reasons for moving ``rows`` to ``after`` (id -> slot; the rest stay)."""
    page = make_page(rows, counts)
    lineup = {r.yahoo_id: after.get(r.yahoo_id, r.slot) for r in rows}
    plan = Plan(
        "L1",
        lineup,
        choice,
        NOTHING,
        ctx.pop("applied", ()),
        warnings=tuple(warnings),
    )
    return reasons(page, plan, diff(page, lineup), answer, Context(now=NOW, **ctx))


def note(id: int, kind: str, player: str | None, text: str) -> Note:
    return Note(id, kind, player, None, text, date(*DAY), date(*DAY))  # type: ignore[arg-type]


def answer(start=(), bench=()) -> AdviceAnswer:
    return AdviceAnswer("L1", tuple(start), tuple(bench), "fit")


def choice(*candidates: str, open_slots: int = 1) -> ChoicePoint:
    return ChoicePoint("overflow", "L1", candidates, open_slots)


# --- to BN ---------------------------------------------------------------------


def test_out_player_benched_for_his_status():
    rows = [make_row("a", ALL, slot="PG", status="INJ", tip="20:00")]
    assert why(rows, {"a": "BN"}) == {"a": "out: INJ"}


def test_player_without_a_game_benched_for_the_day():
    rows = [make_row("a", ALL, slot="PG")]
    assert why(rows, {"a": "BN"}) == {"a": "no game on Thu"}


def test_player_whose_game_started_benched():
    rows = [make_row("a", ALL, slot="PG", tip="11:00")]
    assert why(rows, {"a": "BN"}) == {"a": "his game has started"}


def test_applied_bench_note_benches_him():
    rows = [make_row("a", ALL, slot="PG", tip="20:00")]
    notes = [
        note(4, "bench", "a", "never applied"),
        note(1, "start", "a", "play him"),  # another kind, same player
        note(2, "guidance", None, "go big"),  # names nobody
        note(3, "bench", "a", "rest tonight"),
    ]
    got = why(rows, {"a": "BN"}, notes=notes, applied=("1", "2", "3"))
    assert got == {"a": "your bench note: rest tonight"}


def test_claude_bench_benches_him():
    rows = [make_row("a", ALL, slot="PG", tip="20:00")]
    got = why(rows, {"a": "BN"}, answer=answer(bench=["a"]), by_claude={"a"})
    assert got == {"a": f"{CLAUDE}benched him"}


def test_a_bench_claude_asked_for_that_the_rules_made_anyway_is_the_rules():
    """The plan without the answer benched him too (H2H ignores Claude's bench without a
    note; roto pace can bench the same player): the rule is the reason, not Claude."""
    rows = [make_row("a", ALL, slot="Util", tip="20:00")]
    assert why(rows, {"a": "BN"}, answer=answer(bench=["a"])) == {"a": FIT}
    got = why(rows, {"a": "BN"}, answer=answer(bench=["a"]), ahead={"Util"})
    assert got == {"a": "Util is ahead of games-played pace"}


def test_claude_comes_before_the_rules_when_his_answer_moved_the_player():
    rows = [make_row("a", ALL, slot="Util", tip="20:00")]
    got = why(rows, {"a": "BN"}, answer=answer(bench=["a"]), ahead={"Util"}, by_claude={"a"})
    assert got == {"a": f"{CLAUDE}benched him"}


def test_roto_floor_sends_his_fill_back_to_bn():
    rows = [
        make_row("a", ALL, slot="PG", tip="20:00", rank=158),
        make_row("b", ALL, slot="Util", tip="20:00"),
    ]
    got = why(
        rows,
        {"a": "BN", "b": "BN"},
        warnings=["pace_unknown", "floor_sat:a:150", "floor_sat:b:150"],
    )
    assert got == {
        "a": "below the top-150 rank floor (rank 158)",
        "b": "below the top-150 rank floor (no rank)",
    }


def test_starter_who_plays_benched_by_no_rule_says_so():
    rows = [make_row("a", ALL, slot="PG", tip="20:00")]
    assert why(rows, {"a": "BN"}, starters={"a"}) == {"a": FIT}


def test_fill_leaving_a_slot_ahead_of_pace():
    rows = [make_row("a", ALL, slot="Util", tip="20:00")]
    assert why(rows, {"a": "BN"}, ahead={"Util"}) == {"a": "Util is ahead of games-played pace"}


def test_fill_gives_way_to_the_users_starter():
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=10),
        make_row("r", ALL, tip="20:00", rank=90),
    ]
    assert why(rows, {"f": "BN", "r": "PG"}, starters={"r"}, ahead={"PG"}) == {
        "f": "your starter r plays again",
        "r": "your starter, back in; plays vs SAC 20:00 (rank 90)",
    }


def test_fill_gives_way_to_claudes_pick():
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=10),
        make_row("c", ALL, tip="20:00", rank=90),
    ]
    got = why(
        rows,
        {"f": "BN", "c": "PG"},
        answer=answer(start=["c"]),
        choice=choice("c", "f"),
        by_claude={"f", "c"},
    )
    assert got == {
        "f": f"{CLAUDE}picked c over him",
        "c": f"{CLAUDE}picked him among 2 for 1 open slot(s); plays vs SAC 20:00 (rank 90)",
    }


def test_claudes_bench_names_only_the_players_his_answer_put_in():
    """f was benched by Claude's answer; c starts because of it, r would start anyway
    (the plan without the answer starts him too): only c is Claude's pick."""
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=10),
        make_row("o", ALL, slot="Util", status="O", tip="20:00"),
        make_row("c", ALL, tip="20:00", rank=90),
        make_row("r", ALL, tip="20:00", rank=20),
    ]
    got = why(
        rows,
        {"f": "BN", "o": "BN", "c": "PG", "r": "Util"},
        answer=answer(start=["c"], bench=["f"]),
        by_claude={"f", "c"},
    )
    assert got["f"] == f"{CLAUDE}picked c over him"


def test_fill_gives_way_to_a_better_ranked_player():
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=90),
        make_row("c", ALL, tip="20:00", rank=10),
    ]
    got = why(rows, {"f": "BN", "c": "PG"}, counts={"PG": 1, "BN": 3}, answer=answer(start=["c"]))
    assert got == {
        "f": "ranked behind c, who start",
        "c": f"plays vs SAC 20:00 (rank 10); {FIT}",
    }


def test_fill_benched_for_a_worse_ranked_player_says_no_rule():
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=10),
        make_row("c", ALL, tip="20:00", rank=90),
    ]
    got = why(rows, {"f": "BN", "c": "PG"}, answer=answer(start=["c"]), choice=choice("x"))
    assert got["f"] == FIT


def test_choice_point_without_an_answer_is_no_claude_pick():
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=10),
        make_row("c", ALL, tip="20:00", rank=90),
    ]
    got = why(rows, {"f": "BN", "c": "PG"}, choice=choice("c", "f"))
    assert got["f"] == FIT


def test_a_shuffle_is_not_a_player_coming_in():
    rows = [
        make_row("f", ALL, slot="Util", tip="20:00", rank=50),
        make_row("a", ALL, slot="PG", tip="20:00", rank=90),
        make_row("c", ("PG", "BN"), tip="20:00", rank=10),
    ]
    got = why(rows, {"f": "BN", "a": "Util", "c": "PG"}, counts={"PG": 1, "Util": 1, "BN": 3})
    assert got["f"] == "ranked behind c, who start"


def test_starter_benched_for_a_better_ranked_player_says_no_rule():
    rows = [
        make_row("r", ALL, slot="PG", tip="20:00", rank=90),
        make_row("c", ALL, tip="20:00", rank=10),
    ]
    got = why(rows, {"r": "BN", "c": "PG"}, starters={"r"})
    assert got["r"] == FIT


def test_fill_benched_with_nobody_coming_in_says_no_rule():
    rows = [make_row("f", ALL, slot="PG", tip="20:00")]
    assert why(rows, {"f": "BN"}) == {"f": FIT}


# --- into an active slot ---------------------------------------------------------


def test_sub_fills_in_for_players_who_cannot_play():
    rows = [
        make_row("o", ALL, slot="PG", status="O", tip="20:00"),
        make_row("n", ALL, slot="Util"),
        replace(make_row("s", ALL, tip="20:00", rank=30), game=Game(at("20:00"), "@SAC")),
        make_row("t", ALL, tip="21:00", rank_preseason=50),
    ]
    got = why(rows, {"o": "BN", "n": "BN", "s": "PG", "t": "Util"})
    fills = "fills one of 2 places freed by players who can't play"
    assert got["s"] == f"plays at SAC 20:00 (rank 30); {fills}"
    assert got["t"] == f"plays vs SAC 21:00 (rank 50); {fills}"


def test_sub_names_the_one_player_he_fills_in_for():
    rows = [
        make_row("o", ALL, slot="PG", status="O", tip="20:00"),
        make_row("s", ALL, tip="20:00", rank=30),
    ]
    got = why(rows, {"o": "BN", "s": "PG"})
    assert got["s"] == "plays vs SAC 20:00 (rank 30); fills in for o (out: O)"


def test_player_starts_in_an_empty_slot():
    rows = [make_row("s", ALL, tip="20:00")]
    assert why(rows, {"s": "PG"}) == {"s": "plays vs SAC 20:00; an active slot was empty"}


def test_idle_player_parked_when_the_bench_is_full():
    rows = [make_row("n", ALL)]
    assert why(rows, {"n": "Util"}) == {
        "n": "no game on Thu; parked in an empty Util: the bench is full"
    }


def test_hand_benched_player_started_when_nobody_else_can():
    rows = [make_row("h", ALL, tip="20:00", rank=5)]
    got = why(rows, {"h": "PG"}, warnings=["kept_override:h"])
    assert got == {"h": "you benched him, but nobody else can fill PG; plays vs SAC 20:00 (rank 5)"}


def test_applied_start_note_starts_him():
    rows = [make_row("a", ALL, tip="20:00")]
    got = why(rows, {"a": "PG"}, notes=[note(7, "start", "a", "play him")], applied=("7",))
    assert got == {"a": "your start note: play him; plays vs SAC 20:00"}


def test_a_player_claude_moved_outside_the_choice_point_is_still_his_pick():
    rows = [make_row("a", ALL, tip="20:00")]
    got = why(rows, {"a": "PG"}, answer=answer(start=["a"]), by_claude={"a"})
    assert got == {"a": f"{CLAUDE}picked him; plays vs SAC 20:00"}


def test_ranked_behind_never_names_a_player_parked_in_an_empty_slot():
    rows = [
        make_row("f", ALL, slot="PG", tip="20:00", rank=90),
        make_row("x", ALL, status="O", tip="20:00", rank=5),
    ]
    got = why(rows, {"f": "BN", "x": "Util"})
    assert got["f"] == FIT


def test_candidate_claude_did_not_rank_is_no_claude_pick():
    rows = [make_row("a", ALL, tip="20:00")]
    got = why(rows, {"a": "PG"}, answer=answer(start=["z"]), choice=choice("a"))
    assert not got["a"].startswith(CLAUDE)


# --- between active slots --------------------------------------------------------


def test_uncertain_starter_moves_where_a_later_bench_player_covers_him():
    rows = [make_row("q", ALL, slot="PG", status="GTD", tip="19:00")]
    assert why(rows, {"q": "Util"}) == {
        "q": "GTD: moved to Util, where a bench player who tips later can cover him"
    }


def test_shuffle_makes_room_for_another_player():
    rows = [
        make_row("a", ALL, slot="PG", tip="20:00"),
        make_row("b", ("PG", "BN"), tip="20:00"),
    ]
    assert why(rows, {"a": "Util", "b": "PG"})["a"] == "moves to Util so b fits at PG"


def test_shuffle_off_a_slot_ahead_of_pace():
    rows = [make_row("a", ALL, slot="Util", tip="20:00")]
    assert why(rows, {"a": "PG"}, ahead={"Util"}) == {"a": "Util is ahead of games-played pace"}


def test_starter_shuffled_off_an_ahead_slot_says_no_rule():
    rows = [make_row("a", ALL, slot="Util", tip="20:00")]
    assert why(rows, {"a": "PG"}, ahead={"Util"}, starters={"a"}) == {"a": FIT}


def test_shuffle_no_rule_explains_says_so():
    rows = [make_row("a", ALL, slot="Util", tip="20:00")]
    assert why(rows, {"a": "PG"}) == {"a": FIT}


# --- IL swaps ----------------------------------------------------------------------


def test_il_swap_pairs_the_out_player_and_the_returning_one():
    rows = [
        make_row("cade", (*ALL, "IL"), slot="Util", status="O", tip="20:00"),
        make_row("allen", (*ALL, "IL"), slot="IL", tip="20:00", rank=5),
    ]
    assert why(rows, {"cade": "IL", "allen": "Util"}) == {
        "cade": "IL swap: out: O, into IL for allen",
        "allen": "IL swap: back from IL for cade; plays vs SAC 20:00 (rank 5)",
    }


def test_il_swap_whose_returning_player_sits():
    rows = [
        make_row("cade", (*ALL, "IL"), slot="Util", status="O", tip="20:00"),
        make_row("allen", (*ALL, "IL"), slot="IL"),
    ]
    page = make_page(rows, COUNTS, roster_illegal=True)  # a swap Yahoo needs, game or not
    lineup = {"cade": "IL", "allen": "BN"}
    plan = Plan("L1", lineup, None, NOTHING, ())
    got = reasons(page, plan, diff(page, lineup), None, Context(now=NOW))
    assert got["allen"] == "IL swap: back from IL for cade, to BN"


def test_il_moves_without_a_partner_name_what_they_can():
    rows = [
        make_row("o", (*ALL, "IL"), slot="PG", status="O", tip="20:00"),
        make_row("i", (*ALL, "IL"), slot="IL", status="O", tip="20:00"),
    ]
    assert why(rows, {"o": "IL", "i": "PG"}) == {"o": "out: O, into IL", "i": "back from IL, to PG"}


def test_a_swap_the_plan_leaves_half_done_names_no_partner():
    rows = [
        make_row("cade", (*ALL, "IL"), slot="Util", status="O", tip="20:00"),
        make_row("allen", (*ALL, "IL"), slot="IL", tip="20:00", rank=5),
    ]
    assert why(rows, {"allen": "PG"}) == {"allen": "back from IL; plays vs SAC 20:00 (rank 5)"}


def test_moves_of_players_not_on_the_page_are_left_out():
    rows = [make_row("a", ALL, slot="PG")]
    page = make_page(rows, COUNTS)
    plan = Plan("L1", {"a": "BN"}, None, NOTHING, ())
    moves = [Move("a", "a", "PG", "BN"), Move("ghost", "ghost", "BN", "PG")]
    assert reasons(page, plan, moves, None, Context(now=NOW)) == {"a": "no game on Thu"}


# --- the roster before and after ----------------------------------------------------


def test_detail_rows_carry_slot_before_and_after_and_the_game():
    rows = [
        make_row("a", ALL, slot="PG", status="O", tip="20:00", rank=12, rank_preseason=3),
        make_row("b", ALL, locked=True, rank_preseason=40),
    ]
    page = make_page(rows, COUNTS)
    assert detail_rows(page, {"a": "BN"}) == [
        {
            "id": "a",
            "name": "a",
            "team": "LAL",
            "status": "O",
            "opponent": "SAC",
            "tip": at("20:00").isoformat(),
            "locked": False,
            "rank": 12,
            "allowed": ["PG", "Util", "BN"],
            "before": "PG",
            "after": "BN",
        },
        {
            "id": "b",
            "name": "b",
            "team": "LAL",
            "status": None,
            "opponent": None,
            "tip": None,
            "locked": True,
            "rank": 40,
            "allowed": ["PG", "Util", "BN"],
            "before": "BN",
            "after": "BN",
        },
    ]
