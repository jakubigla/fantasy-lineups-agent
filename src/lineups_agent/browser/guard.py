"""Request guard.

``decide`` is a pure function that says whether one browser request may leave
the machine. Two state-changing requests are ever allowed: the lineup save POST
for the user's own teams (``[lineup_post]``), and the roto add/drop POST
(``[add_drop_post]``, ADR 0002) while adds mode is ``live``, for exactly the one
add and drop the session registered, once. The one read allowed past the action
patterns is the add/drop confirmation page (``[add_page_get]``): only the exact
URL the session armed for one load, as that top-frame load. The one other is a
league's classic standings view (``[standings_get]``, #134), only the byte-exact
``/nba/{league}/standings?opt_out=1`` as a top-frame load. Every rule denies
when in doubt: a request is allowed only when a rule affirmatively allows it.
"""

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import SplitResult, parse_qsl, unquote, urlsplit

READ_METHODS = frozenset({"GET", "HEAD"})
DEFAULT_PORTS = {"http": 80, "https": 443}
MAX_DECODE_ROUNDS = 10
# IL and IL+ are deliberately absent. A lineup save may name them only as a balanced
# swap (an out player in for each player leaving that slot): see il_swap_problem.
SLOT_VALUES = frozenset({"PG", "SG", "G", "SF", "PF", "F", "C", "Util", "BN"})
SWAP_SLOT_VALUES = frozenset({"IL", "IL+"})
NO_IL_PLAYERS: Mapping[str, str] = MappingProxyType({})
# Yahoo's lineup form carries one hidden "0_<slot>=<slot>" per empty active slot.
EMPTY_SLOT_PLACEHOLDERS = frozenset(f"0_{s}" for s in SLOT_VALUES - {"BN"})
LINEUP_POST_PATH = re.compile(r"/nba/([0-9]+)/([0-9]+)/editroster", re.ASCII)
ADD_DROP_POST_PATH = re.compile(r"/nba/([0-9]+)/([0-9]+)/addplayer", re.ASCII)
# A Yahoo player id as the add/drop form carries it: digits, no leading zero.
PLAYER_ID = re.compile(r"[1-9][0-9]*", re.ASCII)
LIVE = "live"
ADD_PAGE_PATH = re.compile(r"/nba/([0-9]+)/addplayer", re.ASCII)
ADD_PAGE_QUERY = re.compile(r"apid=[1-9][0-9]*", re.ASCII)
STANDINGS_VIEW_PATH = re.compile(r"/nba/[0-9]+/standings", re.ASCII)
STANDINGS_VIEW_QUERY = "opt_out=1"
DATE_FORMAT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
DIGITS = re.compile(r"[0-9]+", re.ASCII)


@dataclass(frozen=True)
class RequestInfo:
    method: str
    url: str
    resource_type: str
    is_navigation: bool
    post_data: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str


@dataclass(frozen=True)
class HostRules:
    yahoo: frozenset[str]
    # Login pages: never fetched, only recognised (a redirect there means NeedsLogin).
    login: frozenset[str]


@dataclass(frozen=True)
class GuardRules:
    hosts: HostRules
    action_patterns: tuple[str, ...]
    post_host: str
    post_fields: Mapping[str, re.Pattern[str]]
    add_page_host: str
    add_page_accounts: frozenset[str]
    standings_host: str
    standings_accounts: frozenset[str]
    add_drop_host: str
    add_drop_accounts: frozenset[str]
    add_drop_fields: Mapping[str, re.Pattern[str]]

    @classmethod
    def load(cls, path: Path | None = None) -> "GuardRules":
        """Load rules from ``path`` or the packaged ``guard_rules.toml``.

        Every key is required: a rules file with a missing section raises
        rather than silently falling back to something more permissive.
        """
        if path is None:
            text = (
                resources.files("lineups_agent.browser")
                .joinpath("guard_rules.toml")
                .read_text(encoding="utf-8")
            )
        else:
            text = path.read_text(encoding="utf-8")
        return cls.from_dict(tomllib.loads(text))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GuardRules":
        hosts, yahoo, post = data["hosts"], data["yahoo"], data["lineup_post"]
        add_page, add_drop = data["add_page_get"], data["add_drop_post"]
        standings = data["standings_get"]
        patterns = tuple(p.lower() for p in yahoo["action_patterns"])
        if not patterns:
            raise ValueError("yahoo action_patterns must not be empty")
        return cls(
            hosts=HostRules(yahoo=_lower_set(hosts["yahoo"]), login=_lower_set(hosts["login"])),
            action_patterns=patterns,
            post_host=post["host"].lower(),
            post_fields={name: re.compile(rx, re.ASCII) for name, rx in post["fields"].items()},
            add_page_host=add_page["host"].lower(),
            add_page_accounts=frozenset(add_page["accounts"]),
            standings_host=standings["host"].lower(),
            standings_accounts=frozenset(standings["accounts"]),
            add_drop_host=add_drop["host"].lower(),
            add_drop_accounts=frozenset(add_drop["accounts"]),
            add_drop_fields={
                name: re.compile(rx, re.ASCII) for name, rx in add_drop["fields"].items()
            },
        )


def _lower_set(values: list[str]) -> frozenset[str]:
    return frozenset(v.lower() for v in values)


def normalize_host(host: str | None) -> str:
    """Lowercase ``host`` and drop one trailing dot (``example.com.`` is ``example.com``)."""
    return (host or "").lower().removesuffix(".")


def decode_fully(text: str) -> str | None:
    """Percent-decode until stable so %2564 cannot hide a pattern; None if it never settles."""
    for _ in range(MAX_DECODE_ROUNDS):
        decoded = unquote(text)
        if decoded == text:
            return text
        text = decoded
    return None


def _deny(reason: str) -> Verdict:
    return Verdict(False, reason)


def _allow(reason: str) -> Verdict:
    return Verdict(True, reason)


@dataclass(frozen=True)
class AddDrop:
    """The one add/drop the session registered for its next POST (ADR 0002):
    the league, the player to add, and the player to drop (None: no drop)."""

    league: str
    add_id: str
    drop_id: str | None


def decide(
    req: RequestInfo,
    rules: GuardRules,
    own_teams: frozenset[tuple[str, str]],
    il_players: Mapping[str, str] = NO_IL_PLAYERS,
    *,
    account: str | None = None,
    top_frame: bool = False,
    armed_add_page: str | None = None,
    adds_mode: str | None = None,
    armed_add_drop: AddDrop | None = None,
) -> Verdict:
    """``account`` is the session's Yahoo account (``h2h`` / ``roto``), ``top_frame``
    whether the request is the page's own top-level navigation, and
    ``armed_add_page`` the one add/drop page URL the session is loading right now.
    Without all three the add/drop page is never allowed. ``adds_mode`` is the
    session's adds mode and ``armed_add_drop`` the add/drop it registered: the
    add/drop POST is allowed only with ``adds_mode == "live"``, that registration,
    the account and the top frame."""
    grant = _Grant(account, top_frame, armed_add_page, adds_mode, armed_add_drop)
    try:
        return _decide(req, rules, own_teams, il_players, grant)
    except Exception as exc:  # noqa: BLE001 - fail closed: a guard bug must never allow
        return _deny(f"guard error ({type(exc).__name__})")


# Yahoo's own page scripts POST here (news "Stream"/"Headlines" widgets) on every page.
# Still blocked; only counted as routine instead of alerted.
PAGE_WIDGET_POST_PATHS = frozenset({"/sports_ms/_rcv/remote"})


def _page_widget_post(req: RequestInfo, method: str, raw_path: str, path: str) -> bool:
    return (
        method == "POST"
        and not req.is_navigation
        and raw_path == path
        and path in PAGE_WIDGET_POST_PATHS
    )


def is_alarming(req: RequestInfo, rules: GuardRules, *, top_frame: bool) -> bool:
    """For a denied request: did the agent itself try something forbidden?

    True for any non-GET/HEAD to the lineup host (except a page-script POST to a
    known Yahoo widget endpoint), any request there matching an
    action pattern (or whose URL hides its form behind unstable encoding), and a
    top-frame navigation off Yahoo Fantasy that is not a Yahoo login page.
    Everything else (foreign scripts, ads, Yahoo telemetry) is routine. Never raises.
    """
    try:
        method = req.method.strip().upper()
        parts = urlsplit(req.url)
        host = normalize_host(parts.hostname)
    except Exception:  # noqa: BLE001 - an unparsable URL is suspicious only up top
        return bool(req.is_navigation and top_frame)
    if host == rules.post_host:
        path, query = decode_fully(parts.path), decode_fully(parts.query)
        if path is None or query is None:
            return True
        target = path.lower() + ("?" + query.lower() if query else "")
        if any(pattern in target for pattern in rules.action_patterns):
            return True
        if method not in READ_METHODS and not _page_widget_post(req, method, parts.path, path):
            return True
    return bool(
        req.is_navigation
        and top_frame
        and host not in rules.hosts.yahoo
        and host not in rules.hosts.login
    )


def _decide(
    req: RequestInfo,
    rules: GuardRules,
    own_teams: frozenset[tuple[str, str]],
    il_players: Mapping[str, str],
    grant: "_Grant",
) -> Verdict:
    method = req.method.strip().upper()
    try:
        parts = urlsplit(req.url)
        scheme = parts.scheme.lower()
        host = normalize_host(parts.hostname)
        port = parts.port
    except ValueError:
        return _deny("malformed URL")

    if scheme == "about":
        if req.url == "about:blank" and req.is_navigation and method == "GET":
            return _allow("about:blank navigation")
        return _deny("about: URL other than an about:blank navigation")
    if scheme not in DEFAULT_PORTS:
        return _deny(f"scheme '{scheme}' is not http(s)")
    if not host:
        return _deny("URL has no host")
    if parts.username is not None or parts.password is not None:
        return _deny("URL contains credentials")
    if port is not None and port != DEFAULT_PORTS[scheme]:
        return _deny(f"non-default port {port}")

    if host in rules.hosts.login:
        return _deny("login page")
    if host not in rules.hosts.yahoo:
        return _deny(f"foreign host {host}")
    if scheme != "https":
        return _deny("Yahoo requests must use https")

    decoded_path = decode_fully(parts.path)
    decoded_query = decode_fully(parts.query)
    if decoded_path is None or decoded_query is None:
        return _deny("URL percent-encoding does not decode to a stable form")

    if method in READ_METHODS:
        if _is_add_page(req, method, parts, host, rules, own_teams, grant):
            return _allow("armed add/drop page read for an own team")
        if _is_standings_view(req, method, parts, rules, grant):
            return _allow("standings view read")
        target = decoded_path.lower()
        if decoded_query:
            target += "?" + decoded_query.lower()
        for pattern in rules.action_patterns:
            if pattern in target:
                return _deny(f"action pattern '{pattern}'")
        return _allow(f"{method} read")
    if method != "POST":
        return _deny(f"method {method or '<empty>'} not allowed")
    return _decide_post(req, parts, decoded_path, host, rules, own_teams, il_players, grant)


@dataclass(frozen=True)
class _Grant:
    """What the session hands the guard beyond the request: its account, the frame,
    the add page it armed, its adds mode and the add/drop it registered."""

    account: str | None
    top_frame: bool
    armed_url: str | None
    adds_mode: str | None = None
    add_drop: AddDrop | None = None


def _is_add_page(
    req: RequestInfo,
    method: str,
    parts: SplitResult,
    host: str,
    rules: GuardRules,
    own_teams: frozenset[tuple[str, str]],
    grant: _Grant,
) -> bool:
    """The URL the session armed, and it is exactly ``GET
    /nba/{league}/addplayer?apid={id}``: the top-frame document navigation, raw
    ASCII with no encoding, no other parameter and no fragment, on an allowed
    account, in a league where that account has its own team."""
    if grant.armed_url is None or req.url != grant.armed_url:
        return False
    if not (grant.top_frame and req.is_navigation and req.resource_type == "document"):
        return False
    if method != "GET" or grant.account not in rules.add_page_accounts:
        return False
    if host != rules.add_page_host or parts.fragment:
        return False
    path = ADD_PAGE_PATH.fullmatch(parts.path)
    if path is None or ADD_PAGE_QUERY.fullmatch(parts.query) is None:
        return False
    return any(league == path.group(1) for league, _ in own_teams)


def _is_standings_view(
    req: RequestInfo, method: str, parts: SplitResult, rules: GuardRules, grant: _Grant
) -> bool:
    """A league's classic standings view (#134): the URL is byte for byte
    ``https://{host}/nba/{league}/standings?opt_out=1`` (no encoding, no other
    parameter, no fragment, no port, the host as written), a GET as the top-frame
    document navigation of an allowed account. Live Standings needs a script the
    guard denies; this view, the owner checked, saves no setting. Every other
    ``opt_out`` or ``opt_in`` stays an action pattern."""
    if method != "GET" or grant.account not in rules.standings_accounts:
        return False
    if not (grant.top_frame and req.is_navigation and req.resource_type == "document"):
        return False
    if STANDINGS_VIEW_PATH.fullmatch(parts.path) is None:
        return False
    return req.url == f"https://{rules.standings_host}{parts.path}?{STANDINGS_VIEW_QUERY}"


def _decide_post(
    req: RequestInfo,
    parts: SplitResult,
    decoded_path: str,
    host: str,
    rules: GuardRules,
    own_teams: frozenset[tuple[str, str]],
    il_players: Mapping[str, str],
    grant: _Grant,
) -> Verdict:
    if host != rules.post_host:
        return _deny("POST to a static-asset host")
    if not req.is_navigation:
        return _deny("POST is not a navigation")
    if parts.query:
        return _deny("POST URL has a query string")
    # Own-team paths are plain ASCII; any encoding in a POST path is suspicious.
    if parts.path != decoded_path:
        return _deny("POST path is percent-encoded")
    add_drop = ADD_DROP_POST_PATH.fullmatch(decoded_path)
    if add_drop is not None:
        team = (add_drop.group(1), add_drop.group(2))
        return _check_add_drop(req, host, rules, own_teams, team, grant)
    match = LINEUP_POST_PATH.fullmatch(decoded_path)
    if match is None:
        return _deny("POST path is not a lineup save")
    if (match.group(1), match.group(2)) not in own_teams:
        return _deny("POST for a team that is not ours")
    if not _is_form(req):
        return _deny("lineup POST is not application/x-www-form-urlencoded")
    return _check_lineup_body(req.post_data, rules, il_players)


def _is_form(req: RequestInfo) -> bool:
    content_type = next((v for k, v in req.headers.items() if k.lower() == "content-type"), "")
    return content_type.split(";")[0].strip().lower() == FORM_CONTENT_TYPE


def _check_add_drop(
    req: RequestInfo,
    host: str,
    rules: GuardRules,
    own_teams: frozenset[tuple[str, str]],
    team: tuple[str, str],
    grant: _Grant,
) -> Verdict:
    """``[add_drop_post]``: adds mode ``live``, an allowed account, the top-frame
    document navigation, an own team in the registered league, and a body of
    exactly the registered add and drop plus the form's fixed fields."""
    if grant.adds_mode != LIVE:
        return _deny(f"add/drop POST while adds mode is {grant.adds_mode or 'unset'}, not live")
    if grant.account not in rules.add_drop_accounts:
        return _deny(f"add/drop POST from account {grant.account or 'unset'}")
    if host != rules.add_drop_host:
        return _deny("add/drop POST to another host")
    if not (grant.top_frame and req.resource_type == "document"):
        return _deny("add/drop POST is not the top-frame document navigation")
    expected = grant.add_drop
    if expected is None:
        return _deny("add/drop POST without a registered add/drop")
    if expected.drop_id == expected.add_id:
        return _deny("add/drop POST registered to add and drop the same player")
    if team not in own_teams:
        return _deny("add/drop POST for a team that is not ours")
    if team[0] != expected.league:
        return _deny(f"add/drop POST for league {team[0]}, registered {expected.league}")
    if not _is_form(req):
        return _deny("add/drop POST is not application/x-www-form-urlencoded")
    return _check_add_drop_body(req.post_data, rules, expected)


def _check_add_drop_body(post_data: str | None, rules: GuardRules, expected: AddDrop) -> Verdict:
    if not post_data:
        return _deny("add/drop POST has no body")
    try:
        pairs = parse_qsl(post_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return _deny("add/drop POST body is not a url-encoded form")
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        return _deny("add/drop POST has duplicate field names (one add, at most one drop)")
    fields = dict(pairs)
    ids = {"apid": expected.add_id}
    if expected.drop_id is not None:
        ids["dpid"] = expected.drop_id
    wanted = set(rules.add_drop_fields) | set(ids)
    if set(fields) != wanted:
        odd = sorted(set(fields) ^ wanted)
        return _deny(f"add/drop POST fields differ from the form's: {odd}")
    for name, value in ids.items():
        if not PLAYER_ID.fullmatch(value) or fields[name] != value:
            return _deny(f"add/drop POST {name} is not the registered player")
    for name, pattern in rules.add_drop_fields.items():
        if not pattern.fullmatch(fields[name]):
            return _deny(f"add/drop POST field '{name}' has a malformed value")
    return _allow("registered add/drop for own roto team")


def _check_lineup_body(
    post_data: str | None, rules: GuardRules, il_players: Mapping[str, str]
) -> Verdict:
    if not post_data:
        return _deny("lineup POST has no body")
    try:
        pairs = parse_qsl(post_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return _deny("lineup POST body is not a url-encoded form")

    # Empty-slot placeholders: exact name, value equal to the slot; may repeat
    # (two empty Util slots). They name no player, so they can't move anyone.
    placeholders = [(n, v) for n, v in pairs if n in EMPTY_SLOT_PLACEHOLDERS]
    for name, value in placeholders:
        if value != name[2:]:
            return _deny(f"empty-slot field '{name}' has value '{value}'")
    pairs = [(n, v) for n, v in pairs if n not in EMPTY_SLOT_PLACEHOLDERS]

    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        return _deny("lineup POST has duplicate field names")

    fields = dict(pairs)
    for name, value in fields.items():
        if DIGITS.fullmatch(name):
            if name.startswith("0"):
                return _deny(f"player id with leading zero ({name})")
            if value not in SLOT_VALUES | SWAP_SLOT_VALUES:
                return _deny(f"lineup POST slot '{value}' not allowed for player {name}")
        elif name not in rules.post_fields:
            return _deny(f"lineup POST field '{name}' not allowed")
        elif not rules.post_fields[name].fullmatch(value):
            return _deny(f"lineup POST field '{name}' has a malformed value")

    problem = il_swap_problem(
        ((n, v) for n, v in fields.items() if DIGITS.fullmatch(n)), il_players
    )
    if problem is not None:
        return _deny(problem)

    date = fields.get("date")
    if date is None or not DATE_FORMAT.fullmatch(date):
        return _deny("lineup POST date missing or not YYYY-MM-DD")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return _deny("lineup POST date is not a real date")
    return _allow("lineup save for own team")


def il_swap_problem(pairs: Iterable[tuple[str, str]], il_players: Mapping[str, str]) -> str | None:
    """Why (player id, slot) ``pairs`` are not balanced IL swaps, or None.

    ``il_players`` maps each player in IL / IL+ on the page about to be saved to
    that slot. An IL player named in the save must leave IL for an ordinary slot;
    an IL or IL+ value may name only a player not in IL; and for each of IL and
    IL+, as many players move in as leave. The count in each IL slot never changes.
    Balance and slot type only: who may go to IL (status, lock, Yahoo's options)
    is engine/validate.py's check, done before every save.
    """
    moving_in = dict.fromkeys(SWAP_SLOT_VALUES, 0)
    leaving = dict.fromkeys(SWAP_SLOT_VALUES, 0)
    for pid, value in pairs:
        if pid in il_players:
            slot = il_players[pid]
            if slot not in SWAP_SLOT_VALUES:
                return f"IL player {pid} has unknown IL slot '{slot}'"
            if value not in SLOT_VALUES:
                return f"IL player {pid} must leave IL, not go to '{value}'"
            leaving[slot] += 1
        elif value in SWAP_SLOT_VALUES:
            moving_in[value] += 1
    for slot in sorted(SWAP_SLOT_VALUES):
        if moving_in[slot] != leaving[slot]:
            return f"IL swap unbalanced for {slot}: {moving_in[slot]} in, {leaving[slot]} out"
    return None
