"""The cockpit's read model, from a state DB built in the test (synthetic leagues only)."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.dashboard import model
from lineups_agent.dashboard.model import add_key, lineup_key
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.hints import Hint
from lineups_agent.gains_map import MapRow
from lineups_agent.models import Backup, Beneficiaries, Gain, Verdict, WhoGains
from lineups_agent.signals import health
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


def build(store, st=None, now=NOW, on_ac=True):
    return model.build(model.snapshot(store, st or status(), now, TZ, on_ac=lambda: on_ac))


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


def test_a_live_plan_is_saved_once_a_verified_write_of_its_pass_follows_it(store):
    write(store, -1)  # an earlier pass's save
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    card = build(store).cards[0]
    assert card.live and not card.saved and card.outcome == "not_sent"
    write(store, 0, verified=False)  # its pass: runner._log stamps one `at` per pass
    card = build(store).cards[0]
    assert not card.saved and card.rejected and card.outcome == "rejected"
    log(store, "lineup_write_confirmed", {"league": "1001", "fdate": FD, "attempt": 1})
    card = build(store).cards[0]
    assert card.saved and not card.rejected and card.outcome == "on_yahoo"


def test_a_shadow_plan_is_a_dry_run(store):
    log(store, "plan_detail", detail([SIT, START]))
    log(store, "lineup_write", {"league": "1001", "fdate": FD, "verified": False}, minutes=1)
    card = build(store).cards[0]
    assert not card.rejected and card.outcome == "dry_run"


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
    assert card.outcome == "dry_run" and card.inputs is None  # logged before inputs were


@pytest.mark.parametrize(
    ("outcome", "sent", "saved", "seen"),
    [
        ("shadow", False, False, "dry_run"),
        (None, False, False, "dry_run"),  # logged before outcomes were: shadow
        ("saved", True, True, "on_yahoo"),
        ("unconfirmed: no read-back; Yahoo may have kept it", True, False, "unconfirmed"),
        ("not saved: Yahoo said no", True, False, "rejected"),
        ("not sent: yielded to a lineup check", False, False, "not_sent"),
        ("not sent: the league changes rosters weekly", False, False, "not_sent"),
    ],
)
def test_an_add_is_tagged_with_what_the_writer_logged(store, outcome, sent, saved, seen):
    add = {"league": "2001", "fdate": FD, "add": {"id": "201", "name": "Player H"}}
    log(store, "adds_decision", {**add, "outcome": outcome, "sent": sent, "saved": saved}, account="roto")  # fmt: skip
    card = build(store).cards[0]
    assert card.outcome == seen and card.result == outcome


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
    by = {v.league: v.rate for v in cp.leagues}
    assert (by["1001"].judged, by["1001"].agreed, by["1001"].pct) == (1, 1, 100)
    assert (by["1003"].judged, by["1003"].agreed, by["1003"].pct) == (2, 1, 50)
    assert by["1003"].league_name == "League 3" and by["1003"].to_judge == 0
    assert cp.card(k1).verdict.verdict == "agree" and cp.card("nope") is None


def test_a_league_with_nothing_judged_has_no_rate_but_counts_what_is_left(store):
    log(store, "plan_detail", detail([SIT, START]))
    (v,) = build(store).leagues
    assert v.rate.pct is None and v.rate.to_judge == 1


def test_a_nights_adds_stay_to_judge_through_the_next_fantasy_date(store):
    """NOW is 04:00 on Dec 4 in Los Angeles: Dec 3's add is judged the morning after."""
    add = {"add": {"id": "201", "name": "Player H"}, "outcome": "shadow"}
    for day, league in (("2026-12-02", "2001"), ("2026-12-03", "2002")):
        log(store, "adds_decision", {"league": league, "fdate": day, **add}, account="roto")
    cp = build(store)
    assert cp.to_judge() == 1
    assert {v.league: v.rate.to_judge for v in cp.leagues} == {"2001": 0, "2002": 1}


def test_a_plan_for_a_past_fantasy_date_is_not_to_judge(store):
    """NOW is 04:00 on Dec 4 in Los Angeles: Dec 4 is still to judge, Dec 3 is past."""
    log(store, "plan_detail", {**detail([SIT, START]), "fdate": "2026-12-03"})
    log(store, "plan_detail", {**detail([SIT, START]), "fdate": "2026-12-04"})
    cp = build(store)
    assert cp.today == date(2026, 12, 4)
    assert cp.to_judge() == 1 and len(cp.cards) == 2
    (v,) = cp.leagues
    assert v.rate.to_judge == 1


def test_the_owners_kept_add_drops_show_in_their_league_newest_first(store):
    add = {"id": "201", "name": "Player H"}
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "add": add, "drop": None}, 0, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": FD, "add": "201", "drop": "203", "saved": True, "supervised": True}, 5, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": FD, "add": "204", "drop": None, "saved": False}, 6, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": FD, "add": "205", "drop": None, "saved": True}, 7, "roto")  # fmt: skip
    (v,) = build(store).leagues
    assert [(s.add.name, s.drop.name if s.drop else None) for s in v.supervised] == [
        ("player 205", None),
        ("Player H", "player 203"),
    ]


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


@pytest.mark.parametrize(("on_ac", "shown"), [(True, []), (False, ["battery"])])
def test_a_battery_alert_is_over_once_the_mac_is_on_ac(store, on_ac, shown):
    alert = {"key": "battery", "title": "Laptop on battery", "body": "plug it in", "at": "2026-12-03T20:02:00+01:00"}  # fmt: skip
    h = build(store, status(alerts=[alert]), on_ac=on_ac).header
    assert [a.key for a in h.must_act] == shown and h.other_alerts == 0


def test_the_snapshot_asks_pmset_whether_the_mac_is_on_ac(store, monkeypatch):
    monkeypatch.setattr(model.power, "on_ac_power", lambda: False)
    assert model.snapshot(store, status(), NOW, TZ).on_ac is False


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
    assert cp.now.tzinfo == TZ


# -- leagues -------------------------------------------------------------------------------

NIGHT = "2026-12-03"
ADD = {"id": "201", "name": "Player H"}
DROP = {"id": "202", "name": "Player I"}
NO_GAIN = "no add: no free agent stands to gain from tonight's events"
NO_DROP = "no add: nobody on the droppable list can be dropped, and no open spot"


def settings(store, league, name, account="roto", team="3", teams=12, day=date(2026, 12, 4)):
    info = {
        "league_id": league,
        "team_id": team,
        "name": name,
        "account": account,
        "scoring": account,
        "num_teams": teams,
    }
    store.cache_answer(league, day, f"settings:{team}", json.dumps(info))


def decision(store, league, reason=None, add=None, drop=None, minutes=0, fdate=NIGHT, **over):
    payload = {"league": league, "fdate": fdate, "add": add, "drop": drop, "reason": reason}
    log(store, "adds_decision", {**payload, "outcome": "shadow", **over}, minutes, "roto")


def test_every_league_comes_from_the_cached_settings_roto_first_then_by_name(store):
    settings(store, "2002", "league b")
    settings(store, "2001", "League A")
    settings(store, "1001", "League H", account="h2h", teams=None)
    settings(store, "1001", "League H old name", account="h2h", day=date(2026, 12, 1))
    store.cache_answer("2003", date(2026, 12, 4), "settings:4", "not json")
    store.cache_answer("2004", date(2026, 12, 4), "settings:4", '{"name": "no ids"}')
    log(store, "league_pass", {"league": "1005", "fdate": FD, "moves": []})  # an event only
    cp = build(store)
    assert [(v.account, v.league, v.name, v.scoring) for v in cp.leagues] == [
        ("roto", "2001", "League A", "roto"),
        ("roto", "2002", "league b", "roto"),
        ("h2h", "1005", "League 1005", "h2h"),
        ("h2h", "1001", "League H", "h2h"),
    ]
    assert cp.leagues[0].teams == 12 and cp.leagues[3].teams is None
    assert cp.league("h2h", "1001").name == "League H" and cp.league("roto", "1001") is None


def test_a_league_named_by_events_keeps_the_name_an_event_gave_it(store):
    log(store, "plan_detail", detail([SIT, START], league="1002", name="League 2"))
    log(store, "lineup_write", {"league": "1002", "fdate": FD, "verified": True}, minutes=1)
    (v,) = build(store).leagues
    assert v.name == "League 2" and v.lineup[0].league_name == "League 2"


def test_settings_name_the_cards_too(store):
    settings(store, "1001", "League From Settings", account="h2h")
    log(store, "plan_detail", detail([SIT, START], name="League Old"))
    assert build(store).cards[0].league_name == "League From Settings"


def test_the_night_is_the_latest_fantasy_date_the_watch_decided_on(store):
    log(store, "adds_pass", {"fdate": "2026-12-02", "result": "ok"}, -60, "roto")
    log(store, "adds_pass", {"fdate": NIGHT, "result": "ok"}, 0, "roto")
    log(store, "adds_pass", {"fdate": NIGHT, "result": "page_budget", "reason": "out"}, 5, "roto")
    log(store, "adds_pass", {"fdate": "2026-12-04", "result": "page_reserve"}, 9, "roto")
    decision(store, "2001", NO_GAIN, fdate="2026-12-02")
    decision(store, "2001", NO_GAIN, minutes=1)
    n = build(store).night
    assert (n.fdate, n.passes, n.last_result, n.last_reason) == (
        date(2026, 12, 3),
        2,
        "page_budget",
        "out",
    )
    assert n.last_at == (NOW - timedelta(hours=2, minutes=-5)).astimezone(TZ)


def test_no_watch_decision_is_no_night(store):
    n = build(store).night
    assert (n.fdate, n.passes, n.last_at, n.last_result) == (None, 0, None, None)


def test_a_nights_passes_without_an_add_are_grouped_by_reason_latest_first(store):
    settings(store, "2001", "League A")
    decision(store, "2001", NO_GAIN, minutes=0)
    decision(store, "2001", NO_GAIN, minutes=20)
    decision(store, "2001", NO_DROP, minutes=40)
    decision(store, "2001", NO_DROP, minutes=60)
    decision(store, "2001", NO_DROP, minutes=80)
    decision(store, "2001", None, minutes=90)
    decision(store, "2001", NO_GAIN, minutes=0, fdate="2026-12-02")  # another night
    (v,) = build(store).leagues
    assert [(g.reason, g.count, g.plain) for g in v.no_adds] == [
        ("no reason given", 1, "no reason given"),
        (NO_DROP, 3, "no droppable player"),
        (NO_GAIN, 2, "no free agent gained"),
    ]
    g = v.no_adds[1]
    assert (g.last - g.first) == timedelta(minutes=40)
    assert v.adds == () and not v.unread


def test_the_nights_waiver_players_worth_a_claim_show_once_each_as_first_seen(store):
    settings(store, "2001", "League A")
    portis = {"name": "Bobby Portis", "team": "MIL", "clears": "2026-12-05", "out": "Myles Turner"}
    bare = {"name": "Player W"}  # a record with neither date, team nor absence
    decision(store, "2001", NO_GAIN, minutes=0, claims=[portis])
    decision(store, "2001", NO_GAIN, minutes=20, claims=[{**portis, "name": "bobby  PORTIS"}, bare])
    decision(store, "2001", NO_GAIN, minutes=0, fdate="2026-12-02", claims=[{"name": "Old"}])
    (v,) = build(store).leagues
    first, second = v.claims
    assert (first.player, first.team, first.clears, first.out) == (
        "Bobby Portis",
        "MIL",
        date(2026, 12, 5),
        "Myles Turner",
    )
    assert first.at == NOW - timedelta(hours=2)
    assert first.line == "worth a claim: Bobby Portis (clears Dec 5)"
    assert (second.line, second.team, second.out) == ("worth a claim: Player W", "", "")


@pytest.mark.parametrize(
    ("reason", "plain"),
    [
        ("could not read Yahoo: team 9/1: missing table#statTable0", "could not read Yahoo"),
        (NO_DROP, "no droppable player"),
        (NO_GAIN, "no free agent gained"),
        ("no add: 2 adds in this league today, cap 2", "cap reached"),
        ("no add: one good night, no role change", "one good night, no role change"),
        ("no add, Claude's choice rejected: no source backs it", "no verified source"),
    ],
)
def test_a_no_add_reason_reads_in_plain_words(reason, plain):
    assert model.plain_reason(reason) == plain


def test_a_league_the_watch_could_not_read_last_is_unread(store):
    settings(store, "2001", "League A")
    decision(store, "2001", NO_GAIN, minutes=0)
    decision(store, "2001", "could not read Yahoo: team 2001/3: missing x", minutes=5)
    assert build(store).leagues[0].unread
    decision(store, "2001", NO_GAIN, minutes=9)
    assert not build(store).leagues[0].unread


def test_a_nights_adds_are_its_cards_and_count_against_the_cap(store):
    settings(store, "2001", "League A")
    decision(store, "2001", "starts", ADD, None, minutes=0)
    decision(store, "2001", "starts more", {"id": "203", "name": "Player K"}, DROP, minutes=30)
    decision(store, "2001", "no add: 2 adds in this league today, cap 2", minutes=40)
    decision(
        store,
        "2001",
        "x",
        {"id": "204", "name": "P"},
        None,
        minutes=50,
        outcome="not sent: yielded to a lineup check",
    )
    decision(store, "2001", "x", {"id": "205", "name": "Q"}, None, minutes=55, outcome="saved", sent=True)  # fmt: skip
    decision(store, "2001", "old", {"id": "206", "name": "R"}, None, fdate="2026-12-01")
    log(store, "add_drop", {"league": "2001", "fdate": NIGHT, "add": "207", "posts": 1}, 60, "roto")  # fmt: skip
    log(store, "add_drop", {"league": "2001", "fdate": NIGHT, "add": "208", "posts": 0}, 61, "roto")  # fmt: skip
    cp = build(store)
    (v,) = cp.leagues
    assert [c.add.name for c in v.adds] == ["Q", "P", "Player K", "Player H"]  # latest first
    assert v.adds_used == 2 + 1 + 1  # two shadow adds, one sent, one supervised that posted
    assert [c.add.name for c in v.history] == ["R"]
    assert cp.adds_cap == model.ADDS_CAP
    assert v.cards == (*v.adds, *v.lineup, *v.history)


def test_the_lineup_is_the_plans_from_today_on_and_the_rest_is_history(store):
    log(store, "plan_detail", detail([SIT], fdate="2026-12-05"))
    log(store, "plan_detail", detail([SIT, START]))
    log(store, "plan_detail", detail([START], fdate="2026-12-04"))  # today
    log(store, "plan_detail", detail([SHIFT], fdate="2026-12-03"))  # past: history
    (v,) = build(store).leagues
    assert [c.fdate.isoformat() for c in v.lineup] == ["2026-12-04", "2026-12-05", FD]
    assert [c.fdate.isoformat() for c in v.history] == ["2026-12-03"]


def test_the_last_lineup_pass_names_its_problems_and_a_skipped_one_is_passed_over(store):
    settings(store, "1001", "League H", account="h2h")
    problems = ["sat below the top-150 floor", "SG behind games-played pace"]
    log(store, "league_pass", {"league": "1001", "fdate": "2026-12-05", "problems": []}, 0)
    log(store, "league_pass", {"league": "1001", "fdate": FD, "problems": problems}, 5)
    log(store, "league_pass", {"league": "1001", "fdate": FD, "skipped": "no games"}, 9)
    (v,) = build(store).leagues
    assert v.last_pass.problems == tuple(problems) and v.last_pass.fdate == date(2026, 12, 6)
    settings(store, "1002", "League Q", account="h2h")
    assert build(store).league("h2h", "1002").last_pass is None


def test_a_leagues_events_are_its_own_account_s_even_with_the_same_id(store):
    log(store, "league_pass", {"league": "1001", "fdate": FD, "problems": ["h2h one"]}, 0)
    log(store, "league_pass", {"league": "1001", "fdate": FD, "problems": ["roto one"]}, 5, "roto")
    cp = build(store)
    assert cp.league("h2h", "1001").last_pass.problems == ("h2h one",)
    assert cp.league("roto", "1001").last_pass.problems == ("roto one",)


def test_the_droppable_list_is_the_roto_leagues_own_or_none_when_unreadable(store):
    settings(store, "2001", "League A")
    settings(store, "2002", "League B")
    settings(store, "1001", "League H", account="h2h", team="9")
    rows = [
        Droppable(1, "2001", "Player M", "owner", date(2026, 12, 9)),
        Droppable(2, "2002", "Player N", "agent"),
        Droppable(3, "1001", "Player O", "owner"),  # an H2H league has no adds
    ]
    cp = model.build(
        model.snapshot(store, status(), NOW, TZ, droppable=rows, adds_cap=1, on_ac=lambda: True)
    )
    assert [d.player for d in cp.league("roto", "2001").droppable] == ["Player M"]
    assert cp.league("h2h", "1001").droppable == () and cp.adds_cap == 1
    gone = model.build(model.snapshot(store, status(), NOW, TZ, droppable=None, on_ac=lambda: True))
    assert gone.league("roto", "2001").droppable is None


# -- what an add was decided on ------------------------------------------------------------


def inputs(**over) -> dict:
    raw = {
        "events": [
            {
                "key": "e1",
                "kind": "starter_out",
                "player": "Player J",
                "team": "AAA",
                "reason": "out tonight",
            },  # fmt: skip
            {
                "key": "e2",
                "kind": "trending",
                "player": "Player H",
                "team": "AAA",
                "reason": "adds up",
            },  # fmt: skip
            {
                "key": "e3",
                "kind": "breakout",
                "player": "Player Z",
                "team": "CCC",
                "reason": "other",
            },  # fmt: skip
        ],
        "candidates": [
            {
                "id": "201",
                "name": "Player H",
                "team": "AAA",
                "positions": ["SG", "SF"],
                "status": None,
                "news": "starts",
                "percent_rostered": 12.0,
                "percent_rostered_change": 4.0,
                "rank_season": 180,
                "rank_last14": 60,
                "events": ["e1", "e2"],
                "tonight": "30 min, 18 pts",
            },
            {"id": "209", "name": "Player Z", "events": ["e3"]},
        ],  # fmt: skip
        "droppable": [
            {
                "id": "202",
                "name": "Player I",
                "team": "BBB",
                "slot": "BN",
                "status": "GTD",
                "game": {"tip": "2026-12-04T01:00:00+00:00", "opponent": "@DDD"},
                "rank_current": 250,
                "rank_last14": 300,
                "rank_preseason": 120,
            },
        ],  # fmt: skip
        "open_spot": False,
        "posts": [
            {
                "source": "bluesky",
                "author": "Analyst",
                "posted_at": "2026-12-04T02:00:00+00:00",
                "url": "https://example.com/p/1",
                "players": ["Player J"],
                "untrusted_text": "J out",
            },
            {
                "source": "reddit",
                "author": "Fan",
                "posted_at": "bad",
                "url": "javascript:alert(1)",
                "players": ["Player H"],
                "untrusted_text": "H <starts>",
            },
            {
                "source": "x",
                "author": "Other",
                "posted_at": None,
                "url": "https://x.example/2",
                "players": ["Player Z"],
                "untrusted_text": "about Z",
            },
        ],  # fmt: skip
    }
    return {**raw, **over}


def test_an_add_card_carries_what_claude_decided_it_on(store):
    decision(store, "2001", "starts", ADD, DROP, inputs=inputs())
    i = build(store).cards[0].inputs
    assert (i.add.name, i.add.where, i.add.rank_season, i.add.rank_l14) == (
        "Player H",
        "SG, SF",
        180,
        60,
    )
    assert (i.add.rostered, i.add.rostered_change, i.add.tonight) == (12.0, 4.0, "30 min, 18 pts")
    assert (i.drop.name, i.drop.where, i.drop.status, i.drop.rank_season) == (
        "Player I",
        "BN",
        "GTD",
        250,
    )
    assert i.drop.opponent == "@DDD" and i.drop.tip == datetime(2026, 12, 4, 2, 0, tzinfo=TZ)
    assert [e.player for e in i.events] == ["Player J", "Player H"] and i.trending
    # the posts about the add or the events it acted on; a link only when http(s)
    assert [(p.author, p.url) for p in i.posts] == [
        ("Analyst", "https://example.com/p/1"),
        ("Fan", None),
    ]
    assert i.posts[0].at == datetime(2026, 12, 4, 3, 0, tzinfo=TZ) and i.posts[1].at is None
    assert (i.offered, i.open_spot) == (2, False)


def test_an_add_card_carries_each_sides_bbm_lines_with_their_read_time(store):
    today = {
        "ref": "201:today", "read_at": "2026-12-04T01:30:00+00:00", "value": 0.42, "rank": 95,
        "games": 1, "minutes": 33.0, "line": "14.2 pts", "tags": ["Josh: Buy"],
    }  # fmt: skip
    ros = {"ref": "202:ros", "value": "junk", "rank": True, "minutes": False, "line": None}
    ros["tags"] = "junk"
    raw = inputs()
    raw["candidates"][0] |= {"bbm_today": today, "bbm_ros": "junk"}
    raw["droppable"][0] |= {"bbm_ros": ros}
    decision(store, "2001", "starts", ADD, DROP, inputs=raw)
    i = build(store).cards[0].inputs
    assert i.add.bbm == (
        model.BbmView(
            "today", 33.0, "14.2 pts", datetime(2026, 12, 4, 2, 30, tzinfo=TZ), ("Josh: Buy",)
        ),
    )  # fmt: skip
    assert i.drop.bbm == (model.BbmView("ros", None, "", None),)
    assert not {"value", "rank"} & set(vars(i.add.bbm[0]))  # one league's: never on the card


def test_inputs_read_leniently_when_a_part_is_missing(store):
    raw = {"candidates": [{"id": "999"}, "junk"], "droppable": ["junk"], "open_spot": True}
    decision(store, "2001", "x", ADD, None, inputs=raw)
    i = build(store).cards[0].inputs
    assert (i.add, i.drop, i.events, i.posts, i.offered, i.open_spot) == (
        None,
        None,
        (),
        (),
        1,
        True,
    )
    assert not i.trending
    decision(store, "2002", "x", ADD, DROP, inputs=inputs(droppable=[{"id": "202", "game": None}]))
    side = build(store).league("roto", "2002").adds[0].inputs.drop
    assert (side.name, side.opponent, side.tip, side.rank_season) == ("", None, None, None)


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://example.com/a", True),
        ("http://example.com/a", True),
        ("javascript:alert(1)", False),
        ("//example.com/a", False),
        ("https:///nohost", False),
        ("https://[x", False),  # urlsplit refuses it
        (None, False),
        (7, False),
    ],
)
def test_a_post_link_is_kept_only_when_it_is_http_or_https_with_a_host(url, kept):
    assert model._safe_url(url) == (url if kept else None)


# -- the sources an add cited -------------------------------------------------------------------

NEWS = "https://www.news.example.com/j-out"


def sources() -> list:
    return [
        {"kind": "post", "ref": "https://example.com/p/1", "says": "J <out>", "verified": True},
        {"kind": "web", "ref": NEWS, "says": "out two weeks", "verified": True},
        {"kind": "web", "ref": "https://made.example/up", "says": "invented", "verified": False},
        {"kind": "web", "ref": "javascript:alert(1)", "says": "no link", "verified": False},
        {"kind": "projection", "ref": "201:ros", "says": "30 mpg", "verified": True},
        {"kind": "post", "ref": "https://x.example/9", "says": "not in inputs"},
        {"kind": "web", "ref": "https://[x", "says": "urlsplit refuses it"},
        "junk",
    ]


def test_an_add_card_lists_its_sources_as_checked_with_who_when_and_a_safe_link(store):
    web = [{"kind": "search", "url": NEWS, "title": "J out"}, "junk", {"url": "u", "title": ""}]
    decision(
        store, "2001", "starts", ADD, DROP, inputs=inputs(), sources=sources(),
        drop_reason="weakest on the list", web=web,
    )  # fmt: skip
    card = build(store).cards[0]
    assert card.drop_reason == "weakest on the list"
    post, page, invented, bad, projection, unknown, refused = card.sources
    assert (post.kind, post.by, post.verified, post.url) == (
        "post",
        "Analyst",
        True,
        "https://example.com/p/1",
    )
    assert post.at == datetime(2026, 12, 4, 3, 0, tzinfo=TZ) and post.says == "J <out>"
    assert (page.by, page.title, page.url, page.at) == ("news.example.com", "J out", NEWS, None)
    assert (invented.by, invented.verified, invented.title) == ("made.example", False, "")
    assert (bad.url, bad.by) == (None, "javascript:alert(1)")  # no link, never clickable
    assert (projection.by, projection.url, projection.verified) == ("201:ros", None, True)
    assert (unknown.by, unknown.verified) == ("x.example", False)
    assert (refused.url, refused.by) == (None, "https://[x")  # no link, and no crash


def test_an_add_logged_before_sources_were_kept_has_none_to_show(store):
    decision(store, "2001", "starts", ADD, DROP, inputs=inputs())
    card = build(store).cards[0]
    assert card.sources is None and card.drop_reason is None
    decision(store, "2002", "starts", ADD, DROP, sources=[])
    assert build(store).league("roto", "2002").adds[0].sources == ()


def test_the_minutes_history_line_of_the_add_comes_with_its_basis(store):
    line = "+7.9 min, +3.0 pts per game over 6 games without Player J (vs 20 with), medium"
    gains = {"basis": "learned", "note": "n", "lines": ["Player Q: +1 min", f"Player H: {line}"]}
    events = inputs()["events"]
    raw = inputs(
        events=[
            {**events[0], "gains": gains},
            {**events[1], "gains": {"basis": "odd", "lines": [f"PLAYER H: {line}", 3]}},
        ]
    )
    decision(store, "2001", "starts", ADD, DROP, inputs=raw)
    first, second = build(store).cards[0].inputs.events
    assert (first.history, first.basis) == (line, "from the games they missed")
    assert (second.history, second.basis) == (line, None)  # by name, case aside
    other = {**events[0], "gains": {"basis": "learned", "lines": ["Player Q: +1 min"]}}
    decision(store, "2002", "x", ADD, DROP, inputs=inputs(events=[other, events[1]]))
    no_line = build(store).league("roto", "2002").adds[0].inputs.events
    assert [(e.history, e.basis) for e in no_line] == [(None, None), (None, None)]


# -- lineup saves no plan card covers --------------------------------------------------------


def write(store, minutes, verified=True, attempt=1, fdate=FD, moves=(SIT, START), league="1001"):
    payload = {"league": league, "fdate": fdate, "attempt": attempt, "verified": verified}
    log(store, "lineup_write", {**payload, "moves": list(moves)}, minutes)


def test_a_verified_save_without_a_plan_card_is_an_on_yahoo_entry_in_its_league(store):
    write(store, 0)
    write(store, 5, verified=False, attempt=2, moves=[SHIFT])  # not kept, never confirmed
    write(store, 9, verified=False, attempt=3, moves=[SHIFT], fdate="2026-12-05")
    log(
        store, "lineup_write_confirmed", {"league": "1001", "fdate": "2026-12-05", "attempt": 3}, 12
    )
    log(store, "lineup_write_confirmed", {"league": "1001", "fdate": FD, "attempt": 9}, 13)
    (v,) = build(store).leagues
    assert [(s.fdate.isoformat(), [m.name for m in s.moves]) for s in v.saves] == [
        ("2026-12-05", ["Player C"]),  # confirmed after a slow re-read
        (FD, ["Player A", "Player B"]),
    ]
    assert v.cards == () and v.saves[0].at > v.saves[1].at


def test_a_save_a_live_card_already_tags_is_not_listed_twice(store):
    write(store, -10, moves=[SHIFT])  # an earlier save, before this plan: still its own entry
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    write(store, 0)
    log(store, "plan_detail", detail([SIT], league="1002", name="League 2"))  # shadow
    write(store, 0, league="1002", moves=[SIT])  # a shadow card covers nothing, even its pass's
    cp = build(store)
    assert cp.league("h2h", "1001").lineup[0].outcome == "on_yahoo"
    assert [[m.name for m in s.moves] for s in cp.league("h2h", "1001").saves] == [["Player C"]]
    assert len(cp.league("h2h", "1002").saves) == 1


def test_a_later_pass_save_whose_plan_detail_failed_is_listed_beside_an_earlier_saved_card(
    store,
):
    # one pass (one `at`): the plan and its save; a later pass on the same date saves without
    # a plan card, since its plan_detail failed (#71)
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    write(store, 0)
    log(store, "plan_detail_failed", {"league": "1001", "fdate": FD, "error": "x"}, 30)
    write(store, 30, moves=[SHIFT])
    write(store, 60)  # the card's own moves again, in a later pass: still its own entry
    v = build(store).leagues[0]
    assert v.lineup[0].outcome == "on_yahoo"
    assert [[m.name for m in s.moves] for s in v.saves] == [
        ["Player A", "Player B"],
        ["Player C"],
    ]


def test_a_plan_card_is_saved_only_by_a_save_of_its_own_pass(store):
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    write(store, 30)  # the same moves, a later pass whose plan_detail failed
    v = build(store).leagues[0]
    assert v.lineup[0].outcome == "not_sent" and len(v.saves) == 1


@pytest.mark.parametrize("confirmed", [False, True])
def test_a_card_whose_rejected_plan_was_replanned_and_saved_is_on_yahoo_with_the_retrys_moves(
    store, confirmed
):
    # attempt 1 rejected; the retry of the same pass re-planned and Yahoo kept other moves,
    # verified on its response or confirmed by the re-read (#66)
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    write(store, 0, verified=False)
    write(store, 0, verified=not confirmed, attempt=2, moves=[START])
    if confirmed:
        log(store, "lineup_write_confirmed", {"league": "1001", "fdate": FD, "attempt": 2})
    v = build(store).leagues[0]
    (card,) = v.lineup
    assert card.outcome == "on_yahoo" and not card.rejected
    assert [m.name for m in card.retried] == ["Player B"]
    assert [m.name for m in card.moves] == ["Player A", "Player B"]  # the plan Yahoo rejected
    assert [m.name for m in card.shown_moves] == ["Player B"]
    assert v.saves == ()


def test_a_retry_cards_roster_is_the_one_yahoo_kept(store):
    # the plan's rows are the rejected plan's lineup; a retry logged before #120 has only its
    # moves, so the card's roster is the one the pass read with them applied (#114)
    idle = {"id": "104", "name": "Player D", "from": "SG", "to": "SG"}
    log(
        store,
        "plan_detail",
        detail([SIT, START], shadow=False, rows=[*map(row, [SIT, START, idle])]),
    )
    write(store, 0, verified=False)
    write(store, 0, attempt=2, moves=[START])
    (card,) = build(store).leagues[0].lineup
    assert [(r.name, r.before, r.after) for r in card.rows] == [
        ("Player A", "PG", "PG"),
        ("Player B", "BN", "PG"),
        ("Player D", "SG", "SG"),
    ]
    assert [r.name for r in card.rows if r.changed] == ["Player B"]


def test_a_retry_move_the_plan_also_made_has_no_plan_reason_since_it_may_name_a_move_not_kept(
    store,
):
    # the plan benched A for B; the retry kept A's sit with C taking PG, so A's plan reason
    # (which can name B) would state a pairing Yahoo didn't keep (#119 C1)
    take = {"id": "103", "name": "Player C", "from": "BN", "to": "PG"}
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    write(store, 0, verified=False)
    write(store, 0, attempt=2, moves=[SIT, take])
    (card,) = build(store).leagues[0].lineup
    assert [(m.name, m.reason) for m in card.retried] == [("Player A", None), ("Player C", None)]
    assert [m.reason for m in card.moves] == ["reason for Player A", "reason for Player B"]


# The first save kept A's sit and B's start; the re-planned retry sat X and started Y (#120).
SIT_X = {"id": "105", "name": "Player X", "from": "SG", "to": "BN"}
START_Y = {"id": "106", "name": "Player Y", "from": "BN", "to": "SG"}
LANDED = {**SIT, "from": "BN"}, {**START, "from": "PG"}  # the retry read them where they landed


def replanned(store, retry_at=0) -> None:
    """A plan of four moves, rejected; the retry's own detail; its save of the other two."""
    log(store, "plan_detail", detail([SIT, START, SIT_X, START_Y], shadow=False))
    write(store, 0, verified=False, moves=[SIT, START, SIT_X, START_Y])
    retry = detail([SIT_X, START_Y], shadow=False)
    retry["rows"] += [row(m) for m in LANDED]
    retry["reasons"] = {"105": "out: O", "106": "fills in for Player X (out: O)"}
    log(store, "retry_detail", retry, retry_at)
    write(store, 0, attempt=2, moves=[SIT_X, START_Y])


def test_a_retry_cards_roster_folds_the_retrys_own_rows_so_a_landed_first_move_shows(store):
    # A and B moved in the rejected first save and the retry didn't repeat them: only the
    # retry's own rows say where they are
    replanned(store)
    (card,) = build(store).leagues[0].lineup
    assert card.outcome == "on_yahoo"
    assert sorted((r.name, r.before, r.after) for r in card.rows) == [
        ("Player A", "PG", "BN"),
        ("Player B", "BN", "PG"),
        ("Player X", "SG", "BN"),
        ("Player Y", "BN", "SG"),
    ]


def test_a_retry_cards_kept_moves_carry_the_retrys_own_reasons(store):
    replanned(store)
    (card,) = build(store).leagues[0].lineup
    assert [(m.name, m.reason) for m in card.retried] == [
        ("Player X", "out: O"),
        ("Player Y", "fills in for Player X (out: O)"),
    ]
    assert [m.reason for m in card.moves][:1] == ["reason for Player A"]  # the plan's own


def test_a_retry_detail_of_another_pass_is_not_this_cards(store):
    replanned(store, retry_at=30)
    (card,) = build(store).leagues[0].lineup
    assert [m.reason for m in card.retried] == [None, None]
    assert {r.name for r in card.rows if r.changed} == {"Player X", "Player Y"}


def test_a_retry_yahoo_rejected_too_keeps_the_plans_roster_and_moves(store):
    # the retry re-planned Y onto the bench and Yahoo rejected it as well: the card is the
    # rejected plan, its roster as planned
    log(store, "plan_detail", detail([SIT, START, SIT_X, START_Y], shadow=False))
    write(store, 0, verified=False, moves=[SIT, START, SIT_X, START_Y])
    retry = detail([SIT_X], shadow=False)
    retry["rows"] += [row(m) for m in (*LANDED, {**START_Y, "to": "BN"})]
    log(store, "retry_detail", retry)
    write(store, 0, verified=False, attempt=2, moves=[SIT_X])
    (card,) = build(store).leagues[0].lineup
    assert card.outcome == "rejected" and card.retried == ()
    assert ("Player Y", "BN", "SG") in {(r.name, r.before, r.after) for r in card.rows}


# The first save of four moves was rejected; the re-read found A's sit and B's start kept,
# and the re-plan found nothing more to change (Y is locked in SG), so no second save went out
# (#122). The re-read's rows say where each player is and his lock.
LANDED_REASONS = {"101": "out: O", "102": "fills in for Player A (out: O)"}


def landed(store, moves=(SIT, START), at=0) -> None:
    """A plan of four moves, rejected; the re-read's detail of the moves Yahoo kept."""
    log(store, "plan_detail", detail([SIT, START, SIT_X, START_Y], shadow=False))
    write(store, 0, verified=False, moves=[SIT, START, SIT_X, START_Y])
    kept = detail(list(moves), shadow=False)
    kept["rows"] = [row(m) for m in (SIT, START)] + [
        row({**m, "to": m["from"]}, locked=m is SIT_X, status="O" if m is SIT_X else None)
        for m in (SIT_X, START_Y)
    ]
    kept["reasons"] = {i: r for i, r in LANDED_REASONS.items() if i in {m["id"] for m in moves}}
    log(store, "landed_detail", kept, at)
    log(store, "league_pass", {"league": "1001", "fdate": FD, "wrote": True, "moves": []}, at)


def test_a_rejected_save_whose_landed_part_was_enough_is_partly_on_yahoo(store):
    landed(store)
    v = build(store).leagues[0]
    (card,) = v.lineup
    assert card.outcome == "on_yahoo" and card.partial and not card.rejected
    assert [(m.name, m.reason) for m in card.shown_moves] == [
        ("Player A", "out: O"),
        ("Player B", "fills in for Player A (out: O)"),
    ]
    assert [m.name for m in card.moves] == ["Player A", "Player B", "Player X", "Player Y"]
    assert v.saves == ()  # the card covers its save


def test_a_partly_saved_cards_roster_is_the_one_yahoo_kept(store):
    # the plan's rows would fold X's sit and Y's start, which Yahoo did not keep
    landed(store)
    (card,) = build(store).leagues[0].lineup
    assert sorted((r.name, r.before, r.after) for r in card.rows) == [
        ("Player A", "PG", "BN"),
        ("Player B", "BN", "PG"),
        ("Player X", "SG", "SG"),
        ("Player Y", "BN", "BN"),
    ]


def test_a_partly_saved_cards_roster_has_the_re_reads_locks_and_statuses(store):
    # the plan's rows are the page read before the save: X neither locked nor out there
    landed(store)
    (card,) = build(store).leagues[0].lineup
    x = next(r for r in card.rows if r.name == "Player X")
    assert (x.after, x.locked, x.status) == ("SG", True, "O")


def test_a_landed_detail_with_no_kept_move_leaves_the_card_rejected(store):
    # Yahoo kept nothing and the re-read needed nothing: the plan was rejected, not saved
    landed(store, moves=())
    v = build(store).leagues[0]
    (card,) = v.lineup
    assert card.outcome == "rejected" and not card.partial and card.retried == ()
    assert v.saves == ()


def test_a_landed_detail_of_another_pass_is_not_this_cards(store):
    landed(store, at=30)
    (card,) = build(store).leagues[0].lineup
    assert card.outcome == "rejected" and not card.partial and card.retried == ()


def test_a_rejected_save_logged_before_122_still_reads_rejected(store):
    log(store, "plan_detail", detail([SIT, START, SIT_X, START_Y], shadow=False))
    write(store, 0, verified=False, moves=[SIT, START, SIT_X, START_Y])
    log(store, "league_pass", {"league": "1001", "fdate": FD, "wrote": True, "moves": []})
    (card,) = build(store).leagues[0].lineup
    assert card.outcome == "rejected" and not card.partial
    assert {(r.name, r.after) for r in card.rows} >= {("Player X", "BN"), ("Player Y", "SG")}


def test_a_card_saved_after_a_retry_is_not_partly_saved(store):
    replanned(store)
    (card,) = build(store).leagues[0].lineup
    assert card.outcome == "on_yahoo" and card.retried and not card.partial


def test_a_card_whose_retry_saved_the_same_moves_is_on_yahoo_once(store):
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    write(store, 0, verified=False)
    write(store, 0, attempt=2, moves=[START, SIT])
    v = build(store).leagues[0]
    assert v.lineup[0].outcome == "on_yahoo" and v.saves == ()
    assert v.lineup[0].retried == () and v.lineup[0].shown_moves == v.lineup[0].moves


def test_each_live_card_is_saved_by_its_own_leagues_save(store):
    log(store, "plan_detail", detail([SIT, START], shadow=False))
    log(store, "plan_detail", detail([SIT], league="1002", name="League 2", shadow=False))
    write(store, 0)
    write(store, 0, moves=[SIT], league="1002")
    cp = build(store)
    assert [c.outcome for c in cp.cards] == ["on_yahoo", "on_yahoo"]
    assert all(v.saves == () for v in cp.leagues)


# --- the night's sources (#74) -----------------------------------------------------------

X_OK = {"source": "X", "status": "ok", "count": 35, "reason": ""}
X_DOWN = {"source": "X", "status": "failed", "count": 0, "reason": "could not read @a: HTTP 503"}
REDDIT_OFF = {"source": "Reddit", "status": "off", "count": 0, "reason": "no API key"}
BLUESKY_NONE = {"source": "Bluesky", "status": "not configured", "count": 0, "reason": ""}


def health_lines(store, fdate, lines, minutes):
    log(store, "adds_sources", {"fdate": fdate, "sources": lines}, minutes, "roto")


def test_the_nights_sources_show_each_latest_line_and_any_failure_earlier_that_night(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "no add"}, 0, "roto")
    health_lines(store, "2026-12-05", [X_DOWN], minutes=-60)  # another night: not this one's
    health_lines(store, FD, [X_DOWN, REDDIT_OFF, BLUESKY_NONE], minutes=0)
    health_lines(store, FD, [X_DOWN, REDDIT_OFF, BLUESKY_NONE], minutes=15)
    health_lines(store, FD, [X_OK, REDDIT_OFF, BLUESKY_NONE, {"source": "BBM"}], minutes=30)
    cp = build(store)
    got = {v.health.source: v for v in cp.source_health}
    assert [v.health.line for v in cp.source_health] == [
        "X: 35 posts",
        "Reddit: off: no API key",
        "Bluesky: not configured",
    ]
    x = got["X"]
    assert x.at == (NOW - timedelta(hours=2, minutes=-30)).astimezone(TZ)
    assert [(f.line, f.passes) for f in x.earlier] == [
        ("X: failed: could not read @a: HTTP 503", 2)
    ]
    assert x.earlier[0].last == (NOW - timedelta(hours=2, minutes=-15)).astimezone(TZ)
    assert got["Reddit"].health.failing and got["Reddit"].earlier == ()  # the same line all night


def test_earlier_lines_name_only_failures_latest_first_and_a_source_read_last_goes_last(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "no add"}, 0, "roto")
    x_few = {**X_OK, "count": 3}
    x_cap = {**X_DOWN, "status": "off", "reason": "monthly budget reached"}
    health_lines(store, FD, [x_few, BLUESKY_NONE], minutes=0)  # an ok line: never "earlier"
    health_lines(store, FD, [X_DOWN], minutes=10)
    health_lines(store, FD, [x_cap], minutes=20)
    health_lines(store, FD, [X_OK], minutes=30)
    cp = build(store)
    assert [v.health.source for v in cp.source_health] == ["X", "Bluesky"]  # Bluesky read at 0 only
    assert [f.line for f in cp.source_health[0].earlier] == [
        "X: off: monthly budget reached",
        "X: failed: could not read @a: HTTP 503",
    ]


def test_without_a_decided_night_the_sources_are_the_latest_nights(store):
    health_lines(store, "2026-12-05", [X_DOWN], minutes=0)
    health_lines(store, FD, [X_OK], minutes=10)
    assert [v.health.line for v in build(store).source_health] == ["X: 35 posts"]


def test_no_source_line_means_no_sources(store):
    assert build(store).source_health == ()


def test_cockpit_shows_tonights_sources_before_tonights_first_decision(store):
    """V1-1: tonight's passes read the sources before any of them decides."""
    yesterday, tonight = "2026-12-05", "2026-12-06"
    log(
        store,
        "adds_decision",
        {"league": "2001", "fdate": yesterday, "reason": "no add"},
        0,
        "roto",
    )
    reddit = {"source": "Reddit", "status": "ok", "count": 4, "reason": ""}
    health_lines(store, yesterday, [reddit], minutes=0)
    health_lines(store, tonight, [REDDIT_OFF], minutes=30)
    cp = build(store)
    assert cp.night.fdate == date.fromisoformat(yesterday)
    assert [v.health.line for v in cp.source_health] == ["Reddit: off: no API key"]


def test_a_decided_night_newer_than_every_source_read_carries_their_lines_as_status_does(store):
    """#107: the cockpit shows what ``lineups status`` shows, marked from an earlier night."""
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "no add"}, 0, "roto")
    health_lines(store, "2026-12-05", [X_OK], minutes=0)
    assert [(v.health.line, v.carried) for v in build(store).source_health] == [
        ("X: 35 posts", True)
    ]


def test_a_source_tonights_first_pass_did_not_read_keeps_last_nights_line(store):
    """V2-2: last night every pass read Reddit as off; tonight's first pass stopped after X."""
    yesterday, tonight = "2026-12-05", "2026-12-06"
    log(store, "adds_decision", {"league": "2001", "fdate": yesterday, "reason": "x"}, 0, "roto")
    health_lines(store, "2026-12-04", [BLUESKY_NONE], minutes=-60)  # two nights ago: still kept
    health_lines(store, yesterday, [X_DOWN, REDDIT_OFF], minutes=0)
    health_lines(store, tonight, [X_OK], minutes=30)  # stopped after X
    cp = build(store)
    assert [(v.health.line, v.carried) for v in cp.source_health] == [
        ("X: 35 posts", False),  # read tonight: last night's failure is not carried
        ("Reddit: off: no API key", True),
        ("Bluesky: not configured", True),  # #107: read within the week, as status keeps it
    ]
    reddit = cp.source_health[1]
    assert reddit.at == (NOW - timedelta(hours=2)).astimezone(TZ) and reddit.earlier == ()
    assert cp.source_health[0].earlier == ()


BBM_OK = {"source": "BBM", "status": "ok", "count": 2, "reason": "", "unit": "player"}
BBM_IDLE = {"source": "BBM", "status": "not read", "count": 0, "reason": "no add call"}
BBM_LOGIN = {"source": "BBM", "status": "off", "count": 0, "reason": "needs login"}


def test_a_later_pass_without_an_add_call_never_hides_tonights_bbm_read(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [X_OK, BBM_IDLE], minutes=0)
    health_lines(store, FD, [X_OK, BBM_OK], minutes=10)
    health_lines(store, FD, [X_OK, BBM_IDLE], minutes=20)
    got = {v.health.source: v for v in build(store).source_health}
    assert got["BBM"].health.line == "BBM: 2 players"
    assert got["BBM"].at == (NOW - timedelta(hours=2, minutes=-10)).astimezone(TZ)


def test_bbm_needing_login_stays_failing_after_a_pass_without_an_add_call(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [BBM_LOGIN], minutes=0)
    health_lines(store, FD, [BBM_IDLE], minutes=10)
    (bbm,) = build(store).source_health
    assert bbm.health.line == "BBM: off: needs login" and bbm.earlier == ()


def test_bbm_not_read_all_night_says_so(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [BBM_IDLE], minutes=0)
    health_lines(store, FD, [BBM_IDLE], minutes=10)
    (bbm,) = build(store).source_health
    assert bbm.health.line == "BBM: not read: no add call" and not bbm.health.failing


# -- one rule for status, the chat and the cockpit (#86, #107) ----------------------------

BBM_NONE = {"source": "BBM", "status": "not configured", "count": 0, "reason": ""}
BBM_FAILED = {"source": "BBM", "status": "failed", "count": 0, "reason": "HTTP 500"}


@pytest.mark.parametrize("last_night", [BBM_LOGIN, BBM_FAILED])
def test_tonights_not_read_bbm_never_hides_last_nights_failure_in_the_cockpit(store, last_night):
    """#86 V3-1: last night an add call found BBM logged out (or failing); tonight's passes
    made no add call yet. The cockpit carries last night's line, failing, as status does."""
    yesterday, tonight = "2026-12-05", "2026-12-06"
    health_lines(store, yesterday, [X_OK, last_night], minutes=0)
    health_lines(store, tonight, [X_OK, BBM_IDLE], minutes=30)
    health_lines(store, tonight, [X_OK, BBM_IDLE], minutes=40)
    got = {v.health.source: v for v in build(store).source_health}
    bbm = got["BBM"]
    assert bbm.carried and bbm.health.failing and bbm.at == at(0) and bbm.since == at(0)
    assert bbm.health == health.SourceHealth.from_json(last_night) and bbm.earlier == ()
    assert not got["X"].carried


def test_a_failure_nights_ago_stays_failing_through_nights_bbm_was_not_read(store):
    """#107: failed on one night, then two nights of passes without an add call."""
    health_lines(store, "2026-12-03", [BBM_LOGIN], minutes=-3 * 24 * 60)
    health_lines(store, "2026-12-04", [BBM_IDLE], minutes=-2 * 24 * 60)
    health_lines(store, "2026-12-05", [BBM_IDLE], minutes=-24 * 60)
    health_lines(store, "2026-12-06", [BBM_IDLE], minutes=0)
    (bbm,) = build(store).source_health
    assert bbm.carried and bbm.health.line == "BBM: off: needs login"
    assert bbm.at == at(-3 * 24 * 60)


def test_a_line_older_than_a_week_no_longer_stands(store):
    health_lines(store, "2026-11-26", [BBM_LOGIN], minutes=-8 * 24 * 60)
    health_lines(store, "2026-12-06", [BBM_IDLE], minutes=0)
    (bbm,) = build(store).source_health
    assert bbm.health.line == "BBM: not read: no add call" and not bbm.carried


def test_not_configured_then_not_read_says_not_read(store):
    """#86 V3-2: the owner set bbm_league_id; no add call since."""
    health_lines(store, "2026-12-05", [BBM_NONE], minutes=0)
    health_lines(store, "2026-12-06", [BBM_IDLE], minutes=30)
    (bbm,) = build(store).source_health
    assert bbm.health.line == "BBM: not read: no add call" and not bbm.carried


def test_the_carried_line_is_the_latest_of_the_night_before_not_its_first(store):
    """#86 V3-3: kills the mutant that carries the night before's first line."""
    yesterday, tonight = "2026-12-05", "2026-12-06"
    health_lines(store, yesterday, [X_OK, BBM_OK], minutes=0)
    health_lines(store, yesterday, [X_OK, BBM_LOGIN], minutes=10)
    health_lines(store, yesterday, [X_OK, BBM_IDLE], minutes=20)
    health_lines(store, tonight, [X_OK], minutes=30)
    got = {v.health.source: v for v in build(store).source_health}
    assert got["BBM"].carried and got["BBM"].health.line == "BBM: off: needs login"
    assert got["BBM"].at == at(10)


def test_a_carried_failure_is_failing_since_it_began_on_every_night_it_shows(store):
    """PR #113 F2: failing at 20:05 and 22:05 on 5 Dec; on 6 Dec BBM was not read."""

    def lines(fdate: str, day: int, hour: int, minute: int, line: dict) -> None:
        when = datetime(2026, 12, day, hour, minute, tzinfo=TZ)
        store.log("adds_sources", {"fdate": fdate, "sources": [line]}, when)

    def bbm(now: datetime) -> model.SourceHealthView:
        cp = model.build(model.snapshot(store, status(), now, TZ, on_ac=lambda: True))
        (v,) = cp.source_health
        assert health.read_when(v.since, cp.now, cp.fantasy_tz) == "Sat 5 Dec, 20:05"
        return v

    lines("2026-12-05", 5, 20, 5, BBM_LOGIN)
    lines("2026-12-05", 5, 22, 5, BBM_LOGIN)
    lines("2026-12-05", 5, 23, 30, BBM_IDLE)
    first = bbm(datetime(2026, 12, 6, 0, 30, tzinfo=TZ))  # still 5 Dec in Los Angeles
    assert not first.carried and first.since == datetime(2026, 12, 5, 20, 5, tzinfo=TZ)
    lines(FD, 6, 21, 0, BBM_IDLE)
    second = bbm(datetime(2026, 12, 6, 22, 0, tzinfo=TZ))
    assert second.carried and second.since == first.since
    assert second.at == datetime(2026, 12, 5, 22, 5, tzinfo=TZ)


@pytest.mark.parametrize(
    "nights",
    [
        [("2026-12-05", [BBM_LOGIN]), ("2026-12-06", [BBM_IDLE])],
        [("2026-12-05", [X_DOWN, BBM_FAILED]), ("2026-12-06", [BBM_IDLE, X_OK])],
        [("2026-12-05", [BBM_NONE, REDDIT_OFF]), ("2026-12-06", [BBM_IDLE])],
        [("2026-12-04", [BBM_OK]), ("2026-12-05", [BBM_IDLE]), ("2026-12-06", [X_DOWN])],
    ],
)
def test_status_and_the_cockpit_show_each_source_the_same(store, nights):
    """#107: one rule (``health.standing``) for ``lineups status``, the chat and the cockpit."""
    from lineups_agent import chat_server

    for i, (fdate, lines) in enumerate(nights):
        health_lines(store, fdate, lines, minutes=(i - len(nights) + 1) * 60)
    store.set_value(health.STARTED, at(-30).isoformat())  # between the last two nights
    cockpit = [(v.health.line, v.at) for v in build(store).source_health]
    said = chat_server._sources(store, NOW, TZ, model.FANTASY_TZ)
    assert said is not None
    chat = [
        (health.SourceHealth.from_json(raw).line, datetime.fromisoformat(raw["at"]))
        for raw in said["lines"]
    ]
    assert chat == cockpit


# -- who gains -----------------------------------------------------------------------------


def gain(name: str) -> Gain:
    return Gain(1, name, 4, 6, "medium", 6.0, 0.01, 4.0, 2.0, 1.0, 0.2, 0.1, 0.5, 0.3, 0.02, None)


def regular(player: str, team: str) -> WhoGains:
    found = Beneficiaries((player,), "learned", (gain("Teammate T"),), "learned from 4 games")
    return WhoGains(1, player, team, found, 4, 6, 0, 0, "medium")


def hint(id_: int, out: str, team: str | None) -> Hint:
    return Hint(id_, out, "Teammate T", team=team)


BUILT = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def test_who_gains_lists_every_team_by_code_with_its_regulars_by_name():
    rows = [
        MapRow(regular("Zed Zulu", "ORL"), BUILT - timedelta(hours=1)),
        MapRow(regular("Ádam Able", "ORL"), BUILT),
        MapRow(regular("Carl Chi", "CHI"), BUILT - timedelta(hours=2)),
    ]
    rosters = {"zed zulu": {"ORL"}, "nobody much": {"BKN"}}
    g = model.who_gains(rows, rosters, [], TZ)
    assert g.built and not g.unreadable and not g.hints_unreadable
    assert g.computed_at == BUILT.astimezone(TZ) and g.computed_at.tzinfo == TZ
    assert [t.team for t in g.teams] == ["BKN", "CHI", "ORL"]
    bkn, _, orl = g.teams
    assert bkn.regulars == () and bkn.hints == ()  # a team with no regulars still shows
    assert [r.entry.player for r in orl.regulars] == ["Ádam Able", "Zed Zulu"]
    assert g.unplaced == ()


def test_each_hint_sits_under_its_regular_else_its_team_else_unplaced():
    rows = [MapRow(regular("Zed Zulu", "ORL"), BUILT)]
    hints = [
        hint(1, "zed  ZULU", "ORL"),  # his, by name
        hint(2, "Bench Guy", "ORL"),  # out player no regular: the team's
        hint(3, "Zed Zulu", "MIA"),  # a namesake elsewhere: that team's
        hint(4, "Far Away", None),  # the box scores don't place it yet
    ]
    g = model.who_gains(rows, {}, hints, TZ)
    teams = {t.team: t for t in g.teams}
    assert list(teams) == ["MIA", "ORL"]
    assert [h.id for h in teams["ORL"].regulars[0].hints] == [1]
    assert [h.id for h in teams["ORL"].hints] == [2]
    assert [h.id for h in teams["MIA"].hints] == [3] and teams["MIA"].regulars == ()
    assert [h.id for h in g.unplaced] == [4]


def test_a_map_not_built_or_unreadable_and_unreadable_hints_say_so():
    empty = model.who_gains([], {}, [hint(1, "Bench Guy", "ORL")], TZ)
    assert not empty.built and not empty.unreadable and empty.computed_at is None
    assert [t.team for t in empty.teams] == ["ORL"]  # the hint's team still shows
    broken = model.who_gains(None, {}, None, TZ)
    assert not broken.built and broken.unreadable and broken.hints_unreadable
    assert broken.teams == () and broken.unplaced == ()


def at(minutes: int) -> datetime:
    return (NOW - timedelta(hours=2, minutes=-minutes)).astimezone(TZ)


def test_a_failing_source_says_since_when_after_its_last_ok_line(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [X_DOWN, REDDIT_OFF], minutes=0)
    health_lines(store, FD, [X_OK, REDDIT_OFF], minutes=10)
    health_lines(store, FD, [X_DOWN, REDDIT_OFF], minutes=20)
    health_lines(store, FD, [X_DOWN, REDDIT_OFF], minutes=30)
    got = {v.health.source: v for v in build(store).source_health}
    assert got["X"].since == at(20)  # the failure before its ok line is over
    assert got["Reddit"].since == at(0)  # failing all night


def test_a_source_that_reads_again_or_never_failed_has_no_since(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [X_DOWN, BLUESKY_NONE], minutes=0)
    health_lines(store, FD, [X_OK, BLUESKY_NONE], minutes=10)
    got = {v.health.source: v for v in build(store).source_health}
    assert got["X"].since is None and got["Bluesky"].since is None


def test_bbm_failing_then_not_read_is_failing_since_its_failure(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [BBM_OK], minutes=0)
    health_lines(store, FD, [BBM_LOGIN], minutes=10)
    health_lines(store, FD, [BBM_IDLE], minutes=20)
    (bbm,) = build(store).source_health
    assert bbm.health.failing and bbm.since == at(10)


def test_a_source_carried_from_the_night_before_is_failing_since_its_line_or_not_at_all(store):
    yesterday, tonight = "2026-12-05", "2026-12-06"
    log(store, "adds_decision", {"league": "2001", "fdate": yesterday, "reason": "x"}, 0, "roto")
    health_lines(store, yesterday, [REDDIT_OFF, BLUESKY_NONE], minutes=0)
    health_lines(store, tonight, [X_OK], minutes=30)
    got = {v.health.source: v for v in build(store).source_health}
    assert got["Reddit"].carried and got["Reddit"].since == at(0)
    assert got["Bluesky"].carried and got["Bluesky"].since is None


# -- a failure from before the daemon's restart (#105) ------------------------------------

BBM_DOWN = {"source": "BBM", "status": "failed", "count": 0, "reason": "Playwright error"}


def test_a_bbm_failure_before_the_daemons_start_is_not_read_since_the_restart(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [X_OK, BBM_DOWN], minutes=0)
    health_lines(store, FD, [X_OK, BBM_IDLE], minutes=20)
    store.set_value(health.STARTED, at(10).isoformat())
    got = {v.health.source: v for v in build(store).source_health}
    bbm = got["BBM"]
    assert bbm.health.line == (
        "BBM: not read since the restart (last read failed at 11:00: Playwright error)"
    )
    assert not bbm.health.failing and bbm.since is None and bbm.at == at(0)
    assert bbm.earlier == ()  # the failure it stands for is not listed again
    assert not any(v.health.failing for v in got.values())


def test_a_bbm_failure_read_since_the_daemons_start_is_failing_since_it(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [BBM_OK], minutes=0)
    health_lines(store, FD, [BBM_DOWN], minutes=20)
    health_lines(store, FD, [BBM_IDLE], minutes=30)
    store.set_value(health.STARTED, at(10).isoformat())
    (bbm,) = build(store).source_health
    assert bbm.health.line == "BBM: failed: Playwright error" and bbm.since == at(20)


def test_a_login_needed_before_the_daemons_start_still_needs_the_owner(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [BBM_LOGIN], minutes=0)
    health_lines(store, FD, [BBM_IDLE], minutes=20)
    store.set_value(health.STARTED, at(10).isoformat())
    (bbm,) = build(store).source_health
    assert bbm.health.line == "BBM: off: needs login" and bbm.since == at(0)


def test_a_failure_carried_from_the_night_before_the_daemons_start_is_not_read(store):
    yesterday, tonight = "2026-12-05", "2026-12-06"
    log(store, "adds_decision", {"league": "2001", "fdate": yesterday, "reason": "x"}, 0, "roto")
    health_lines(store, yesterday, [X_OK, BBM_DOWN, REDDIT_OFF], minutes=0)
    health_lines(store, tonight, [X_OK], minutes=30)
    store.set_value(health.STARTED, at(10).isoformat())
    got = {v.health.source: v for v in build(store).source_health}
    assert got["BBM"].carried and not got["BBM"].health.failing and got["BBM"].since is None
    assert got["BBM"].health.status == "not read"
    assert got["Reddit"].carried and got["Reddit"].since == at(0)  # off: unchanged


def test_the_fantasy_zone_the_snapshot_read_in_decides_an_earlier_night(store):
    log(store, "adds_decision", {"league": "2001", "fdate": FD, "reason": "x"}, 0, "roto")
    health_lines(store, FD, [BBM_DOWN], minutes=0)
    store.set_value(health.STARTED, at(10).isoformat())
    tz = ZoneInfo("Pacific/Pago_Pago")  # 23:00 on 3 Dec when the BBM read failed, 01:00 now
    cp = model.build(model.snapshot(store, status(), NOW, TZ, tz, on_ac=lambda: True))
    assert cp.fantasy_tz == tz
    assert cp.source_health[0].health.reason.startswith(
        "since the restart (last read failed at Fri 4 Dec, 11:00: "
    )


# -- out tonight ---------------------------------------------------------------------------


def absent(kind: str, player: str, team: str = "AAA", key: str = "k") -> dict:
    return {"key": key, "kind": kind, "player": player, "team": team, "reason": f"{kind} reason"}


def test_out_tonight_lists_the_nights_starter_outs_and_the_owners_rostered_outs_once(store):
    first = {"events": [absent("starter_out", "Player J"), absent("trending", "Player H")]}
    second = {
        "events": [
            absent("rostered_out", "player  j"),  # the same player, as the owner's: his
            absent("starter_out", "Player K", "BBB"),
            absent("rostered_out", "Player M", "CCC"),
            absent("starter_out", ""),  # no player: left out
            "not an event",
        ]
    }
    decision(store, "2001", "x", inputs=first, minutes=0)
    decision(store, "2002", "x", inputs=second, minutes=5)
    decision(
        store,
        "2003",
        "x",
        inputs={"events": [absent("starter_out", "Player Z")]},
        fdate="2026-12-01",
    )
    decision(store, "2004", "x", inputs="not a dict", minutes=6)
    cp = build(store)
    assert cp.night.fdate == date.fromisoformat(NIGHT)
    assert [(a.player, a.team, a.yours) for a in cp.out_tonight] == [
        ("player  j", "AAA", True),  # the owner's first
        ("Player M", "CCC", True),
        ("Player K", "BBB", False),
    ]
    assert cp.out_tonight[0].reason == "rostered_out reason"


def test_a_starter_out_after_the_owners_rostered_out_keeps_him_the_owners(store):
    decision(store, "2001", "x", inputs={"events": [absent("rostered_out", "Player J")]})
    decision(store, "2002", "x", inputs={"events": [absent("starter_out", "Player J")]}, minutes=5)
    decision(
        store,
        "2002",
        "x",
        inputs={"events": [{"kind": "starter_out", "player": "Player Q"}]},
        minutes=6,
    )
    (j, q) = build(store).out_tonight
    assert (j.player, j.yours, j.reason) == ("Player J", True, "starter_out reason")
    assert (q.team, q.yours, q.reason) == ("", False, "")


def may_miss(player: str, team: str = "AAA") -> dict:
    return {"kind": "may_miss", "player": player, "team": team, "reason": f"{player} may miss"}


def test_out_tonight_lists_the_may_misses_standing_after_the_absences_the_add_calls_saw(store):
    decision(store, "2001", "x", inputs={"events": [absent("starter_out", "Player J")]})
    old = [may_miss("Player Gone")]
    log(store, "adds_may_miss", {"fdate": NIGHT, "standing": old}, 1, "roto")
    standing = [
        may_miss("Player Q", "BBB"),
        may_miss("player j"),  # the add calls saw him out tonight: that one stands for him
        may_miss("Player P", "BBB"),
        may_miss(""),  # no player: left out
        "not an entry",
    ]
    log(store, "adds_may_miss", {"fdate": NIGHT, "standing": standing}, 2, "roto")
    out = build(store).out_tonight
    assert [(a.player, a.team, a.yours, a.may_miss) for a in out] == [
        ("Player J", "AAA", False, False),
        ("Player P", "BBB", False, True),
        ("Player Q", "BBB", False, True),
    ]
    assert out[1].reason == "Player P may miss"


def test_the_latest_may_miss_event_stands_even_with_none_left_or_no_night_decided(store):
    log(store, "adds_may_miss", {"fdate": NIGHT, "standing": [may_miss("Player Q")]}, 0, "roto")
    assert [a.player for a in build(store).out_tonight] == ["Player Q"]
    log(store, "adds_may_miss", {"fdate": NIGHT, "standing": "not a list"}, 1, "roto")
    assert build(store).out_tonight == ()


def test_no_decided_night_is_no_one_out(store):
    log(store, "adds_pass", {"fdate": NIGHT, "result": "ok"}, 0, "roto")
    assert build(store).out_tonight == ()


# -- the pages' choices ----------------------------------------------------------------------


def league_view(account="roto", league="2001", **over) -> model.LeagueView:
    v = model.LeagueView(
        account=account, league=league, name=f"League {league}", scoring=account, teams=12,
        rate=model.Rate(account, league, "", 0, 0, 0), adds=(), no_adds=(), adds_used=0,
        lineup=(), last_pass=None, history=(), supervised=(), saves=(), droppable=(),
    )  # fmt: skip

    return replace(v, **over)


def to_judge(n: int, account="roto", league="2001") -> model.Rate:
    return model.Rate(account, league, "", 0, 0, n)


def test_a_league_is_quiet_with_no_add_no_unread_page_no_lineup_and_nothing_to_judge(store):
    log(store, "plan_detail", detail([SIT, START]))
    decision(store, "2001", NO_GAIN)
    decision(store, "2002", "no add: could not read Yahoo's team page", minutes=1)
    decision(store, "2003", None, add=ADD, minutes=2)
    settings(store, "2004", "League D")
    cp = build(store)
    quiet = {v.league: v.quiet for v in cp.leagues}
    assert quiet == {"1001": False, "2001": True, "2002": False, "2003": False, "2004": True}
    judged = next(v for v in cp.leagues if v.league == "2001")

    assert not replace(judged, rate=to_judge(1)).quiet


@pytest.mark.parametrize(
    ("account", "raw", "tab"),
    [
        ("roto", None, "tonight"),
        ("roto", "", "tonight"),
        ("roto", "history", "history"),
        ("roto", "droppable", "droppable"),
        ("roto", "HISTORY", "tonight"),
        ("h2h", "droppable", "tonight"),
        ("h2h", "history", "history"),
    ],
)
def test_a_league_page_picks_the_tab_it_has_and_anything_else_is_tonight(account, raw, tab):
    v = league_view(account)
    assert v.tab(raw, date(2026, 12, 4)) == tab
    assert v.tabs == (
        ("tonight", "history", "droppable") if account == "roto" else ("tonight", "history")
    )


@pytest.mark.parametrize(
    ("raw", "show"),
    [
        (None, "all"),
        ("", "all"),
        ("roto", "roto"),
        ("h2h", "h2h"),
        ("judge", "judge"),
        ("x", "all"),
    ],
)
def test_tonight_picks_its_filter_and_anything_else_shows_all(raw, show):
    assert model.pick_show(raw) == show


def cockpit_of(leagues, cards=(), today=date(2026, 12, 6)) -> model.Cockpit:
    return model.Cockpit(
        header=None, cards=tuple(cards), leagues=tuple(leagues),  # type: ignore[arg-type]
        night=model.Night(None, 0, None, None, None), adds_cap=2, now=NOW, today=today,
    )  # fmt: skip


def test_each_filter_shows_what_it_says():
    roto, judged = league_view(), league_view(league="2002", rate=to_judge(1, league="2002"))
    h2h = league_view("h2h", "1001", rate=to_judge(2, "h2h", "1001"))
    cp = cockpit_of([roto, judged, h2h])
    assert cp.shown("all") == (roto, judged, h2h)
    assert cp.shown("roto") == (roto, judged)
    assert cp.shown("h2h") == (h2h,)
    assert cp.shown("judge") == (judged, h2h)


def test_what_is_left_to_judge_splits_into_adds_and_lineups_and_the_first_league_to_judge(store):
    settings(store, "2001", "League A")
    settings(store, "2002", "League B")
    decision(store, "2002", None, add=ADD, fdate=FD)
    decision(store, "2002", None, add=DROP, fdate=FD, minutes=1)
    log(store, "plan_detail", detail([SIT, START]))
    log(store, "plan_detail", detail([SIT, START], league="1002", name="League C"))
    log(store, "plan_detail", detail([SIT, START], league="1003", name="League D"))
    judge(store, lineup_key("h2h", "1003", FD, [SIT, START]), league="1003")
    log(store, "plan_detail", detail([SIT, START], fdate="2026-12-01", league="1004"))  # past
    cp = build(store)
    assert cp.judge_split() == (2, 2, 3)
    assert cp.first_to_judge().league == "2002"  # roto first, then by name; League A has none
    assert cockpit_of([league_view()]).first_to_judge() is None
    assert cockpit_of([]).judge_split() == (0, 0, 0)


# -- who gains: the night's absences, the team and the search ---------------------------------


def test_regulars_come_most_games_missed_first_then_last_season_then_by_name():
    rows = [
        MapRow(replace(regular("Few Missed", "ORL"), missed=1), BUILT),
        MapRow(replace(regular("Bee Same", "ORL"), missed=5, past_missed=1), BUILT),
        MapRow(replace(regular("Ace Same", "ORL"), missed=5, past_missed=1), BUILT),
        MapRow(replace(regular("More Last", "ORL"), missed=5, past_missed=9), BUILT),
    ]
    (orl,) = model.who_gains(rows, {}, [], TZ).teams
    assert [r.entry.player for r in orl.regulars] == [
        "More Last",
        "Ace Same",
        "Bee Same",
        "Few Missed",
    ]


def test_each_absence_comes_with_his_map_entry_by_name_and_team():
    rows = [MapRow(regular("Zed Zulu", "ORL"), BUILT), MapRow(regular("Zed Zulu", "MIA"), BUILT)]
    absences = (
        model.Absence("zed  ZULU", "ORL", True, "out"),
        model.Absence("Zed Zulu", "BOS", False, "out"),  # traded: no entry on that team
        model.Absence("Nobody", "ORL", False, "out"),
    )
    g = model.who_gains(rows, {}, [], TZ, absences)
    assert [o.absence for o in g.out_tonight] == list(absences)
    assert g.out_tonight[0].regular is not None and g.out_tonight[0].regular.entry.team == "ORL"
    assert g.out_tonight[1].regular is None and g.out_tonight[2].regular is None
    assert model.who_gains(rows, {}, [], TZ).out_tonight == ()


def test_the_team_is_the_one_asked_for_else_the_first_absent_players_else_the_first():
    rows = [MapRow(regular("A", t), BUILT) for t in ("ATL", "BOS", "CHI")]
    out = (model.Absence("X", "ZZZ", False, ""), model.Absence("Y", "CHI", False, ""))
    g = model.who_gains(rows, {}, [], TZ, out)
    assert g.team("BOS").team == "BOS"
    assert g.team("bos").team == "CHI" and g.team(None).team == "CHI"  # unknown: the default
    plain = model.who_gains(rows, {}, [], TZ)
    assert plain.team("XXX").team == "ATL" and plain.team("").team == "ATL"
    assert model.who_gains([], {}, [], TZ).team("ATL") is None


def test_the_search_matches_a_regular_a_gainer_or_a_backup_on_any_team():
    found = Beneficiaries(
        ("Zed Zulu",), "learned", (gain("Gain Guy"),), "x", (Backup(9, "Back Up", "C", 9.0, 0, 0),)
    )
    rows = [
        MapRow(replace(regular("Zed Zulu", "ORL"), found=found), BUILT),
        MapRow(regular("Ãmy Other", "BOS"), BUILT),
    ]
    g = model.who_gains(rows, {}, [], TZ)
    assert [(t, r.entry.player) for t, r in g.search("ZULU")] == [("ORL", "Zed Zulu")]
    assert [t for t, _ in g.search("gain guy")] == ["ORL"]
    assert [t for t, _ in g.search("back")] == ["ORL"]
    assert [t for t, _ in g.search("amy")] == ["BOS"]  # accents folded
    assert [t for t, _ in g.search("teammate")] == ["BOS"]  # his gainer, not Zed's
    assert g.search("   ") == () and g.search("nobody") == ()
    assert g.teams[1].regulars[0].names == ("Zed Zulu", "Gain Guy", "Back Up")


def test_a_league_page_opens_on_history_when_only_history_holds_a_card_to_judge(store):
    """Last night's add stays to judge the next day, but tonight's first decision moves it
    under History: the plain league link opens there."""
    decision(store, "2001", None, add=ADD, fdate="2026-12-03")
    decision(store, "2001", NO_GAIN, fdate="2026-12-04", minutes=5)
    cp = build(store)
    (v,) = cp.leagues
    today = cp.today
    assert (v.adds, len(v.history), v.rate.to_judge) == ((), 1, 1)
    assert (v.to_judge_on("tonight", today), v.to_judge_on("history", today)) == (0, 1)
    assert v.to_judge_on("droppable", today) == 0
    assert v.tab(None, today) == "history" and v.tab("tonight", today) == "tonight"
    assert v.tab("droppable", today) == "droppable"
    assert v.tab(None, today + timedelta(days=1)) == "tonight"  # no longer to judge


def test_a_league_page_opens_on_tonight_when_tonight_holds_a_card_to_judge_too(store):
    decision(store, "2001", None, add=ADD, fdate="2026-12-03")
    decision(store, "2001", None, add=DROP, fdate="2026-12-04", minutes=5)
    cp = build(store)
    (v,) = cp.leagues
    assert (v.to_judge_on("tonight", cp.today), v.to_judge_on("history", cp.today)) == (1, 1)
    assert v.tab(None, cp.today) == "tonight" and v.tab("", cp.today) == "tonight"


def test_a_league_yahoo_did_not_read_tonight_opens_on_tonight_though_history_holds_a_card(store):
    decision(store, "2001", None, add=ADD, fdate="2026-12-03")
    decision(
        store, "2001", "no add: could not read Yahoo's team page", fdate="2026-12-04", minutes=5
    )
    cp = build(store)
    (v,) = cp.leagues
    assert v.unread and v.judge_tab(cp.today) == "history"
    assert v.tab(None, cp.today) == "tonight" and v.tab("history", cp.today) == "history"


def test_an_open_lineup_on_tonight_keeps_the_page_on_tonight_though_history_holds_an_add(store):
    """Last night's add is open under History and tonight added nobody, but a lineup change
    waits to be judged on Tonight: the page opens there."""
    decision(store, "2001", None, add=ADD, fdate="2026-12-03")
    decision(store, "2001", NO_GAIN, fdate="2026-12-04", minutes=5)
    log(store, "plan_detail", detail([SIT, START], league="2001"), account="roto")
    cp = build(store)
    (v,) = cp.leagues
    assert (v.adds, len(v.lineup), v.unread) == ((), 1, False)
    assert (v.to_judge_on("tonight", cp.today), v.to_judge_on("history", cp.today)) == (1, 1)
    assert v.judge_tab(cp.today) == "tonight" and v.tab(None, cp.today) == "tonight"


def test_an_absence_source_shows_the_report_or_the_post_its_window_names(store):
    """#148: an add judged over a window cites its absence: the report (linked) or the post."""
    report = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-04_05_30PM.pdf"
    windows = [
        {
            "ref": "may_miss:1:2026-12-04",
            "source": {
                "kind": "report",
                "at": "2026-12-04T22:30:00+00:00",
                "ref": report,
                "author": "",
            },
        },
        {
            "ref": "may_miss:2:2026-12-04",
            "source": {
                "kind": "post",
                "at": "2026-12-04T02:00:00+00:00",
                "ref": "77",
                "author": "UnderdogNBA",
            },
        },
        {"ref": "may_miss:3:2026-12-04", "source": "junk"},
        "junk",
    ]
    cited = [
        {"kind": "absence", "ref": "may_miss:1:2026-12-04", "says": "out", "verified": True},
        {"kind": "absence", "ref": "may_miss:2:2026-12-04", "says": "hurt", "verified": True},
        {"kind": "absence", "ref": "may_miss:3:2026-12-04", "says": "?", "verified": False},
    ]
    decision(
        store, "2001", "starts", ADD, DROP, inputs={**inputs(), "windows": windows}, sources=cited
    )
    listed, posted, odd = build(store).cards[0].sources
    assert (listed.kind, listed.by, listed.url) == ("absence", "NBA injury report", report)
    assert listed.at == datetime(2026, 12, 4, 23, 30, tzinfo=TZ)
    assert (posted.by, posted.url, posted.at) == (
        "UnderdogNBA",
        None,
        datetime(2026, 12, 4, 3, 0, tzinfo=TZ),
    )
    assert (odd.by, odd.url) == ("may_miss:3:2026-12-04", None)
