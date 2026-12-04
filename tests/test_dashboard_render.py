"""The cockpit's pages from view models: what each card and view says (synthetic data)."""

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.dashboard import model, render

TZ = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 12, 4, 13, 0, tzinfo=TZ)
FD = date(2026, 12, 6)
JUDGED = model.Judged("agree", "", NOW)


def mv(name, frm, to, direction, reason=None):
    return model.MoveView(name.lower(), name, frm, to, direction, reason)


SIT = mv("Player A", "PG", "BN", "sit", "no game Saturday")
START = mv("Player B", "BN", "PG", "start", "plays vs BBB")
ROW = model.RowView("a", "Player A", "AAA", None, "vs BBB", NOW, False, 40, "PG", "BN")

HEADER = model.Header(
    error=None,
    mode="shadow",
    adds_mode="off",
    daemon="running",
    daemon_detail=None,
    heartbeat_age_s=40,
    logins=(model.Login("h2h", "ok", NOW), model.Login("roto", "needs_login", NOW)),
    claude_used=2,
    claude_cap=20,
    pages=(("h2h", 119), ("roto", 492)),
    page_cap=600,
    last_watch_at=None,
    last_watch_result=None,
    must_act=(),
    other_alerts=0,
)


def lineup(**over) -> model.LineupCard:
    c = model.LineupCard(
        key="lineup|h2h|1001|2026-12-06|x",
        account="h2h",
        league="1001",
        league_name="League 1",
        fdate=FD,
        at=NOW,
        live=False,
        saved=False,
        moves=(SIT, START),
        rows=(ROW,),
        detailed=True,
        advice=None,
        notes_applied=(),
        kept_benched=(),
        kept_started=(),
        replaced=0,
        replaced_judged=None,
        verdict=None,
    )
    return replace(c, **over)


def add(**over) -> model.AddCard:
    c = model.AddCard(
        key="add|roto|2001|2026-12-06|201|",
        account="roto",
        league="2001",
        league_name="League 7",
        fdate=FD,
        at=NOW,
        live=False,
        add=model.PlayerRef("201", "Player H"),
        drop=None,
        reason="",
        evidence=(),
        confidence=None,
        horizon_days=None,
        sent=False,
        saved=False,
        verdict=None,
    )
    return replace(c, **over)


def cockpit(cards=(), saved=(), leagues=(), header=HEADER, judged=0, agreed=0) -> model.Cockpit:
    return model.Cockpit(
        header=header,
        cards=tuple(cards),
        saved=tuple(saved),
        overall=model.Rate("", "", "All leagues", judged, agreed, 0),
        leagues=tuple(leagues),
        fdates=tuple(sorted({c.fdate for c in cards}, reverse=True)),
        now=NOW,
        today=NOW.date(),
    )


def page(cp, view="would", show="all", fdate=None) -> str:
    return render.page(cp, view=view, show=show, fdate=fdate, back="/", nonce="n0nce")


def test_the_header_shows_the_mode_the_daemon_logins_and_usage():
    body = page(cockpit())
    assert "Lineups cockpit" in body and "mode-shadow" in body
    assert "daemon running" in body and "40s ago" in body
    assert "logged in" in body and "login needed" in body
    assert "Last lineup pass" in body and f"logged in · {NOW:%H:%M}" in body  # story 2: freshness
    assert ">119<" in body and ">492<" in body and "of 600 each" in body
    assert "of 20" in body and "no pass yet" in body


@pytest.mark.parametrize(("age", "text"), [(89, "89s ago"), (600, "10 min ago"), (5400, "2 h ago")])
def test_the_heartbeat_age_reads_in_seconds_minutes_or_hours(age, text):
    assert text in page(cockpit(header=replace(HEADER, heartbeat_age_s=age)))


def test_a_busy_daemon_names_its_step_and_a_gone_one_has_no_age():
    h = replace(HEADER, daemon="busy", daemon_detail="watch")
    assert "daemon busy: watch" in page(cockpit(header=h))
    gone = page(cockpit(header=replace(HEADER, daemon="not running", heartbeat_age_s=None)))
    assert "daemon not running" in gone and "ago" not in gone.split("daemon not running")[1][:80]


def test_logins_without_a_pass_or_with_another_result_say_so():
    h = replace(
        HEADER, logins=(model.Login("h2h", None, None), model.Login("roto", "page_budget", NOW))
    )
    body = page(cockpit(header=h))
    assert "no pass yet" in body and "page budget" in body


def test_must_act_alerts_show_in_full_and_the_rest_only_as_a_count():
    alert = model.AlertView("login:roto", "Yahoo login needed", "run <lineups login roto>", NOW)
    body = page(cockpit(header=replace(HEADER, must_act=(alert,), other_alerts=1)))
    assert 'role="alert"' in body and "run &lt;lineups login roto&gt;" in body
    assert "1 other alert in the last 24 hours" in body
    many = page(cockpit(header=replace(HEADER, other_alerts=108)))
    assert "108 other alerts" in many and 'role="alert"' not in many


def test_the_last_watch_pass_shows_its_time_and_result():
    h = replace(
        HEADER,
        last_watch_at=datetime(2026, 12, 3, 3, 0, tzinfo=TZ),
        last_watch_result="page_reserve",
    )
    assert "Thu 3 Dec, 03:00" in page(cockpit(header=h)) and "page reserve" in page(
        cockpit(header=h)
    )


def test_a_status_error_is_said_plainly():
    body = page(cockpit(header=replace(HEADER, error="config <broken>")))
    assert "Status could not be read: config &lt;broken&gt;" in body


def test_a_lineup_card_shows_each_move_with_its_reason_paired_and_the_roster():
    body = page(cockpit([lineup()]))
    assert "Would do" in body and "2 moves" in body and "planned 13:00" in body
    group = body.split('<li class="group">')[1]
    assert "Player A" in group and "Player B" in group  # the sit and its start together
    assert "no game Saturday" in body and "plays vs BBB" in body
    assert "Roster before and after" in body and 'class="changed"' in body
    assert "Saturday" not in body.split("<h2>")[0]
    assert "<h2>Sunday 6 December</h2>" in body


def test_moves_that_do_not_pair_stand_alone():
    shift = mv("Player C", "Util", "C", "shift")
    il_in, il_out = mv("Player D", "BN", "IL", "il"), mv("Player E", "IL", "BN", "il")
    other = mv("Player F", "BN", "SG", "start")
    body = page(cockpit([lineup(moves=(SIT, other, shift, il_in, il_out), rows=())]))
    groups = body.split('<li class="group">')[1:]
    assert len(groups) == 4  # A alone (F takes SG), F, C, and D with E
    assert "Player D" in groups[3] and "Player E" in groups[3]
    assert "Roster before and after" not in body and "1 move" not in body


def test_one_move_is_singular():
    assert "1 move<" in page(cockpit([lineup(moves=(SIT,))]))


def test_a_live_card_says_whether_it_was_saved():
    assert "Saved on Yahoo</span>" in page(cockpit([lineup(live=True, saved=True)]))
    assert "Live, not saved" in page(cockpit([lineup(live=True)]))


@pytest.mark.parametrize(
    ("verdict", "word"), [("agree", "agreed with"), ("disagree", "disagreed with")]
)
def test_a_plan_that_replaced_a_judged_one_says_so(verdict, word):
    judged = model.Judged(verdict, "", NOW)
    body = page(cockpit([lineup(replaced=1, replaced_judged=judged)]))
    assert f"This plan replaces the one you {word}" in body


def test_earlier_unjudged_plans_are_counted_softly():
    assert "Replaces 1 earlier plan for" in page(cockpit([lineup(replaced=1)]))
    assert "Replaces 2 earlier plans" in page(cockpit([lineup(replaced=2)]))


def test_an_older_plan_says_it_has_no_reasons():
    body = page(cockpit([lineup(detailed=False, rows=())]))
    assert "Recorded before reasons were logged" in body


def test_claude_notes_and_kept_choices_show_escaped():
    c = lineup(
        advice="start <him>",
        notes_applied=("bench Player A",),
        kept_benched=("Player X",),
        kept_started=("Player Y",),
    )
    body = page(cockpit([c]))
    assert "start &lt;him&gt;" in body and "Your notes: bench Player A" in body
    assert (
        "Kept on the bench as you set: Player X" in body and "Kept in as you set: Player Y" in body
    )


def test_roster_rows_show_status_lock_and_no_game():
    rows = (
        replace(ROW, status="O", locked=True),
        replace(
            ROW, id="b", status="GTD", opponent=None, tip=None, rank=None, before="BN", after="BN"
        ),
        replace(ROW, id="c", opponent="@CCC", tip=None),
    )
    body = page(cockpit([lineup(rows=rows)]))
    assert "st-out" in body and "st-doubt" in body and "locked" in body
    assert "no game" in body and "@CCC<" in body


def test_a_judged_card_shows_the_verdict_and_note_and_presses_its_button():
    v = model.Judged("disagree", "I'd keep <him>", datetime(2026, 12, 3, 9, 5, tzinfo=TZ))
    body = page(cockpit([lineup(verdict=v)]))
    assert "You&#x27;d do it differently" not in body  # a fixed word, not a value
    assert "You'd do it differently" in body and "I&#x27;d keep &lt;him&gt;" in body
    assert "Thu 3 Dec, 09:05" in body and "is-disagree" in body
    assert 'value="disagree" aria-pressed="true"' in body
    assert 'value="I&#x27;d keep &lt;him&gt;"' in body  # the note is prefilled to change
    agreed = page(cockpit([lineup(verdict=JUDGED)]))
    assert "You agreed" in agreed and 'value="agree" aria-pressed="true"' in agreed


def test_the_verdict_form_posts_the_card_key_and_where_to_come_back():
    body = page(cockpit([lineup(key='lineup|h2h|1001|2026-12-06|"x"')]))
    assert 'action="/verdict"' in body and 'method="post"' in body
    assert 'name="key" value="lineup|h2h|1001|2026-12-06|&quot;x&quot;"' in body
    assert 'name="back" value="/"' in body


def test_an_add_card_shows_who_comes_in_who_goes_why_and_the_evidence():
    c = add(
        drop=model.PlayerRef("202", "Player I"),
        reason="starts while <Player J> is out",
        evidence=("Player J: out tonight",),
        confidence="medium",
        horizon_days=7,
    )
    body = page(cockpit([c]))
    assert "Would add" in body and "medium confidence" in body and "decided 13:00" in body
    assert "Player H" in body and "Player I" in body and "for about 7 days" in body
    assert "starts while &lt;Player J&gt; is out" in body and "Player J: out tonight" in body


def test_an_add_into_an_open_spot_says_nobody_is_dropped():
    body = page(cockpit([add(horizon_days=1)]))
    assert "Open roster spot, nobody dropped" in body and "roto add" in body
    assert "for about 1 day<" in body and "Evidence" not in body


def test_an_add_card_says_whether_it_was_kept_on_yahoo():
    assert "Added on Yahoo" in page(cockpit([add(saved=True, sent=True)]))
    assert "Sent, not kept" in page(cockpit([add(sent=True)]))


def test_cards_group_under_their_fantasy_date():
    body = page(cockpit([lineup(), lineup(key="other"), add(fdate=date(2026, 12, 5))]))
    assert (
        body.count('<section class="day">') == 2
        and body.count("<article") == 3
        and "Saturday 5 December" in body
    )


@pytest.mark.parametrize(
    ("show", "text"),
    [
        ("todo", "Nothing left to judge"),
        ("judged", "No judged decisions here yet"),
        ("all", "No decisions recorded in the last two weeks"),
    ],
)
def test_an_empty_filter_says_what_to_expect(show, text):
    assert text in page(cockpit(), show=show)


def test_the_agreement_rate_and_the_queue():
    body = page(cockpit([lineup()], judged=4, agreed=3))
    assert "75<small>%</small>" in body and "You agreed with 3 of 4" in body and "w-75" in body
    assert '<p class="big num">1</p><p class="rate-label">to judge' in body
    assert "Judge a decision to start" in page(cockpit())


def test_the_filters_keep_each_other_and_mark_the_current_one():
    body = page(cockpit([lineup()]), show="judged", fdate=FD)
    assert 'href="/?show=todo&amp;date=2026-12-06"' in body
    assert 'href="/?show=judged&amp;date=2026-12-06" aria-current=page' in body
    assert 'href="/?show=judged">Every date' in body


def test_the_saved_view_lists_lineup_saves_and_adds():
    saves = (
        model.SavedView(NOW, "h2h", "1001", "League 1", FD, (SIT, START), None, None, False),
        model.SavedView(NOW, "roto", "2001", "League 7", FD, (), model.PlayerRef("1", "Player H"),
                        model.PlayerRef("2", "Player I"), True),
        model.SavedView(NOW, "roto", "2001", "League 7", FD, (), model.PlayerRef("3", "Player K"),
                        None, False),
    )  # fmt: skip
    body = page(cockpit(saved=saves), view="saved")
    assert "Player A" in body and "for Sun 6 Dec" in body
    assert "dropped Player I" in body and "by you, supervised" in body
    assert "Player K</strong>, open spot" in body and "by the agent" in body
    assert "aria-current=page>Saved on Yahoo" in body


def test_an_empty_saved_view_points_back_to_would_do():
    assert "Nothing saved on Yahoo" in page(cockpit(), view="saved")


def test_the_league_table_shows_each_rate_and_the_total():
    rates = (
        model.Rate("h2h", "1001", "League 1", 4, 3, 1),
        model.Rate("roto", "2001", "League <7>", 0, 0, 2),
    )
    body = page(cockpit(leagues=rates, judged=4, agreed=3), view="leagues")
    assert "75%" in body and "League &lt;7&gt;" in body and "not judged" in body
    assert "All leagues" in body


def test_an_empty_league_table_says_so():
    assert "No decisions yet" in page(cockpit(), view="leagues")


def test_a_message_page_escapes_its_text():
    body = render.message("Not <allowed>", "use <the> command", "n")
    assert "Not &lt;allowed&gt;" in body and "use &lt;the&gt; command" in body


def test_the_card_anchor_is_stable_and_safe():
    assert render.card_id("k") == render.card_id("k") and render.card_id("k").startswith("c-")
    assert render.card_id("k") != render.card_id("j")


def test_the_page_reloads_itself_marked_auto_and_drops_the_mark_once_loaded():
    """The server's idle clock skips ``auto=1`` reloads (story 16); the page removes the
    mark from its address so the owner's own reloads keep counting."""
    body = page(cockpit())
    assert "location.replace(" in body and "location.reload(" not in body
    assert "searchParams.set('auto', '1')" in body
    assert "if (here.searchParams.has('auto')) {" in body  # strip the mark only where it is
    assert "searchParams.delete('auto')" in body and "history.replaceState(" in body


def test_the_agreement_figure_never_shrinks_into_its_caption():
    assert (
        ".rate .big { color: var(--agree); min-width: 1.6em; flex: none; white-space: nowrap; }"
        in (render.CSS)
    )
