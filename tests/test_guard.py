from importlib import resources

import pytest

from lineups_agent.browser.guard import GuardRules, RequestInfo, decide, is_alarming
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
    for resource, nav in (("xhr", False), ("fetch", False), ("xhr", True), ("script", True)):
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


@pytest.mark.parametrize(
    "path",
    [
        "/nba/51006/9/dropplayer",
        "/nba/51006/dropplayer?dpid=5765",
        "/nba/51006/9/editwaiverclaim",
        "/nba/51006/claimplayer?apid=6632",
        "/nba/51006/players?waiver=1",
        "/nba/51006/9/proposetrade",
        "/nba/51006/9/pendingtransactions",
        "/nba/51006/9/canceltransaction",
        "/nba/51006/9/editroster",
        "/nba/51006/startactiveplayers",
        "/nba/51006/9?crumb=abc",
    ],
)
def test_action_pages_stay_denied_for_the_roto_account(path):
    assert not add_page(get(BASE + path), armed=BASE + path).allowed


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
