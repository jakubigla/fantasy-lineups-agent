from dataclasses import replace

from helpers import make_page, make_row

from lineups_agent.engine.il_swaps import (
    editable_ids,
    find_swaps,
    held_swaps,
    illegal_resolved,
    swapped_view,
)
from lineups_agent.models import ILSwap

COUNTS = {"PG": 1, "SG": 1, "Util": 1, "BN": 2, "IL": 1, "IL+": 1}


def cade(**kw):
    base = {"slot": "Util", "status": "O", "tip": "20:00", "rank": 10}
    return make_row("cade", ("PG", "Util", "BN", "IL"), **(base | kw))


def allen(**kw):
    base = {"slot": "IL", "status": None, "tip": "20:00", "rank": 60}
    return make_row("allen", ("SG", "Util", "BN", "IL"), **(base | kw))


def other(pid="x", **kw):
    base = {"slot": "PG", "tip": "20:00", "rank": 30}
    return make_row(pid, ("PG", "Util", "BN"), **(base | kw))


def page(*rows, **kw):
    return make_page(rows, COUNTS, **kw)


def test_cade_allen_swap():
    assert find_swaps(page(cade(), allen(), other())) == (ILSwap("cade", "allen", "IL"),)


def test_no_partner_no_swap():
    assert find_swaps(page(cade(), other())) == ()
    assert find_swaps(page(allen(), other())) == ()


def test_q_out_row_not_moved_in():
    assert find_swaps(page(cade(status="Q"), allen())) == ()


def test_il_leaver_may_be_q():
    assert find_swaps(page(cade(), allen(status="Q"))) == (ILSwap("cade", "allen", "IL"),)


def test_il_leaver_still_out_stays():
    assert find_swaps(page(cade(), allen(status="O"))) == ()
    assert find_swaps(page(cade(), allen(status="INJ"))) == ()


def test_il_plus_matches_only_il_plus():
    plus = allen(slot="IL+")
    assert find_swaps(page(cade(), plus)) == ()
    offers_plus = cade(status="NA")
    offers_plus = replace(offers_plus, allowed_slots=("PG", "Util", "BN", "IL+"))
    assert find_swaps(page(offers_plus, plus)) == (ILSwap("cade", "allen", "IL+"),)


def test_locked_rows_never_swap():
    assert find_swaps(page(cade(locked=True), allen())) == ()
    assert find_swaps(page(cade(), allen(locked=True))) == ()


def test_pairing_order():
    bench_out = make_row("b", ("PG", "BN", "IL"), slot="BN", status="O", tip="20:00", rank=1)
    active_out = make_row(
        "u", ("PG", "Util", "BN", "IL"), slot="Util", status="O", tip="20:00", rank=50
    )
    assert find_swaps(page(bench_out, active_out, allen())) == (ILSwap("u", "allen", "IL"),)
    second_il = make_row("ben", ("SG", "BN", "IL"), slot="IL", tip="20:00", rank=70)
    counts = COUNTS | {"IL": 2}
    swaps = find_swaps(make_page((bench_out, active_out, allen(), second_il), counts))
    assert swaps == (ILSwap("u", "allen", "IL"), ILSwap("b", "ben", "IL"))


def test_pairing_breaks_ties_by_rank():
    first = make_row("p", ("PG", "BN", "IL"), slot="PG", status="O", rank=40)
    second = make_row("q", ("SG", "BN", "IL"), slot="SG", status="O", rank=20)
    assert find_swaps(page(first, second, allen())) == (ILSwap("q", "allen", "IL"),)


def test_swapped_view():
    p = page(cade(), allen(), other())
    view = swapped_view(p)
    slots = {r.yahoo_id: r.slot for r in view.rows}
    assert slots == {"cade": "IL", "allen": "BN", "x": "PG"}
    assert view.rows[2] == p.rows[2]
    assert replace(view, rows=p.rows) == p


def test_swapped_view_without_swaps_is_the_page():
    p = page(cade(), other())
    assert swapped_view(p) is p


def test_editable_ids_includes_swap_il_row():
    stays = make_row("stay", ("C", "BN", "IL"), slot="IL", status="O", rank=80)
    p = page(cade(), allen(), other(), stays, other("lock", locked=True))
    assert editable_ids(p) == ["cade", "allen", "x"]


def test_illegal_resolved():
    assert illegal_resolved(page(cade(), allen()))
    healthy = make_row("ben", ("SG", "BN", "IL"), slot="IL+", rank=70)
    assert not illegal_resolved(page(cade(), allen(), healthy))
    assert not illegal_resolved(page(cade(), allen(locked=True)))
    still_out = allen(status="O")
    assert not illegal_resolved(page(other(), still_out))  # no swap: another cause
    assert not illegal_resolved(page(other()))


# --- a player leaves IL only on a date he has a game --------------------------


def test_returning_player_without_a_game_is_held():
    p = page(cade(slot="BN"), allen(tip=None), other())
    assert find_swaps(p) == ()
    assert held_swaps(p) == (ILSwap("cade", "allen", "IL"),)
    assert swapped_view(p) is p
    assert editable_ids(p) == ["cade", "x"]


def test_returning_player_with_a_game_is_not_held():
    p = page(cade(slot="BN"), allen(), other())
    assert find_swaps(p) == (ILSwap("cade", "allen", "IL"),)
    assert held_swaps(p) == ()


def test_out_row_goes_to_the_il_row_that_plays():
    idle = allen(tip=None)
    plays = make_row("ben", ("SG", "BN", "IL"), slot="IL", tip="20:00", rank=70)
    counts = COUNTS | {"IL": 2}
    p = make_page((cade(), idle, plays), counts)
    assert find_swaps(p) == (ILSwap("cade", "ben", "IL"),)
    assert held_swaps(p) == ()  # cade is taken: nobody is left for allen
    dee = make_row("dee", ("PG", "BN", "IL"), slot="BN", status="O", rank=15)
    p = make_page((cade(), idle, plays, dee), counts)
    assert find_swaps(p) == (ILSwap("cade", "ben", "IL"),)
    assert held_swaps(p) == (ILSwap("dee", "allen", "IL"),)


def test_illegal_page_keeps_the_swap_for_the_runner_to_hold():
    p = page(cade(slot="BN"), allen(tip=None), other(), roster_illegal=True)
    assert find_swaps(p) == (ILSwap("cade", "allen", "IL"),)
    assert held_swaps(p) == (ILSwap("cade", "allen", "IL"),)
    assert illegal_resolved(p)
    plays = page(cade(slot="BN"), allen(), other(), roster_illegal=True)
    assert held_swaps(plays) == ()


def test_held_il_rows_never_leave():
    p = replace(page(cade(slot="BN"), allen(), other()), held_il=frozenset({"allen"}))
    assert find_swaps(p) == ()
    assert swapped_view(p) is p
    assert editable_ids(p) == ["cade", "x"]


def test_one_held_swap_per_out_player_the_runners_hold_first():
    # One out player (cade): allen would sit (held by the runner), ben has no game.
    # Only one swap was possible, so one is held: allen's, whichever comes first.
    ben = make_row("ben", ("SG", "BN", "IL"), slot="IL", tip=None, rank=70)
    counts = COUNTS | {"IL": 2}
    for rows in ((cade(slot="BN"), allen(), ben), (cade(slot="BN"), ben, allen())):
        p = replace(make_page(rows, counts), held_il=frozenset({"allen"}))
        assert held_swaps(p) == (ILSwap("cade", "allen", "IL"),)


def test_a_held_swap_needs_an_out_player_left_unswapped():
    # cade goes to IL for bo, who starts: allen's hold has no out player left.
    bo = make_row("bo", ("C", "BN", "IL"), slot="IL", tip="20:00", rank=70)
    p = make_page((cade(slot="BN"), allen(), bo), COUNTS | {"IL": 2})
    p = replace(p, held_il=frozenset({"allen"}))
    assert find_swaps(p) == (ILSwap("cade", "bo", "IL"),)
    assert held_swaps(p) == ()


def test_a_held_row_with_no_game_is_held_once():
    dee = make_row("dee", ("PG", "BN", "IL"), slot="BN", status="O", rank=15)
    p = replace(page(cade(slot="BN"), allen(tip=None), dee), held_il=frozenset({"allen"}))
    assert held_swaps(p) == (ILSwap("cade", "allen", "IL"),)
