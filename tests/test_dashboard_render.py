"""The cockpit's pages from view models: what each bar, row, card and page says (synthetic
data)."""

import html
from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.dashboard import model, render
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.hints import Hint
from lineups_agent.models import Backup, Beneficiaries, Gain, WhoGains
from lineups_agent.signals import health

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
        rejected=False,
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


def view(**over) -> model.LeagueView:
    roto = over.get("scoring", "roto") == "roto"
    v = model.LeagueView(
        account="roto" if roto else "h2h",
        league="2001" if roto else "1001",
        name="League 7" if roto else "League 1",
        scoring="roto",
        teams=12,
        rate=model.Rate("roto", "2001", "League 7", 0, 0, 0),
        adds=(),
        no_adds=(),
        adds_used=0,
        lineup=(),
        last_pass=None,
        history=(),
        supervised=(),
        saves=(),
        droppable=(),
    )
    return replace(v, **over)


NIGHT = model.Night(date(2026, 12, 4), 0, None, None, None)


def cockpit(leagues=(), cards=(), header=HEADER, night=NIGHT, today=None) -> model.Cockpit:
    every = [*cards, *(c for v in leagues for c in v.cards)]
    return model.Cockpit(
        header=header,
        cards=tuple(every),
        leagues=tuple(leagues),
        night=night,
        adds_cap=2,
        now=NOW,
        today=today or NOW.date(),
    )


def page(cp, show="") -> str:
    return render.home(cp, nonce="n0nce", show=show)


def league(v, cp=None, tab="") -> str:
    return render.league(cp or cockpit([v]), v, back="/league/x/1", nonce="n0nce", tab=tab)


# -- the top bar ---------------------------------------------------------------------------


def bar(body: str) -> str:
    return body.split('<header class="bar">')[1].split("</header>")[0]


def test_the_top_bar_names_the_cockpit_marks_the_page_and_shows_the_status_as_pills():
    top = bar(page(cockpit()))
    assert '<a class="brand" href="/">' in top and "Lineups cockpit" in top
    assert '<a href="/" aria-current="page">Tonight</a><a href="/gains">Who gains</a>' in top
    assert 'class="pill mode mode-shadow"' in top and "Shadow lineups · adds off" in top
    assert "Daemon <span" in top and "40s ago" in top
    # the canvas's short words on the bar, what each counts on hover
    assert (
        '<li class="pill" title="Claude calls today, of the daily cap">Claude'
        ' <span class="dim">2 / 20</span></li>'
    ) in top
    assert (
        '<li class="pill" title="Yahoo pages today: h2h 119, roto 492, of 600">Yahoo'
        ' <span class="dim">119 · 492 / 600</span></li>'
    ) in top
    assert "failing" not in top and 'role="alert"' not in top
    gains = bar(
        render.gains(cockpit(), model.GainsView(False, False, None, (), (), False), nonce="n")
    )
    assert '<a href="/">Tonight</a><a href="/gains" aria-current="page">Who gains</a>' in gains


def test_one_mode_for_lineups_and_adds_reads_as_one_pill():
    top = bar(page(cockpit(header=replace(HEADER, mode="live", adds_mode="live"))))
    assert "Live · lineups &amp; adds" in top and "mode-live" in top


@pytest.mark.parametrize(("age", "text"), [(89, "89s ago"), (600, "10 min ago"), (5400, "2 h ago")])
def test_the_heartbeat_age_reads_in_seconds_minutes_or_hours(age, text):
    assert text in bar(page(cockpit(header=replace(HEADER, heartbeat_age_s=age))))


def test_a_busy_daemon_names_its_step_and_a_gone_one_has_no_age_and_the_alarm_colour():
    busy = bar(page(cockpit(header=replace(HEADER, daemon="busy", daemon_detail="watch"))))
    assert "Daemon busy: watch" in busy and 'class="lamp busy"' in busy
    assert '<li class="pill"><span class="lamp busy"' in busy
    h = replace(HEADER, daemon="not running", heartbeat_age_s=None)
    gone = bar(page(cockpit(header=h)))
    assert '<li class="pill bad"><span class="lamp off"' in gone and "Daemon not running" in gone
    assert "ago" not in gone


def test_a_failing_source_shows_as_a_pill_in_the_alarm_colour():
    off = model.SourceHealthView(model.SourceHealth("BBM", "off", 0, "needs login"), NOW, ())
    ok = model.SourceHealthView(model.SourceHealth("X", "ok", 3), NOW, ())
    top = bar(page(replace(cockpit(), source_health=(off, ok))))
    assert (
        '<li class="pill bad"><span class="lamp off" aria-hidden="true"></span>1 source failing'
        in top
    )
    two = bar(
        page(
            replace(
                cockpit(), source_health=(off, replace(off, health=replace(off.health, source="X")))
            )
        )
    )
    assert "2 sources failing" in two


def test_must_act_alerts_show_as_a_prominent_line_under_the_bar():
    alert = model.AlertView("login:roto", "Yahoo login needed", "run <lineups login roto>", NOW)
    top = bar(page(cockpit(header=replace(HEADER, must_act=(alert,)))))
    assert 'role="alert"' in top and "<strong>Yahoo login needed</strong>" in top
    assert "run &lt;lineups login roto&gt;" in top and "13:00" in top


def test_a_status_error_is_said_plainly():
    top = bar(page(cockpit(header=replace(HEADER, error="config <broken>"))))
    assert "Status could not be read: config &lt;broken&gt;" in top and "Claude" not in top


# -- Tonight -------------------------------------------------------------------------------


def h2h(**over) -> model.LeagueView:
    return view(
        **{"scoring": "h2h", "rate": model.Rate("h2h", "1001", "League 1", 0, 0, 0), **over}
    )


def head(body: str) -> str:
    return body.split('<div class="page-head">')[1].split("</div>")[0]


def test_tonight_names_the_night_its_watch_passes_and_each_accounts_last_lineup_pass():
    night = model.Night(date(2026, 12, 4), 21, NOW, "page_reserve", None)
    line = head(page(cockpit(night=night)))
    assert "<h1>Tonight <span" in line and "Friday 4 December" in line
    assert "21 watch passes · last at 13:00, page reserve" in line
    assert "lineup passes h2h 13:00, roto login needed 13:00" in line
    logins = (model.Login("h2h", None, None), model.Login("roto", "page_budget", NOW))
    other = head(page(cockpit(header=replace(HEADER, logins=logins))))
    assert "0 watch passes · lineup passes h2h no pass yet, roto page budget 13:00" in other
    assert "lineup passes" not in head(page(cockpit(header=replace(HEADER, error="x", logins=()))))


@pytest.mark.parametrize(
    ("night", "today", "title"),
    [
        (date(2026, 12, 3), date(2026, 12, 4), "Last night"),
        (date(2026, 12, 1), date(2026, 12, 4), "The latest night"),
        (None, date(2026, 12, 4), "Tonight"),
    ],
)
def test_tonight_names_the_night_it_shows(night, today, title):
    body = page(cockpit(night=model.Night(night, 0, None, None, None), today=today))
    assert f"<h1>{title} <span" in body


def needs(body: str) -> str:
    return body.split('<section class="needs"')[1].split("</section>")[0]


def test_needs_you_sends_the_owner_to_the_first_league_with_something_to_judge():
    first = view(league="2002", name="League <2>", rate=model.Rate("roto", "2002", "L", 0, 0, 1))
    leagues = [
        view(rate=model.Rate("roto", "2001", "L", 0, 0, 0)),
        replace(first, adds=(add(league="2002", key="a1"),)),
        h2h(lineup=(lineup(), lineup(key="k2")), rate=model.Rate("h2h", "1001", "L", 0, 0, 2)),
    ]
    part = needs(page(cockpit(leagues)))
    assert '<a class="need need-judge" href="/league/roto/2002?tab=tonight">' in part
    assert (
        "3 decisions in 2 leagues" in part
        and "1 add, 2 lineups · start with League &lt;2&gt;" in part
    )
    assert '<section class="needs"' not in page(cockpit([view()]))


def test_needs_you_names_a_source_down_since_it_began_failing_and_a_league_yahoo_did_not_read():
    off = model.SourceHealthView(
        model.SourceHealth("B<b>M", "off", 0, "needs <login>"),
        NOW,
        (),
        since=datetime(2026, 12, 4, 2, 10, tzinfo=TZ),
    )
    carried = replace(off, health=replace(off.health, source="Reddit"), since=None)
    ok = model.SourceHealthView(model.SourceHealth("X", "ok", 3), NOW, ())
    bad = model.ReasonGroup("could not read Yahoo: <team> 1/2", 1, NOW, NOW)
    cp = replace(
        cockpit([view(name="League <7>", no_adds=(bad,))]), source_health=(off, carried, ok)
    )
    part = needs(page(cp))
    # 02:10 Friday in Warsaw is Thursday's fantasy night: an earlier one, so its day (#105)
    assert (
        "B&lt;b&gt;M failing since Fri 4 Dec, 02:10" in part and "off: needs &lt;login&gt;" in part
    )
    assert "Reddit failing since 13:00" in part and "X failing" not in part
    assert '<a class="need need-unread" href="/league/roto/2001?tab=tonight">' in part
    assert "League &lt;7&gt;: Yahoo&#x27;s page couldn&#x27;t be read" not in part  # fixed words
    assert "League &lt;7&gt;: Yahoo's page couldn't be read" in part
    assert "could not read Yahoo: &lt;team&gt; 1/2" in part


def numbers(body: str) -> list[tuple[str, str]]:
    part = body.split('<section class="numbers"')[1].split("</section>")[0]
    cells = part.split("<div>")[1:]
    return [
        (c.split('">')[1].split("<")[0], c.split('<p class="dim">')[1].split("<")[0]) for c in cells
    ]


def test_four_numbers_sum_the_adds_the_lineup_changes_what_to_judge_and_the_agreement():
    leagues = [
        view(
            adds=(add(), add(key="k2", live=True, result="not sent: x")),
            rate=model.Rate("roto", "2001", "L", 4, 3, 2),
        ),
        h2h(lineup=(lineup(), lineup(key="k3", fdate=date(2026, 12, 7)))),
    ]
    assert numbers(page(cockpit(leagues))) == [
        ("2", "adds · 1 dry run, 1 not saved"),
        ("2", "lineup changes in 1 league · dry run"),
        ("4", "to judge"),
        ("3 of 4", "agreed of judged"),
    ]
    assert 'class="big num hot">4<' in page(cockpit(leagues))
    assert numbers(page(cockpit())) == [
        ("0", "adds"),
        ("0", "lineup changes in 0 leagues"),
        ("0", "to judge"),
        ("–", "agreed · none judged yet"),
    ]
    saved = [
        view(adds=(add(live=True, sent=True, saved=True),)),
        h2h(lineup=(lineup(live=True, saved=True),)),
    ]
    assert [n[1] for n in numbers(page(cockpit(saved)))][:2] == [
        "adds · saved",
        "lineup changes in 1 league · saved",
    ]


def table(body: str) -> str:
    return body.split('<section class="panel leagues"')[1].split("</section>")[0]


def rows(body: str) -> list[str]:
    return table(body).split("<tbody>")[1].split("<tr")[1:]


def test_the_leagues_table_has_a_row_per_league_linking_to_its_page():
    part = table(page(cockpit([view(), h2h(teams=None)])))
    first, second = rows(page(cockpit([view(), h2h(teams=None)])))
    assert (
        '<a href="/league/roto/2001">League 7</a><span class="sub">Roto · 12 teams</span>' in first
    )
    assert '<span class="sub">Head to head</span>' in second
    assert 'aria-label="Open League 7"' in first
    assert '<th scope="col">Tonight\'s add</th>' in part


def test_a_roto_row_shows_tonights_add_and_drop_or_why_none_and_an_h2h_row_a_dash():
    adds = (add(drop=model.PlayerRef("2", "Player <I>")), add(key="k2"))
    (row,) = rows(page(cockpit([view(adds=adds)])))
    assert '<span class="in">+ Player H</span>' in row
    assert '<span class="sub">− Player &lt;I&gt; · dry run · +1 more add</span>' in row
    (one,) = rows(page(cockpit([view(adds=(add(live=True, sent=True, saved=True),))])))
    assert "into an open spot · saved</span>" in one and "more add" not in one
    g = model.ReasonGroup("no add: nobody on the droppable list can be dropped", 2, NOW, NOW)
    (none,) = rows(page(cockpit([view(no_adds=(g,))])))
    assert '<span class="dim">No add</span><span class="sub">no droppable player</span>' in none
    (never,) = rows(page(cockpit([view()])))
    assert "the watch made no call here" in never
    bad = model.ReasonGroup("could not read Yahoo: team 1/2", 1, NOW, NOW)
    (unread,) = rows(page(cockpit([view(no_adds=(bad,))])))
    assert '<span class="warn">Couldn\'t read Yahoo</span>' in unread
    (dash,) = rows(page(cockpit([h2h()])))
    assert '<td><span class="dim">—</span></td>' in dash


def test_a_card_saved_after_a_retry_shows_what_yahoo_kept_and_the_plan_it_rejected():
    c = lineup(live=True, saved=True, retried=(START,))
    card = league(h2h(lineup=(c,))).split('<article class="card is-')[1].split("</article>")[0]
    assert "On Yahoo" in card and "Yahoo rejected</span>" not in card
    assert "<h2>Sun 6 Dec: Started Player B</h2>" in card and "· 1 change</span>" in card
    kept, rejected = card.split('<p class="flag">Saved on Yahoo after a retry: Started Player B.')[
        1
    ].split('<p class="aside">Yahoo rejected the first plan:</p>')
    assert "Player B" in kept and "Player A" not in kept
    assert "Player A" in rejected and "no game Saturday" in rejected
    home = page(cockpit([h2h(lineup=(c,))]))
    (row,) = rows(home)
    assert "<strong>1 change</strong>" in row and "for Sun 6 Dec · saved" in row
    assert ("1", "lineup changes in 1 league · saved") in numbers(home)
    (hrow,) = history(h2h(history=(replace(c, fdate=date(2026, 12, 3)),)))
    assert "Started Player B" in summary(hrow) and "1 change" in summary(hrow)
    assert "Yahoo rejected the first plan:" in hrow
    plain = league(h2h(lineup=(lineup(live=True, saved=True),)))
    assert "after a retry" not in plain and "first plan" not in plain


def test_a_card_saved_after_a_retry_folds_its_roster_as_saved():
    # the model gives a retry card its roster as saved; the fold says so (#114)
    kept = replace(ROW, id="b", name="Player B", before="BN", after="PG")
    c = lineup(live=True, saved=True, retried=(START,), rows=(replace(ROW, after="PG"), kept))
    roster = league(h2h(lineup=(c,))).split('<details class="roster">')[1].split("</details>")[0]
    assert "Show the whole roster as saved\n" in roster and "· 2 players, 1 changed" in roster
    assert "Show the whole roster\n" in league(h2h(lineup=(lineup(live=True, saved=True),)))


def test_a_card_saved_after_a_retry_says_its_moves_have_no_recorded_reason():
    c = lineup(live=True, saved=True, retried=(replace(START, reason=None),))
    body = league(h2h(lineup=(c,)))
    kept = body.split("Saved on Yahoo after a retry: Started Player B.")[1].split("first plan")[0]
    assert kept.startswith(" No reason was recorded for the retry's moves.</p>")
    assert 'class="why"' not in kept
    assert "No reason was recorded" not in league(h2h(lineup=(lineup(live=True, saved=True),)))


def test_a_card_saved_after_a_retry_shows_the_retrys_own_reasons_when_it_logged_them():
    # a retry logged with its detail (#120) gives its moves their reasons
    c = lineup(live=True, saved=True, retried=(START,))
    body = league(h2h(lineup=(c,)))
    kept = body.split("Saved on Yahoo after a retry: Started Player B.")[1].split("first plan")[0]
    assert kept.startswith("</p>") and '<span class="why">plays vs BBB</span>' in kept
    assert "No reason was recorded" not in body


SIT_X = mv("Player X", "SG", "BN", "sit", "out: O")
START_Y = mv("Player Y", "BN", "SG", "start", "fills in for Player X")


def partly(**over) -> model.LineupCard:
    """A rejected save of four moves whose landed part, A's sit and B's start, was enough."""
    kept = (replace(SIT, reason="out: O"), START)
    c = lineup(
        live=True, saved=True, moves=(SIT, START, SIT_X, START_Y), retried=kept, partial=True
    )
    return replace(c, **over)


def test_a_partly_saved_card_says_what_yahoo_kept_and_the_rest_it_did_not():
    c = partly()
    card = league(h2h(lineup=(c,))).split('<article class="card is-')[1].split("</article>")[0]
    assert '<span class="tag t-saved">Partly on Yahoo</span>' in card
    assert "Yahoo rejected" not in card and "after a retry" not in card
    assert "· 2 changes</span>" in card
    kept, rest = card.split(
        '<p class="flag">Partly on Yahoo: Benched Player A, started Player B. Yahoo kept only '
        "these moves of the first save, and the re-read found nothing more the agent could "
        "change, so no second save was sent.</p>"
    )[1].split('<p class="aside">Not kept on Yahoo:</p>')
    rest = rest.split('<details class="roster">')[0]
    assert "Player A" in kept and "out: O" in kept and "Player B" in kept
    assert "Player X" not in kept and "Player Y" not in kept
    assert "Player X" in rest and "Player Y" in rest
    assert "Player A" not in rest and "Player B" not in rest
    assert "no longer needed" not in card


def test_a_partly_saved_card_counts_as_saved_for_its_kept_moves():
    c = partly()
    home = page(cockpit([h2h(lineup=(c,))]))
    (row,) = rows(home)
    assert "<strong>2 changes</strong>" in row and "for Sun 6 Dec · saved" in row
    assert ("2", "lineup changes in 1 league · saved") in numbers(home)
    (hrow,) = history(h2h(history=(replace(c, fdate=date(2026, 12, 3)),)))
    assert "Benched Player A, started Player B" in summary(hrow)
    assert "2 changes" in summary(hrow) and "Partly on Yahoo ·" in summary(hrow)
    assert "Not kept on Yahoo:" in hrow


def not_kept(c: model.LineupCard) -> str:
    body = league(h2h(lineup=(c,)))
    return body.split("Not kept on Yahoo:")[1].split('<details class="roster">')[0]


@pytest.mark.parametrize("slots", [{"to_slot": "IL"}, {"from_slot": "PG"}])
def test_a_partly_saved_cards_kept_move_between_other_slots_leaves_the_plans_in_the_rest(slots):
    # the plan moved X from SG to BN; what Yahoo kept for X is another move
    rest = not_kept(partly(retried=(replace(SIT_X, **slots),)))
    assert "Player X" in rest and "Player A" in rest


def test_a_partly_saved_card_with_the_whole_plan_kept_lists_no_rest():
    c = partly(moves=(SIT, START))
    body = league(h2h(lineup=(c,)))
    assert "Partly on Yahoo: Benched Player A, started Player B." in body
    assert "Not kept on Yahoo" not in body


def test_a_partly_saved_card_folds_its_roster_as_saved():
    kept = replace(ROW, id="b", name="Player B", before="BN", after="PG")
    roster = league(h2h(lineup=(partly(rows=(ROW, kept)),))).split('<details class="roster">')[1]
    assert "Show the whole roster as saved\n" in roster


def test_a_row_shows_the_lineup_changes_for_which_dates_and_the_count_to_judge():
    later = lineup(fdate=date(2026, 12, 7), key="k2")
    rate = model.Rate("h2h", "1001", "League 1", 0, 0, 2)
    (row,) = rows(page(cockpit([h2h(lineup=(lineup(), later), rate=rate)])))
    assert "<strong>2 changes</strong>" in row
    assert '<span class="sub">for Sun 6 Dec + 1 later date · dry run</span>' in row
    assert '<span class="count">2</span>' in row
    (one,) = rows(page(cockpit([h2h(lineup=(lineup(moves=(SIT,), live=True, saved=True),))])))
    assert "<strong>1 change</strong>" in one and "for Sun 6 Dec · saved" in one
    (none,) = rows(page(cockpit([h2h()])))
    assert '<span class="dim">No changes</span>' in none and '<td class="num">–</td>' in none


def test_a_row_with_nothing_tonight_is_dimmed():
    quiet, busy = rows(page(cockpit([h2h(), h2h(lineup=(lineup(),), league="1002")])))
    assert quiet.startswith(' class="quiet">') and not busy.startswith(' class="quiet">')


def test_the_filters_are_links_with_their_counts_and_each_shows_what_it_says():
    judged = model.Rate("h2h", "1002", "L", 0, 0, 1)
    leagues = [view(), h2h(), h2h(league="1002", name="League 2", rate=judged)]
    body = page(cockpit(leagues))
    nav = table(body).split('<nav class="seg" aria-label="Show">')[1].split("</nav>")[0]
    assert '<a href="/?show=all" aria-current="true">All <span class="n">3</span></a>' in nav
    assert '<a href="/?show=roto">Roto <span class="n">1</span></a>' in nav
    assert (
        'Head to head <span class="n">2</span>' in nav
        and 'To judge <span class="n">1</span>' in nav
    )
    for show, names in (
        ("roto", ["League 7"]),
        ("h2h", ["League 1", "League 2"]),
        ("judge", ["League 2"]),
        ("all", ["League 7", "League 1", "League 2"]),
        ("nonsense", ["League 7", "League 1", "League 2"]),
    ):
        shown = [r.split("</a>")[0].rsplit(">", 1)[1] for r in rows(page(cockpit(leagues), show))]
        assert shown == names, show
    assert '<a href="/?show=judge" aria-current="true">' in page(cockpit(leagues), "judge")
    empty = page(cockpit([view()]), "judge")
    assert "No league here." in empty


def test_with_no_leagues_home_says_when_they_appear():
    assert "No leagues yet" in page(cockpit())


EARLY = datetime(2026, 12, 4, 2, 10, tzinfo=TZ)
SOURCES = (
    model.SourceHealthView(
        model.SourceHealth("X", "ok", 35),
        NOW,
        (model.SourceFailure("X: failed: HTTP 503", 2, EARLY),),
    ),
    model.SourceHealthView(model.SourceHealth("Reddit", "off", 0, "no <API> key"), EARLY, ()),
    model.SourceHealthView(model.SourceHealth("Bluesky", "not configured"), EARLY, ()),
)


def sources_line(body: str) -> str:
    return body.split('<section class="sources-line"')[1].split("</section>")[0]


def test_the_sources_line_gives_each_source_a_lamp_and_its_count_or_reason_then_the_quiet_alerts():
    cp = replace(cockpit(header=replace(HEADER, other_alerts=184)), source_health=SOURCES)
    part = sources_line(page(cp))
    assert "Sources at 13:00" in part
    assert (
        '<span class="lamp on" aria-hidden="true"></span>X <span class="dim">35 posts</span>'
        in part
    )
    assert (
        '<span class="src-i bad"><span class="lamp off"' in part
        and "off: no &lt;API&gt; key" in part
    )
    assert '<span class="lamp none"' in part and "not configured" in part
    assert "184 other alerts in 24 h, none needing you" in part


def test_the_sources_line_is_only_the_alerts_before_a_pass_read_the_sources_and_none_without_either():
    part = sources_line(page(cockpit(header=replace(HEADER, other_alerts=1))))
    assert '<h2 id="sources-h">Alerts</h2>' in part and "1 other alert in 24 h" in part
    assert '<section class="sources-line"' not in page(cockpit())


def test_a_failure_from_the_previous_local_day_names_its_day_on_the_card_and_the_panel():
    """Verifier F1 on #106: Sat 5 Dec, 10:16, seen Sun 01:17 in Warsaw (still 5 Dec in LA)."""
    sat = datetime(2026, 12, 5, 10, 16, tzinfo=TZ)
    down = model.SourceHealthView(
        model.SourceHealth("BBM", "failed", 0, "boom"), sat, (), since=sat
    )
    cp = replace(
        cockpit([view()]), source_health=(down,), now=datetime(2026, 12, 6, 1, 17, tzinfo=TZ)
    )
    assert "BBM failing since Sat 5 Dec, 10:16" in needs(page(cp))
    assert "read at Sat 5 Dec, 10:16" in side_panel(league(view(), cp))


def test_a_failure_from_before_the_restart_shows_as_not_read_with_no_pill_card_or_panel():
    """#105: the model gives a failure read before the daemon's start as not read."""
    down = model.SourceHealth("BBM", "failed", 0, "Playwright error", "player")
    stale = model.SourceHealthView(
        health.as_of(down, NOW, NOW.replace(hour=21), NOW, model.FANTASY_TZ), NOW, ()
    )
    ok = model.SourceHealthView(model.SourceHealth("X", "ok", 3), NOW, ())
    cp = replace(cockpit([view()]), source_health=(stale, ok))
    body = page(cp)
    assert "failing" not in bar(body) and '<section class="needs"' not in body
    assert (
        '<span class="lamp none" aria-hidden="true"></span>BBM <span class="dim">not read since '
        "the restart (last read failed at 13:00: Playwright error)</span>" in sources_line(body)
    )
    assert "Sources</h2>" not in side_panel(league(view(), cp))


def test_a_sources_name_and_reason_are_escaped():
    v = model.SourceHealthView(
        model.SourceHealth("B<b>&M", "failed", 0, "<script>x</script>"), NOW, ()
    )
    body = page(replace(cockpit(), source_health=(v,)))
    assert "B&lt;b&gt;&amp;M" in body and "<script>x" not in body


# -- one league: the head and the tabs ------------------------------------------------------


def test_the_league_head_has_a_breadcrumb_its_kind_teams_and_how_many_are_left_to_judge():
    rate = model.Rate("roto", "2001", "League 7", 4, 3, 2)
    old = add(fdate=date(2026, 12, 3), key="old")  # still to judge: the night before
    gone = add(fdate=date(2026, 12, 1), key="gone")
    body = league(view(rate=rate, adds=(add(),), lineup=(lineup(),), history=(old, gone)))
    assert '<nav class="crumb" aria-label="Breadcrumb"><a href="/">Tonight</a>' in body
    assert "<h1>League 7</h1>" in body and "Roto · 12 teams · " in body
    assert '<span class="todo">2 of 3 to judge</span>' in body
    assert "all judged" in league(view(lineup=(lineup(verdict=JUDGED),)))
    assert "Head to head · <span" in league(h2h(teams=None)) and "nothing to judge" in league(h2h())


def tabs(body: str) -> str:
    return body.split('<nav class="seg tabs" aria-label="Sections">')[1].split("</nav>")[0]


def test_a_roto_league_has_three_tabs_with_counts_and_an_h2h_league_two():
    v = view(
        adds=(add(),), lineup=(lineup(),), history=(add(key="h"),),
        saves=(model.LineupSave(NOW, "roto", "2001", FD, (SIT,)),),
        droppable=(Droppable(1, "2001", "Player M", "owner"),),
    )  # fmt: skip
    part = tabs(league(v))
    assert (
        '<a href="/league/x/1?tab=tonight" aria-current="page">Tonight <span class="n">2</span>'
        ' <span class="todo">· 2 to judge</span></a>'
    ) in part
    assert (
        '<a href="/league/x/1?tab=history">History <span class="n">2</span>'
        ' <span class="todo">· 1 to judge</span></a>'
    ) in part
    assert '<a href="/league/x/1?tab=droppable">Droppable <span class="n">1</span></a>' in part
    assert "Droppable" not in tabs(league(h2h()))
    assert '<span class="n">0</span>' in tabs(league(view(droppable=None)))


@pytest.mark.parametrize(
    ("v", "tab", "shown"),
    [
        (view(), "", "tonight"),
        (view(), "history", "history"),
        (view(), "droppable", "droppable"),
        (view(), "<x>", "tonight"),
        (h2h(), "droppable", "tonight"),  # an H2H league has no droppable list
        (h2h(), "history", "history"),
    ],
)
def test_each_tab_shows_what_it_says_and_an_unknown_one_shows_tonight(v, tab, shown):
    body = league(v, tab=tab)
    current = tabs(body).split(' aria-current="page">')[1].split(" <")[0]
    assert current == render.TAB_WORDS[shown]
    assert ("No lineup changes from" in body) == (shown == "tonight")
    assert ("Nothing earlier in the last two weeks." in body) == (shown == "history")
    assert ('aria-label="Droppable list"' in body) == (shown == "droppable")


# -- the side panel ---------------------------------------------------------------------------


def side_panel(body: str) -> str:
    return body.split('<aside class="side-col"')[1].split("</aside>")[0]


def test_the_side_panel_counts_the_passes_that_added_nobody_and_links_to_the_card():
    groups = (
        model.ReasonGroup("no add: 2 adds in this league today, cap 2", 12, NOW, NOW),
        model.ReasonGroup("no add: no free agent stands to gain", 1, NOW, NOW),
    )
    part = side_panel(league(view(no_adds=groups, adds_used=2)))
    assert "<h2>Adds for Fri 4 Dec</h2>" in part and "<strong>2 of 2</strong> used" in part
    assert 'class="meter full"' in part and part.count('class="pip on"') == 2
    assert (
        '<p class="dim">13 watch passes added nobody, see '
        '<a href="/league/roto/2001?tab=tonight#no-add">Tonight</a>.</p>'
    ) in part
    assert "cap reached" not in part and "no free agent" not in part
    quiet = side_panel(league(view()))
    assert (
        "<strong>0 of 2</strong>" in quiet
        and "meter full" not in quiet
        and "added nobody" not in quiet
    )
    over = side_panel(league(view(adds_used=3)))
    assert over.count('class="pip') == 3


def test_the_side_panel_shows_the_last_lineup_pass_and_its_problems():
    problems = ("sat below the top-150 <floor>", "SG behind games-played pace")
    part = side_panel(league(view(last_pass=model.LinePass(FD, NOW, problems))))
    assert "13:00 for Sun 6 Dec, raised:" in part and "top-150 &lt;floor&gt;" in part
    quiet = side_panel(league(view(last_pass=model.LinePass(FD, NOW, ()))))
    assert '13:00 for Sun 6 Dec · <span class="good">no problems</span>' in quiet
    assert "No lineup pass in the last two weeks." in side_panel(league(view()))


def test_the_side_panel_lists_the_droppable_list_in_short_for_roto_only():
    rows_ = (Droppable(1, "2001", "Player <M>", "owner"), Droppable(2, "2001", "Player N", "agent"))
    part = side_panel(league(view(droppable=rows_)))
    assert "<h2>Droppable · 2</h2><p>Player &lt;M&gt;, Player N</p>" in part
    assert "<h2>Droppable · 0</h2>" in side_panel(league(view()))
    assert "Could not be read" in side_panel(league(view(droppable=None)))
    h = side_panel(league(h2h()))
    assert "Droppable" not in h and "Adds for" not in h


def test_the_side_panel_shows_the_sources_only_when_one_is_failing():
    failing = replace(cockpit([view()]), source_health=SOURCES)
    part = side_panel(league(view(), failing))
    assert "<h2>Sources</h2>" in part
    assert '<li class="src bad"><span class="who"><span class="lamp off"' in part
    assert "Earlier: X: failed: HTTP 503, 2 watch passes, the last at Fri 4 Dec, 02:10" in part
    fine = replace(cockpit([view()]), source_health=SOURCES[:1])
    assert "<h2>Sources</h2>" not in side_panel(league(view(), fine))


def test_a_source_carried_from_an_earlier_night_says_so():
    v = model.SourceHealthView(
        model.SourceHealth("Reddit", "off", 0, "no API key"), EARLY, (), True
    )
    part = side_panel(league(view(), replace(cockpit([view()]), source_health=(v,))))
    assert "read at Fri 4 Dec, 02:10, an earlier night: not read yet tonight" in part
    tonight = replace(cockpit([view()]), source_health=(replace(v, carried=False),))
    assert "not read yet tonight" not in league(view(), tonight)


# -- the Tonight tab: lineup cards ----------------------------------------------------------


def test_a_lineup_card_is_tagged_titled_by_its_date_and_lists_only_the_moves():
    body = league(h2h(lineup=(lineup(),)))
    assert '<span class="kind k-lineup">LINEUP</span>' in body
    assert '<span class="dim">set 13:00 · 2 changes</span>' in body
    assert "<h2>Sun 6 Dec: Player B in for Player A at PG</h2>" in body
    group = body.split('<li class="group">')[1]
    assert "Player A" in group and "Player B" in group  # the sit and its start together
    assert "no game Saturday" in body and "plays vs BBB" in body
    for word in ("Would", "would do"):
        assert word not in body


def test_a_lineup_card_without_one_sit_and_its_start_is_titled_by_its_moves():
    three = league(h2h(lineup=(lineup(moves=(SIT, START, mv("Player C", "Util", "C", "shift"))),)))
    assert "<h2>Sun 6 Dec: Benched Player A, started Player B, moved Player C to C</h2>" in three
    apart = league(h2h(lineup=(lineup(moves=(SIT, mv("Player F", "BN", "SG", "start"))),)))
    assert "<h2>Sun 6 Dec: Benched Player A, started Player F</h2>" in apart
    starts = league(h2h(lineup=(lineup(moves=(START, mv("Player F", "BN", "SG", "start"))),)))
    assert "<h2>Sun 6 Dec: Started Player B, started Player F</h2>" in starts


def test_three_lineup_dates_show_three_move_lists_and_no_roster_outside_a_closed_details():
    dates = tuple(lineup(key=f"k{d}", fdate=date(2026, 12, d)) for d in (6, 7, 8))
    body = league(h2h(lineup=dates))
    assert body.count('<ol class="moves">') == 3 and body.count("<table>") == 3
    outside = body
    for part in body.split('<details class="roster">')[1:]:
        outside = outside.replace(part.split("</details>")[0], "")
    assert "<table>" not in outside and '<details class="roster" open' not in body


def test_the_whole_roster_is_one_folded_table_with_the_changed_rows_marked():
    rows_ = (
        ROW,
        replace(ROW, id="b", name="Player <Q>", status="O", locked=True, before="BN", after="BN"),
        replace(
            ROW, id="c", status="GTD", opponent=None, tip=None, rank=None, before="IL+", after="IL+"
        ),
        replace(ROW, id="d", opponent="@CCC", tip=None, before="SG", after="SG"),
    )
    body = league(h2h(lineup=(lineup(rows=rows_),)))
    roster = body.split('<details class="roster">')[1].split("</details>")[0]
    assert "Show the whole roster" in roster and "· 4 players, 1 changed" in roster
    assert "<th>Slot</th><th>Player</th><th>Game</th><th>Status</th>" in roster
    changed = roster.split('<tr class="changed">')[1].split("</tr>")[0]
    assert (
        '<span class="slot s-PG">PG</span><span class="to" aria-label="to">→</span><span class="slot s-BN">BN</span>'
        in changed
    )
    assert roster.count('<tr class="changed">') == 1
    assert 'Player &lt;Q&gt; <span class="dim">AAA</span> <span class=lock>locked</span>' in roster
    assert (
        "st-out" in roster
        and "st-doubt" in roster
        and '<span class="slot s-ILp">IL+</span>' in roster
    )
    assert '<span class="dim">no game</span>' in roster and "@CCC</td>" in roster
    assert "vs BBB <span" in roster
    assert "Show the whole roster" not in league(h2h(lineup=(lineup(rows=()),)))


def test_one_change_and_one_player_are_singular():
    body = league(h2h(lineup=(lineup(moves=(SIT,)),)))
    assert "set 13:00 · 1 change<" in body and "· 1 player, 1 changed" in body


@pytest.mark.parametrize(
    ("moves", "words"),
    [
        ((mv("A", "PG", "SG", "shift"),), "Moved A to SG"),
        ((mv("A", "BN", "IL", "il"), mv("B", "IL+", "BN", "il")), "Put A on IL, took B off IL+"),
        (tuple(mv(n, "BN", "PG", "start") for n in "ABCDE"), "Started A, started B, started C, 2 more"),
    ],
)  # fmt: skip
def test_lineup_words_name_each_kind_of_move(moves, words):
    assert render.lineup_words(moves) == words


def test_moves_that_do_not_pair_stand_alone():
    shift = mv("Player C", "Util", "C", "shift")
    il_in, il_out = mv("Player D", "BN", "IL", "il"), mv("Player E", "IL", "BN", "il")
    other = mv("Player F", "BN", "SG", "start")
    body = league(h2h(lineup=(lineup(moves=(SIT, other, shift, il_in, il_out), rows=()),)))
    groups = body.split('<li class="group">')[1:]
    assert len(groups) == 4  # A alone (F takes SG), F, C, and D with E
    assert "Player D" in groups[3] and "Player E" in groups[3]


@pytest.mark.parametrize(
    ("over", "tag"),
    [
        ({}, "Dry run"),
        ({"live": True, "saved": True}, "On Yahoo"),
        ({"live": True, "rejected": True}, "Yahoo rejected"),
        ({"live": True}, "Not sent"),
    ],
)
def test_a_lineup_card_is_tagged_with_what_became_of_it(over, tag):
    assert f">{tag}</span>" in league(h2h(lineup=(lineup(**over),)))


@pytest.mark.parametrize(
    ("verdict", "word"), [("agree", "agreed with"), ("disagree", "disagreed with")]
)
def test_a_lineup_that_replaced_a_judged_one_says_so(verdict, word):
    judged = model.Judged(verdict, "", NOW)
    body = league(h2h(lineup=(lineup(replaced=1, replaced_judged=judged),)))
    assert f"This lineup replaces the one you {word}" in body


def test_earlier_unjudged_lineups_are_counted_softly():
    assert "Replaces 1 earlier lineup for" in league(h2h(lineup=(lineup(replaced=1),)))
    assert "Replaces 2 earlier lineups" in league(h2h(lineup=(lineup(replaced=2),)))
    judged = lineup(replaced=1, replaced_judged=JUDGED, verdict=JUDGED)
    assert "Replaces 1 earlier lineup" in league(h2h(lineup=(judged,)))


def test_an_older_lineup_says_it_has_no_reasons():
    body = league(h2h(lineup=(lineup(detailed=False, rows=()),)))
    assert "Recorded before reasons were logged" in body


def test_claude_notes_and_kept_choices_show_escaped():
    c = lineup(
        advice="start <him>",
        notes_applied=("bench Player A",),
        kept_benched=("Player X",),
        kept_started=("Player Y",),
    )
    body = league(h2h(lineup=(c,)))
    assert "start &lt;him&gt;" in body and "Your notes: bench Player A" in body
    assert "Kept on the bench as you set: Player X" in body
    assert "Kept in as you set: Player Y" in body


def test_the_tonight_tab_lists_the_waiver_players_worth_a_claim_after_the_no_add_card():
    portis = model.ClaimView(
        "Bobby <Portis>",
        "MIL",
        date(2026, 12, 5),
        "Myles <Turner> & co",
        datetime(2026, 12, 4, 4, 30, tzinfo=TZ),
    )
    body = league(view(no_adds=(), claims=(portis,)))
    assert body.index('id="no-add"') < body.index('id="claims"')
    card = body.split('id="claims"')[1].split("</article>")[0]
    assert "<h2>Worth a claim</h2>" in card and "the agent never claims them" in card
    assert "<strong>worth a claim: Bobby &lt;Portis&gt; (clears Dec 5)</strong>" in card
    assert "Myles &lt;Turner&gt; &amp; co out, 04:30" in card  # the absent player's name too
    # Padded at the foot as the no-add card is.
    assert ".noadd .card-in, .claims .card-in { padding-bottom: 16px; }" in body
    assert 'id="claims"' not in league(view())  # none: no card
    assert 'id="claims"' not in league(h2h(claims=(portis,)))  # roto only


def test_with_no_lineup_change_the_tonight_tab_says_so():
    assert "No lineup changes from Fri 4 Dec on." in league(h2h())


# -- the judge bar -----------------------------------------------------------------------------


def test_the_judge_bar_posts_the_card_key_and_returns_to_the_league_page():
    body = league(h2h(lineup=(lineup(key='lineup|h2h|1001|2026-12-06|"x"'),)))
    bar_ = body.split('<div class="judge-bar">')[1].split("</div>")[0]
    assert 'action="/verdict"' in bar_ and 'method="post"' in bar_
    assert 'name="key" value="lineup|h2h|1001|2026-12-06|&quot;x&quot;"' in bar_
    assert 'name="back" value="/league/x/1?tab=tonight"' in bar_
    assert ">Agree</button>" in bar_ and ">I'd do it differently</button>" in bar_
    assert 'name="note"' in bar_ and "Not judged yet" in bar_ and "aria-pressed" not in bar_


def test_a_judged_card_shows_the_verdict_and_note_and_presses_its_button():
    v = model.Judged("disagree", "I'd keep <him>", datetime(2026, 12, 3, 9, 5, tzinfo=TZ))
    body = league(h2h(lineup=(lineup(verdict=v),)))
    assert "You&#x27;d do it differently" not in body  # a fixed word, not a value
    assert "You'd do it differently" in body and "I&#x27;d keep &lt;him&gt;" in body
    assert "Thu 3 Dec, 09:05" in body and "is-disagree" in body
    assert 'value="disagree" aria-pressed="true"' in body
    assert 'value="I&#x27;d keep &lt;him&gt;"' in body  # the note is prefilled to change
    agreed = league(h2h(lineup=(lineup(verdict=JUDGED),)))
    assert "You agreed" in agreed and 'value="agree" aria-pressed="true"' in agreed
    assert "Not judged yet" not in agreed and 'class="vnote"' not in agreed


# -- the Tonight tab: add cards -----------------------------------------------------------------


def test_an_add_card_is_tagged_and_titled_by_the_action_with_claudes_reason():
    c = add(
        drop=model.PlayerRef("202", "Player I"),
        reason="starts while <Player J> is out",
        confidence="medium",
        horizon_days=7,
    )
    body = league(view(adds=(c,)))
    assert '<span class="kind k-add">ADD</span><span class="tag t-dry">Dry run</span>' in body
    assert '<span class="tag t-sure">Medium confidence · ~7 days</span>' in body
    assert '<span class="dim">decided 13:00 for Sun 6 Dec</span>' in body
    assert "<h2>Add Player H, drop Player I</h2>" in body
    assert '<p class="reason">starts while &lt;Player J&gt; is out</p>' in body
    assert 'class="tag t-sure"' not in league(view(adds=(add(),)))
    assert "~1 day<" in league(view(adds=(add(horizon_days=1),)))
    assert '<span class="tag t-sure">Low confidence</span>' in league(
        view(adds=(add(confidence="low"),))
    )


def test_an_add_into_an_open_spot_says_so_and_out_is_the_open_spot():
    body = league(view(adds=(add(),)))
    assert "<h2>Add Player H into an open spot</h2>" in body
    assert "Open roster spot: nobody dropped" in body


@pytest.mark.parametrize(
    ("over", "tag", "why"),
    [
        ({"sent": True, "saved": True, "result": "saved"}, "On Yahoo", None),
        ({"sent": True, "result": "not saved: Yahoo said <no>"}, "Yahoo rejected", "Yahoo said &lt;no&gt;"),
        ({"sent": True, "result": "unconfirmed: no read-back; Yahoo may have kept it"}, "Unconfirmed", "may have kept it"),
        ({"result": "not sent: yielded to a lineup check"}, "Not sent", "yielded to a lineup check"),
        ({"result": "shadow"}, "Dry run", None),
    ],
)  # fmt: skip
def test_an_add_card_says_what_yahoo_did_with_it_and_why(over, tag, why):
    body = league(view(adds=(add(live=over["result"] != "shadow", **over),)))
    assert f">{tag}</span>" in body
    assert (why is not None) == ('<p class="flag">Yahoo: ' in body)
    assert why is None or why in body


def side(**over) -> model.Side:
    s = model.Side(
        name="Player H", team="AAA", where="SG, SF", status=None, news="starts <tonight>",
        rostered=12.0, rostered_change=4.0, rank_season=180, rank_l14=60, opponent=None,
        tip=None, tonight="30 min, 18 pts",
    )  # fmt: skip
    return replace(s, **over)


def inputs(**over) -> model.AddInputs:
    i = model.AddInputs(
        add=side(),
        drop=side(name="Player I", where="BN", status="GTD", news=None, rostered=None,
                  rostered_change=None, rank_season=250, rank_l14=300, opponent="@DDD",
                  tip=NOW, tonight=None),
        events=(model.EventView("starter_out", "Player J", "AAA", "out <tonight>"),),
        posts=(
            model.PostView("bluesky", "Analyst", NOW, "J is <out>", 'https://e.example/p?a=1&b="2"'),
            model.PostView("reddit", "Fan", None, "no link", None),
        ),
        open_spot=False,
        offered=3,
    )  # fmt: skip
    return replace(i, **over)


def matchup(body: str) -> tuple[str, str]:
    part = body.split('<div class="matchup">')[1]
    return part.split('<div class="side side-in">')[1].split("</div>")[0], part.split(
        '<div class="side side-out'
    )[1].split("</div>")[0]


def test_in_and_out_stand_side_by_side_with_what_claude_saw_of_each():
    c = add(
        drop=model.PlayerRef("202", "Player I"),
        inputs=inputs(),
        drop_reason="weakest <on> the list",
    )
    in_, out = matchup(league(view(adds=(c,))))
    assert '<p class="role">IN</p>' in in_ and '<span class="where">AAA · SG, SF</span>' in in_
    assert "Tonight: <strong>30 min, 18 pts</strong>" in in_
    assert (
        'Rostered 12% <span class="trend t-up">+4</span> · rank 180 this season, 60 over the last 14 days'
        in in_
    )
    assert "starts &lt;tonight&gt;" in in_
    assert (
        '<p class="role">OUT</p>' in out
        and "Player I" in out
        and '<span class="where">AAA · BN</span>' in out
    )
    assert "Rank <strong>250</strong> this season, 300 over the last 14 days" in out
    assert "weakest &lt;on&gt; the list" in out and "st-doubt" in out
    assert "Next game @DDD 13:00" in out


def test_a_side_claude_did_not_see_and_unknown_figures_read_as_dashes():
    i = inputs(add=None, drop=None)
    c = add(drop=model.PlayerRef("202", "Player <I>"), inputs=i, drop_reason="the weakest")
    in_, out = matchup(league(view(adds=(c,))))
    assert "Player H" in in_ and "Not in what Claude saw" in in_
    assert "Player &lt;I&gt;" in out and "Not in what Claude saw" in out and "the weakest" in out
    bare = side(rostered=None, rank_season=None, news=None, tonight=None, team=None, where=None)
    in_, out = matchup(
        league(
            view(
                adds=(
                    add(drop=model.PlayerRef("2", "Player I"), inputs=inputs(add=bare, drop=bare)),
                )
            )
        )
    )
    assert "Rostered – · rank – this season, 60" in in_ and "Tonight" not in in_
    assert '<span class="where"></span>' in in_ and "Next game" not in out
    flat = side(rostered=30.0, rostered_change=0.0)
    in_, _ = matchup(league(view(adds=(add(inputs=inputs(add=flat)),))))
    assert "Rostered 30% · rank" in in_
    down = side(rostered_change=-2.0)
    in_, _ = matchup(league(view(adds=(add(inputs=inputs(add=down)),))))
    assert 't-down">-2<' in in_
    no_tip = side(opponent="@EEE", tip=None)
    _, out = matchup(
        league(view(adds=(add(drop=model.PlayerRef("2", "P"), inputs=inputs(drop=no_tip)),)))
    )
    assert "Next game @EEE</p>" in out
    tip_only = side(opponent=None, tip=NOW)
    _, out = matchup(
        league(view(adds=(add(drop=model.PlayerRef("2", "P"), inputs=inputs(drop=tip_only)),)))
    )
    assert "Next game  13:00</p>" in out


def test_each_side_shows_its_bbm_today_and_rest_of_season_with_the_read_time():
    today = model.BbmView("today", 33.0, "14.2 pts <3pm>", NOW, ("Josh: <Buy>",))
    ros = model.BbmView("ros", None, "9.1 pts", None)
    i = inputs(add=side(bbm=(today, ros)), drop=side(name="Player I", bbm=(ros,)))
    body = league(view(adds=(add(drop=model.PlayerRef("2", "Player I"), inputs=i),)))
    in_, out = matchup(body)
    assert (
        '<span class="dim">BBM today</span> <span class="num">33 min</span>:'
        ' 14.2 pts &lt;3pm&gt; <span class="dim">read 13:00</span>'
        ' <span class="dim">Josh: &lt;Buy&gt;</span>'
    ) in in_
    assert '<span class="dim">BBM rest of season</span>: 9.1 pts</p>' in in_
    assert '<span class="dim">BBM rest of season</span>: 9.1 pts</p>' in out
    assert "no Basketball Monster projections" not in body


def source(**over) -> model.SourceView:
    s = model.SourceView(
        kind="post", verified=True, by="Analyst", at=NOW, says="J is <out>",
        url='https://e.example/p?a=1&b="2"',
    )  # fmt: skip
    return replace(s, **over)


def test_an_add_card_lists_its_sources_with_a_tick_when_verified_its_host_linked_and_its_note():
    found = (
        source(),
        source(kind="web", by="news.example.com", at=None, title="J <out> 2 weeks",
               url="https://news.example.com/j"),
        source(kind="web", verified=False, by="made.example", at=None, says="out a month",
               url=None),
        source(kind="projection", by="201:ros", at=None, url=None, says="30 mpg"),
        source(kind="absence", by="NBA injury report", at=None, url=None, says="J out"),
    )  # fmt: skip
    body = league(view(adds=(add(sources=found),)))
    part = body.split('<ul class="srcs" aria-label="Sources">')[1].split("</ul>")[0]
    assert part.index("Post") < part.index("Web page") < part.index("Projection")
    assert part.index("Projection") < part.index("Absence") < part.index("NBA injury report")
    assert part.count('aria-label="verified">✓</span>') == 4
    assert part.count('aria-label="not verified">✗</span>') == 1
    assert (
        'href="https://e.example/p?a=1&amp;b=&quot;2&quot;" target="_blank" rel="noopener noreferrer">Analyst</a>'
        in part
    )
    assert '>news.example.com</a> <span class="dim">J &lt;out&gt; 2 weeks</span>' in part
    assert '<span class="says">J is &lt;out&gt;</span>' in part
    assert part.count("Not verified") == 1 and 'class="source unverified"' in part
    assert "<strong>made.example</strong>" in part and '<span class="dim">13:00</span>' in part


def test_an_add_card_without_sources_says_when_they_were_not_kept_or_none_was_cited():
    assert "Recorded before sources were kept." in league(view(adds=(add(),)))
    body = league(view(adds=(add(sources=()),)))
    assert "No source cited." in body and "Recorded before" not in body


def test_the_footer_says_how_many_free_agents_claude_chose_from_and_a_missing_input():
    body = league(view(adds=(add(inputs=inputs()),)))
    assert "Claude chose from 3 free agents · no Basketball Monster projections" in body
    spot = league(view(adds=(add(inputs=inputs(open_spot=True, offered=1, add=None, drop=None)),)))
    assert "Claude chose from 1 free agent, with an open roster spot · no Basketball" in spot
    assert "Claude chose" not in league(view(adds=(add(),)))


def test_what_the_add_acted_on_is_folded_with_its_events_and_posts():
    body = league(view(adds=(add(inputs=inputs()),)))
    acted = body.split('<details class="acted"><summary>What it acted on</summary>')[1].split(
        "</details>"
    )[0]
    assert "out &lt;tonight&gt;" in acted and "Trending on Yahoo" not in acted
    assert 'href="https://e.example/p?a=1&amp;b=&quot;2&quot;"' in acted
    assert acted.count("Open the post") == 1  # the post with no safe link has none
    assert "J is &lt;out&gt;" in acted and "<strong>Analyst</strong>" in acted
    trending = inputs(events=(model.EventView("trending", "Player H", "AAA", "adds up"),), posts=())
    part = league(view(adds=(add(inputs=trending),)))
    assert "Trending on Yahoo" in part and "Posts Claude read" not in part
    assert "What it acted on" not in league(view(adds=(add(inputs=inputs(events=(), posts=())),)))
    old = league(view(adds=(add(evidence=("Player J: <out> tonight",)),)))
    assert "What it acted on" in old and "Player J: &lt;out&gt; tonight" in old
    assert "What it acted on" not in league(view(adds=(add(),)))


def test_the_minutes_history_reads_with_its_basis_and_sample():
    line = "+7.9 min per game over 6 games without Player J (vs 20 with)"
    j = model.EventView("starter_out", "Player J", "AAA", "out", line, "from the games they missed")
    k = model.EventView("starter_out", "Player K", "AAA", "out", "+1 <min>", None)
    body = league(view(adds=(add(inputs=inputs(events=(j, k))),)))
    assert (
        "Minutes history, our own box scores, from the games they missed:</span> " + line
    ) in body
    assert "Minutes history, our own box scores:</span> +1 &lt;min&gt;" in body


def test_no_add_tonight_is_one_compact_card_with_the_passes_and_why():
    groups = (
        model.ReasonGroup("no add: nobody <droppable>", 3, NOW, NOW.replace(hour=15)),
        model.ReasonGroup("no add: no free agent stands to gain", 1, NOW, NOW),
    )
    body = league(view(no_adds=groups))
    card = body.split('<article class="card noadd"')[1].split("</article>")[0]
    assert "<h2>No add tonight</h2>" in card and "4 watch passes looked at this league" in card
    assert '<article class="card noadd" id="no-add">' in body
    assert (
        "<strong>nobody &lt;droppable&gt;</strong>" in card
        and "<strong>no free agent gained</strong>" in card
    )
    assert "3 watch passes, 13:00 to 15:00" in card and "1 watch pass, 13:00</span>" in card
    never = league(view())
    assert "The adds watch made no call in this league on this night." in never
    assert "No add tonight" not in league(view(adds=(add(),))) and "No add tonight" not in league(
        h2h()
    )


def test_a_no_add_reason_shows_once_when_its_detail_only_adds_the_no_add_prefix():
    r = "one good night, no role change"
    body = league(view(no_adds=(model.ReasonGroup("no add: " + r, 1, NOW, NOW),)))
    assert body.count(r) == 1
    assert f"<li><strong>{r}</strong>" in body and 'class="full"' not in body


def test_a_no_add_detail_that_says_more_than_the_plain_reason_is_still_shown():
    full = "no add: nobody on the droppable list can be dropped, and no open spot"
    card = league(view(no_adds=(model.ReasonGroup(full, 1, NOW, NOW),)))
    assert "<strong>no droppable player</strong>" in card
    assert f'<span class="full">{full}</span>' in card


def test_two_passes_with_the_same_reason_show_one_line_with_two_watch_passes():
    r = "one good night, no role change"
    groups = model.ReasonGroup("no add: " + r, 2, NOW.replace(hour=11), NOW)
    body = league(view(no_adds=(groups,)))
    card = body.split('<article class="card noadd"')[1].split("</article>")[0]
    assert card.count("<li>") == 1 and card.count(r) == 1
    assert "2 watch passes, 11:00 to 13:00" in card


def test_passes_that_added_nobody_beside_an_add_show_their_reasons_where_the_panel_links():
    full = "no add: nobody on the droppable list can be dropped, and no open spot"
    groups = (model.ReasonGroup(full, 2, NOW.replace(hour=11), NOW),)
    body = league(view(adds=(add(),), no_adds=groups))
    assert 'href="/league/roto/2001?tab=tonight#no-add">Tonight</a>' in side_panel(body)
    main = body.split('<div class="main-col">')[1].split('<aside class="side-col"')[0]
    assert main.index('class="card is-') < main.index('<article class="card noadd" id="no-add">')
    card = main.split('<article class="card noadd"')[1].split("</article>")[0]
    assert "<h2>Passes that added nobody</h2>" in card and "No add tonight" not in card
    assert "2 watch passes looked at this league and added nobody:" in card
    assert "<strong>no droppable player</strong>" in card and full in card
    assert "2 watch passes, 11:00 to 13:00" in card


def test_the_tonight_tab_puts_the_adds_first_then_the_lineups_by_date():
    body = league(
        view(adds=(add(),), lineup=(lineup(key="a"), lineup(key="b", fdate=date(2026, 12, 7))))
    )
    assert body.index("k-add") < body.index("Sun 6 Dec: ") < body.index("Mon 7 Dec: ")


# -- the History and Droppable tabs ---------------------------------------------------------


def history(v) -> list[str]:
    body = league(v, tab="history")
    return (
        body.split('<section class="panel history" aria-label="History">')[1]
        .split("</section>")[0]
        .split('<details class="hrow"')[1:]
    )


def summary(row: str) -> str:
    return row.split("<summary>")[1].split("</summary>")[0]


def test_history_is_a_line_a_day_and_save_newest_first_each_opening_its_moves():
    old = lineup(fdate=date(2026, 12, 2), key="old", at=NOW)
    save = model.LineupSave(NOW, "h2h", "1001", date(2026, 12, 3), (SIT, START))
    first, second = history(h2h(history=(old,), saves=(save,)))
    assert '<span class="d">Thu 3 Dec</span>' in summary(first)
    assert 'Benched Player A, started Player B <span class="dim">· 2 changes</span>' in summary(
        first
    )
    assert '<span class="tag t-saved">On Yahoo</span>' in summary(first)
    assert '<li class="group">' in first and "Saved 13:00." in first and "judge-bar" not in first
    assert '<span class="tag t-dry">Dry run · not judged</span>' in summary(second)
    assert second.startswith(f' id="{render.card_id("old")}">')
    assert 'name="back" value="/league/x/1?tab=history"' in second


def test_history_rows_say_the_verdict_and_an_add_opens_its_reason_and_sources():
    agreed = add(
        fdate=date(2026, 12, 2), key="a", verdict=JUDGED, reason="why <not>", sources=(source(),)
    )
    differ = lineup(
        fdate=date(2026, 12, 1),
        key="d",
        live=True,
        saved=True,
        verdict=model.Judged("disagree", "", NOW),
    )
    bare = add(fdate=date(2026, 11, 30), key="b", drop=model.PlayerRef("2", "Player L"))
    a, d, b = history(view(history=(agreed, differ, bare)))
    assert 'Added Player H into an open spot <span class="dim">· roto add</span>' in summary(a)
    assert "Dry run · you agreed" in summary(a) and "why &lt;not&gt;" in a and 'class="srcs"' in a
    assert "On Yahoo · you&#x27;d do it differently" in summary(d)
    assert "Added Player H, dropped Player L" in summary(b) and 'class="reason"' not in b
    assert 'class="srcs"' not in b


def test_history_lists_the_owners_own_adds_and_says_when_it_is_empty():
    own = model.Supervised(
        NOW, "roto", "2001", date(2026, 12, 3), model.PlayerRef("1", "Player K"), None
    )
    dropped = replace(own, fdate=FD, drop=model.PlayerRef("2", "Player L"))
    first, second = history(view(supervised=(own, dropped)))
    assert "Added Player K, dropped Player L" in summary(first)
    assert (
        'Added Player K into an open spot <span class="dim">· by you, with adds-once</span>'
        in summary(second)
    )
    assert "Made by you at 13:00." in second and ">On Yahoo</span>" in summary(second)
    assert "Nothing earlier in the last two weeks." in league(view(), tab="history")


def test_the_droppable_tab_shows_who_and_how_to_change_it_in_chat():
    rows_ = (
        Droppable(1, "2001", "Player <M>", "owner", date(2026, 12, 9)),
        Droppable(2, "2001", "Player N", "agent"),
    )
    body = league(view(droppable=rows_, name="League <7>"), tab="droppable")
    part = body.split('aria-label="Droppable list">')[1].split("</section>")[0]
    assert "The adds may drop only these." in part and "droppable in League &lt;7&gt;" in part
    assert "Player &lt;M&gt;" in part and "you listed him, until Wed 9 Dec" in part
    assert "the agent added him" in part
    assert "can only add into an open" in league(view(), tab="droppable")
    assert "could not be read" in league(view(droppable=None), tab="droppable")


# -- misc ------------------------------------------------------------------------------------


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


def test_no_page_has_an_inline_style_or_loads_anything_from_the_network():
    """The CSP allows the one nonced stylesheet and script: an inline style would not apply,
    and nothing may load from elsewhere."""
    v = view(
        adds=(add(inputs=inputs(), sources=(source(),)),),
        lineup=(lineup(),),
        history=(lineup(key="h"),),
    )
    out = model.Absence("Regular R", "ORL", True, "out")
    g = gains_view(
        [team(regulars=[model.RegularView(regular(), ())])],
        out_tonight=(model.OutCard(out, model.RegularView(regular(), ())),),
    )
    for body in (
        page(cockpit([v])),
        league(v),
        league(v, tab="history"),
        league(v, tab="droppable"),
        render.gains(cockpit(), g, nonce="n0nce", open_="1"),
    ):
        assert " style=" not in body and "<link" not in body and " src=" not in body
        assert body.count("<style") == 1 and body.count("<script") == 1
        assert "@import" not in body and "url(" not in body


# -- who gains -----------------------------------------------------------------------------

BAD = "<script>x</script>"


def gain(name="Teammate T", **over) -> Gain:
    g = Gain(
        person_id=1,
        name=name,
        games_without=4,
        games_with=6,
        confidence="medium",
        minutes=6.24,
        usage=0.01,
        points=4.0,
        rebounds=-2.04,
        assists=1.0,
        steals=0.2,
        blocks=-0.04,
        threes=0.5,
        turnovers=0.3,
        fg_pct=0.05,
        ft_pct=None,
    )
    return replace(g, **over)


GAIN = gain()


def regular(
    player="Regular R", gains=(GAIN,), basis="learned", backups=(), first=False, **over
) -> WhoGains:
    found = Beneficiaries((player,), basis, gains, "learned from 4 games", backups, first)
    w = WhoGains(1, player, "ORL", found, 4, 6, 0, 0, "high")
    return replace(w, **over)


def team(name="ORL", regulars=(), hints=()) -> model.TeamGains:
    return model.TeamGains(name, tuple(regulars), tuple(hints))


def gains_view(teams=(), **over) -> model.GainsView:
    g = model.GainsView(True, False, NOW, tuple(teams), (), False)
    return replace(g, **over)


def gains_page(g, **kw) -> str:
    return render.gains(cockpit(), g, nonce="n0nce", **kw)


def one(entry: WhoGains, **kw) -> str:
    """The page of one team with one regular, his row."""
    body = gains_page(gains_view([team(regulars=[model.RegularView(entry, ())])]), **kw)
    return body.split('<details class="reg"')[1].split("</details>")[0]


def test_who_gains_escapes_every_name_and_note():
    mine = Hint(1, BAD + "out", BAD + "gains", note=BAD + "note", team=BAD)
    loose = Hint(2, BAD + "far", BAD + "away", team=None)
    r = model.RegularView(regular(BAD + "player", gains=(gain(BAD + "mate"),)), (mine,))
    absent = model.OutCard(model.Absence(BAD + "absent", BAD, True, BAD + "why", may_miss=True), r)
    body = gains_page(
        gains_view(
            [team(BAD, [r], [replace(mine, id=3)])], unplaced=(loose,), out_tonight=(absent,)
        ),
        q="",
    )
    assert "<script>x" not in body
    for text in ("player", "mate", "gains", "note", "out", "far", "away", "absent", "why"):
        assert f"&lt;script&gt;x&lt;/script&gt;{text}" in body
    assert 'href="/gains?team=%3Cscript%3Ex%3C/script%3E"' in body
    searched = gains_page(gains_view([team(BAD, [r])]), q=BAD)
    assert "<script>x" not in searched and 'value="&lt;script&gt;x&lt;/script&gt;"' in searched


def test_with_no_query_the_page_shows_one_team_not_every_team():
    teams = [
        team(t, [model.RegularView(regular(f"Regular {t}", team=t, person_id=i), ())])
        for i, t in enumerate(("ATL", "BOS", "CHI"))
    ]
    body = gains_page(gains_view(teams))
    assert body.count('<details class="reg"') == 1 and "Regular ATL" in body
    assert (
        '<h2 id="team-h">ATL</h2><span class="dim">1 regular · most games missed first</span>'
        in body
    )
    links = body.split('<nav class="team-links" aria-label="Teams">')[1].split("</nav>")[0]
    assert '<a href="/gains?team=ATL" aria-current="page">ATL <span class="n">1</span></a>' in links
    assert '<a href="/gains?team=BOS">BOS <span class="n">1</span></a>' in links
    chi = gains_page(gains_view(teams), team="CHI")
    assert chi.count('<details class="reg"') == 1 and "Regular CHI" in chi
    assert '<a href="/gains?team=CHI" aria-current="page">' in chi
    assert "Regular ATL" in gains_page(gains_view(teams), team="ZZZ")  # unknown: the default


def test_the_default_team_is_the_first_out_tonight_players():
    teams = [
        team(t, [model.RegularView(regular(f"Regular {t}", team=t), ())]) for t in ("ATL", "BOS")
    ]
    out = (model.OutCard(model.Absence("Someone", "BOS", False, "out"), None),)
    assert "Regular BOS" in gains_page(gains_view(teams, out_tonight=out))
    assert '<h2 id="team-h">ATL</h2>' in gains_page(gains_view(teams, out_tonight=out), team="ATL")


def test_the_search_finds_a_gainer_on_another_team_with_his_regulars_team_named():
    a = model.RegularView(
        regular("Regular A", gains=(gain("Bench <Guy>"),), team="ATL", person_id=5), ()
    )
    b = model.RegularView(regular("Regular B", team="BOS", position="C"), ())
    body = gains_page(gains_view([team("ATL", [a]), team("BOS", [b])]), team="BOS", q="  bench ")
    assert '<h2 id="team-h">Matches for “bench”</h2><span class="dim">1 regular</span>' in body
    assert body.count('<details class="reg"') == 1 and "Regular A" in body
    assert '<strong>Regular A</strong> <span class="dim">ATL</span>' in body
    assert (
        'value="bench"' in body
        and 'aria-current="page">' not in body.split("team-links")[1].split("</nav>")[0]
    )
    none = gains_page(gains_view([team("ATL", [a])]), q="nobody")
    assert "No regular, gainer or backup matches that name." in none and "0 regulars" in none


def test_a_team_with_no_regulars_says_so_and_shows_its_hints():
    h = Hint(1, "Bench Guy", "Wing W", note="hot hand", until=FD, team="BKN")
    body = gains_page(gains_view([team("BKN", hints=[h])]))
    assert render.NO_REGULAR in body and "0 regulars" in body
    assert "When Bench Guy is out, Wing W gains" in body
    assert "hot hand" in body and "until Sun 6 Dec" in body and "your hint" in body


def test_a_regulars_row_is_folded_with_his_games_his_confidence_and_his_top_three_gainers():
    four = tuple(
        gain(f"Mate {n}", shrunk=1.0 - n / 10, value=1.0, confidence="low" if n == 2 else "high")
        for n in range(4)
    )
    row = one(regular(gains=four, past_missed=3, past_played=7, position="PG"))
    assert row.startswith(' id="r-1"><summary>')
    assert (
        '<span class="dot c-high" title="high confidence"></span><strong>Regular R</strong> <span class="dim">PG</span>'
        in row
    )
    assert "missed 4 of 10 this season · 3 last season" in row
    chips = row.split('<span class="chips">')[1].split("</span></summary>")[0]
    assert chips.count('class="chip') == 3 and "Mate 3" not in chips
    assert '<span class="chip">Mate 0 <b>+1.00</b></span>' in chips
    assert '<span class="chip low">Mate 2 <b>+0.80</b></span>' in chips
    plain = one(regular())
    assert (
        "missed 4 of 10 this season</span>" in plain
        and "last season" not in plain.split("</summary>")[0]
    )
    assert '<span class="chip">Teammate T <b>+6.2 min</b></span>' in plain  # ranked by minutes
    assert " open>" not in plain and plain.startswith(' id="r-1"><summary>')
    assert one(regular(), open_="1").startswith(' id="r-1" open><summary>')


def test_a_regulars_open_row_shows_each_teammates_gains_with_losses_in_the_alarm_colour():
    two = regular(gains=(gain(past_without=2, past_with=5),))
    row = one(two)
    body = row.split('<th scope="row" class="who">Teammate T</th>')[1].split("</tr>")[0]
    cells = [c.split(">", 1)[1].split("<")[0] for c in body.split("<td")[1:]]
    # Value (none: ranked by minutes), Min, Pts, Reb, Ast, 3PM, Stl, Blk, TO
    assert cells[:9] == ["–", "+6.2", "+4.0", "-2.0", "+1.0", "+0.5", "+0.2", "+0.0", "+0.3"]
    assert cells[9:11] == ["4 vs 6", "2 vs 5"]
    assert '<td class="num loss">-2.0</td>' in body  # a loss
    assert '<td class="num flat">+0.0</td>' in body  # -0.04 is none, never "-0.0"
    assert '<td class="num loss">+0.3</td>' in body  # more turnovers count against
    assert '<td class="num">+4.0</td>' in body  # a gain in plain ink
    assert '<td class="num">-0.5</td>' in one(regular(gains=(gain(turnovers=-0.5),)))
    assert '<td class="num flat">+0.1</td>' in one(regular(gains=(gain(steals=0.05),)))
    assert 'class="tag t-live">medium</span>' in body
    assert "FG%" not in row and '<th class="num">TO</th><th class="num">This season</th>' in row
    lone = one(regular(gains=(gain(games_without=0, games_with=0),)))
    assert '<td class="num nowrap">–</td>' in lone


def test_a_gains_value_is_shown_shrunk_with_the_unshrunk_one_in_its_title():
    valued = regular(gains=(gain(value=0.9049, shrunk=0.47391, past_without=3, past_with=8),))
    row = one(valued)
    body = row.split('<th scope="row" class="who">Teammate T</th>')[1]
    # 4 vs 6 this season, 3 vs 8 last at half weight: 4 + 1.5 games.
    assert body.startswith(
        '<td class="num val" title="9-cat +0.90, shrunk for 5.5 games">+0.47</td>'
    )
    zero = one(regular(gains=(gain(value=-0.004, shrunk=-0.0001, games_without=1),)))
    assert 'title="9-cat +0.00, shrunk for 1 game">+0.00</td>' in zero  # never "-0.00"


def test_a_gain_without_both_values_shows_none():
    halves = (gain(value=0.9, shrunk=None), gain(name="Other O", value=None, shrunk=0.4))
    row = one(regular(gains=halves))
    for name in ("Teammate T", "Other O"):
        body = row.split(f'<th scope="row" class="who">{name}</th>')[1].split("</tr>")[0]
        assert body.startswith('<td class="num">–</td>')


JEVON = Backup(6, "Jevon <b>Carter</b>", "PG", 14.04, 0, 0)
NO_START = Backup(7, "Emanuel Miller", None, 9.0, 2, 1)


def test_a_regulars_position_backups_follow_his_learned_gains_as_dashed_chips():
    entry = regular(backups=(JEVON, NO_START))
    row = one(entry)
    assert "<b>Carter" not in row
    backups = row.split('<div class="backups">')[1].split("</div>")[0]
    assert '<span class="dim">Then, at his position:</span>' in backups
    line = entry.found.line(JEVON).replace("<", "&lt;").replace(">", "&gt;")
    assert (
        f'<span class="chip dashed" title="{line}">Jevon &lt;b&gt;Carter&lt;/b&gt; <span class="dim">PG · 14.0 min</span>'
        in backups
    )
    assert 'Emanuel Miller <span class="dim">9.0 min</span>' in backups
    assert row.index("</table>") < row.index('<div class="backups">')


def test_backups_listed_first_say_so():
    low = regular(gains=(gain(confidence="low"),), backups=(JEVON,), first=True)
    assert "Listed first, as every learned gain is of low confidence." in one(low)


def test_a_regular_with_no_sample_shows_his_position_backups_as_chips_and_says_why():
    alone = regular(basis="position", gains=(), backups=(JEVON, NO_START))
    row = one(alone)
    chips = row.split('<span class="chips">')[1].split("</span></summary>")[0]
    assert (
        '<span class="chip dashed">Jevon &lt;b&gt;Carter&lt;/b&gt; <span class="dim">PG</span></span>'
        in chips
    )
    assert '<span class="chip dashed">Emanuel Miller <span class="dim"></span></span>' in chips
    assert "No sample to learn from: learned from 4 games" in row and "<table" not in row
    assert "No games without him yet. At his position:" in row
    nobody = one(regular(basis="position", gains=()))
    assert '<span class="dim">nobody listed</span>' in nobody and 'class="backups"' not in nobody


def test_a_regulars_own_hint_sits_in_his_row_without_repeating_his_name():
    h = Hint(1, "Regular R", "Wing W", note="hot hand", team="ORL")
    body = gains_page(gains_view([team(regulars=[model.RegularView(regular(), (h,))])]))
    row = body.split('<details class="reg"')[1].split("</details>")[0]
    assert "your hint</span><span>Wing W gains</span>" in row and "hot hand" in row
    assert "When Regular R is out" not in body


def test_the_regulars_rows_link_by_person_and_the_href_opens_his_row():
    assert render.gains_href("OKC") == "/gains?team=OKC"
    assert render.gains_href("OKC", "12") == "/gains?team=OKC&open=12#r-12"


def outs(body: str) -> str:
    return body.split('<section class="outs"')[1].split("</section>")[0]


def test_out_tonight_shows_a_card_per_absence_with_his_top_three_gainers_as_bars():
    four = tuple(gain(f"Mate {n}", shrunk=2.0 - n, value=1.0) for n in range(4))
    entry = model.RegularView(regular(gains=four, position="C", person_id=9), ())
    alone = model.RegularView(regular("Alone A", basis="position", gains=(), backups=(JEVON,)), ())
    cards = (
        model.OutCard(model.Absence("Regular R", "ORL", True, "out by Yahoo"), entry),
        model.OutCard(model.Absence("Alone A", "ORL", False, "out"), alone),
        model.OutCard(model.Absence("Not Mapped", "BOS", False, "out"), None),
    )
    part = outs(gains_page(gains_view([team(regulars=[entry, alone])], out_tonight=cards)))
    first, second, third = part.split('<a class="out"')[1:]
    assert first.startswith(' href="/gains?team=ORL&amp;open=9#r-9">')
    assert '<strong>Regular R</strong><span class="tag t-trend">your player</span>' in first
    assert '<span class="dim">ORL · C</span>' in first
    assert first.count('class="bar-row"') == 3 and "Mate 3" not in first
    assert (
        '<span class="gbar"><span class="w-100"></span></span><span class="num">+2.00</span>'
        in first
    )
    assert '<span class="w-50"></span></span><span class="num">+1.00</span>' in first
    assert (
        '<span class="w-5"></span></span><span class="num">+0.00</span>' in first
    )  # at least a sliver
    assert "your player" not in second and 'class="chip dashed"' in second
    assert third.startswith(' href="/gains?team=BOS">') and "Not in the who-gains map" in third
    assert '<span class="dim">BOS</span>' in third
    assert '<section class="outs"' not in gains_page(gains_view([team()]))


def test_a_may_miss_card_is_tagged_and_says_its_source_and_games_missed():
    entry = model.RegularView(regular(gains=(gain("Mate 0"),), person_id=9), ())
    reason = "may miss his team's next games, 1 game missed; NBA injury report of 06 Dec"
    cards = (
        model.OutCard(model.Absence("Regular R", "ORL", False, reason, may_miss=True), entry),
        model.OutCard(model.Absence("Other O", "ORL", False, "left early"), None),
    )
    part = outs(gains_page(gains_view([team(regulars=[entry])], out_tonight=cards)))
    first, second = part.split('<a class="out"')[1:]
    assert '<strong>Regular R</strong><span class="tag t-live">may miss</span>' in first
    assert f'<span class="out-why dim">{html.escape(reason)}</span>' in first
    assert "may miss" not in second and "left early" not in second  # only a may_miss says why
    bare = model.OutCard(model.Absence("Regular R", "ORL", False, "", may_miss=True), entry)
    assert "out-why" not in outs(
        gains_page(gains_view([team(regulars=[entry])], out_tonight=(bare,)))
    )


def test_out_tonight_bars_hold_when_no_gain_is_above_zero():
    low = model.RegularView(regular(gains=(gain(shrunk=-0.3, value=-0.2),)), ())
    part = outs(
        gains_page(
            gains_view(
                [team(regulars=[low])],
                out_tonight=(model.OutCard(model.Absence("Regular R", "ORL", False, ""), low),),
            )
        )
    )
    assert '<span class="w-5"></span></span><span class="num">-0.30</span>' in part


@pytest.mark.parametrize(
    ("over", "text", "absent"),
    [
        ({"built": False, "computed_at": None}, render.NOT_BUILT, "· built"),
        (
            {"built": False, "unreadable": True, "computed_at": None},
            "map could not be read",
            render.NOT_BUILT,
        ),
        ({"hints_unreadable": True}, "Your hints could not be read", render.NOT_BUILT),
        ({}, "· built 13:00", render.NOT_BUILT),
    ],
)
def test_who_gains_says_when_the_map_or_the_hints_are_missing(over, text, absent):
    body = gains_page(gains_view(**over))
    assert text in body and absent not in body


def test_without_a_team_there_is_no_picker_and_no_team():
    body = gains_page(gains_view(built=False, computed_at=None))
    assert 'class="team-links"' not in body and 'id="team-h"' not in body


def test_hints_the_box_scores_do_not_place_have_their_own_section():
    loose = Hint(4, "Far Away", "Near By")
    assert "Your other hints" not in gains_page(gains_view())
    body = gains_page(gains_view(unplaced=(loose,)))
    assert "Your other hints" in body and "When Far Away is out, Near By gains" in body
    assert body.index("Your other hints") < body.index('<p class="legend dim">')
