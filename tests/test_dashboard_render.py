"""The cockpit's pages from view models: what each tile, card and page says (synthetic data)."""

from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from lineups_agent.dashboard import model, render
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.hints import Hint
from lineups_agent.models import Backup, Beneficiaries, Gain, WhoGains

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


def page(cp) -> str:
    return render.home(cp, nonce="n0nce")


def league(v, cp=None) -> str:
    return render.league(cp or cockpit([v]), v, back="/league/x/1", nonce="n0nce")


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


# -- action cards, on a league page --------------------------------------------------------


def h2h(**over) -> model.LeagueView:
    return view(
        **{"scoring": "h2h", "rate": model.Rate("h2h", "1001", "League 1", 0, 0, 0), **over}
    )


def test_a_lineup_card_reads_as_the_action_paired_with_reasons_and_the_roster():
    body = league(h2h(lineup=(lineup(),)))
    assert "<h3>Benched Player A, started Player B</h3>" in body
    assert "Dry run" in body and "2 changes" in body and "set 13:00" in body
    assert "for Sun 6 Dec" in body
    group = body.split('<li class="group">')[1]
    assert "Player A" in group and "Player B" in group  # the sit and its start together
    assert "no game Saturday" in body and "plays vs BBB" in body
    assert "Roster before and after" in body and 'class="changed"' in body
    for word in ("Would", "would do", "To judge", "to judge"):
        assert word not in body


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
    assert "Roster before and after" not in body


def test_one_change_is_singular():
    assert "1 change<" in league(h2h(lineup=(lineup(moves=(SIT,)),)))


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


def test_roster_rows_show_status_lock_and_no_game():
    rows = (
        replace(ROW, status="O", locked=True),
        replace(
            ROW, id="b", status="GTD", opponent=None, tip=None, rank=None, before="BN", after="BN"
        ),
        replace(ROW, id="c", opponent="@CCC", tip=None),
    )
    body = league(h2h(lineup=(lineup(rows=rows),)))
    assert "st-out" in body and "st-doubt" in body and "locked" in body
    assert "no game" in body and "@CCC<" in body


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


def test_the_verdict_form_posts_the_card_key_and_returns_to_the_league_page():
    body = league(h2h(lineup=(lineup(key='lineup|h2h|1001|2026-12-06|"x"'),)))
    assert 'action="/verdict"' in body and 'method="post"' in body
    assert 'name="key" value="lineup|h2h|1001|2026-12-06|&quot;x&quot;"' in body
    assert 'name="back" value="/league/x/1"' in body


def test_an_add_card_reads_as_the_add_with_claudes_reason_on_top():
    c = add(
        drop=model.PlayerRef("202", "Player I"),
        reason="starts while <Player J> is out",
        evidence=("Player J: out tonight",),
        confidence="medium",
        horizon_days=7,
    )
    body = league(view(adds=(c,)))
    assert "<h3>Added Player H, dropped Player I</h3>" in body
    assert "medium confidence, for about 7 days" in body and "decided 13:00" in body
    assert "starts while &lt;Player J&gt; is out" in body and "Player J: out tonight" in body
    assert body.index("starts while") < body.index("Player J: out tonight")
    assert ">Dry run</span>" in body


def test_an_add_into_an_open_spot_says_so():
    body = league(view(adds=(add(horizon_days=1),)))
    assert "Added Player H into an open spot" in body and "roto add" not in body
    assert "for about 1 day<" in body and "<h4>" not in body
    assert "roto add" in league(view(adds=(add(),)))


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


def test_an_add_shows_the_add_and_the_drop_side_by_side_with_what_claude_read():
    body = league(view(adds=(add(drop=model.PlayerRef("202", "Player I"), inputs=inputs()),)))
    matchup = body.split('<div class="matchup">')[1].split('<div class="evidence">')[0]
    assert matchup.index("Player H") < matchup.index("Player I")
    assert ">180<" in matchup and ">60<" in matchup and ">250<" in matchup and ">300<" in matchup
    assert '12% <span class="trend t-up">+4</span>' in matchup
    assert "starts &lt;tonight&gt;" in matchup and "30 min, 18 pts" in matchup
    assert "st-doubt" in matchup and "@DDD 13:00" in matchup
    assert "out &lt;tonight&gt;" in body and "Trending on Yahoo" not in body
    assert "Claude chose from 3 free agents." in body


def test_posts_are_quotes_that_link_out_safely():
    body = league(view(adds=(add(inputs=inputs()),)))
    assert 'href="https://e.example/p?a=1&amp;b=&quot;2&quot;"' in body
    assert 'target="_blank" rel="noopener noreferrer"' in body
    assert body.count("Open the post") == 1  # the post with no safe link has none
    assert "J is &lt;out&gt;" in body and "<strong>Analyst</strong>" in body


def test_an_add_into_an_open_spot_with_inputs_and_a_trending_flag():
    i = inputs(
        drop=None,
        add=side(rostered_change=-2.0),
        events=(model.EventView("trending", "Player H", "AAA", "adds up"),),
        posts=(),
        open_spot=True,
        offered=1,
    )
    body = league(view(adds=(add(inputs=i),)))
    assert "Open roster spot" in body and "Trending on Yahoo" in body
    assert 't-down">-2<' in body and "Posts Claude read" not in body
    assert "Claude chose from 1 free agent, with an open roster spot." in body


def test_a_side_claude_did_not_see_and_unknown_figures_read_as_dashes():
    i = inputs(add=None, drop=side(rostered=None, rank_season=None, news=None, tonight=None))
    body = league(view(adds=(add(drop=model.PlayerRef("202", "Player H"), inputs=i),)))
    assert "Not in what Claude saw" in body and ">–<" in body
    plain = side(rostered=30.0, rostered_change=0.0)
    assert ">30%</dd>" in league(view(adds=(add(inputs=inputs(add=plain)),)))
    unknown = side(rostered=None)
    assert "<dt>Rostered</dt><dd>–</dd>" in league(view(adds=(add(inputs=inputs(add=unknown)),)))


def test_each_side_shows_its_bbm_today_and_rest_of_season_with_the_read_time():
    today = model.BbmView("today", 33.0, "14.2 pts <3pm>", NOW, ("Josh: <Buy>",))
    ros = model.BbmView("ros", None, "9.1 pts", None)
    i = inputs(add=side(bbm=(today, ros)), drop=side(name="Player I", bbm=(ros,)))
    body = league(view(adds=(add(inputs=i),)))
    matchup = body.split('<div class="matchup">')[1].split('<div class="evidence">')[0]
    assert (
        '<span class="dim">BBM today</span> <span class="num">33 min</span>:'
        ' 14.2 pts &lt;3pm&gt; <span class="dim">read 13:00</span>'
        ' <span class="dim">Josh: &lt;Buy&gt;</span>'
    ) in matchup
    assert matchup.count('<span class="dim">BBM rest of season</span>') == 2
    assert '<span class="dim">BBM rest of season</span>: 9.1 pts</p>' in matchup
    bbm_lines = [x.split("</p>")[0] for x in matchup.split('<p class="line bbm">')[1:]]
    assert len(bbm_lines) == 3  # BBM's value and rank are one league's: never on the card
    assert not any(w in x for x in bbm_lines for w in ("value", "rank"))
    assert "BBM" not in league(view(adds=(add(inputs=inputs()),)))


def source(**over) -> model.SourceView:
    s = model.SourceView(
        kind="post", verified=True, by="Analyst", at=NOW, says="J is <out>",
        url='https://e.example/p?a=1&b="2"',
    )  # fmt: skip
    return replace(s, **over)


def test_an_add_card_lists_its_sources_escaped_with_safe_links_and_unverified_marked():
    found = (
        source(),
        source(kind="web", by="news.example.com", at=None, title="J <out> 2 weeks",
               url="https://news.example.com/j"),
        source(kind="web", verified=False, by="made.example", at=None, says="out a month",
               url=None),
        source(kind="projection", by="201:ros", at=None, url=None, says="30 mpg"),
    )  # fmt: skip
    body = league(view(adds=(add(sources=found),)))
    part = body.split("<h4>Sources</h4>")[1]
    assert part.index("Post") < part.index("Web page") < part.index("Projection")
    assert "J is &lt;out&gt;" in part and "J &lt;out&gt; 2 weeks" in part
    assert 'href="https://e.example/p?a=1&amp;b=&quot;2&quot;"' in part
    assert part.count('target="_blank" rel="noopener noreferrer">Open</a>') == 2
    assert part.count("Not verified") == 1 and 'class="source unverified"' in part
    assert "<strong>made.example</strong>" in part and "13:00" in part


def test_an_add_card_without_sources_says_when_they_were_not_kept_or_none_was_cited():
    assert "Recorded before sources were kept." in league(view(adds=(add(),)))
    body = league(view(adds=(add(sources=()),)))
    assert "No source cited." in body and "Recorded before" not in body


def test_the_drop_gives_its_own_reason():
    c = add(drop=model.PlayerRef("202", "Player I"), drop_reason="weakest <on> the list")
    body = league(view(adds=(c,)))
    assert "<strong>Drop Player I:</strong> weakest &lt;on&gt; the list" in body
    assert "<strong>Drop" not in league(view(adds=(add(drop_reason="no drop"),)))


def test_the_minutes_history_reads_with_its_basis_and_sample():
    line = "+7.9 min per game over 6 games without Player J (vs 20 with)"
    j = model.EventView("starter_out", "Player J", "AAA", "out", line, "from the games they missed")
    k = model.EventView("starter_out", "Player K", "AAA", "out", "+1 <min>", None)
    body = league(view(adds=(add(inputs=inputs(events=(j, k))),)))
    assert (
        "Minutes history, our own box scores, from the games they missed:</span> " + line
    ) in body
    assert "Minutes history, our own box scores:</span> +1 &lt;min&gt;" in body


# -- the league page -----------------------------------------------------------------------


def test_a_roto_page_shows_adds_droppable_lineup_and_history_in_that_order():
    body = league(view(lineup=(lineup(account="roto", league="2001"),)))
    order = [body.index(f'id="{s}"') for s in ("adds", "droppable", "lineup", "history")]
    assert order == sorted(order)
    assert '<h2 class="league-name">League 7</h2>' in body and "Roto, 12 teams" in body


def test_an_h2h_page_has_no_adds_sections():
    body = league(h2h(teams=None))
    assert 'id="adds"' not in body and 'id="droppable"' not in body
    assert 'id="lineup"' in body and 'id="history"' in body and "Head to head<" in body
    assert 'href="/#h2h"' in body


def test_no_add_tonight_groups_the_passes_by_reason_with_their_times():
    groups = (
        model.ReasonGroup("no add: nobody <droppable>", 3, NOW, NOW.replace(hour=15)),
        model.ReasonGroup("no add: no free agent stands to gain", 1, NOW, NOW),
    )
    body = league(view(no_adds=groups, adds_used=2))
    assert "No add tonight" in body and "4 watch passes looked at this league" in body
    assert "no add: nobody &lt;droppable&gt;" in body and "no free agent gained" in body
    assert "13:00 to 15:00" in body and ">3<" in body
    assert "<strong>2 of 2</strong> adds used for Fri 4 Dec" in body and "meter full" in body
    assert body.count('class="pip on"') == 2


def test_beside_the_nights_adds_the_other_passes_say_why_in_a_line():
    groups = (
        model.ReasonGroup("no add: 2 adds in this league today, cap 2", 12, NOW, NOW),
        model.ReasonGroup("no add: no free agent stands to gain", 1, NOW, NOW),
    )
    body = league(view(adds=(add(),), no_adds=groups))
    assert (
        "The other 13 watch passes added nobody: cap reached (12), no free agent gained (1)."
        in body
    )
    assert "No add tonight" not in body and "added nobody" not in league(view(adds=(add(),)))
    one = league(view(no_adds=(groups[1],)))
    assert "1 watch pass looked at this league" in one


def test_a_league_the_watch_never_looked_at_says_so():
    body = league(view())
    assert "The adds watch made no call in this league" in body
    assert "<strong>0 of 2</strong>" in body and "meter full" not in body


def test_the_droppable_list_shows_who_and_says_plainly_when_empty_or_unreadable():
    rows = (
        Droppable(1, "2001", "Player <M>", "owner", date(2026, 12, 9)),
        Droppable(2, "2001", "Player N", "agent"),
    )
    body = league(view(droppable=rows))
    assert "Player &lt;M&gt;" in body and "you listed him, until Wed 9 Dec" in body
    assert "the agent added him" in body
    assert "can only add into an open" in league(view(droppable=()))
    assert "could not be read" in league(view(droppable=None))


def test_the_last_lineup_pass_shows_its_problems():
    problems = ("sat below the top-150 <floor>", "SG behind games-played pace")
    body = league(view(last_pass=model.LinePass(FD, NOW, problems)))
    assert "The last lineup pass, for Sun 6 Dec at 13:00, raised:" in body
    assert "top-150 &lt;floor&gt;" in body and "games-played pace" in body
    quiet = league(view(last_pass=model.LinePass(FD, NOW, ())))
    assert "raised no problems" in quiet
    assert "No lineup changes from Fri 4 Dec on." in quiet


def test_history_lists_a_lineup_save_no_card_covers_as_on_yahoo_with_its_moves():
    save = model.LineupSave(NOW, "h2h", "1001", date(2026, 12, 3), (SIT, START))
    hist = league(h2h(saves=(save,))).split('id="history"')[1]
    assert "Thursday 3 December" in hist and "<h3>Benched Player A, started Player B</h3>" in hist
    assert ">On Yahoo</span>" in hist and "saved 13:00" in hist and "2 changes" in hist
    assert '<li class="group">' in hist and "Agree" not in hist


def test_history_lists_earlier_actions_by_date_with_the_owners_own_adds():
    old = add(fdate=date(2026, 12, 2), key="old", verdict=JUDGED)
    own = model.Supervised(
        NOW, "roto", "2001", date(2026, 12, 3), model.PlayerRef("1", "Player K"), None
    )
    body = league(view(history=(old,), supervised=(own,)))
    hist = body.split('id="history"')[1]
    assert hist.index("Thursday 3 December") < hist.index("Wednesday 2 December")
    assert "Added Player K into an open spot" in hist and "by you, with adds-once" in hist
    assert ">On Yahoo</span>" in hist and "You agreed" in hist
    assert "Nothing earlier" in league(view())
    dropped = model.Supervised(
        NOW, "roto", "2001", FD, model.PlayerRef("1", "Player K"), model.PlayerRef("2", "Player L")
    )
    assert "Added Player K, dropped Player L" in league(view(supervised=(dropped,)))


def test_the_league_header_shows_the_agreement_and_what_is_not_judged_yet():
    rate = model.Rate("roto", "2001", "League 7", 4, 3, 2)
    body = league(view(rate=rate))
    assert "75<small>%</small>" in body and "You agreed with 3 of 4 actions" in body
    assert "w-75" in body and '<p class="big num todo-n">2</p>' in body
    assert "No action judged yet" in league(view())


# -- home ----------------------------------------------------------------------------------


def test_home_lists_roto_tiles_first_then_h2h_each_linking_to_its_page():
    body = page(cockpit([view(), h2h()]))
    assert body.index('id="roto"') < body.index('id="h2h"')
    assert 'href="/league/roto/2001"' in body and 'href="/league/h2h/1001"' in body
    assert "1 league<" in body and "12 teams" in body


def test_a_roto_tile_shows_the_add_as_done_with_its_tag():
    adds = (add(drop=model.PlayerRef("2", "Player I")), add(key="k2"))
    body = page(cockpit([view(adds=adds)]))
    tile = body.split('class="tile tone-add"')[1]
    assert "Added <strong>Player H</strong>" in tile and "dropped Player I" in tile
    assert "+1 more add" in tile and ">Dry run</span>" in tile
    one = page(cockpit([view(adds=(add(live=True, sent=True, saved=True),))]))
    assert "into an open spot" in one and "more add" not in one and ">On Yahoo<" in one


def test_a_roto_tile_without_an_add_says_why_in_plain_words():
    g = model.ReasonGroup("no add: nobody on the droppable list can be dropped", 2, NOW, NOW)
    body = page(cockpit([view(no_adds=(g,))]))
    assert "No add" in body and "no droppable player" in body and "tone-quiet" in body
    assert "the watch made no call here" in page(cockpit([view()]))
    bad = model.ReasonGroup("could not read Yahoo: team 1/2", 1, NOW, NOW)
    unread = page(cockpit([view(no_adds=(bad,))]))
    assert 'class="tile tone-unread"' in unread and 'class="call call-none call-bad"' in unread


def test_an_h2h_tile_has_no_add_call_and_shows_its_lineup_and_rate():
    later = lineup(fdate=date(2026, 12, 7), key="k2")
    rate = model.Rate("h2h", "1001", "League 1", 2, 1, 2)
    body = page(cockpit([h2h(lineup=(lineup(), later), rate=rate)]))
    tile = body.split('class="tile tone-judge"')[1]
    assert "call-" not in tile and "2 changes for Sun 6 Dec" in tile and "+1 later date" in tile
    assert ">Dry run</span>" in tile and "50%" in tile and '<span class="todo">2</span>' in tile
    quiet = page(cockpit([h2h()]))
    assert "no changes" in quiet and "none judged" in quiet
    live = page(cockpit([h2h(lineup=(lineup(live=True, saved=True),))]))
    assert "Dry run" not in live.split('<div class="tile-head">')[1]


def test_tonight_sums_the_leagues_and_links_to_where_it_happened():
    night = model.Night(date(2026, 12, 4), 21, NOW, "page_reserve", None)
    bad = model.ReasonGroup("could not read Yahoo: x", 1, NOW, NOW)
    leagues = [
        view(
            adds=(add(), add(key="k2", live=True, result="not sent: x")),
            rate=model.Rate("roto", "2001", "L", 0, 0, 2),
        ),
        view(league="2002", name="League <8>", no_adds=(bad,)),
        h2h(lineup=(lineup(), lineup(key="k3", fdate=date(2026, 12, 7)))),
    ]
    body = page(cockpit(leagues, night=night))
    digest = body.split('class="digest"')[1].split("</dl>")[0]
    assert '<h2 id="tonight">Tonight' in body and "Friday 4 December" in body
    assert (
        '<a class="n" href="#roto">21</a>' in digest and "the last at 13:00: page reserve" in digest
    )
    assert '"n hot">2<' in digest and "1 dry run" in digest
    assert 'href="/league/roto/2001#adds"' in digest
    assert '<span class="n">2</span><span class="tag t-dry">Dry run</span>' in digest
    assert "in 1 league" in digest and 'href="/league/h2h/1001#lineup"' in digest
    assert '"n bad">1<' in digest and "League &lt;8&gt;" in digest


@pytest.mark.parametrize(
    ("night", "today", "title"),
    [
        (date(2026, 12, 3), date(2026, 12, 4), "Last night"),
        (date(2026, 12, 1), date(2026, 12, 4), "The latest night"),
        (None, date(2026, 12, 4), "Tonight"),
    ],
)
def test_the_digest_names_the_night_it_shows(night, today, title):
    body = page(cockpit(night=model.Night(night, 0, None, None, None), today=today))
    assert f'<h2 id="tonight">{title}' in body and "none yet" in body
    assert '"n">0<' in body and "in 0 leagues" in body


def test_with_no_leagues_home_says_when_they_appear():
    assert "No leagues yet" in page(cockpit())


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


# --- the night's sources (#74) -----------------------------------------------------------

EARLY = datetime(2026, 12, 4, 2, 10, tzinfo=TZ)
SOURCES = (
    model.SourceHealthView(
        model.SourceHealth("X", "ok", 35),
        NOW,
        (model.SourceFailure("X: failed: HTTP 503", 2, EARLY),),
    ),
    model.SourceHealthView(model.SourceHealth("Reddit", "off", 0, "no <API> key"), NOW, ()),
    model.SourceHealthView(model.SourceHealth("Bluesky", "not configured"), NOW, ()),
)


def test_the_home_page_shows_the_nights_sources_and_names_a_failing_one():
    body = page(replace(cockpit(), source_health=SOURCES))
    part = body.split('id="sources"')[1].split("</section>")[0]
    assert "1 failing" in part
    assert '<li class="src"><span class="who"><span class="lamp on"' in part
    assert '<li class="src bad"><span class="who"><span class="lamp off"' in part
    assert "off: no &lt;API&gt; key" in part and "not configured" in part
    assert '<span class="lamp none"' in part and "35 posts" in part
    assert "Earlier: X: failed: HTTP 503, 2 watch passes, the last at 02:10" in part


def test_the_home_page_leaves_the_sources_out_until_a_pass_read_them():
    assert 'id="sources"' not in page(cockpit())


def test_a_roto_league_shows_the_sources_after_its_adds_even_before_any_read():
    v = view()
    body = league(v)
    assert body.index('id="adds"') < body.index('id="sources"') < body.index('id="droppable"')
    assert "No watch pass has read the post sources on this night." in body
    fine = league(v, replace(cockpit([v]), source_health=SOURCES[:1]))
    assert "failing" not in fine.split('id="sources"')[1].split("</h2>")[0]
    assert 'id="sources"' not in league(view(scoring="h2h"))


def test_a_sources_name_and_an_earlier_failure_are_escaped():
    """V1-4: an earlier line carries a server's error text; a later source names itself."""
    v = model.SourceHealthView(
        model.SourceHealth("B<b>&M", "ok", 1),
        NOW,
        (model.SourceFailure("X: failed: <script>alert(1)</script> & co", 1, EARLY),),
    )
    part = (
        page(replace(cockpit(), source_health=(v,))).split('id="sources"')[1].split("</section>")[0]
    )
    assert "B&lt;b&gt;&amp;M" in part and "<b>" not in part
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; co" in part and "<script>" not in part


def test_a_source_carried_from_an_earlier_night_says_so_and_counts_as_failing():
    v = model.SourceHealthView(
        model.SourceHealth("Reddit", "off", 0, "no API key"), EARLY, (), True
    )
    part = (
        page(replace(cockpit(), source_health=(v,))).split('id="sources"')[1].split("</section>")[0]
    )
    assert "1 failing" in part
    assert "read at 02:10, an earlier night: not read yet tonight" in part
    tonight = page(replace(cockpit(), source_health=(replace(v, carried=False),)))
    assert "not read yet tonight" not in tonight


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


def gains_page(g) -> str:
    return render.gains(cockpit(), g, nonce="n0nce")


def test_who_gains_escapes_every_name_and_note():
    mine = Hint(1, BAD + "out", BAD + "gains", note=BAD + "note", team=BAD)
    loose = Hint(2, BAD + "far", BAD + "away", team=None)
    r = model.RegularView(regular(BAD + "player", gains=(gain(BAD + "mate"),)), (mine,))
    body = gains_page(
        gains_view(
            [team(BAD, [r], [replace(mine, id=3)])],
            unplaced=(loose,),
        )
    )
    assert "<script>" not in body
    for text in ("player", "mate", "gains", "note", "out", "far", "away"):
        assert f"&lt;script&gt;x&lt;/script&gt;{text}" in body
    assert f'href="#{render.team_id(BAD)}"' in body and f'id="{render.team_id(BAD)}"' in body


def test_a_team_with_no_regulars_says_so_and_shows_its_hints():
    h = Hint(1, "Bench Guy", "Wing W", note="hot hand", until=FD, team="BKN")
    body = gains_page(gains_view([team("BKN", hints=[h])]))
    assert render.NO_REGULAR in body and "0 regulars" in body
    assert "When Bench Guy is out, Wing W gains" in body
    assert "hot hand" in body and "until Sun 6 Dec" in body and "your hint" in body


def test_a_regular_shows_his_teammates_gains_games_and_confidence():
    two = regular(past_missed=3, past_played=7, gains=(gain(past_without=2, past_with=5),))
    body = gains_page(gains_view([team(regulars=[model.RegularView(two, ())])]))
    assert "Regular R out" in body and "1 regular" in body
    assert "missed 4, played 6 this season" in body and "missed 3, played 7 last season" in body
    row = body.split('<td class="who">Teammate T</td>')[1].split("</tr>")[0]
    cells = [c.split(">", 1)[1].split("<")[0] for c in row.split("<td")[1:]]
    # Value (none: ranked by minutes), Min, Pts, Reb, Ast, 3PM, Stl, Blk, TO, FG% (a share:
    # 0.05 is 5 points), FT% (none)
    assert cells[:11] == [
        "–",
        "+6.2",
        "+4.0",
        "-2.0",
        "+1.0",
        "+0.5",
        "+0.2",
        "+0.0",  # -0.04, never "-0.0"
        "+0.3",
        "+5.0",
        "–",
    ]
    assert cells[11:13] == ["4 vs 6", "2 vs 5"]
    assert 'class="tag t-live">medium confidence' in row
    assert 'class="tag t-saved">high confidence' in body
    one = regular(gains=(gain(games_without=0, games_with=0),))
    one_season = gains_page(gains_view([team(regulars=[model.RegularView(one, ())])]))
    meta = one_season.split('<p class="meta">')[1].split("</p>")[0]
    assert meta == "<span>missed 4, played 6 this season</span>"  # no last season
    assert '<td class="num nowrap">–</td>' in one_season


def test_a_regulars_own_hint_sits_in_his_block_without_repeating_his_name():
    h = Hint(1, "Regular R", "Wing W", note="hot hand", team="ORL")
    body = gains_page(gains_view([team(regulars=[model.RegularView(regular(), (h,))])]))
    block = body.split("<h3>Regular R out</h3>")[1].split("</article>")[0]
    assert "your hint</span><span>Wing W gains</span>" in block and "hot hand" in block
    assert "When Regular R is out" not in body


def test_a_gains_value_is_shown_shrunk_with_the_unshrunk_one_in_its_title():
    valued = regular(gains=(gain(value=0.9049, shrunk=0.47391, past_without=3, past_with=8),))
    body = gains_page(gains_view([team(regulars=[model.RegularView(valued, ())])]))
    assert '<th class="num">Value</th><th class="num">Min</th>' in body
    row = body.split('<td class="who">Teammate T</td>')[1].split("</tr>")[0]
    # 4 vs 6 this season, 3 vs 8 last at half weight: 4 + 1.5 games.
    assert row.startswith('<td class="num" title="9-cat +0.90, shrunk for 5.5 games">+0.47</td>')
    one = regular(gains=(gain(value=-0.004, shrunk=-0.0001, games_without=1),))
    body = gains_page(gains_view([team(regulars=[model.RegularView(one, ())])]))
    assert 'title="9-cat +0.00, shrunk for 1 game">+0.00</td>' in body  # never "-0.00"


def test_a_gain_without_both_values_shows_none():
    halves = (gain(value=0.9, shrunk=None), gain(name="Other O", value=None, shrunk=0.4))
    body = gains_page(gains_view([team(regulars=[model.RegularView(regular(gains=halves), ())])]))
    for name in ("Teammate T", "Other O"):
        row = body.split(f'<td class="who">{name}</td>')[1].split("</tr>")[0]
        assert row.startswith('<td class="num">–</td>')


JEVON = Backup(6, "Jevon <b>Carter</b>", "PG", 14.04, 0, 0)
NO_START = Backup(7, "Emanuel Miller", None, 9.0, 2, 1)


def test_a_regulars_position_backups_follow_his_learned_gains_as_who_gains_lines_them():
    entry = regular(backups=(JEVON, NO_START))
    body = gains_page(gains_view([team(regulars=[model.RegularView(entry, ())])]))
    block = body.split("<h3>Regular R out</h3>")[1].split("</article>")[0]
    assert "<b>" not in block
    first, second = (entry.found.line(b) for b in (JEVON, NO_START))
    assert first.startswith("Jevon <b>Carter</b> (position, PG): 14.0 min per game")
    escaped = first.replace("<", "&lt;").replace(">", "&gt;")
    assert block.index("</table>") < block.index(escaped) < block.index(second)
    assert 'class="tag t-dry">position</span><span>' + escaped in block


def test_backups_come_first_when_the_map_puts_them_first():
    low = regular(gains=(gain(confidence="low"),), backups=(JEVON, NO_START), first=True)
    body = gains_page(gains_view([team(regulars=[model.RegularView(low, ())])]))
    block = body.split("<h3>Regular R out</h3>")[1].split("</article>")[0]
    # Jevon Carter (a known position) leads; Emanuel Miller, of none, stays after.
    assert block.index("Jevon &lt;b&gt;Carter") < block.index("<table")
    assert block.index("</table>") < block.index("Emanuel Miller (position, no start")


def test_a_regular_with_no_sample_lists_his_position_backups():
    alone = regular(basis="position", gains=(), backups=(JEVON,), first=True)
    body = gains_page(gains_view([team(regulars=[model.RegularView(alone, ())])]))
    block = body.split("<h3>Regular R out</h3>")[1].split("</article>")[0]
    assert block.index("No sample to learn from") < block.index("Jevon &lt;b&gt;Carter")
    assert "<table" not in block


def test_a_regular_with_no_sample_says_why():
    alone = regular(basis="position", gains=())
    body = gains_page(gains_view([team(regulars=[model.RegularView(alone, ())])]))
    assert "No sample to learn from: learned from 4 games" in body and "<table" not in body


@pytest.mark.parametrize(
    ("over", "text", "absent"),
    [
        ({"built": False, "computed_at": None}, render.NOT_BUILT, "Built "),
        (
            {"built": False, "unreadable": True, "computed_at": None},
            "map could not be read",
            render.NOT_BUILT,
        ),
        ({"hints_unreadable": True}, "Your hints could not be read", render.NOT_BUILT),
        ({}, "Built 13:00", render.NOT_BUILT),
    ],
)
def test_who_gains_says_when_the_map_or_the_hints_are_missing(over, text, absent):
    body = gains_page(gains_view(**over))
    assert text in body and absent not in body


def test_hints_the_box_scores_do_not_place_have_their_own_section():
    loose = Hint(4, "Far Away", "Near By")
    assert "Your other hints" not in gains_page(gains_view())
    body = gains_page(gains_view(unplaced=(loose,)))
    assert "Your other hints" in body and "When Far Away is out, Near By gains" in body


def test_home_links_to_who_gains():
    assert 'href="/gains"' in page(cockpit())
