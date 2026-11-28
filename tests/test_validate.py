from dataclasses import replace
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from lineups_agent.engine.validate import diff, form_fields, validate
from lineups_agent.models import Move, TeamPage
from lineups_agent.yahoo.parsers import lineup_of, parse_team_page

FIX = Path(__file__).parent / "fixtures/yahoo/h2h"


def page51006() -> TeamPage:
    html = (FIX / "team_51006.html").read_text()
    return parse_team_page(
        html, "51006", "9", date(2026, 11, 25), ZoneInfo("Europe/Warsaw")
    )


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
    rows = tuple(
        replace(r, allowed_slots=("BN",)) if r.yahoo_id == "6057" else r for r in p.rows
    )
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
