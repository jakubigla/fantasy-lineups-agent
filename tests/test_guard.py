import dataclasses
import re
from importlib import resources
from urllib.parse import urlencode, urlsplit

import pytest

from lineups_agent.browser.bbm_guard import BbmRules
from lineups_agent.browser.bbm_guard import decide as bbm_decide
from lineups_agent.browser.bbm_guard import is_alarming as bbm_is_alarming
from lineups_agent.browser.bbm_guard import is_login_url as bbm_is_login_url
from lineups_agent.browser.guard import AddDrop, GuardRules, RequestInfo, decide, is_alarming
from lineups_agent.browser.session import BrowserSession
from lineups_agent.config import Limits
from lineups_agent.yahoo import urls

R = GuardRules.load()
OWN = frozenset({("51006", "9")})
BASE = "https://basketball.fantasysports.yahoo.com"


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def get(url):
    return RequestInfo("GET", url, "document", True)


def post(path, body, nav=True):
    return RequestInfo("POST", BASE + path, "document", nav, body, FORM)


def test_get_team_page_allowed():
    assert decide(get(BASE + "/nba/51006/9?date=2026-11-26"), R, OWN).allowed


def test_static_asset_get_allowed():
    assert decide(get("https://s.yimg.com/a/x.css"), R, OWN).allowed


@pytest.mark.parametrize(
    "path",
    [
        "/nba/51006/9/dropplayer",
        "/nba/51006/players?addplayer=1",
        "/nba/51006/proposetrade",
        "/nba/51006/9/editroster",
        "/nba/51006/startactiveplayers",
        "/nba/51006/9?crumb=abc",
    ],
)
def test_get_action_pages_denied(path):
    assert not decide(get(BASE + path), R, OWN).allowed


def test_lineup_post_allowed():
    body = "date=2026-11-26&stat1=S&stat2=D&crumb=X&jsubmit=Save+Changes&6057=Util&5765=BN"
    assert decide(post("/nba/51006/9/editroster", body), R, OWN).allowed


def test_lineup_post_other_team_denied():
    body = "date=2026-11-26&crumb=X&6057=Util"
    assert not decide(post("/nba/51006/3/editroster", body), R, OWN).allowed


@pytest.mark.parametrize(
    "body",
    [
        "date=2026-11-26&crumb=X&6057=IL",
        "date=2026-11-26&crumb=X&6057=IL%2B",
        "date=2026-11-26&crumb=X&drop=6057",
        "date=tomorrow&crumb=X&6057=BN",
        "date=2026-11-26&crumb=X&6057=Util&add=1",
    ],
)
def test_lineup_post_bad_body_denied(body):
    assert not decide(post("/nba/51006/9/editroster", body), R, OWN).allowed


@pytest.mark.parametrize(
    "body",
    [
        "date=2026-11-26&date=2026-11-27&crumb=X&6057=BN",
        "date=2026-11-26&crumb=X&6057=BN&6057=Util",
        "date=2026-11-26&crumb=X&6057",
        "",
        None,
        "crumb=X&6057=BN",
    ],
)
def test_lineup_post_malformed_denied(body):
    assert not decide(post("/nba/51006/9/editroster", body), R, OWN).allowed


@pytest.mark.parametrize(
    "path",
    [
        "/nba/51006/9/editroster/",
        "/nba/51006/9/editroster?x=1",
        "/nba/51006/9/%65ditroster/x",
        "/nba/51006/9/editroster/../3/editroster",
    ],
)
def test_lineup_post_wrong_path_denied(path):
    assert not decide(post(path, "date=2026-11-26&crumb=X&6057=BN"), R, OWN).allowed


def test_non_navigation_post_denied():
    assert not decide(
        post("/nba/51006/9/editroster", "date=2026-11-26&crumb=X", nav=False), R, OWN
    ).allowed


def test_post_to_static_host_and_other_methods_denied():
    assert not decide(
        RequestInfo("POST", "https://s.yimg.com/x", "document", True, "a=b"), R, OWN
    ).allowed
    for m in ("PUT", "DELETE", "PATCH", ""):
        assert not decide(RequestInfo(m, BASE + "/nba/51006/9", "xhr", False), R, OWN).allowed


def test_foreign_and_login_hosts_denied():
    assert not decide(get("https://geo.yahoo.com/p"), R, OWN).allowed
    v = decide(get("https://login.yahoo.com/"), R, OWN)
    assert not v.allowed and v.reason == "login page"


def test_host_trailing_dot_and_case_and_port():
    assert decide(get("https://BASKETBALL.fantasysports.yahoo.com./nba/51006/9"), R, OWN).allowed
    assert not decide(
        get("https://basketball.fantasysports.yahoo.com:8443/nba/51006/9"), R, OWN
    ).allowed
    assert not decide(get("http://user@basketball.fantasysports.yahoo.com/nba"), R, OWN).allowed


def test_encoded_action_denied():
    assert not decide(get(BASE + "/nba/51006/9/%64ropplayer"), R, OWN).allowed
    assert not decide(get(BASE + "/nba/51006/9/%2564ropplayer"), R, OWN).allowed


GOOD = "date=2026-11-26&crumb=X&6057=BN"


def test_il_player_field_denied():
    assert decide(post("/nba/51006/9/editroster", GOOD), R, OWN).allowed
    v = decide(post("/nba/51006/9/editroster", GOOD), R, OWN, il_players={"6057": "IL"})
    assert not v.allowed


@pytest.mark.parametrize(
    "body",
    [
        "--b\r\nContent-Disposition: form-data; name=date\r\n\r\n2026-11-26\r\n--b--",
        "date=2026-11-26&crumb=X;6057=IL",
        "date=2026-11-26&crumb=X%0D%0Ax&6057=BN",
        "date=2026-11-26&crumb=X&6057=BN&stat1=a%0Ab",
        "date=2026-11-26&crumb=X&jsubmit=Save%0A",
        "date=2026-11-26&crumb=X&ret=http%3A%2F%2Fevil.com",
        "date=2026-11-26&crumb=",
    ],
)
def test_lineup_post_bad_values_denied(body):
    assert not decide(post("/nba/51006/9/editroster", body), R, OWN).allowed


def test_lineup_post_ret_ok():
    assert decide(post("/nba/51006/9/editroster", GOOD + "&ret=%2Fnba%2F51006%2F9"), R, OWN).allowed


@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Type": "multipart/form-data; boundary=b"}, {"Content-Type": "text/plain"}],
)
def test_lineup_post_wrong_content_type_denied(headers):
    req = RequestInfo("POST", BASE + "/nba/51006/9/editroster", "document", True, GOOD, headers)
    assert not decide(req, R, OWN).allowed


def test_content_type_header_case_insensitive():
    req = RequestInfo(
        "POST",
        BASE + "/nba/51006/9/editroster",
        "document",
        True,
        GOOD,
        {"content-type": "Application/X-WWW-Form-Urlencoded; charset=UTF-8"},
    )
    assert decide(req, R, OWN).allowed


@pytest.mark.parametrize(
    "path",
    [
        "/nba/51006/9/editwaiverclaim",
        "/nba/51006/9/pendingtransactions",
        "/nba/51006/9/canceltransaction",
        "/nba/51006/players?waiver=1",
        "/nba/51006/9?action=claim",
    ],
)
def test_more_action_pages_denied(path):
    assert not decide(get(BASE + path), R, OWN).allowed


@pytest.mark.parametrize(
    "path",
    [
        "/nba",
        "/nba/51006/settings",
        "/nba/51006/9?date=2026-11-26&stat1=S_AS_2026",
        "/nba/51006/matchup",
    ],
)
def test_normal_pages_allowed(path):
    assert decide(get(BASE + path), R, OWN).allowed


def test_plain_http_denied():
    req = RequestInfo(
        "POST",
        "http://basketball.fantasysports.yahoo.com/nba/51006/9/editroster",
        "document",
        True,
        GOOD,
        FORM,
    )
    assert not decide(req, R, OWN).allowed
    assert not decide(get("http://basketball.fantasysports.yahoo.com/nba/51006/9"), R, OWN).allowed
    assert not decide(get("http://s.yimg.com/a.css"), R, OWN).allowed


def test_leading_zero_player_field_denied():
    body = "date=2026-11-26&crumb=X&06057=BN"
    v = decide(post("/nba/51006/9/editroster", body), R, OWN, il_players={"6057": "IL"})
    assert not v.allowed
    assert not decide(post("/nba/51006/9/editroster", body), R, OWN).allowed


def test_content_type_exact_media_type():
    req = RequestInfo(
        "POST",
        BASE + "/nba/51006/9/editroster",
        "document",
        True,
        GOOD,
        {"Content-Type": "application/x-www-form-urlencodedXYZ"},
    )
    assert not decide(req, R, OWN).allowed


# --- which blocks are alarming (alerted) vs routine (counted) ------------------


def _req(method, url, resource="script", nav=False):
    return RequestInfo(method, url, resource, nav)


@pytest.mark.parametrize(
    "req, top",
    [
        # Yahoo's own telemetry and foreign script hosts on every page
        (_req("POST", "https://geo.yahoo.com/p?s=1", "ping"), False),
        (_req("POST", "https://apis.mail.yahoo.com/ws/v3/batch", "xhr"), False),
        (_req("GET", "https://sp.yimg.com/bundle.js"), False),
        (_req("GET", "https://jsapi.login.yahoo.com/w/device_users"), False),
        (_req("GET", "https://pub-api.fantasysports.yahoo.com/x", "fetch"), False),
        (_req("GET", "https://ads.example.com/ad", "document", True), False),  # iframe
        # Yahoo's news widgets POST from page scripts on every Fantasy page
        (_req("POST", BASE + "/sports_ms/_rcv/remote?ctrl=Stream&m_id=apolloStream", "xhr"), False),
        (_req("POST", BASE + "/sports_ms/_rcv/remote?ctrl=Headlines&m_mode=json", "fetch"), False),
        # a top-frame navigation to a login page is NeedsLogin, not an attack
        (_req("GET", "https://login.yahoo.com/?done=x", "document", True), True),
    ],
)
def test_routine_blocks_are_not_alarming(req, top):
    assert not decide(req, R, OWN).allowed
    assert is_alarming(req, R, top_frame=top) is False


@pytest.mark.parametrize(
    "req, top",
    [
        (post("/nba/51006/9/dropplayer", "crumb=X"), True),
        (post("/nba/51006/7/editroster", "date=2026-11-26&6057=BN"), True),  # not ours
        (_req("DELETE", BASE + "/nba/51006/9", "xhr"), False),
        (_req("POST", BASE + "/nba/51006/9/editroster", "xhr"), False),  # not a nav
        # the widget exemption is narrow: navigations, other paths, actions still alarm
        (_req("POST", BASE + "/sports_ms/_rcv/remote?ctrl=Stream", "document", True), True),
        (_req("POST", BASE + "/sports_ms/_rcv/remote/x", "xhr"), False),
        (_req("POST", BASE + "/sports_ms/_rcv/%72emote", "xhr"), False),
        (_req("POST", BASE + "/sports_ms/_rcv/remote?ctrl=dropplayer", "xhr"), False),
        (get(BASE + "/nba/51006/9/addplayer?pid=1"), True),
        (_req("GET", BASE + "/nba/51006/%2574rade", "xhr"), False),  # encoded action
        (get("https://evil.example.com/"), True),  # top frame left Yahoo Fantasy
    ],
)
def test_forbidden_attempts_are_alarming(req, top):
    assert not decide(req, R, OWN).allowed
    assert is_alarming(req, R, top_frame=top) is True


# --- empty-slot placeholders: Yahoo's form carries "0_<slot>=<slot>" per empty slot --


@pytest.mark.parametrize(
    "extra", ["&0_Util=Util", "&0_SF=SF", "&0_Util=Util&0_Util=Util", "&0_C=C&0_PG=PG"]
)
def test_empty_slot_placeholders_allowed(extra):
    assert decide(post("/nba/51006/9/editroster", GOOD + extra), R, OWN).allowed


@pytest.mark.parametrize(
    "extra",
    [
        "&0_Util=BN",  # value must equal the slot
        "&0_Util=C",
        "&0_BN=BN",  # only active slots are ever empty placeholders
        "&0_IL=IL",
        "&0_Util=Util%0A",
        "&00_Util=Util",
        "&0_util=Util",
        "&0_Util",
        "&0_drop=drop",
    ],
)
def test_bad_placeholders_denied(extra):
    assert not decide(post("/nba/51006/9/editroster", GOOD + extra), R, OWN).allowed


def test_duplicates_still_denied_outside_placeholders():
    assert not decide(
        post("/nba/51006/9/editroster", GOOD + "&0_Util=Util&6057=BN"), R, OWN
    ).allowed


# --- IL swaps: an out player into IL only as one leaves it, one for one --------

SWAP = "/nba/51006/9/editroster"
D = "date=2026-11-26&crumb=X&"


def test_balanced_il_swap_allowed():
    v = decide(post(SWAP, D + "6057=IL&5660=BN"), R, OWN, il_players={"5660": "IL"})
    assert v.allowed, v.reason


def test_balanced_il_plus_swap_allowed():
    v = decide(post(SWAP, D + "6057=IL%2B&5660=Util"), R, OWN, il_players={"5660": "IL+"})
    assert v.allowed, v.reason


def test_two_balanced_swaps_allowed():
    body = D + "6057=IL&5660=BN&6058=IL%2B&6018=PG"
    v = decide(post(SWAP, body), R, OWN, il_players={"5660": "IL", "6018": "IL+"})
    assert v.allowed, v.reason


@pytest.mark.parametrize(
    ("body", "il_players"),
    [
        ("6057=IL", {}),  # in, nobody out
        ("5660=BN", {"5660": "IL"}),  # out, nobody in
        ("5660=IL", {"5660": "IL"}),  # an IL player valued IL
        ("5660=IL%2B&6057=IL", {"5660": "IL"}),  # IL player moved to IL+
        ("6057=IL&5660=BN", {"5660": "IL+"}),  # wrong type
        ("6057=IL&6058=IL&5660=BN", {"5660": "IL"}),  # two in, one out
        ("6057=IL%2B&5660=BN", {"5660": "IL"}),  # IL+ in for an IL leaver
        ("6057=IL&5660=DROP", {"5660": "IL"}),  # leaver's value not a slot
        ("6057=il&5660=BN", {"5660": "IL"}),  # case matters
        ("6057=IL&5660=BN&5661=BN", {"5660": "IL", "5661": "IL"}),  # two out, one in
        ("6057=IL+&5660=BN", {"5660": "IL+"}),  # raw + decodes to a space
        ("6057=IL%252B&5660=BN", {"5660": "IL+"}),  # double-encoded
        ("6057=%20IL&5660=BN", {"5660": "IL"}),  # whitespace
        ("6057=Il%2B&5660=BN", {"5660": "IL+"}),  # case
        ("6057=IL&5660=BN&0_IL=IL", {"5660": "IL"}),  # IL placeholder
        ("6057=IL&5660=BN&5660=BN", {"5660": "IL"}),  # duplicate leaver
    ],
)
def test_unbalanced_il_swaps_denied(body, il_players):
    assert not decide(post(SWAP, D + body), R, OWN, il_players=il_players).allowed


# --- the add/drop confirmation page: the one armed URL, own roto leagues only ---

ADD_PAGE = BASE + "/nba/51006/addplayer?apid=6632"


def add_page(req, armed=ADD_PAGE, account="roto", top_frame=True, own=OWN):
    """The guard's verdict as fetch_add_page sees it: ``armed`` is the URL it loads."""
    return decide(req, R, own, account=account, top_frame=top_frame, armed_add_page=armed)


def test_armed_add_page_allowed_as_the_top_frame_load_of_an_own_roto_league():
    v = add_page(get(ADD_PAGE))
    assert v.allowed, v.reason


def test_add_page_denied_when_nothing_is_armed():
    assert not add_page(get(ADD_PAGE), armed=None).allowed
    assert not decide(get(ADD_PAGE), R, OWN, account="roto", top_frame=True).allowed
    assert not decide(get(ADD_PAGE), R, OWN).allowed


@pytest.mark.parametrize(
    "armed",
    [
        BASE + "/nba/51006/addplayer?apid=6633",  # another player: a stray or W id
        BASE + "/nba/51007/addplayer?apid=6632",
        "https://basketball.fantasysports.yahoo.com./nba/51006/addplayer?apid=6632",
        ADD_PAGE + "#",
    ],
)
def test_add_page_denied_for_any_url_but_the_armed_one(armed):
    assert not add_page(get(ADD_PAGE), armed=armed).allowed


def test_add_page_denied_in_a_subframe_or_as_a_script_request():
    assert not add_page(get(ADD_PAGE), top_frame=False).allowed  # an iframe
    cases = (("xhr", False), ("fetch", False), ("xhr", True), ("script", True), ("document", False))
    for resource, nav in cases:
        assert not add_page(RequestInfo("GET", ADD_PAGE, resource, nav)).allowed


@pytest.mark.parametrize("account", ["h2h", None, "", "ROTO"])
def test_add_page_denied_for_any_other_account(account):
    assert not add_page(get(ADD_PAGE), account=account).allowed


def test_add_page_denied_in_a_league_without_an_own_team():
    other = BASE + "/nba/51007/addplayer?apid=6632"
    assert not add_page(get(other), armed=other).allowed
    assert not add_page(get(ADD_PAGE), own=frozenset()).allowed


def test_add_page_denied_as_post_or_head():
    form = post("/nba/51006/addplayer", "apid=6632&crumb=X")
    with_query = RequestInfo("POST", ADD_PAGE, "document", True, "crumb=X", FORM)
    head = RequestInfo("HEAD", ADD_PAGE, "document", True)
    assert not add_page(form, armed=form.url).allowed
    for req in (with_query, head):
        assert not add_page(req).allowed


@pytest.mark.parametrize(
    "url",
    [
        # anything but apid=<id>: a crumb, a drop, a claim, a second parameter
        BASE + "/nba/51006/addplayer?apid=6632&crumb=X",
        BASE + "/nba/51006/addplayer?crumb=X&apid=6632",
        BASE + "/nba/51006/addplayer?apid=6632&dpid=5765",
        BASE + "/nba/51006/addplayer?apid=6632&waiver=1",
        BASE + "/nba/51006/addplayer?apid=6632&",
        BASE + "/nba/51006/addplayer?apid=6632;crumb=X",
        BASE + "/nba/51006/addplayer?apid=6632#crumb=X",
        BASE + "/nba/51006/addplayer?apid=06632",
        BASE + "/nba/51006/addplayer?apid=",
        BASE + "/nba/51006/addplayer?apid=6632x",
        BASE + "/nba/51006/addplayer?APID=6632",
        BASE + "/nba/51006/addplayer?apid=%36632",
        BASE + "/nba/51006/addplayer",
        # any other path: case, encoding, a team or a suffix, the watch list
        BASE + "/nba/51006/AddPlayer?apid=6632",
        BASE + "/NBA/51006/addplayer?apid=6632",
        BASE + "/nba/51006/%61ddplayer?apid=6632",
        BASE + "/nba/51006/addplayer/?apid=6632",
        BASE + "/nba/51006/9/addplayer?apid=6632",
        BASE + "/nba/51006/addplayer/submit?apid=6632",
        BASE + "/nba/51006/addplayerwatch?mid=9&apid=6632&crumb=X",
        BASE + "/nba/051006/addplayer?apid=6632",
        # another host, scheme or port
        "https://s.yimg.com/nba/51006/addplayer?apid=6632",
        "http://basketball.fantasysports.yahoo.com/nba/51006/addplayer?apid=6632",
        "https://basketball.fantasysports.yahoo.com:8443/nba/51006/addplayer?apid=6632",
    ],
)
def test_add_page_other_shapes_denied_even_when_armed(url):
    assert not add_page(get(url), armed=url).allowed


@pytest.mark.parametrize("pattern", R.action_patterns)
def test_every_action_pattern_stays_denied_for_the_roto_account(pattern):
    url = BASE + "/nba/51006/9" + (pattern if pattern.startswith("/") else "/" + pattern)
    assert not add_page(get(url), armed=url).allowed
    assert not add_page(get(url)).allowed


def test_denied_add_pages_are_alarming():
    for req, account in (
        (get(ADD_PAGE), "h2h"),
        (get(ADD_PAGE + "&crumb=X"), "roto"),
        (post("/nba/51006/addplayer", "apid=6632&crumb=X"), "roto"),
    ):
        assert not add_page(req, account=account).allowed
        assert is_alarming(req, R, top_frame=True)


def test_rules_without_the_add_page_section_do_not_load(tmp_path):
    text = resources.files("lineups_agent.browser").joinpath("guard_rules.toml").read_text()
    start = text.index("[add_page_get]")
    end = text.index("[lineup_post]")
    path = tmp_path / "rules.toml"
    path.write_text(text[:start] + text[end:], encoding="utf-8")
    with pytest.raises(KeyError):
        GuardRules.load(path)


def test_the_url_builders_make_pages_the_guard_lets_out():
    url = urls.add_player("51006", "6632")
    assert add_page(get(url), armed=url).allowed
    for account in ("roto", "h2h"):
        assert decide(get(urls.free_agents("51006")), R, OWN, account=account).allowed


STANDINGS = "https://basketball.fantasysports.yahoo.com/nba/51006/standings"


STANDINGS_VIEW = STANDINGS + "?opt_out=1"


@pytest.mark.parametrize("account", ["roto", "h2h", None])
def test_the_standings_page_is_a_plain_read_and_nothing_else_on_it_is(account):
    """#134: a league's standings (the team page's nav links ``/nba/<L>/standings``) is a
    top-frame GET with no rule of its own, not caught by any action pattern, and any
    other method on it or on its classic view, a POST in adds mode ``live`` with a
    registered pair included, is denied."""
    verdict = decide(get(STANDINGS), R, OWN, account=account, top_frame=True)
    assert verdict.allowed and verdict.reason == "GET read"
    assert not any(p in "/nba/51006/standings" for p in R.action_patterns)
    for url in (STANDINGS, STANDINGS_VIEW):
        for body in ("", "stage=2&crumb=X&apid=6632&dpid=5765", GOOD):
            req = RequestInfo("POST", url, "document", True, body, FORM)
            assert not decide(req, R, OWN, account=account, top_frame=True).allowed, body
            assert not add_drop(req, account=account or "roto").allowed, body
        for m in ("PUT", "DELETE", "PATCH", "OPTIONS", *(("HEAD",) if "?" in url else ())):
            req = RequestInfo(m, url, "document", True)
            assert not decide(req, R, OWN, account=account, top_frame=True).allowed, m


def view(req, account="roto", top_frame=True, **grants):
    return decide(req, R, OWN, account=account, top_frame=top_frame, **grants)


def test_the_classic_standings_view_is_the_one_opt_out_read():
    """#134: Live Standings needs a script the guard denies, so the standings are read
    from ``/nba/<L>/standings?opt_out=1``, the classic server-rendered view, which the
    owner checked in the roto profile saves no setting. Exactly that URL, as
    ``urls.standings`` builds it, is a GET the guard lets out as the top-frame document
    navigation of the roto account, in any league (a read changes no team, and
    ``lineups discover`` runs with none), with its own reason."""
    assert urls.standings("51006") == STANDINGS_VIEW
    assert urls.standings("7") == BASE + "/nba/7/standings?opt_out=1"
    for url in (STANDINGS_VIEW, urls.standings("7"), urls.standings("1234567890")):
        verdict = view(get(url))
        assert verdict.allowed and verdict.reason == "standings view read", url
    assert decide(get(STANDINGS_VIEW), R, frozenset(), account="roto", top_frame=True).allowed
    assert R.standings_accounts == frozenset({"roto"})


@pytest.mark.parametrize(
    "url",
    [
        # another path
        BASE + "/nba/51006/standings/x?opt_out=1",
        BASE + "/nba/51006/standings/?opt_out=1",
        BASE + "/nba/51006/standingsx?opt_out=1",
        BASE + "/nba/51006/9/standings?opt_out=1",
        BASE + "/nba/51006/settings?opt_out=1",
        BASE + "/x/nba/51006/standings?opt_out=1",
        BASE + "/nba/standings?opt_out=1",
        BASE + "/nba//standings?opt_out=1",
        BASE + "/nba/abc/standings?opt_out=1",
        BASE + "/nba/-1/standings?opt_out=1",
        BASE + "/nba/\u0665\u0661/standings?opt_out=1",  # Arabic-Indic digits
        BASE + "/NBA/51006/standings?opt_out=1",
        BASE + "/nba/51006/Standings?opt_out=1",
        BASE + "/nba/51006/st%61ndings?opt_out=1",
        BASE + "/nba/51006%2Fstandings?opt_out=1",
        BASE + "//nba/51006/standings?opt_out=1",
        # another query
        STANDINGS + "?opt_out=1&x=1",
        STANDINGS + "?x=1&opt_out=1",
        STANDINGS + "?opt_out=1&opt_out=1",
        STANDINGS + "?opt_out=1&opt_in=1",
        STANDINGS + "?opt_out=1;x=1",
        STANDINGS + "?opt_out=2",
        STANDINGS + "?opt_out=01",
        STANDINGS + "?opt_out=1 ",
        STANDINGS + "?opt_out=",
        STANDINGS + "?opt_out",
        STANDINGS + "?OPT_OUT=1",
        STANDINGS + "?Opt_Out=1",
        STANDINGS + "?opt_out=%31",
        STANDINGS + "?opt%5Fout=1",
        STANDINGS + "?opt%255Fout=1",
        STANDINGS + "?%6Fpt_out=1",
        STANDINGS + "?opt_in=1",
        STANDINGS + "?opt_in=0",
        STANDINGS + "?opt_out=0",
        STANDINGS + "?&opt_out=1",
        STANDINGS + "??opt_out=1",
        STANDINGS + "?opt_out=1\n",
        STANDINGS + "?opt_out=\t1",
        BASE + "/nba/51006/standings\n?opt_out=1",
        BASE + "/nba/510\t06/standings?opt_out=1",
        BASE + "/nba/5%31006/standings?opt_out=1",
        BASE + "/nba/51006/standings%3Fopt_out=1",
        # a fragment, even an empty one
        STANDINGS_VIEW + "#",
        STANDINGS_VIEW + "#x",
        # another host, scheme, port or spelling of the host
        "https://s.yimg.com/nba/51006/standings?opt_out=1",
        "https://sp.yimg.com/nba/51006/standings?opt_out=1",
        "https://login.yahoo.com/nba/51006/standings?opt_out=1",
        "https://football.fantasysports.yahoo.com/nba/51006/standings?opt_out=1",
        "http://basketball.fantasysports.yahoo.com/nba/51006/standings?opt_out=1",
        "https://basketball.fantasysports.yahoo.com:443/nba/51006/standings?opt_out=1",
        "https://basketball.fantasysports.yahoo.com:8443/nba/51006/standings?opt_out=1",
        "https://basketball.fantasysports.yahoo.com./nba/51006/standings?opt_out=1",
        "https://Basketball.Fantasysports.Yahoo.com/nba/51006/standings?opt_out=1",
        "https://u@basketball.fantasysports.yahoo.com/nba/51006/standings?opt_out=1",
        "HTTPS://basketball.fantasysports.yahoo.com/nba/51006/standings?opt_out=1",
    ],
)
def test_every_other_opt_out_or_opt_in_shape_stays_denied(url):
    """#134: only the byte-exact view is let out. Another path, query, fragment, host,
    scheme, port or spelling, with or without encoding or a stray tab or newline, stays
    denied, armed as an add page too, and each one on the fantasy host is still an
    alarming action pattern."""
    for req in (get(url), RequestInfo("HEAD", url, "document", True)):
        verdict = view(req)
        assert not verdict.allowed, (url, verdict)
        assert not view(req, armed_add_page=url).allowed, url
    if urlsplit(url).hostname.rstrip(".") == "basketball.fantasysports.yahoo.com":
        assert is_alarming(get(url), R, top_frame=True), url


@pytest.mark.parametrize(
    "resource, nav, top",
    [
        ("document", True, False),  # an iframe's navigation
        ("document", False, True),
        ("document", False, False),
        ("xhr", False, False),
        ("fetch", False, False),
        ("xhr", True, True),
        ("script", True, True),
        ("other", True, True),
        ("Document", True, True),
        ("", True, True),
    ],
)
def test_the_standings_view_is_only_the_top_frame_document_navigation(resource, nav, top):
    """#134: a subframe, a page script or anything but the top frame's own document load
    of the exact view is denied, and alarming."""
    req = RequestInfo("GET", STANDINGS_VIEW, resource, nav)
    verdict = view(req, top_frame=top)
    assert not verdict.allowed and verdict.reason == "action pattern 'opt_out'", verdict
    assert is_alarming(req, R, top_frame=top)


@pytest.mark.parametrize("account", ["h2h", None, "", "bbm", "ROTO", "Roto", " roto", "h2h "])
def test_the_standings_view_is_only_for_the_roto_account(account):
    """#134: like the add page, the view is granted per account, and only to roto, the
    profile where the owner checked it saves no setting: h2h, a session without an
    account, or any other, is denied it."""
    verdict = view(get(STANDINGS_VIEW), account=account)
    assert not verdict.allowed and verdict.reason == "action pattern 'opt_out'", verdict


def test_the_standings_view_is_not_granted_without_the_grants():
    """#134: the hop guard's bare check (no account, no top frame) and a session that
    passes neither deny the view, as they deny the add page."""
    assert not decide(get(STANDINGS_VIEW), R, OWN).allowed
    assert not decide(get(STANDINGS_VIEW), R, OWN, account="roto").allowed
    assert not decide(get(STANDINGS_VIEW), R, OWN, top_frame=True).allowed


def test_rules_without_the_standings_section_do_not_load(tmp_path):
    text = resources.files("lineups_agent.browser").joinpath("guard_rules.toml").read_text()
    start = text.index("\n[standings_get]\n")
    end = text.index("\n[add_drop_post]\n")
    path = tmp_path / "rules.toml"
    path.write_text(text[:start] + text[end:], encoding="utf-8")
    with pytest.raises(KeyError):
        GuardRules.load(path)


@pytest.mark.parametrize(
    "host, accounts, allowed",
    [
        ('"s.yimg.com"', '["roto", "h2h"]', set()),
        ('"basketball.fantasysports.yahoo.com"', "[]", set()),
        ('"basketball.fantasysports.yahoo.com"', '["roto", "h2h"]', {"roto", "h2h"}),
    ],
)
def test_the_standings_view_follows_its_rules_section(tmp_path, host, accounts, allowed):
    """#134: the host and accounts come from ``[standings_get]``: another host there
    denies the view on the fantasy host, and the view goes to the accounts listed alone."""
    text = resources.files("lineups_agent.browser").joinpath("guard_rules.toml").read_text()
    start = text.index("\n[standings_get]\n")
    end = text.index("\n[add_drop_post]\n")
    section = f"\n[standings_get]\nhost = {host}\naccounts = {accounts}\n\n"
    path = tmp_path / "rules.toml"
    path.write_text(text[:start] + section + text[end:], encoding="utf-8")
    rules = GuardRules.load(path)
    for account in ("roto", "h2h"):
        verdict = decide(get(STANDINGS_VIEW), rules, OWN, account=account, top_frame=True)
        assert verdict.allowed is (account in allowed), account


TRENDS = (
    "https://basketball.fantasysports.yahoo.com/nba/buzzindex"
    "?sort=BI_A&sdir=1&pos=ALL&src=combined&bimtab=A&trendtab=O"
)


def test_the_trends_page_is_a_plain_read_and_no_add_or_drop_url_is():
    """#29: Transaction Trends is read as a top-frame GET on the roto account with no rule
    of its own, and no add or drop URL rides along with it."""
    assert urls.trends() == TRENDS
    verdict = decide(get(TRENDS), R, OWN, account="roto", top_frame=True)
    assert verdict.allowed and verdict.reason == "GET read"
    for url in (
        urls.add_player("51006", "6632"),  # not armed: denied
        BASE + "/nba/51006/9/addplayer?apid=6632",
        BASE + "/nba/51006/9/dropplayer?dpid=5765",
        BASE + "/nba/buzzindex?addplayer=1",
        BASE + "/nba/buzzindex?dropplayer=5765",
        BASE + "/nba/51006/addplayer?apid=6632&dpid=5765",
    ):
        assert not decide(get(url), R, OWN, account="roto", top_frame=True).allowed, url
    assert not decide(
        RequestInfo("POST", TRENDS, "document", True, "apid=6632", FORM),
        R,
        OWN,
        account="roto",
        top_frame=True,
        adds_mode="live",
    ).allowed


# --- the add/drop POST: live adds mode, the registered pair, own roto team only ---

ADD_DROP_PATH = "/nba/51006/9/addplayer"
PAIR = AddDrop("51006", "6632", "5765")
ADD_DROP_BODY = "stage=2&crumb=X.y_z&stat1=P&stat2=P&apid=6632&dpid=5765"


def add_drop(
    req,
    pair=PAIR,
    mode="live",
    account="roto",
    top_frame=True,
    own=OWN,
):
    """The guard's verdict as submit_add_drop's POST sees it."""
    return decide(
        req,
        R,
        own,
        account=account,
        top_frame=top_frame,
        adds_mode=mode,
        armed_add_drop=pair,
    )


def test_registered_add_drop_allowed_in_live_mode():
    v = add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY))
    assert v.allowed, v.reason


def test_registered_add_without_a_drop_allowed_without_a_dpid():
    alone = AddDrop("51006", "6632", None)
    v = add_drop(post(ADD_DROP_PATH, "stage=2&crumb=X&stat1=P&stat2=P&apid=6632"), pair=alone)
    assert v.allowed, v.reason
    # A drop the registration doesn't name is refused.
    assert not add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY), pair=alone).allowed


@pytest.mark.parametrize("mode", ["off", "shadow", None, "", "LIVE", "Live", " live"])
def test_add_drop_denied_in_any_mode_but_live(mode):
    v = add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY), mode=mode)
    assert not v.allowed
    assert "adds mode" in v.reason


@pytest.mark.parametrize(
    "body",
    [
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6633&dpid=5765",  # a different add id
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5766",  # a different drop id
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&apid=6633&dpid=5765",  # two adds
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&apid=6632&dpid=5765",  # the add twice
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765&dpid=5766",  # two drops
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765&dpid=5765",  # the drop twice
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632",  # the registered drop left out
        "stage=2&crumb=X&stat1=P&stat2=P&dpid=5765",  # no add
        # a claim, a FAB bid, a waiver or a trade field: every other field is refused
        ADD_DROP_BODY + "&claim=1",
        ADD_DROP_BODY + "&faab=5",
        ADD_DROP_BODY + "&fab_bid=5",
        ADD_DROP_BODY + "&bid=5",
        ADD_DROP_BODY + "&waiver=1",
        ADD_DROP_BODY + "&tpid=1234",
        ADD_DROP_BODY + "&submit_drop_player=Add",
        ADD_DROP_BODY + "&6632=BN",
        # the form's fixed fields: each one present, well-formed, once
        "crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=3&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=1&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=2&crumb=&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=2&crumb=a+b&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=2&crumb=X&stat1=P%26faab%3D5&stat2=P&apid=6632&dpid=5765",  # stat1 smuggle
        "stage=2&crumb=X&stat1=&stat2=P&apid=6632&dpid=5765",
        "stage=2&crumb=X&stat1=P&stat2=P%26claim%3D1&apid=6632&dpid=5765",  # stat2 smuggle
        "stage=2&crumb=X&stat1=P&stat2=&apid=6632&dpid=5765",
        "stage=2&stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=2&crumb=X&stat1=P&stat2=P&apid=06632&dpid=5765",
        "Stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid=5765",
        "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid",
        "",
        None,
    ],
)
def test_add_drop_body_other_than_the_registered_pair_denied(body):
    assert not add_drop(post(ADD_DROP_PATH, body)).allowed


@pytest.mark.parametrize("account", ["h2h", None, "", "ROTO"])
def test_add_drop_denied_for_any_other_account(account):
    assert not add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY), account=account).allowed


@pytest.mark.parametrize(
    ("path", "pair", "own"),
    [
        ("/nba/51006/3/addplayer", PAIR, OWN),  # another team in the league
        (ADD_DROP_PATH, PAIR, frozenset({("51006", "3")})),  # not an own team
        (ADD_DROP_PATH, PAIR, frozenset()),
        ("/nba/51007/9/addplayer", PAIR, OWN | {("51007", "9")}),  # not the registered league
        (ADD_DROP_PATH, AddDrop("51007", "6632", "5765"), OWN),
    ],
)
def test_add_drop_denied_for_another_team_or_league(path, pair, own):
    assert not add_drop(post(path, ADD_DROP_BODY), pair=pair, own=own).allowed


def test_add_drop_denied_without_a_registration_or_for_one_player_both_ways():
    assert not add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY), pair=None).allowed
    assert not decide(post(ADD_DROP_PATH, ADD_DROP_BODY), R, OWN, account="roto").allowed
    same = AddDrop("51006", "6632", "6632")
    body = "stage=2&crumb=X&stat1=P&stat2=P&apid=6632&dpid=6632"
    assert not add_drop(post(ADD_DROP_PATH, body), pair=same).allowed
    zero = AddDrop("51006", "06632", "5765")
    body = "stage=2&crumb=X&stat1=P&stat2=P&apid=06632&dpid=5765"
    assert not add_drop(post(ADD_DROP_PATH, body), pair=zero).allowed


def test_add_drop_denied_outside_the_top_frame_document_navigation():
    assert not add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY), top_frame=False).allowed
    assert not add_drop(post(ADD_DROP_PATH, ADD_DROP_BODY, nav=False)).allowed
    xhr = RequestInfo("POST", BASE + ADD_DROP_PATH, "xhr", True, ADD_DROP_BODY, FORM)
    assert not add_drop(xhr).allowed


@pytest.mark.parametrize(
    "url",
    [
        BASE + ADD_DROP_PATH + "?apid=6632",
        BASE + "/nba/51006/9/%61ddplayer",
        BASE + "/nba/51006/9/addplayer/",
        BASE + "/nba/51006/9/AddPlayer",
        BASE + "/nba/51006/addplayer",  # the page's GET path, as a POST
        BASE + "/nba/51006/9/addplayerwatch",
        BASE + "/nba/51006/9/claimplayer",
        BASE + "/nba/51006/9/dropplayer",
        BASE + "/nba/51006/9/proposetrade",
        BASE + "/nba/051006/9/addplayer",
        "https://s.yimg.com" + ADD_DROP_PATH,
        "http://basketball.fantasysports.yahoo.com" + ADD_DROP_PATH,
    ],
)
def test_add_drop_other_urls_denied_even_when_registered(url):
    req = RequestInfo("POST", url, "document", True, ADD_DROP_BODY, FORM)
    assert not add_drop(req).allowed


@pytest.mark.parametrize("headers", [{}, {"Content-Type": "multipart/form-data"}])
def test_add_drop_denied_unless_url_encoded(headers):
    req = RequestInfo("POST", BASE + ADD_DROP_PATH, "document", True, ADD_DROP_BODY, headers)
    assert not add_drop(req).allowed


def test_add_drop_rule_never_widens_the_lineup_post():
    # The registration and live mode allow nothing on the lineup path but a lineup.
    assert not add_drop(post("/nba/51006/9/editroster", ADD_DROP_BODY)).allowed


def test_denied_add_drop_posts_are_alarming():
    for req, mode in (
        (post(ADD_DROP_PATH, ADD_DROP_BODY), "shadow"),
        (post(ADD_DROP_PATH, ADD_DROP_BODY + "&claim=1"), "live"),
    ):
        assert not add_drop(req, mode=mode).allowed
        assert is_alarming(req, R, top_frame=True)


def test_add_drop_denied_on_a_host_its_rule_does_not_name():
    rules = dataclasses.replace(R, add_drop_host="other.example")
    req = post(ADD_DROP_PATH, ADD_DROP_BODY)
    v = decide(
        req, rules, OWN, account="roto", top_frame=True, adds_mode="live", armed_add_drop=PAIR
    )
    assert not v.allowed and "host" in v.reason


def test_rules_without_the_add_drop_section_do_not_load(tmp_path):
    text = resources.files("lineups_agent.browser").joinpath("guard_rules.toml").read_text()
    start = text.index("[add_drop_post]")
    end = text.index("[lineup_post]")
    path = tmp_path / "rules.toml"
    path.write_text(text[:start] + text[end:], encoding="utf-8")
    with pytest.raises(KeyError):
        GuardRules.load(path)


class _Frame:
    parent_frame = None


class _Request:
    """What the route hook reads from a Playwright request."""

    def __init__(self, url, method="POST", body=ADD_DROP_BODY):
        self.url, self.method, self.post_data = url, method, body
        self.resource_type, self.headers, self.frame = "document", FORM, _Frame()

    def is_navigation_request(self):
        return True


class _Route:
    def __init__(self):
        self.calls = []

    def fallback(self):
        self.calls.append("fallback")

    def abort(self, reason):
        self.calls.append("abort")


def _route(session, request):
    route = _Route()
    session._on_route(route, request)
    return route.calls


def test_a_registration_lets_one_post_out_and_is_not_reused():
    """The session's route hook hands the guard its adds mode and registration, and
    clears the registration once the guard lets one POST out."""
    blocked = []
    session = BrowserSession("roto", OWN, Limits(), lambda *b: blocked.append(b), adds_mode="live")
    session._armed_add_drop = PAIR
    assert _route(session, _Request(BASE + ADD_DROP_PATH)) == ["fallback"]
    assert session._armed_add_drop is None
    assert _route(session, _Request(BASE + ADD_DROP_PATH)) == ["abort"]  # reused: denied
    assert blocked and blocked[0][3] is True  # alarming: a guard: alert


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_the_session_in_any_mode_but_live_never_lets_the_post_out(mode):
    blocked = []
    session = BrowserSession("roto", OWN, Limits(), lambda *b: blocked.append(b), adds_mode=mode)
    session._armed_add_drop = PAIR
    assert _route(session, _Request(BASE + ADD_DROP_PATH)) == ["abort"]
    assert session._armed_add_drop == PAIR  # a denied POST doesn't use it up
    assert blocked[0][3] is True


# --- the bbm profile's guard (#75, h2h-advisor's [bbm] rules, ported) ----------------

BR = BbmRules.load()
BBM_HOST = "https://basketballmonster.com"
WWW_BBM = "https://www.basketballmonster.com"
DAILY = f"{BBM_HOST}/dailyprojections.aspx"
PROJ = f"{BBM_HOST}/Projections.aspx"  # mixed case on purpose, as BBM spells it
UNSETTLED = f"{BBM_HOST}/%" + "25" * 12 + "41"  # percent-decodes past MAX_DECODE_ROUNDS
PLUMBING = [("__VIEWSTATE", "a"), ("__VIEWSTATEGENERATOR", "b"), ("__EVENTVALIDATION", "c")]


def bbm(url, method="GET", body=None, *, nav=True, kind="document", top=True):
    return bbm_decide(RequestInfo(method, url, kind, nav, body), BR, top_frame=top)


def postback(url, *pairs, **kw):
    return bbm(url, "POST", urlencode(pairs), **kw)


@pytest.mark.parametrize(
    "url",
    [
        DAILY,
        PROJ,
        f"{BBM_HOST}/",
        BBM_HOST,
        f"{WWW_BBM}/dailyprojections.aspx",
        f"{BBM_HOST}/css/site.css?d=20260101",
        f"{BBM_HOST}/scripts/app.js",
        f"{BBM_HOST}/WebResource.axd?d=abc&t=1",
        f"{BBM_HOST}/ScriptResource.axd?d=abc&t=1",
        f"{BBM_HOST}/favicon.ico",
        "https://basketballmonster.com./Projections.aspx",
    ],
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_bbm_reads_of_the_projection_pages_and_their_assets_are_allowed(url, method):
    verdict = bbm(url, method)
    assert verdict.allowed, verdict.reason


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/nba/51006/9",  # a Yahoo page
        "https://s.yimg.com/a/x.css",  # Yahoo's static host
        "https://login.yahoo.com/",
        f"{BASE}/nba/51006/9/editroster",
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_the_bbm_profile_never_reaches_yahoo(url, method):
    verdict = bbm(url, method, "date=2026-11-26&crumb=X&6057=Util")
    assert not verdict.allowed
    assert "foreign host" in verdict.reason


@pytest.mark.parametrize(
    "url",
    [DAILY, PROJ, f"{BBM_HOST}/css/site.css", f"{WWW_BBM}/dailyprojections.aspx"],
)
def test_the_yahoo_profiles_never_reach_basketball_monster(url):
    assert not decide(get(url), R, OWN).allowed
    body = urlencode([("__EVENTTARGET", "PlayerFilterControl"), *PLUMBING])
    assert not decide(RequestInfo("POST", url, "document", True, body, FORM), R, OWN).allowed


@pytest.mark.parametrize(
    "path",
    [
        "/playerrankings.aspx",
        "/playerinfo.aspx?i=6728",
        "/api/x/remove.json",
        "/login.aspx",
        "/Login.aspx",
        "/logout.aspx",
        "/account.aspx",
        "/%2561ccount.aspx",  # double-encoded "account"
        "/LeagueSettings.aspx",
        "/subscribe.aspx",
        "/payment",
        "/dailyprojections.aspx/x.js",  # path-info: runs the page, whatever the suffix
        "/WebResource.axd/x.js",
        "/handler.ashx?x=1.js",
        "/svc.asmx/Remove",
    ],
)
def test_bbm_reads_of_any_other_path_are_denied(path):
    assert not bbm(BBM_HOST + path).allowed


@pytest.mark.parametrize(
    "query",
    [
        "__EVENTTARGET=PlayerFilterControl",
        "__eventtarget=x",
        "__VIEWSTATE=a",
        "__CALLBACKID=x",
        "PlayerFilterControl=AllPlayers",
        "pageTitleRowLeague=703",
        "GAMEDATE=2026-11-25",
        "DateNextButton=Next",
        "CSVBUTTON=1",
        "dcsave_DisplayColumnsId=1",
    ],
)
def test_a_bbm_get_carrying_a_postback_in_its_query_is_denied(query):
    assert not bbm(f"{DAILY}?{query}").allowed
    assert not bbm(f"{BBM_HOST}/css/site.css?{query}").allowed


def test_the_approved_filter_postback_with_the_pages_own_fields_is_allowed():
    verdict = postback(
        DAILY,
        ("__EVENTTARGET", "PlayerFilterControl"),
        ("__EVENTARGUMENT", ""),
        ("GAMEDATE", "2026-11-25"),
        ("PlayerFilterControl", "AllPlayers"),
        *PLUMBING,
        ("__VIEWSTATE3", "b"),
        ("__VIEWSTATEFIELDCOUNT", "107"),
        ("G1234", "on"),
        ("dccol_DisplayColumnsId_17", "on"),
        ("cat_2", "on"),
        ("pos_4", "on"),
        ("PuntCategoriesControl_weight_5", "1"),
        ("ctl00$ContentPlaceHolder1$UseActualResultsCheckBox", "on"),
        ("pageTitleRowFavorites_order", ""),
    )
    assert verdict.allowed, verdict.reason


def test_the_approved_league_postback_is_allowed_on_either_page():
    for url in (DAILY, PROJ, f"{WWW_BBM}/DailyProjections.ASPX"):
        verdict = postback(
            url, ("__EVENTTARGET", "pageTitleRowLeague"), ("pageTitleRowLeague", "703"), *PLUMBING
        )
        assert verdict.allowed, (url, verdict.reason)


@pytest.mark.parametrize("button", ["DateNextButton", "DateBackButton", "datenextbutton"])
@pytest.mark.parametrize("target", [None, "", "PlayerFilterControl"])
def test_a_date_button_postback_is_denied(button, target):
    # The session sets GAMEDATE and posts back through the filter: it never sends a date
    # button, so the guard allows none, alone or beside an approved event target.
    event = () if target is None else (("__EVENTTARGET", target),)
    verdict = postback(DAILY, *event, *PLUMBING, (button, "Next"))
    assert not verdict.allowed
    assert f"field '{button.casefold()}' matches a deny pattern" in verdict.reason


def test_without_the_deny_pattern_a_date_button_is_still_no_event(tmp_path):
    # Even if a rules edit dropped the deny pattern and listed a date button as a page
    # field, a button is no event: only an allowlisted __EVENTTARGET is.
    text = bbm_rules_text()
    deny, field = "    '^date(next|back)button$',\n", '    "pageTitleRowSearch-selected",\n'
    assert deny in text and field in text
    text = text.replace(deny, "", 1).replace(field, field + '    "DateNextButton",\n', 1)
    rules = load_bbm(tmp_path, text)
    assert "datenextbutton" in rules.post_fields["/dailyprojections.aspx"]
    body = urlencode([*PLUMBING, ("DateNextButton", "Next")])
    verdict = bbm_decide(RequestInfo("POST", DAILY, "document", True, body), rules, top_frame=True)
    assert not verdict.allowed
    assert verdict.reason == "bbm POST has no allowlisted __EVENTTARGET"


@pytest.mark.parametrize(
    ("pairs", "why"),
    [
        ([("__EVENTTARGET", "PlayerFilterControl"), ("SaveButton", "Save")], "not in post_fields"),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("G12x", "on")], "not in post_fields"),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("G١٢", "on")], "not in post_fields"),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("cat_1\n", "on")], "not in post_fields"),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("CSVBUTTON", "1")], "deny pattern"),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("DarkToggle", "1")], "deny pattern"),
        ([("__EVENTTARGET", "dcsave_DisplayColumnsId")], "deny pattern"),
        ([("__EVENTTARGET", "TeamFilterControl")], "not in post_event_targets"),
        ([("__EVENTTARGET", "playerfiltercontrol")], "not in post_event_targets"),  # exact
        ([("__EVENTTARGET", "PlayerFilterControl"), ("__EVENTARGUMENT", "x")], "__EVENTARGUMENT"),
        (
            [("__EVENTTARGET", "PlayerFilterControl"), ("__eventtarget", "pageTitleRowLeague")],
            "multiple",
        ),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("DateNextButton", "Next")], "deny pattern"),
        ([("DateNextButton", "Next"), ("DateBackButton", "Back")], "deny pattern"),
        ([("__EVENTARGUMENT", "")], "no allowlisted"),
        ([("__EVENTTARGET", ""), ("GAMEDATE", "2026-11-25")], "no allowlisted"),
        ([("__EVENTTARGET", "PlayerFilterControl"), ("GAMEDATE", "x")] * 1, None),
    ],
)
def test_a_postback_outside_the_approved_shape_is_denied(pairs, why):
    verdict = postback(DAILY, *PLUMBING, *pairs)
    if why is None:  # the guard sees names only: the session constrains values
        assert verdict.allowed
        return
    assert not verdict.allowed
    assert why in verdict.reason


def test_a_daily_pages_field_is_no_field_of_the_rest_of_season_page():
    verdict = postback(PROJ, ("__EVENTTARGET", "PlayerFilterControl"), ("GAMEDATE", "2026-11-25"))
    assert not verdict.allowed and "not in post_fields" in verdict.reason


@pytest.mark.parametrize(
    ("url", "kw", "why"),
    [
        (f"{BBM_HOST}/playerrankings.aspx", {}, "not in post_pages"),
        (f"{BBM_HOST}/login.aspx", {}, "deny path"),
        (f"{DAILY}?x=1", {}, "query string"),
        (DAILY, {"nav": False}, "top frame"),
        (DAILY, {"top": False}, "top frame"),
        ("http://basketballmonster.com/dailyprojections.aspx", {}, "https"),
        ("https://basketballmonster.com:8443/dailyprojections.aspx", {}, "port"),
        ("https://u:p@basketballmonster.com/dailyprojections.aspx", {}, "credentials"),
    ],
)
def test_an_approved_postback_body_is_denied_anywhere_else(url, kw, why):
    verdict = postback(url, ("__EVENTTARGET", "PlayerFilterControl"), *PLUMBING, **kw)
    assert not verdict.allowed
    assert why in verdict.reason


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        (f"{BBM_HOST}/%64ailyprojections.aspx", True),  # decodes to the page itself
        (f"{BBM_HOST}/DAILYPROJECTIONS.ASPX", True),  # IIS paths are case-insensitive
        (f"{BBM_HOST}//dailyprojections.aspx", False),
        (f"{BBM_HOST}/./dailyprojections.aspx", False),
        (f"{BBM_HOST}/%2e/dailyprojections.aspx", False),
    ],
)
def test_a_postback_path_is_judged_decoded_and_never_normalised_further(url, allowed):
    verdict = postback(url, ("__EVENTTARGET", "PlayerFilterControl"), *PLUMBING)
    assert verdict.allowed is allowed, verdict.reason
    assert allowed or "not in post_pages" in verdict.reason


@pytest.mark.parametrize(("body", "why"), [(None, "no form body"), ("a=1&&b", "url-encoded")])
def test_a_postback_without_a_form_body_is_denied(body, why):
    verdict = bbm(DAILY, "POST", body)
    assert not verdict.allowed and why in verdict.reason


@pytest.mark.parametrize("method", ["PUT", "DELETE", "OPTIONS", "PATCH", ""])
def test_other_methods_to_basketball_monster_are_denied(method):
    body = urlencode([("__EVENTTARGET", "PlayerFilterControl"), *PLUMBING])  # approved as a POST
    verdict = bbm(DAILY, method, body)
    assert not verdict.allowed and "not allowed" in verdict.reason


@pytest.mark.parametrize("kind", ["image", "media", "font"])
def test_blocked_resource_types_are_denied(kind):
    assert not bbm(f"{BBM_HOST}/images/logo.png", kind=kind).allowed


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("about:blank", None),
        ("about:srcdoc", "about: URL other"),
        ("ftp://basketballmonster.com/", "not http(s)"),
        ("https:///x", "no host"),
        ("https://[::1/", "malformed"),
        (UNSETTLED, "stable form"),
    ],
)
def test_bbm_odd_urls_are_denied(url, why):
    verdict = bbm(url)
    assert verdict.allowed is (why is None)
    assert why is None or why in verdict.reason


def test_a_bbm_guard_bug_denies():
    verdict = bbm_decide(RequestInfo(None, DAILY, "document", True), BR)  # type: ignore[arg-type]
    assert not verdict.allowed and "guard error" in verdict.reason


@pytest.mark.parametrize(
    ("req", "top", "alarming"),
    [
        (RequestInfo("POST", DAILY, "document", True, "a=1"), True, True),
        (RequestInfo("GET", f"{BBM_HOST}/account.aspx", "document", True), False, True),
        (RequestInfo("GET", UNSETTLED, "script", False), False, True),
        (RequestInfo("GET", f"{BBM_HOST}/login.aspx", "document", True), True, False),
        (RequestInfo("GET", f"{BBM_HOST}/images/x.png", "image", False), False, False),
        (RequestInfo("GET", f"{BASE}/nba/51006/9", "document", True), True, True),
        (RequestInfo("GET", f"{BASE}/nba/51006/9", "document", True), False, False),
        (RequestInfo("GET", "https://ads.example/x.js", "script", False), False, False),
        (RequestInfo("GET", "https://[::1/", "document", True), True, True),
    ],
)
def test_a_denied_bbm_request_is_alarming_only_when_the_agent_tried_it(req, top, alarming):
    assert bbm_is_alarming(req, BR, top_frame=top) is alarming


@pytest.mark.parametrize(
    ("url", "login"),
    [
        (f"{BBM_HOST}/login.aspx?ReturnUrl=%2f", True),
        (f"{WWW_BBM}/Login.aspx", True),
        (DAILY, False),
        ("https://login.yahoo.com/", False),
        (f"{BASE}/login", False),  # a login page, but not Basketball Monster's
        ("https://[::1/", False),
        (UNSETTLED, False),
    ],
)
def test_a_bbm_login_url_is_a_basketball_monster_login_page(url, login):
    assert bbm_is_login_url(url, BR) is login


def bbm_rules_text() -> str:
    return resources.files("lineups_agent.browser").joinpath("bbm_guard_rules.toml").read_text()


def load_bbm(tmp_path, text: str) -> BbmRules:
    path = tmp_path / "rules.toml"
    path.write_text(text)
    return BbmRules.load(path)


def test_a_get_naming_an_event_target_is_denied_even_when_it_is_no_settable_field(tmp_path):
    """Today both targets are settable fields too: rules that let one target be set no more
    still deny it in a GET query, as an event target."""
    text = bbm_rules_text().replace(
        'post_settable_fields = ["GAMEDATE", "PlayerFilterControl", "pageTitleRowLeague"]',
        'post_settable_fields = ["GAMEDATE", "PlayerFilterControl"]',
    )
    rules = load_bbm(tmp_path, text)
    assert "pagetitlerowleague" not in rules.post_settable_fields
    req = RequestInfo("GET", f"{DAILY}?pageTitleRowLeague=1", "document", True)
    verdict = bbm_decide(req, rules, top_frame=True)
    assert not verdict.allowed and "form or event field" in verdict.reason


def test_the_packaged_bbm_rules_load_from_a_path_too(tmp_path):
    assert load_bbm(tmp_path, bbm_rules_text()) == BR
    assert BR.post_event_targets == {"PlayerFilterControl", "pageTitleRowLeague"}
    assert BR.post_settable_fields == {"gamedate", "playerfiltercontrol", "pagetitlerowleague"}
    assert BR.hosts == {"basketballmonster.com", "www.basketballmonster.com"}


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        ('bbm = ["basketballmonster.com", "www.basketballmonster.com"]', "bbm = []", "hosts"),
        (
            'post_pages = ["/dailyprojections.aspx", "/projections.aspx"]',
            'post_pages = ["/dailyprojections.aspx", "/projections.aspx", "/x.aspx"]',
            "no post_fields",
        ),  # fmt: skip
        (
            'get_pages = ["/", "/dailyprojections.aspx", "/projections.aspx"]',
            'get_pages = ["/", "/dailyprojections.aspx"]',
            "not in get_pages",
        ),  # fmt: skip
        (
            'post_pages = ["/dailyprojections.aspx", "/projections.aspx"]',
            'post_pages = ["/dailyprojections.aspx"]',
            "not in post_pages",
        ),  # fmt: skip
        (
            'post_event_targets = ["PlayerFilterControl", "pageTitleRowLeague"]',
            'post_event_targets = ["PlayerFilterControl", "SaveAll"]',
            "not an exact post_fields name",
        ),  # fmt: skip
        (
            'post_settable_fields = ["GAMEDATE",',
            'post_settable_fields = ["Other", "GAMEDATE",',
            "not an exact post_fields name",
        ),  # fmt: skip
        ("'^darktoggle$',", "'^darktoggle$', '^gamedate$',", "matches a deny pattern"),
        ("'^darktoggle$',", "'^dark(toggle$',", "invalid regex"),
    ],
)
def test_contradicting_bbm_rules_fail_to_load(tmp_path, old, new, why):
    text = bbm_rules_text()
    assert old in text
    with pytest.raises(ValueError, match=re.escape(why)):
        load_bbm(tmp_path, text.replace(old, new, 1))


def test_bbm_rules_missing_a_section_fail_to_load(tmp_path):
    with pytest.raises(KeyError):
        load_bbm(tmp_path, bbm_rules_text().replace("[resources]", "[other]"))


STANDINGS_READ = "https://basketball.fantasysports.yahoo.com/nba/51006/standings"


@pytest.mark.parametrize("account", ["roto", "h2h", None])
@pytest.mark.parametrize(
    "query",
    ["opt_out=1", "opt_in=1", "OPT_OUT=1", "opt%5Fout=1", "opt%255Fin=1", "x=1&opt_out=1"],
)
@pytest.mark.parametrize(
    "resource, nav, top",
    [("document", True, True), ("document", True, False), ("xhr", False, False)],
)
def test_the_standings_opt_out_and_opt_in_links_are_denied(account, query, resource, nav, top):
    """#151: an ``opt_out`` or ``opt_in`` link on the standings page is denied (and
    alarming) as the top frame's navigation, a subframe's or a page script's request, in
    any case or encoding, for any account, and with an add page armed on it. #134 lets out
    one shape, ``?opt_out=1`` exactly, as the top frame's document load of the roto account
    (the classic view, which the owner checked saves no setting): skipped here, and
    pinned with every shape around it in the #134 tests above."""
    if (query, resource, nav, top) == ("opt_out=1", "document", True, True) and account == "roto":
        verdict = decide(get(f"{STANDINGS_READ}?{query}"), R, OWN, account=account, top_frame=True)
        assert verdict.allowed and verdict.reason == "standings view read"
        return
    url = f"{STANDINGS_READ}?{query}"
    req = RequestInfo("GET", url, resource, nav)
    verdict = decide(req, R, OWN, account=account, top_frame=top)
    assert not verdict.allowed and verdict.reason.startswith("action pattern 'opt_"), verdict
    assert not decide(req, R, OWN, account=account, top_frame=top, armed_add_page=url).allowed
    assert not decide(RequestInfo("HEAD", url, resource, nav), R, OWN, account=account).allowed
    assert is_alarming(req, R, top_frame=top)


@pytest.mark.parametrize("account", ["roto", "h2h", None])
def test_the_plain_standings_read_stays_allowed_beside_the_opt_out_rule(account):
    """#151: denying ``opt_out``/``opt_in`` leaves the plain standings read, and every page
    the URL builders make, a GET the guard lets out."""
    for url in (
        STANDINGS_READ,
        urls.home(),
        urls.settings("51006"),
        urls.team("51006", "9"),
        urls.free_agents("51006"),
        urls.trends(),
    ):
        verdict = decide(get(url), R, OWN, account=account, top_frame=True)
        assert verdict.allowed and verdict.reason == "GET read", url
