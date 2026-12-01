import random

import pytest
from helpers import at, make_row

from lineups_agent.engine.matching import best_assignment

NOW = at("00:00")
ALL = ("PG", "SG", "G", "SF", "PF", "F", "C", "Util", "BN")
SEVEN = {"PG": 1, "SG": 1, "G": 1, "SF": 1, "PF": 1, "C": 1, "Util": 1, "BN": 3}


def run(rows, slot_counts, playing=None, priority=(), fixed=None, **kw):
    if playing is None:
        playing = {r.yahoo_id for r in rows if r.game is not None}
    return best_assignment(
        rows, slot_counts, set(playing), list(priority), dict(fixed or {}), NOW, **kw
    )


def test_fills_every_slot_when_possible():
    rows = [
        make_row("pg", ("PG", "G", "Util", "BN"), tip="02:00"),
        make_row("sg", ("SG", "G", "Util", "BN"), tip="02:00"),
        make_row("g", ("PG", "SG", "G", "Util", "BN"), tip="02:00"),
        make_row("sf", ("SF", "F", "Util", "BN"), tip="02:00"),
        make_row("pf", ("PF", "F", "Util", "BN"), tip="02:00"),
        make_row("c", ("C", "Util", "BN"), tip="02:00"),
        make_row("u", ("PF", "C", "Util", "BN"), tip="02:00"),
    ]
    # Priority that a naive greedy would get wrong: flexible players first.
    lineup = run(rows, SEVEN, priority=["u", "g", "pg", "sg", "sf", "pf", "c"])
    assert set(lineup) == {r.yahoo_id for r in rows}
    assert sorted(lineup.values()) == sorted(["PG", "SG", "G", "SF", "PF", "C", "Util"])


def test_overflow_follows_priority():
    rows = [make_row(i, ("Util", "BN"), tip="02:00") for i in "ABC"]
    lineup = run(rows, {"Util": 1, "BN": 2}, priority=["C", "A", "B"])
    assert lineup == {"C": "Util", "A": "BN", "B": "BN"}


def test_maximum_count_beats_priority():
    rows = [make_row("A", ("C", "PG", "BN"), tip="02:00"), make_row("B", ("C", "BN"), tip="02:00")]
    lineup = run(rows, {"C": 1, "PG": 1}, priority=["A", "B"])
    assert lineup == {"A": "PG", "B": "C"}


def test_non_playing_starter_benched_for_playing_bench():
    wemby = make_row("wemby", ("C", "Util", "BN"), slot="C", status="O", tip="02:00")
    backup = make_row("backup", ("C", "BN"), slot="BN", tip="03:00")
    lineup = run([wemby, backup], {"C": 1, "BN": 1}, playing={"backup"})
    assert lineup == {"wemby": "BN", "backup": "C"}


def test_fixed_players_keep_slots():
    locked = make_row("L", ("PG", "Util", "BN"), slot="PG", locked=True)  # no game
    kept = make_row("K", ("Util", "BN"), slot="Util", tip="02:00")
    other = make_row("X", ("PG", "Util", "BN"), tip="02:00")
    lineup = run(
        [locked, kept, other],
        {"PG": 1, "Util": 1, "BN": 1},
        playing={"K", "X"},
        priority=["X", "K"],
        fixed={"K": "Util"},
    )
    assert lineup == {"L": "PG", "K": "Util", "X": "BN"}


def test_il_never_touched():
    hurt = make_row("H", ("PG", "Util", "IL", "BN"), slot="IL", status="INJ")
    benchy = make_row("B", ("PG", "Util", "IL", "BN"), tip="02:00")
    other = make_row("O", ("PG", "Util", "IL", "BN"), slot="PG", status="O")
    lineup = run([hurt, benchy, other], {"PG": 1, "Util": 1, "BN": 1, "IL": 1}, playing={"B"})
    assert lineup == {"H": "IL", "B": "PG", "O": "BN"}


def test_uncertain_early_player_goes_to_flexible_slot():
    rows = [
        make_row("A", ("PG", "Util", "BN"), status="Q", tip="01:00"),
        make_row("B", ("PG", "Util", "BN"), tip="03:00"),
        make_row("C", ("Util", "BN"), tip="04:00"),
    ]
    # Both priorities: with [B, A, C] matching alone would put A at PG.
    for priority in (["A", "B", "C"], ["B", "A", "C"]):
        lineup = run(rows, {"PG": 1, "Util": 1, "BN": 1}, priority=priority)
        assert lineup["A"] == "Util" and lineup["B"] == "PG" and lineup["C"] == "BN"


@pytest.mark.parametrize("c_tip,a_slot", [("02:00", "PG"), ("03:00", "PG"), ("03:01", "Util")])
def test_placement_counts_only_strictly_later_bench(c_tip, a_slot):
    rows = [
        make_row("A", ("PG", "Util", "BN"), status="Q", tip="03:00"),
        make_row("B", ("PG", "Util", "BN"), tip="03:00"),
        make_row("C", ("Util", "BN"), tip=c_tip),
    ]
    # Matching alone puts A at PG with this priority; only a strictly
    # later-tip bench player makes the swap worth it.
    lineup = run(rows, {"PG": 1, "Util": 1, "BN": 1}, priority=["B", "A", "C"])
    assert lineup["A"] == a_slot and lineup["C"] == "BN"


def test_all_ids_present_in_output():
    rows = [
        make_row("il", ("PG", "IL", "BN"), slot="IL+", status="INJ"),
        make_row("lk", ("PG", "BN"), slot="BN", locked=True),
        make_row("no", ("PG", "BN"), slot="PG"),  # no game
        make_row("p1", ("PG", "Util", "BN"), tip="02:00"),
        make_row("p2", ("Util", "BN"), tip="02:00"),
        make_row("p3", ("Util", "BN"), tip="02:00"),
    ]
    lineup = run(rows, {"PG": 1, "Util": 1, "BN": 4, "IL+": 1})
    assert set(lineup) == {r.yahoo_id for r in rows}
    assert lineup["il"] == "IL+" and lineup["lk"] == "BN" and lineup["no"] == "BN"
    assert sorted(lineup[i] for i in ("p1", "p2", "p3")) == ["BN", "PG", "Util"]


def test_fixed_over_capacity_raises():
    rows = [
        make_row("A", ("PG", "BN"), slot="PG", locked=True),
        make_row("B", ("PG", "BN"), tip="02:00"),
    ]
    with pytest.raises(ValueError):
        run(rows, {"PG": 1, "BN": 1}, fixed={"B": "PG"})


def test_allowed_override_restricts_slots():
    rows = [
        make_row("A", ("PG", "Util", "BN"), tip="02:00"),
        make_row("B", ("PG", "Util", "BN"), tip="02:00"),
    ]
    lineup = run(
        rows,
        {"PG": 1, "Util": 1, "BN": 2},
        priority=["A", "B"],
        allowed_override={"A": ("Util", "BN"), "B": ("Util", "BN")},
    )
    assert sorted(lineup.values()) == ["BN", "Util"]
    assert lineup["A"] == "Util"


def test_rank_orders_players_missing_from_priority():
    rows = [
        make_row("A", ("Util", "BN"), tip="02:00", rank=50),
        make_row("B", ("Util", "BN"), tip="02:00", rank=5),
        make_row("C", ("Util", "BN"), tip="02:00"),
    ]
    assert run(rows, {"Util": 1, "BN": 2})["B"] == "Util"
    assert run(rows, {"Util": 2, "BN": 1}, priority=["C"]) == {"C": "Util", "B": "Util", "A": "BN"}


def _big_case():
    rows = [
        make_row("g1", ("PG", "G", "Util", "BN"), status="Q", tip="01:00"),
        make_row("g2", ("PG", "SG", "G", "Util", "BN"), tip="02:00"),
        make_row("g3", ("SG", "G", "Util", "BN"), status="GTD", tip="01:30"),
        make_row("f1", ("SF", "PF", "F", "Util", "BN"), tip="03:00"),
        make_row("f2", ("PF", "F", "C", "Util", "BN"), status="D", tip="01:00"),
        make_row("c1", ("C", "Util", "BN"), tip="04:00"),
        make_row("b1", ("PG", "G", "Util", "BN"), tip="04:00"),
        make_row("b2", ("F", "Util", "BN"), tip="04:30"),
        make_row("lk", ("SF", "Util", "BN"), slot="SF", locked=True),
        make_row("il", ("C", "IL", "BN"), slot="IL", status="INJ"),
    ]
    slots = {
        "PG": 1,
        "SG": 1,
        "G": 1,
        "SF": 1,
        "PF": 1,
        "F": 1,
        "C": 1,
        "Util": 1,
        "BN": 3,
        "IL": 1,
    }
    return rows, slots


def test_deterministic_and_independent_of_row_order():
    rows, slots = _big_case()
    first = run(rows, slots, priority=["g1", "f2"])
    assert run(rows, slots, priority=["g1", "f2"]) == first
    rng = random.Random(7)
    for _ in range(20):
        shuffled = rows[:]
        rng.shuffle(shuffled)
        rev_slots = dict(reversed(list(slots.items())))
        assert run(shuffled, rev_slots, priority=["g1", "f2"]) == first


FULL = {"PG": 1, "SG": 1, "G": 1, "SF": 1, "PF": 1, "F": 1, "C": 1, "Util": 3, "BN": 3, "IL": 1}
ANY = ("PG", "SG", "G", "SF", "PF", "F", "C", "Util", "BN")


def _counts(lineup):
    out = {}
    for v in lineup.values():
        out[v] = out.get(v, 0) + 1
    return out


def test_light_night_full_roster_respects_every_capacity():
    # 13-man roster, 10 active + 3 BN; only 6 play, two of them on the bench.
    cur = ["PG", "SG", "G", "SF", "PF", "F", "C", "Util", "Util", "Util", "BN", "BN", "BN"]
    play = {0, 2, 7, 9, 10, 11}
    rows = [
        make_row(f"p{i:02}", ANY, slot=s, tip="02:00" if i in play else None)
        for i, s in enumerate(cur)
    ]
    lineup = run(rows, FULL)
    assert all(n <= FULL[s] for s, n in _counts(lineup).items())
    assert all(lineup[f"p{i:02}"] != "BN" for i in play)


def test_bench_overflow_moves_idle_player_into_empty_place():
    # N1's Util place is forbidden by the override, so somebody idle must
    # take Util or BN overflows.
    rows = [
        make_row("P", ("PG", "Util", "BN"), slot="PG", tip="02:00"),
        make_row("N1", ("PG", "Util", "BN"), slot="Util"),
        make_row("N2", ("Util", "BN"), slot="BN"),
    ]
    lineup = run(rows, {"PG": 1, "Util": 1, "BN": 1}, allowed_override={"N1": ("PG", "BN")})
    assert lineup == {"P": "PG", "N1": "BN", "N2": "Util"}


def test_bench_overflow_that_cannot_be_fixed_raises():
    rows = [make_row(i, ("C", "BN")) for i in "XYZ"]
    with pytest.raises(ValueError):
        run(rows, {"PG": 1, "BN": 1})


def test_placement_finds_three_way_rotation():
    rows = [
        make_row("A", ("PG", "G", "Util", "BN"), status="Q", tip="01:00"),
        make_row("B", ("SF", "PF", "F", "Util", "BN"), tip="00:30"),
        make_row("C", ("SG", "G", "SF", "F", "Util", "BN"), tip="00:30"),
        make_row("D", ("C", "Util", "BN"), tip="04:00"),
    ]
    lineup = run(rows, {"G": 1, "F": 1, "Util": 1, "BN": 1}, priority="ABCD")
    assert lineup == {"A": "Util", "B": "F", "C": "G", "D": "BN"}


def test_already_optimal_lineup_is_unchanged():
    cur = ["PG", "SG", "G", "SF", "PF", "F", "C", "Util", "Util", "Util", "BN", "BN", "BN"]
    rows = [
        make_row(f"p{i:02}", ANY, slot=s, tip="02:00" if i < 6 else None) for i, s in enumerate(cur)
    ]
    lineup = run(rows, FULL)
    assert lineup == {r.yahoo_id: r.slot for r in rows}


def test_fixed_slot_must_be_allowed():
    rows = [make_row("A", ("PG", "BN"), slot="PG", tip="02:00")]
    with pytest.raises(ValueError):
        run(rows, {"PG": 1, "C": 1, "BN": 1}, fixed={"A": "C"})
    assert run(rows, {"PG": 1, "C": 1, "BN": 1}, fixed={"A": "BN"}) == {"A": "BN"}
