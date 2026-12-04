"""The cockpit's read model, from a state DB built in the test (synthetic leagues only)."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.dashboard import model
from lineups_agent.dashboard.model import add_key, lineup_key
from lineups_agent.models import Verdict
from lineups_agent.state import StateStore

TZ = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
FD = "2026-12-06"
SIT = {"id": "101", "name": "Player A", "from": "PG", "to": "BN"}
START = {"id": "102", "name": "Player B", "from": "BN", "to": "PG"}
SHIFT = {"id": "103", "name": "Player C", "from": "Util", "to": "C"}


def status(**over) -> dict:
    s = {
        "mode": "shadow",
        "adds_mode": "shadow",
        "daemon": {"state": "running", "heartbeat_age_s": 40},
        "logins": {
            "h2h": {"result": "ok", "at": "2026-12-04T12:00:00+01:00"},
            "roto": None,
        },
        "claude": {"used_today": 3, "cap": 20},
        "adds": {
            "last_watch_pass": {"at": "2026-12-04T03:00:00+01:00", "result": "ok"},
            "pages": {"cap": 600},
        },
        "alerts": [],
    }
    return {**s, **over}


def row(m: dict, **over) -> dict:
    r = {
        "id": m["id"],
        "name": m["name"],
        "team": "AAA",
        "status": None,
        "opponent": "vs BBB",
        "tip": "2026-12-06T19:30:00-05:00",
        "locked": False,
        "rank": 50,
        "allowed": ["PG", "BN"],
        "before": m["from"],
        "after": m["to"],
    }
    return {**r, **over}


def detail(moves, league="1001", name="League 1", **over) -> dict:
    p = {
        "league": league,
        "league_name": name,
        "fdate": FD,
        "shadow": True,
        "moves": moves,
        "rows": [row(m) for m in moves],
        "reasons": {m["id"]: f"reason for {m['name']}" for m in moves},
        "advice": None,
        "notes_applied": [],
        "kept": {"benched": [], "started": []},
    }
    return {**p, **over}


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "state.sqlite3")
    yield s
    s.close()


def log(store, kind, payload, minutes=0, account="h2h"):
    store.log(kind, {"account": account, **payload}, NOW - timedelta(hours=2, minutes=-minutes))


def build(store, st=None, now=NOW):
    return model.build(model.snapshot(store, st or status(), now, TZ))


def judge(store, key, verdict="agree", league="1001", account="h2h", kind="lineup", minute=0):
    store.set_verdict(
        Verdict(
            key,
            kind,
            account,
            league,
            date.fromisoformat(FD),
            verdict,
            "",
            NOW.replace(minute=minute),
        )
    )


def test_the_latest_plan_for_a_league_and_date_wins_and_an_older_different_one_counts_as_replaced(
    store,
):
    log(store, "plan_detail", detail([SIT, START]), minutes=0)
    log(store, "plan_detail", detail([SIT, START, SHIFT]), minutes=5)
    log(store, "plan_detail", detail([SIT, START, SHIFT]), minutes=10)  # the same plan again
    (card,) = build(store).cards
    assert card.key == lineup_key("h2h", "1001", FD, [SIT, START, SHIFT])
    assert card.replaced == 1 and card.replaced_judged is None
    assert card.detailed and card.league_name == "League 1"
    assert not card.live and not card.saved  # a shadow plan
    assert card.at == (NOW - timedelta(hours=2, minutes=-10)).astimezone(TZ)


def test_a_changed_plan_after_a_verdict_is_a_new_card_that_says_it_replaced_the_judged_one(store):
    log(store, "plan_detail", detail([SIT, START]))
    judge(store, lineup_key("h2h", "1001", FD, [SIT, START]), "disagree")
    log(store, "plan_detail", detail([SIT, START, SHIFT]), minutes=5)
    cp = build(store)
    (card,) = cp.cards
    assert card.verdict is None
    assert card.replaced_judged is not None and card.replaced_judged.verdict == "disagree"
    assert cp.to_judge() == 1


def test_the_verdict_newest_among_replaced_plans_is_the_one_named(store):
    other = {**START, "to": "SG"}
    log(store, "plan_detail", detail([SIT, START]))
    log(store, "plan_detail", detail([SIT, other]), minutes=1)
    log(store, "plan_detail", detail([SHIFT]), minutes=2)
    judge(store, lineup_key("h2h", "1001", FD, [SIT, START]), "agree", minute=1)
    judge(store, lineup_key("h2h", "1001", FD, [SIT, other]), "disagree", minute=2)
    (card,) = build(store).cards
    assert card.replaced == 2 and card.replaced_judged.verdict == "disagree"


def test_the_moves_are_pairs_with_their_reasons_and_the_rows_follow_the_lineup_order(store):
    il_in = {"id": "104", "name": "Player D", "from": "BN", "to": "IL"}
    il_out = {"id": "105", "name": "Player E", "from": "IL", "to": "BN"}
    late = {"id": "106", "name": "Player F", "from": "BN", "to": "SG"}
    stay = {"id": "107", "name": "Player G", "from": "X1", "to": "X1"}
    moves = [START, SHIFT, il_in, il_out, late, SIT]
    d = detail(moves)
    d["rows"] = [*d["rows"], row(stay, tip=None, opponent=None)]
    log(store, "plan_detail", d)
    (card,) = build(store).cards
    assert [(m.name, m.direction) for m in card.moves] == [
        ("Player A", "sit"),
        ("Player B", "start"),
        ("Player F", "start"),
        ("Player C", "shift"),
        ("Player D", "il"),
        ("Player E", "il"),
    ]
    assert card.moves[0].reason == "reason for Player A"
    after = [r.after for r in card.rows]
    assert after == ["PG", "SG", "C", "X1", "BN", "BN", "IL"]  # an unknown slot before BN
    assert card.rows[0].tip == datetime(2026, 12, 7, 1, 30, tzinfo=TZ)
    assert card.rows[0].changed and not card.rows[3].changed and card.rows[3].tip is None


def test_an_old_shadow_moves_plan_is_a_card_marked_older_and_a_detail_of_the_same_plan_fills_it(
    store,
):
    log(store, "shadow_moves", {"league": "1002", "fdate": FD, "moves": [SIT, START]})
    (old,) = build(store).cards
    assert not old.detailed and old.rows == () and old.league_name == "League 1002"
    assert old.moves[0].reason is None
    # the same pass logs both: the detail wins whichever came last
    log(store, "plan_detail", detail([SIT, START], league="1002", name="League 2"), minutes=1)
    log(store, "shadow_moves", {"league": "1002", "fdate": FD, "moves": [SIT, START]}, minutes=1)
    (card,) = build(store).cards
    assert card.detailed and card.replaced == 0 and card.league_name == "League 2"
    assert [m.reason for m in card.moves] == [f"reason for {m['name']}" for m in (SIT, START)]
    assert len(card.rows) == 2


def test_a_plan_with_no_moves_is_no_card(store):
    log(store, "shadow_moves", {"league": "1002", "fdate": FD, "moves": []})
    assert build(store).cards == ()


def test_kept_choices_notes_and_advice_come_through_by_name(store):
    d = detail(
        [SIT, START],
        advice="start the wing",
        notes_applied=["bench Player A"],
        kept={"benched": ["101", "999"], "started": ["102"]},
    )
    log(store, "plan_detail", d)
    (card,) = build(store).cards
    assert card.advice == "start the wing" and card.notes_applied == ("bench Player A",)
    assert card.kept_benched == ("Player A", "999") and card.kept_started == ("Player B",)


def test_the_same_moves_in_another_order_are_the_same_plan(store):
    log(store, "plan_detail", detail([SIT, START]))
    log(store, "plan_detail", detail([START, SIT]), minutes=1)
    (card,) = build(store).cards
    assert card.replaced == 0 and card.key == lineup_key("h2h", "1001", FD, [START, SIT])


def test_a_live_plan_is_saved_once_a_verified_write_follows_it(store):
    log(store, "lineup_write", {"league": "1001", "fdate": FD, "verified": True}, minutes=-1)
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    assert build(store).cards[0].live and not build(store).cards[0].saved
    log(store, "lineup_write", {"league": "1001", "fdate": FD, "verified": False}, minutes=1)
    assert not build(store).cards[0].saved
    log(store, "lineup_write_confirmed", {"league": "1001", "fdate": FD}, minutes=2)
    assert build(store).cards[0].saved


def test_an_adds_decision_with_an_add_becomes_a_card_and_one_without_does_not(store):
    add = {
        "league": "2001",
        "league_name": "League 7",
        "fdate": FD,
        "add": {"id": "201", "name": "Player H"},
        "drop": {"id": "202", "name": "Player I"},
        "reason": "<b>starts</b> tonight",
        "evidence": ["Player J: out tonight"],
        "confidence": "medium",
        "horizon_days": 7,
        "outcome": "shadow",
        "sent": False,
        "saved": False,
    }
    log(store, "adds_decision", add, account="roto")
    log(store, "adds_decision", {**add, "reason": "newer"}, minutes=1, account="roto")
    log(store, "adds_decision", {"league": "2002", "fdate": FD, "reason": "none"}, account="roto")
    log(store, "adds_decision", {**add, "league": "2003", "add": None}, account="roto")
    (card,) = build(store).cards
    assert card.kind == "add" and card.key == add_key("roto", "2001", FD, "201", "202")
    assert card.reason == "newer" and card.drop.name == "Player I" and not card.live
    assert card.evidence == ("Player J: out tonight",) and card.horizon_days == 7


def test_an_add_into_an_open_spot_has_no_drop(store):
    add = {"league": "2001", "fdate": FD, "add": {"id": "201", "name": "Player H"}, "drop": None}
    log(store, "adds_decision", add, account="roto")
    (card,) = build(store).cards
    assert card.drop is None and card.key.endswith("|201|") and card.reason == ""


def test_verdicts_count_into_the_per_league_and_overall_rates(store):
    log(store, "plan_detail", detail([SIT, START]))
    log(store, "plan_detail", detail([SIT, START], league="1003", name="League 3"))
    log(store, "plan_detail", detail([SHIFT], league="1003", name="League 3"), minutes=1)
    k1 = lineup_key("h2h", "1001", FD, [SIT, START])
    judge(store, k1, "agree")
    judge(store, lineup_key("h2h", "1003", FD, [SIT, START]), "agree", league="1003")
    judge(store, lineup_key("h2h", "1003", FD, [SHIFT]), "disagree", league="1003")
    cp = build(store)
    by = {r.league: r for r in cp.leagues}
    assert (by["1001"].judged, by["1001"].agreed, by["1001"].pct) == (1, 1, 100)
    assert (by["1003"].judged, by["1003"].agreed, by["1003"].pct) == (2, 1, 50)
    assert by["1003"].league_name == "League 3" and by["1003"].to_judge == 0
    assert (cp.overall.judged, cp.overall.agreed, cp.overall.pct) == (3, 2, 67)
    assert cp.card(k1).verdict.verdict == "agree" and cp.card("nope") is None


def test_a_league_with_nothing_judged_has_no_rate_but_counts_what_is_left(store):
    log(store, "plan_detail", detail([SIT, START]))
    (r,) = build(store).leagues
    assert r.pct is None and r.to_judge == 1


@pytest.mark.parametrize(
    ("show", "fdate", "keys"),
    [
        ("todo", None, ["b"]),
        ("judged", None, ["a"]),
        ("all", None, ["a", "b", "c"]),
        ("all", date(2026, 12, 5), ["b"]),
        ("all", date(2026, 12, 3), ["c"]),
    ],
)
def test_select_filters_by_verdict_and_date(show, fdate, keys):
    def card(key, day, verdict):
        return model.AddCard(
            key, "roto", "1", "L", day, NOW, False, model.PlayerRef("1", "P"), None, "",
            (), None, None, False, False, verdict,
        )  # fmt: skip

    judged = model.Judged("agree", "", NOW)
    cards = [
        card("a", date(2026, 12, 6), judged),
        card("b", date(2026, 12, 5), None),
        card("c", date(2026, 12, 3), None),  # past: no longer to judge, still under All
    ]
    assert [c.key for c in model.select(cards, show, fdate, date(2026, 12, 4))] == keys


def test_a_plan_for_a_past_fantasy_date_is_not_to_judge(store):
    """NOW is 04:00 on Dec 4 in Los Angeles: Dec 4 is still to judge, Dec 3 is past."""
    log(store, "plan_detail", {**detail([SIT, START]), "fdate": "2026-12-03"})
    log(store, "plan_detail", {**detail([SIT, START]), "fdate": "2026-12-04"})
    cp = build(store)
    assert cp.today == date(2026, 12, 4)
    assert cp.to_judge() == 1 and len(cp.cards) == 2
    (r,) = cp.leagues
    assert r.to_judge == 1


def test_saved_on_yahoo_lists_verified_writes_and_kept_adds_newest_first(store):
    moves = [SIT, START]
    log(
        store,
        "lineup_write",
        {"league": "1001", "fdate": FD, "attempt": 1, "verified": True, "moves": moves},
    )
    log(store, "lineup_write", {"league": "1001", "fdate": FD, "attempt": 2, "verified": False, "moves": [SHIFT]}, 1)  # fmt: skip
    log(store, "lineup_write_confirmed", {"league": "1001", "fdate": FD, "attempt": 2}, 2)
    log(store, "lineup_write_confirmed", {"league": "1001", "fdate": FD, "attempt": 9}, 3)
    add = {"id": "201", "name": "Player H"}
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "add": add, "drop": None, "saved": True}, 4, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": FD, "add": "201", "drop": "203", "saved": True, "supervised": True}, 5, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": FD, "add": "204", "drop": None, "saved": False}, 6, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": FD, "add": "205", "drop": None, "saved": True}, 7, "roto")  # fmt: skip
    saved = build(store).saved
    assert [(s.add.name if s.add else None, s.drop.name if s.drop else None) for s in saved] == [
        ("player 205", None),
        ("Player H", "player 203"),
        ("Player H", None),
        (None, None),
        (None, None),
    ]
    assert saved[1].supervised and not saved[2].supervised
    assert [m.name for m in saved[3].moves] == ["Player C"]  # confirmed after a slow re-read
    assert [m.name for m in saved[4].moves] == ["Player A", "Player B"]


def test_the_header_reads_status_and_shows_only_must_act_alerts_in_full(store):
    alerts = [
        {"key": "login:roto", "title": "Login", "body": "roto", "at": "2026-12-04T10:00:00+01:00"},
        {"key": "login:h2h", "title": "Login", "body": "old", "at": "2026-12-04T09:00:00+01:00"},
        {"key": "guard:h2h", "title": "Guard", "body": "1", "at": "2026-12-04T09:00:00+01:00"},
        {"key": "guard:h2h", "title": "Guard", "body": "2", "at": "2026-12-04T11:00:00+01:00"},
        {"key": "crash", "title": "Crash", "body": None, "at": "2026-12-04T08:00:00+01:00"},
        {"key": "fetch:1", "title": "Page failed", "body": "x", "at": "2026-12-04T08:00:00+01:00"},
        {"key": None, "title": None, "body": None, "at": "2026-12-04T08:00:00+01:00"},
    ]
    store.bump("pages:h2h", date(2026, 12, 4), 119)
    h = build(store, status(alerts=alerts)).header
    assert (h.mode, h.adds_mode, h.daemon, h.heartbeat_age_s) == ("shadow", "shadow", "running", 40)
    assert [(lg.account, lg.result) for lg in h.logins] == [("h2h", "ok"), ("roto", None)]
    assert h.pages == (("h2h", 119), ("roto", 0)) and h.page_cap == 600
    assert (h.claude_used, h.claude_cap, h.last_watch_result) == (3, 20, "ok")
    # login:h2h is over: a later h2h pass went through; the newest guard alert wins
    assert [(a.key, a.body) for a in h.must_act] == [
        ("guard:h2h", "2"),
        ("login:roto", "roto"),
        ("crash", ""),
    ]
    assert h.other_alerts == 2


def test_the_header_names_a_busy_step_and_a_daemon_that_is_gone(store):
    busy = build(
        store, status(daemon={"state": "busy", "busy": "watch", "busy_s": 90, "heartbeat_age_s": 5})
    )
    assert (busy.header.daemon, busy.header.daemon_detail) == ("busy", "watch")
    gone = build(
        store, status(daemon="not running", adds={"last_watch_pass": None, "pages": {"cap": 400}})
    )
    assert gone.header.daemon == "not running" and gone.header.heartbeat_age_s is None
    assert gone.header.last_watch_at is None


def test_a_status_error_is_the_header_and_the_rest_still_builds(store):
    log(store, "plan_detail", detail([SIT, START]))
    cp = build(store, {"error": "config broken"})
    assert cp.header.error == "config broken" and len(cp.cards) == 1


def test_events_older_than_the_window_are_left_out(store):
    store.log(
        "plan_detail",
        {"account": "h2h", **detail([SIT])},
        NOW - model.WINDOW - timedelta(minutes=1),
    )
    assert build(store).cards == ()


def test_cards_come_newest_fantasy_date_first(store):
    log(store, "plan_detail", detail([SIT], fdate="2026-12-05"))
    log(store, "plan_detail", detail([SIT], league="1002", name="League 2"))
    cp = build(store)
    assert [c.fdate.isoformat() for c in cp.cards] == ["2026-12-06", "2026-12-05"]
    assert cp.fdates == (date(2026, 12, 6), date(2026, 12, 5)) and cp.now.tzinfo == TZ
