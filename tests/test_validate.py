from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest
from helpers import make_free_agent, make_league, make_page, make_row

from lineups_agent.config import AddsConfig
from lineups_agent.engine.adds import Candidate, droppable_rows
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.validate import (
    NO_SECOND_SOURCE,
    NO_SOURCE,
    NO_WINDOW_SOURCE,
    POST_HOSTS,
    add_sources,
    check_sources,
    diff,
    form_fields,
    normalize_url,
    validate,
    validate_add,
)
from lineups_agent.engine.window import CandidateWindow, Window, WindowGame
from lineups_agent.models import (
    AddAnswer,
    FormSnapshot,
    MissSource,
    Move,
    Source,
    TeamPage,
    WebRead,
)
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


def test_swap_the_runner_held_rejected():
    p = replace(swap_page(), held_il=frozenset({"allen"}))
    problems = validate(p, swapped(p, cade="IL", allen="Util"))
    assert "player allen is in IL and must not move" in problems
    assert "player cade must not move into IL" in problems
    assert "allen" not in dict(form_fields(p, swapped(p, cade="BN")))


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


# --- validate_add -----------------------------------------------------------------------

CAPS = AddsConfig(mode="shadow", adds_per_league_day=2)


def _roster(open_spot: bool = False, locked: bool = False) -> TeamPage:
    rows = [
        replace(make_row("s1", ["C"], slot="C", rank=5), name="Star"),
        replace(make_row("d1", ["C"], slot="BN", rank=250, locked=locked), name="Stream"),
    ]
    return make_page(rows, {"C": 1, "BN": 2 if open_spot else 1})


WARE = make_free_agent("Kel'el Ware", yahoo_id="w1")
CANDIDATES = (Candidate(agent=WARE, events=(), tonight=None),)
LISTED = [Droppable(id=1, league="L1", player="Stream", added_by="owner")]


POST = "https://x.example.com/beat/status/1"
PACKET = {"posts": [{"url": POST, "untrusted_text": "Ware starts"}]}
FROM_POST = Source("post", POST, "Ware starts tonight")


def _answer(add="w1", drop="d1", league="L1", sources=(FROM_POST,), web=()) -> AddAnswer:
    return AddAnswer(
        league,
        add,
        drop,
        horizon_days=7,
        confidence="high",
        reason="new starter",
        sources=sources,
        web=web,
    )


def _check(answer=None, league=None, page=None, free_agents=(WARE,), **kw) -> list[str]:
    args = {
        "candidates": CANDIDATES,
        "free_agents": free_agents,
        "droppable": LISTED,
        "adds_today": 0,
        "adds_tonight": 0,
        "caps": CAPS,
        "packet": PACKET,
        **kw,
    }
    return validate_add(answer or _answer(), league or make_league(), page or _roster(), **args)


def test_a_candidate_for_a_listed_unlocked_drop_passes():
    assert _check() == []


def test_a_listed_drop_other_than_the_weakest_passes():
    """Which listed player goes is Claude's choice, the weakest only preferred (ADR 0002)."""
    page = _roster()
    stronger = replace(make_row("d2", ["C"], slot="BN", rank=180), name="Old Stream")
    page = make_page([*page.rows, stronger], {"C": 1, "BN": 2})
    both = [*LISTED, Droppable(id=2, league="L1", player="Old Stream", added_by="agent")]
    assert [r.yahoo_id for r in droppable_rows(page, both)] == ["d1", "d2"]  # d1 is weakest
    assert _check(_answer(drop="d2"), page=page, droppable=both) == []


def test_no_drop_passes_with_an_open_spot_only():
    assert _check(_answer(drop=None), page=_roster(open_spot=True)) == []
    assert _check(_answer(drop=None)) == ["no drop, and the roster has no open spot"]


def test_a_drop_off_the_list_is_rejected_with_the_reason():
    assert _check(_answer(drop="s1")) == ["drop s1 (Star) is not on the droppable list"]


def test_the_list_of_another_league_does_not_count():
    other = [Droppable(id=1, league="L2", player="Stream", added_by="owner")]
    assert _check(droppable=other) == ["drop d1 (Stream) is not on the droppable list"]


def test_a_drop_not_on_the_roster_or_locked_is_rejected():
    assert _check(_answer(drop="x9")) == ["drop x9 is not on the roster"]
    assert _check(page=_roster(locked=True)) == ["drop d1 (Stream) is locked"]


def test_a_waiver_add_is_rejected_with_the_reason():
    on_waivers = replace(WARE, availability="W")
    assert _check(free_agents=(on_waivers,)) == [
        "add w1 is not a free agent on the page just read (availability W)"
    ]


def test_an_add_gone_from_the_list_or_out_since_is_rejected():
    assert _check(free_agents=()) == [
        "add w1 is not a free agent on the page just read (not listed)"
    ]
    assert _check(free_agents=(replace(WARE, status="O"),)) == ["add w1 is out (O)"]


def test_an_add_that_is_not_a_candidate_of_this_pass_is_rejected():
    other = make_free_agent("Someone", yahoo_id="o1")
    assert _check(_answer(add="o1"), free_agents=(WARE, other)) == [
        "add o1 is not one of this pass's candidates"
    ]


def test_an_add_already_on_the_roster_is_rejected():
    mine = replace(WARE, yahoo_id="s1")
    found = (Candidate(agent=mine, events=(), tonight=None),)
    assert _check(_answer(add="s1"), free_agents=(mine,), candidates=found) == [
        "add s1 is already on the roster"
    ]


def test_no_add_chosen_is_not_an_add():
    assert _check(_answer(add=None)) == ["no player to add"]


def test_a_third_add_in_a_league_that_day_is_rejected_with_the_reason():
    assert _check(adds_today=1) == []
    assert _check(adds_today=2) == ["2 adds in this league today, cap 2"]


def test_the_nightly_cap_holds_only_when_set():
    assert _check(adds_tonight=9) == []
    night = AddsConfig(mode="live", adds_per_league_day=2, adds_per_night=3)
    assert _check(adds_tonight=2, caps=night) == []
    assert _check(adds_tonight=3, caps=night) == ["3 adds tonight, cap 3"]


def test_an_h2h_league_is_rejected_with_the_reason():
    assert _check(league=make_league(scoring="h2h")) == [
        "league L1 is not a roto league in the roto account"
    ]
    roto_in_h2h_account = replace(make_league(), account="h2h")
    assert _check(league=roto_in_h2h_account) == [
        "league L1 is not a roto league in the roto account"
    ]


def test_an_answer_or_page_for_another_league_is_rejected():
    assert _check(_answer(league="L2")) == ["answer is for league L2, not L1"]
    assert "team page is for league L1, not L2" in _check(
        _answer(league="L2"), league=make_league("L2")
    )


def test_no_add_while_adds_are_off():
    assert _check(caps=AddsConfig(mode="off")) == ["adds are off"]


def test_a_roto_scored_league_is_needed_in_the_roto_account_too():
    h2h_in_roto_account = replace(make_league(), scoring="h2h")
    assert _check(league=h2h_in_roto_account) == [
        "league L1 is not a roto league in the roto account"
    ]


@pytest.mark.parametrize("slot", ["IL", "IL+"])
def test_a_drop_from_il_is_rejected_since_it_frees_no_spot(slot):
    page = _roster()
    rows = tuple(replace(r, slot=slot) if r.yahoo_id == "d1" else r for r in page.rows)
    assert _check(page=replace(page, rows=rows)) == [
        f"drop d1 (Stream) is in {slot}, which frees no roster spot"
    ]


# --- the add's sources ---------------------------------------------------------------------

NEWS = "https://news.example.com/player-j-out"
FETCHED = (WebRead("fetch", NEWS), WebRead("search", "https://other.example.org/a", "A"))


def test_an_add_whose_only_source_is_unverified_is_rejected():
    invented = Source("web", "https://news.example.com/made-up", "out a month")
    assert _check(_answer(sources=(invented,), web=FETCHED)) == [NO_SOURCE]


def test_an_add_with_no_source_at_all_is_rejected():
    assert _check(_answer(sources=())) == [NO_SOURCE]


def test_a_source_claude_marked_verified_counts_only_once_checked():
    claimed = Source("web", "https://news.example.com/made-up", "out a month", verified=True)
    assert _check(_answer(sources=(claimed,))) == [NO_SOURCE]


def test_the_owners_own_pair_needs_no_source():
    assert _check(_answer(sources=()), packet=None) == []


def test_a_fetched_page_or_a_search_result_backs_an_add():
    assert _check(_answer(sources=(Source("web", NEWS, "out"),), web=FETCHED)) == []
    found = Source("web", "https://other.example.org/a", "out")
    assert _check(_answer(sources=(found,), web=FETCHED)) == []


def test_each_source_is_marked_and_an_unverified_one_kept():
    sources = (
        FROM_POST,
        Source("post", "https://x.example.com/beat/status/2", "not in the packet"),
        Source("web", NEWS + "/#latest", "fetched, its fragment and slash aside"),
        Source("web", POST, "a post's URL is no page the call saw"),
        Source("post", NEWS, "a page the call saw is no post in the packet"),
        Source("projection", "w1:ros", "in the packet"),
        Source("projection", "w1:today", "not in the packet"),
        Source("minutes", "history", "our own data"),  # type: ignore[arg-type]
    )
    packet = {**PACKET, "projections": [{"ref": "w1:ros"}, "junk"]}
    checked = check_sources(sources, packet, FETCHED)
    assert [s.verified for s in checked] == [True, False, True, False, False, True, False, False]
    assert [s.says for s in checked] == [s.says for s in sources]


def test_a_packet_without_posts_or_projections_verifies_neither():
    sources = (FROM_POST, Source("projection", "w1:ros", "x"))
    assert [s.verified for s in check_sources(sources, {"posts": None}, ())] == [False, False]


@pytest.mark.parametrize(
    ("url", "normal"),
    [
        ("HTTP://News.Example.COM/a/b/#frag", "https://news.example.com/a/b"),
        ("https://news.example.com/a?id=1", "https://news.example.com/a?id=1"),
        ("  https://news.example.com/  ", "https://news.example.com"),
        ("ftp://news.example.com/a", None),
        ("javascript:alert(1)", None),
        ("https:///no-host", None),
        ("http://[::1", None),  # not a URL at all
        ("search results", None),
    ],
)
def test_urls_are_compared_without_scheme_case_trailing_slash_or_fragment(url, normal):
    assert normalize_url(url) == normal


# --- an add judged over an absence's window (#148) -------------------------------------------

WINDOW_KEY = "may_miss:9001:2026-12-05"
REPORT_URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-12-06_07_30AM.pdf"
SAID = MissSource(
    "report", datetime(2026, 12, 6, 12, 30, tzinfo=UTC), REPORT_URL, "Out: Injury/Illness - Ankle"
)
NEXT = (
    WindowGame("g6", date(2026, 12, 6), "BEE", True),
    WindowGame("g8", date(2026, 12, 8), "CAT", False),
)
# The injury report lists him Out: its source alone may back an add over it.
WINDOW = Window(WINDOW_KEY, "Sam Starman", "MIL", NEXT, SAID, listed=True)
IN_WINDOW = (replace(CANDIDATES[0], windows=(CandidateWindow(WINDOW, NEXT),)),)
WINDOW_PACKET = {**PACKET, "windows": [{"ref": WINDOW_KEY}, "junk"]}
FROM_ABSENCE = Source("absence", WINDOW_KEY, "NBA injury report: Starman Out")


def test_a_window_add_citing_its_absences_source_passes():
    # The report listing him Out backs it alone, no other source needed.
    answer = _answer(sources=(FROM_ABSENCE,))
    assert _check(answer, candidates=IN_WINDOW, packet=WINDOW_PACKET) == []


# The verifier's posts on PR #163 that say nothing of a coming absence, yet each raised a
# may_miss under the post rule of the day: only a post says he is out.
FALSE_POSTS = (
    "Sam Starman can't play defense against this Knicks frontcourt",
    "Sam Starman exited briefly with ankle soreness but returned and finished with 20 points",
)


def _post_only(text: str) -> tuple[Candidate, ...]:
    said = MissSource("post", datetime(2026, 12, 6, 4, tzinfo=UTC), "77", text, "UnderdogNBA")
    window = Window(WINDOW_KEY, "Sam Starman", "MIL", NEXT, said)  # not listed
    return (replace(CANDIDATES[0], windows=(CandidateWindow(window, NEXT),)),)


@pytest.mark.parametrize("text", FALSE_POSTS)
def test_a_window_only_a_post_raised_needs_a_fetched_page_that_says_he_is_out(text):
    post_only = _post_only(text)
    alone = _answer(sources=(FROM_ABSENCE,))
    assert _check(alone, candidates=post_only, packet=WINDOW_PACKET) == [NO_SECOND_SOURCE]
    # Another post in the packet or a projection is no second source: only a page the call
    # fetched (or a search in it returned) is.
    packet = {**WINDOW_PACKET, "projections": [{"ref": "w1:ros"}]}
    other = _answer(sources=(FROM_ABSENCE, FROM_POST, Source("projection", "w1:ros", "x")))
    assert _check(other, candidates=post_only, packet=packet) == [NO_SECOND_SOURCE]
    invented = Source("web", "https://news.example.com/made-up", "Starman out a week")
    unread = _answer(sources=(FROM_ABSENCE, invented), web=FETCHED)
    assert _check(unread, candidates=post_only, packet=WINDOW_PACKET) == [NO_SECOND_SOURCE]
    page = _answer(sources=(FROM_ABSENCE, Source("web", NEWS, "Starman out a week")), web=FETCHED)
    assert _check(page, candidates=post_only, packet=WINDOW_PACKET) == []
    # Without the absence's own source, the page alone is not enough either.
    bare = _answer(sources=(Source("web", NEWS, "Starman out a week"),), web=FETCHED)
    assert _check(bare, candidates=post_only, packet=WINDOW_PACKET) == [NO_WINDOW_SOURCE]


def test_a_listed_window_cited_beside_a_post_only_one_needs_no_second_source():
    raised = _post_only(FALSE_POSTS[1])[0].windows[0]
    listed = Window("may_miss:9002:2026-12-05", "Other Star", "MIL", NEXT, SAID, listed=True)
    both = (replace(CANDIDATES[0], windows=(raised, CandidateWindow(listed, NEXT))),)
    packet = {**PACKET, "windows": [{"ref": WINDOW_KEY}, {"ref": listed.event}]}
    on_report = _answer(sources=(Source("absence", listed.event, "Out"),))
    assert _check(on_report, candidates=both, packet=packet) == []
    # Citing only the post-only one, he still needs the page.
    assert _check(_answer(sources=(FROM_ABSENCE,)), candidates=both, packet=packet) == [
        NO_SECOND_SOURCE
    ]
    # Citing both, the listed one backs it: the report needs no page beside it.
    cites_both = _answer(sources=(FROM_ABSENCE, Source("absence", listed.event, "Out")))
    assert _check(cites_both, candidates=both, packet=packet) == []


# The window's own post, as x_api builds its URL (made-up id), and a link in a post's text
# (off any post host, so only the link rule refuses it).
OWN_POST = "https://x.com/UnderdogNBA/status/2129087793553117328"
LINK_IN_POST = "https://short.example.net/AbCdEf123"


def _second(
    url: str, *, text: str = FALSE_POSTS[0], packet=WINDOW_PACKET, found: str | None = None
) -> list[str]:
    """The problems of an add over a post-only window citing its absence and ``url`` as a
    page, which a search in the call returned (as ``found``, when given)."""
    searched = (WebRead("search", url if found is None else found, "Sam Starman"),)
    answer = _answer(sources=(FROM_ABSENCE, Source("web", url, "Starman out")), web=searched)
    return _check(answer, candidates=_post_only(text), packet=packet)


def test_the_windows_own_post_found_by_a_search_is_no_second_source():
    """Verifier pass 2, G1: the post that raised the window, cited as a page."""
    packet = {**WINDOW_PACKET, "posts": [{"url": OWN_POST, "untrusted_text": "x"}]}
    assert _second(OWN_POST, packet=packet) == [NO_SECOND_SOURCE]
    # Nor any variant of it: scheme, host case, a trailing slash, a query or a fragment.
    for url in (
        "http://X.com/UnderdogNBA/status/2129087793553117328/",
        OWN_POST + "?s=20&t=abc",
        OWN_POST + "#reply",
        "https://user@x.com.:443/UnderdogNBA/status/2129087793553117328",  # user, dot, port
        "https://BSKY.app./profile/a/post/1",  # a post host with a trailing dot
    ):
        assert _second(url, packet=packet) == [NO_SECOND_SOURCE], url


def test_a_post_in_the_packet_cited_as_a_page_is_no_second_source():
    # Off any post host, but a post the packet holds.
    beat = "https://news.example.com/beat/status/9"
    packet = {**WINDOW_PACKET, "posts": [{"url": beat + "?ref=x", "untrusted_text": "y"}]}
    assert _second("HTTPS://News.Example.com/beat/status/9/#top", packet=packet) == [
        NO_SECOND_SOURCE
    ]
    assert _second(NEWS, packet=packet) == []  # another page is
    # A packet post with no http URL (or none at all) excludes nothing.
    odd = {**WINDOW_PACKET, "posts": [{"url": "ftp://files.example.com/a"}, {"url": None}]}
    assert _second(NEWS, packet=odd) == []
    # Its host however written: a user, a port, a trailing dot, www.
    for url in (
        "https://a@news.example.com:8443/beat/status/9",
        "https://www.news.example.com./beat/status/9",
    ):
        assert _second(url, packet=packet) == [NO_SECOND_SOURCE], url


# The window's packet with no post in it: only the host can refuse these (#166). A may_miss
# standing from an earlier night has no post in tonight's packet.
NO_POST_PACKET = {"windows": WINDOW_PACKET["windows"]}


@pytest.mark.parametrize(
    "url",
    [  # written out, so a host dropped from POST_HOSTS fails here
        "https://x.com/beat/status/1",
        "https://twitter.com/beat/status/1",
        "https://mobile.twitter.com/beat/status/1",
        "https://bsky.app/profile/beat.bsky.social/post/1",
        "https://reddit.com/r/nba/comments/1",
        "https://www.reddit.com/r/nba/comments/1",
        "https://old.reddit.com/r/nba/comments/1",
        "https://np.reddit.com/r/nba/comments/1",
        "https://redd.it/abc1",
        "https://i.redd.it/abc1.jpg",
        "https://www.threads.net/@beat/post/1",
        "https://www.threads.com/@beat/post/1",
        "https://www.instagram.com/p/1",
        "https://www.facebook.com/beat/posts/1",
        "https://m.facebook.com/beat/posts/1",
        "https://nitter.net/beat/status/1",
        "https://xcancel.com/beat/status/1",
        "https://fxtwitter.com/beat/status/1",
        "https://vxtwitter.com/beat/status/1",
        "https://fixupx.com/beat/status/1",
        "https://t.co/AbCdEf123",
    ],
)
def test_a_page_on_a_post_host_is_no_second_source(url):
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


def test_every_post_host_is_pinned():
    assert {
        "x.com",
        "twitter.com",
        "bsky.app",
        "reddit.com",
        "redd.it",
        "threads.net",
        "threads.com",
        "instagram.com",
        "facebook.com",
        "nitter.net",
        "xcancel.com",
        "fxtwitter.com",
        "vxtwitter.com",
        "fixupx.com",
        "t.co",
    } <= POST_HOSTS


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com\\@news.example.com/a",
        "https://x.com\\.news.example.com/a",
        "https://x.com\\news.example.com/a",
    ],
)
def test_a_page_whose_url_holds_a_backslash_is_no_second_source(url):
    """#166, guard-reviewer and verifier V3: urlsplit reads a host past the backslash, a
    browser opens x.com."""
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


def _verified_padded(url: str) -> list[str]:
    """``_second`` for ``url`` when the search returned it as ``normalize_url`` reads it,
    which verifies it."""
    found = normalize_url(url)
    assert found is not None
    (source,) = check_sources((Source("web", url, ""),), {}, (WebRead("search", found),))
    assert source.verified, repr(url)
    return _second(url, packet=NO_POST_PACKET, found=found)


@pytest.mark.parametrize(
    "url",
    [
        " https://x.com/beat/status/1",
        "\thttps://x.com/beat/status/1",
        "\nhttps://twitter.com/beat/status/1",
        "\x00https://x.com/beat/status/1",
        "\x1fhttps://x.com/beat/status/1",
        "\u3000https://x.com/beat/status/1",
        "\xa0https://x.com/beat/status/1",
        " https://www.threads.net/@beat/post/1",
        " https://t.co/AbCdEf123",
        "ht\ttps://x.com/beat/status/1",
        "https\n://x.com/beat/status/1",
        "h\rttps://x.com/beat/status/1",
        "https:/\t/x.com/beat/status/1",
        "https://x.com/beat/status/1 ",
    ],
)
def test_a_post_hosts_page_padded_or_split_by_whitespace_is_no_second_source(url):
    """#166, verifier V1: urlsplit strips or drops these, so the search's URL verifies it."""
    assert _verified_padded(url) == [NO_SECOND_SOURCE]


@pytest.mark.parametrize(
    "url",
    [
        "\u3000https://news.example.com/a",
        "https://news.example.com/a\tb",
        "https://news.example.com/a b",
        "https://news.example.com/a\x00b",
        "https://news.example.com/a\x9bb",  # a C1 control
        "https://news.example.com/a\x7fb",  # DEL
    ],
)
def test_a_page_whose_url_holds_whitespace_or_a_control_is_no_second_source(url):
    """#166, verifier V1: what a browser and urlsplit may read apart is no page of its own."""
    assert _verified_padded(url) == [NO_SECOND_SOURCE]


def test_a_packet_posts_url_padded_with_whitespace_still_excludes_its_page():
    """#166, verifier V1: the post's URL is read the way normalize_url reads it."""
    beat = "https://news.example.com/beat/status/9"
    for padded in (" " + beat, "\t" + beat, "ht\ttps://news.example.com/beat/status/9"):
        packet = {**NO_POST_PACKET, "posts": [{"url": padded, "untrusted_text": "y"}]}
        assert _second(beat, packet=packet) == [NO_SECOND_SOURCE], repr(padded)


@pytest.mark.parametrize(
    "url",
    [
        "https://\uff58.com/beat/status/1",  # a fullwidth x
        "https://x\uff0ecom/beat/status/1",  # a fullwidth full stop
        "https://t\u3002co/AbCdEf123",  # an ideographic full stop
        "https://\uff34\uff37\uff29\uff34\uff34\uff25\uff32.com/beat/status/1",
        "https://x.com\u3002/beat/status/1",  # an ideographic trailing dot
    ],
)
def test_a_post_host_written_in_unicode_a_browser_folds_is_no_second_source(url):
    """#166, verifier V2: NFKC, then IDNA, as a browser reads the host."""
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


def test_a_unicode_host_off_the_post_hosts_folds_to_itself_and_a_link_to_it_holds():
    page = "https://b\u00fccher.example/a"
    assert _second(page, packet=NO_POST_PACKET) == []
    # The post links it in punycode: the same host.
    linked = "Sam Starman out https://xn--bcher-kva.example/a"
    assert _second(page, text=linked, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


def test_a_packet_posts_url_with_trailing_dots_still_excludes_its_page():
    """IDNA reads no empty label: the dots go first, as before #166."""
    packet = {**NO_POST_PACKET, "posts": [{"url": "https://news.example.com../a"}]}
    assert _second("https://news.example.com/a", packet=packet) == [NO_SECOND_SOURCE]


@pytest.mark.parametrize(
    "url",
    [
        "https://news..example.com/a",
        "https://news\u2024\u2024example.com/a",  # two one-dot leaders: NFKC's empty label
    ],
)
def test_a_host_idna_cannot_read_is_no_second_source(url):
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


@pytest.mark.parametrize(
    "url",
    [
        "https://%78.com/beat/status/1",
        "https://x%2ecom/beat/status/1",
        "https://t%2Eco/AbCdEf123",
        "https://%54WITTER.com/beat/status/1",  # an upper-case T, percent-encoded
    ],
)
def test_a_post_host_percent_encoded_is_no_second_source(url):
    """#166, verifier V4: a browser percent-decodes the host."""
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


@pytest.mark.parametrize(
    "url",
    [
        "https://%6eews.example.com/a",
        "https://\U0001d40dews.example.com/a",  # a mathematical bold N: NFKC's capital
    ],
)
def test_a_posts_link_spelled_another_way_in_its_host_still_holds(url):
    """#166, verifier V4: decoded and lower-cased after NFKC, it is the post's own link."""
    linked = "Sam Starman out https://news.example.com/a"
    assert _second(url, text=linked, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]
    assert _second(url, packet=NO_POST_PACKET) == []  # with no such link, a page


@pytest.mark.parametrize("char", ["%", "/", "?", "#", "@", ":", "[", "]", " ", "\x00"])
def test_a_host_holding_what_no_host_holds_once_decoded_is_no_second_source(char):
    url = f"https://news{quote(char, safe='')}example.com/a"
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE], url


@pytest.mark.parametrize(
    "url",
    [
        "https://news%EF%BC%8Fexample.com/a",  # a fullwidth solidus: NFKC's /
        "https://x%ff.com/a",  # no UTF-8
    ],
)
def test_a_host_that_folds_to_what_no_host_holds_is_no_second_source(url):
    assert _second(url, packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]


def test_a_packet_posts_url_under_a_folded_www_still_excludes_its_page():
    """Fullwidth www folds to one more www. than the raw host showed: every one goes."""
    www = "\uff57\uff57\uff57"
    packet = {**NO_POST_PACKET, "posts": [{"url": f"https://www.{www}.news.example.com/a"}]}
    assert _second(f"https://{www}.news.example.com/a", packet=packet) == [NO_SECOND_SOURCE]


@pytest.mark.parametrize(
    "url", ["https://example.org/a", "https://b\u00fccher.example/a", "https://News.Example.com/a"]
)
def test_a_page_of_its_own_still_folds_to_one(url):
    assert _second(url, packet=NO_POST_PACKET) == []


def test_a_host_that_only_looks_like_a_post_hosts_page_is_one():
    for url in (
        "https://notx.com/a",
        "https://x.com.example.org/a",
        "https://news.example.com/x.com",
        "https://pt.co/a",  # ends in t.co, but not on it
        "https://notfacebook.com/a",
    ):
        assert _second(url) == [], url


def test_a_link_a_post_or_a_windows_source_holds_is_no_second_source():
    """G1's sibling: Claude fetched a link out of the post's own untrusted text."""
    fetched = (WebRead("fetch", LINK_IN_POST),)
    own = _answer(sources=(FROM_ABSENCE, Source("web", LINK_IN_POST, "out")), web=fetched)
    raised = _post_only(f"Sam Starman out, more: {LINK_IN_POST}.")
    assert _check(own, candidates=raised, packet=WINDOW_PACKET) == [NO_SECOND_SOURCE]
    # Shown in the packet: a post's text, or a window's source, holds it.
    plain = _post_only(FALSE_POSTS[0])
    for packet in (
        {**WINDOW_PACKET, "posts": [{"url": POST, "untrusted_text": f"({LINK_IN_POST})"}]},
        {
            **WINDOW_PACKET,
            "windows": [{"ref": WINDOW_KEY, "source": {"untrusted_text": LINK_IN_POST}}],
        },
    ):
        assert _check(own, candidates=plain, packet=packet) == [NO_SECOND_SOURCE]
    assert _check(own, candidates=plain, packet=WINDOW_PACKET) == []  # held by none
    # A link written without its scheme, the page fetched under www.
    page = "https://www.espn.example.com/nba/story/_/id/1"
    bare = _answer(
        sources=(FROM_ABSENCE, Source("web", page, "out")), web=(WebRead("fetch", page),)
    )
    linked = _post_only("Sam Starman out (espn.example.com/nba/story/_/id/1),")
    assert _check(bare, candidates=linked, packet=WINDOW_PACKET) == [NO_SECOND_SOURCE]
    assert _check(bare, candidates=plain, packet=WINDOW_PACKET) == []
    # Closing quotes, stars or an ellipsis after it.
    encoded = "https://news.example.com/a%20b"
    cited = _answer(
        sources=(FROM_ABSENCE, Source("web", encoded, "out")), web=(WebRead("fetch", encoded),)
    )
    for end in ("\u201d", "*", "_", "\u2026", "\u2019"):
        held = _post_only(f"Sam Starman out \u201chttps://news.example.com/a%20b{end}")
        assert _check(cited, candidates=held, packet=WINDOW_PACKET) == [NO_SECOND_SOURCE], end
    # A link whose last character is its own.
    film = "https://news.example.com/Foo_(film)"
    fetched_film = _answer(
        sources=(FROM_ABSENCE, Source("web", film, "out")), web=(WebRead("fetch", film),)
    )
    in_post = _post_only(f"Sam Starman out {film}")
    assert _check(fetched_film, candidates=in_post, packet=WINDOW_PACKET) == [NO_SECOND_SOURCE]
    # Percent-encoded in the post, plain where cited.
    plain_path = "https://news.example.com/a-b"
    fetched_plain = _answer(
        sources=(FROM_ABSENCE, Source("web", plain_path, "out")),
        web=(WebRead("fetch", plain_path),),
    )
    encoded_in_post = _post_only("Sam Starman out https://news.example.com/a%2Db")
    assert _check(fetched_plain, candidates=encoded_in_post, packet=WINDOW_PACKET) == [
        NO_SECOND_SOURCE
    ]


@pytest.mark.parametrize(
    "said",
    [
        "Sam Starman out NEWS.EXAMPLE.COM/a-b",  # the host in upper case
        "Sam Starman out HTTPS://News.Example.com/a-b",  # the scheme in upper case
        "Sam Starman out https://news.example.com:8443/a-b",  # a port
        "Sam Starman out news.example.com:8443/a-b",  # a port, no scheme
        "Sam Starman out news.example.com/a-b?u=https://other.example.org",  # :// in its query
    ],
)
def test_a_link_in_a_post_is_held_whatever_its_case_port_or_query(said):
    """#166, H3: no case, port or query lets a link out of a post's text escape."""
    page = "https://news.example.com/a-b"
    cited = _answer(
        sources=(FROM_ABSENCE, Source("web", page, "out")), web=(WebRead("fetch", page),)
    )
    assert _check(cited, candidates=_post_only(said), packet=NO_POST_PACKET) == [NO_SECOND_SOURCE]
    assert _check(cited, candidates=_post_only(FALSE_POSTS[0]), packet=NO_POST_PACKET) == []


def test_a_post_hosts_page_still_backs_an_add_that_needs_no_second_source():
    searched = (WebRead("search", OWN_POST, "Ware starts"),)
    answer = _answer(sources=(Source("web", OWN_POST, "Ware starts"),), web=searched)
    assert _check(answer) == []  # no window: a verified page backs it
    listed = _answer(sources=(FROM_ABSENCE, Source("web", OWN_POST, "out")), web=searched)
    assert _check(listed, candidates=IN_WINDOW, packet=WINDOW_PACKET) == []


def test_an_absences_source_backs_no_add_but_one_over_its_window():
    """A window's ref in the packet is no source for a candidate who is not judged over it."""
    answer = _answer(sources=(FROM_ABSENCE,))
    assert _check(answer, packet=WINDOW_PACKET) == [NO_SOURCE]  # Ware has no window
    other = Window("may_miss:9002:2026-12-05", "Other Star", "MIL", NEXT, SAID)
    elsewhere = (replace(CANDIDATES[0], windows=(CandidateWindow(other, NEXT),)),)
    assert _check(answer, candidates=elsewhere, packet=WINDOW_PACKET) == [
        NO_SOURCE,
        NO_WINDOW_SOURCE,
    ]
    # With a post too, the add stands on the post; the window's own source is still missing.
    both = _answer(sources=(FROM_POST, FROM_ABSENCE))
    assert _check(both, packet=WINDOW_PACKET) == []
    assert _check(both, candidates=elsewhere, packet=WINDOW_PACKET) == [NO_WINDOW_SOURCE]


def test_a_window_add_with_no_source_of_its_absence_is_refused():
    # A post in the packet backs an add, but not one judged over the window.
    assert _check(candidates=IN_WINDOW, packet=WINDOW_PACKET) == [NO_WINDOW_SOURCE]
    other = Source("absence", "may_miss:1:2026-12-01", "another absence")
    packet = {**PACKET, "windows": [{"ref": WINDOW_KEY}, {"ref": other.ref}]}
    assert _check(_answer(sources=(FROM_POST, other)), candidates=IN_WINDOW, packet=packet) == [
        NO_WINDOW_SOURCE
    ]
    # Cited, but no window in the packet holds it: unverified, so no source at all.
    assert _check(_answer(sources=(FROM_ABSENCE,)), candidates=IN_WINDOW) == [
        NO_SOURCE,
        NO_WINDOW_SOURCE,
    ]


def test_a_candidate_with_no_game_in_the_window_is_refused():
    idle = (replace(CANDIDATES[0], windows=(CandidateWindow(WINDOW, ()),)),)
    answer = _answer(sources=(FROM_ABSENCE,))
    # The absence's source backs only a window he has a game in: no source at all here.
    assert _check(answer, candidates=idle, packet=WINDOW_PACKET) == [
        NO_SOURCE,
        "add w1 has no game in the window of Sam Starman's absence",
    ]
    # The owner's own pair is held to it too: no packet, no source to check, but the games.
    assert _check(answer, candidates=idle, packet=None) == [
        "add w1 has no game in the window of Sam Starman's absence"
    ]
    assert _check(answer, candidates=IN_WINDOW, packet=None) == []


def test_a_window_add_must_cite_a_window_he_has_games_in():
    empty = Window("may_miss:9002:2026-12-05", "Other Star", "MIL", (), SAID)
    both = (
        replace(
            CANDIDATES[0],
            windows=(CandidateWindow(WINDOW, NEXT), CandidateWindow(empty, ())),
        ),
    )
    packet = {**PACKET, "windows": [{"ref": WINDOW_KEY}, {"ref": empty.event}]}
    idle = Source("absence", empty.event, "Other Star out")
    assert _check(_answer(sources=(idle,)), candidates=both, packet=packet) == [
        NO_SOURCE,
        NO_WINDOW_SOURCE,
    ]
    assert _check(_answer(sources=(FROM_ABSENCE,)), candidates=both, packet=packet) == []


def test_an_absence_source_is_verified_only_against_a_window_in_the_packet():
    sources = (FROM_ABSENCE, Source("absence", "may_miss:1:2026-12-01", "not in the packet"))
    assert [s.verified for s in check_sources(sources, WINDOW_PACKET, ())] == [True, False]
    assert [s.verified for s in check_sources(sources, PACKET, ())] == [False, False]


def test_an_adds_absence_source_is_verified_only_for_a_window_he_has_a_game_in():
    other = Source("absence", "may_miss:9002:2026-12-05", "Other Star out")
    packet = {**WINDOW_PACKET, "windows": [{"ref": WINDOW_KEY}, {"ref": other.ref}]}
    sources = (FROM_POST, FROM_ABSENCE, other)
    marked = add_sources(sources, packet, (), IN_WINDOW[0])
    assert [s.verified for s in marked] == [True, True, False]
    idle = replace(CANDIDATES[0], windows=(CandidateWindow(WINDOW, ()),))
    assert [s.verified for s in add_sources(sources, packet, (), idle)] == [True, False, False]
    assert [s.verified for s in add_sources(sources, packet, (), None)] == [True, False, False]
