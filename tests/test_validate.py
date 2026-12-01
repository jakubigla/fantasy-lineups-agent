from dataclasses import replace
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from helpers import make_page, make_row

from lineups_agent.engine.validate import diff, form_fields, validate
from lineups_agent.models import FormSnapshot, Move, TeamPage
from lineups_agent.yahoo.parsers import lineup_of, parse_team_page

FIX = Path(__file__).parent / "fixtures/yahoo/h2h"


def page51006() -> TeamPage:
    html = (FIX / "team_51006.html").read_text()
    return parse_team_page(html, "51006", "9", date(2026, 11, 25), ZoneInfo("Europe/Warsaw"))


def test_valid_noop():
    assert validate(page51006(), lineup_of(page51006())) == []


def test_slot_not_allowed():
    p = page51006()
    lu = lineup_of(p)
    lu["5294"] = "PG"
    assert any("5294" in s for s in validate(p, lu))


def test_locked_moved():
    p = page51006()
    rows = tuple(replace(r, locked=True) if r.yahoo_id == "6018" else r for r in p.rows)
    p = replace(p, rows=rows)
    lu = lineup_of(p)
    lu["6018"] = "Util"
    lu["10441"] = "BN"
    assert any("6018" in s for s in validate(p, lu))


def test_into_il_rejected():
    p = page51006()
    lu = lineup_of(p)
    lu["6032"] = "IL"
    lu["10441"] = "BN"
    assert any("6032" in s for s in validate(p, lu))


def test_il_row_changed_rejected():
    p = page51006()
    lu = lineup_of(p)
    lu["5660"] = "BN"
    assert any("5660" in s for s in validate(p, lu))


def test_over_capacity():
    p = page51006()
    lu = lineup_of(p)
    lu["10441"] = "C"  # already 5294 in C
    assert any("C" in s for s in validate(p, lu))


def test_unchanged_slot_not_in_allowed_is_fine():
    p = page51006()
    rows = tuple(replace(r, allowed_slots=("BN",)) if r.yahoo_id == "6057" else r for r in p.rows)
    p = replace(p, rows=rows)
    assert validate(p, lineup_of(p)) == []


def test_missing_and_unknown_ids():
    p = page51006()
    lu = lineup_of(p)
    del lu["6018"]
    lu["9999"] = "BN"
    problems = validate(p, lu)
    assert any("6018" in s for s in problems) and any("9999" in s for s in problems)


def test_no_form_blocks():
    p = replace(page51006(), form=None)
    assert validate(p, lineup_of(p))


def test_illegal_roster_blocks():
    p = replace(page51006(), roster_illegal=True)
    assert validate(p, lineup_of(p))


def test_form_fields_shape():
    p = page51006()
    f = form_fields(p, lineup_of(p))
    assert f[:5] == [
        ("date", "2026-11-25"),
        ("stat1", "S"),
        ("stat2", "D"),
        ("crumb", "X"),
        ("jsubmit", "Save Changes"),
    ]
    assert ("6057", "PG") in f
    assert not any(k == "5660" for k, _ in f)
    assert len(f) == 5 + 13


def test_form_fields_omit_locked():
    p = page51006()
    rows = tuple(replace(r, locked=True) if r.yahoo_id == "6057" else r for r in p.rows)
    p = replace(p, rows=rows)
    assert not any(k == "6057" for k, _ in form_fields(p, lineup_of(p)))


def test_diff_lists_moves():
    p = page51006()
    lu = lineup_of(p)
    lu["10441"], lu["6018"] = "BN", "Util"
    assert diff(p, lu) == [
        Move("10441", p.rows[9].name, "Util", "BN"),
        Move("6018", p.rows[11].name, "BN", "Util"),
    ]
    assert diff(p, lineup_of(p)) == []


# --- IL swaps ---------------------------------------------------------------------

SWAP_COUNTS = {"PG": 1, "Util": 1, "BN": 2, "IL": 1}


def swap_page(cade_status="O", extra=(), counts=SWAP_COUNTS, **kw) -> TeamPage:
    rows = [
        make_row(
            "cade",
            ("PG", "Util", "BN", "IL"),
            slot="Util",
            status=cade_status,
            tip="20:00",
            rank=10,
        ),
        make_row("x", ("PG", "Util", "BN"), slot="PG", tip="20:00", rank=20),
        make_row("allen", ("PG", "Util", "BN", "IL"), slot="IL", tip="20:00", rank=5),
        *extra,
    ]
    page = make_page(rows, counts, **kw)
    return replace(page, form=FormSnapshot("/nba/L1/1/editroster", (("date", "2026-11-26"),)))


def swapped(page: TeamPage, **moves) -> dict[str, str]:
    return lineup_of(page) | moves


def test_swap_accepted():
    p = swap_page()
    assert validate(p, swapped(p, cade="IL", allen="BN")) == []
    assert validate(p, swapped(p, cade="IL", allen="Util")) == []


def test_swap_partly_applied_rejected():
    p = swap_page()
    assert any("cade" in s for s in validate(p, swapped(p, cade="IL")))
    assert any("cade" in s for s in validate(p, swapped(p, allen="BN")))


def test_swap_left_out_entirely_accepted():
    p = swap_page()
    assert validate(p, lineup_of(p)) == []  # the planner may fall back to no swap
    illegal = swap_page(roster_illegal=True)
    assert "roster is illegal on Yahoo" in validate(illegal, lineup_of(illegal))


def test_swap_leaver_slot_must_be_allowed():
    p = swap_page()
    assert any("allen" in s for s in validate(p, swapped(p, cade="IL", allen="C")))


def test_il_move_outside_swap_rejected():
    p = swap_page(cade_status="Q")
    problems = validate(p, swapped(p, cade="IL", allen="BN"))
    assert any("cade" in s for s in problems)
    assert any("allen" in s for s in problems)


def test_illegal_roster_resolved_by_swap():
    p = swap_page(roster_illegal=True)
    assert validate(p, swapped(p, cade="IL", allen="BN")) == []
    ben = make_row("ben", ("PG", "BN", "IL"), slot="IL", tip="20:00", rank=30)
    p2 = swap_page(extra=[ben], counts=SWAP_COUNTS | {"IL": 2}, roster_illegal=True)
    assert "roster is illegal on Yahoo" in validate(p2, swapped(p2, cade="IL", allen="BN"))


def test_form_fields_include_swap_rows():
    p = swap_page()
    fields = form_fields(p, swapped(p, cade="IL", allen="BN"))
    assert fields == [("date", "2026-11-26"), ("cade", "IL"), ("x", "PG"), ("allen", "BN")]


def test_form_fields_leave_out_a_swap_left_out():
    p = swap_page()
    assert [n for n, _ in form_fields(p, lineup_of(p))] == ["date", "cade", "x"]


def test_form_fields_leave_unpaired_il_rows_out():
    p = swap_page(cade_status=None)
    assert [n for n, _ in form_fields(p, lineup_of(p))] == ["date", "cade", "x"]
