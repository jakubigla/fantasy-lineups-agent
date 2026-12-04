"""The ``bbm`` profile's request guard: Basketball Monster, read-only but for two
projection postbacks (h2h-advisor's ``[bbm]`` guard, ported; #75).

``decide`` is a pure function that says whether one request of the ``bbm`` profile's
session may leave the machine. Only Basketball Monster's own hosts are ever allowed, over
https: never a Yahoo host (the Yahoo profiles' guard, ``guard.py``, never allows
Basketball Monster either). A GET or HEAD may fetch the two projection pages, the home
page and page assets. The one state-changing request is the ASP.NET postback of a
projection page, as the top frame's own navigation, with an approved ``__EVENTTARGET``
(the row filter, the league) or one date button, and only fields the rules list for that
page. The guard sees field names only: which may be set to a chosen value
(``post_settable_fields``) is the session's check, before any postback. Every rule denies
when in doubt.

Denied whatever the rules file says: path-info after an ASP.NET page or handler
(``/x.aspx/y.js`` runs ``x.aspx``, so a static suffix would not make it an asset),
``.ashx`` and ``.asmx`` handlers (they can act on a GET), a GET whose query names a
WebForms field (``__EVENTTARGET``, ``__VIEWSTATE``, ``__CALLBACKID``: WebForms runs a
postback from the query string too), a POST with a query string, a non-empty
``__EVENTARGUMENT``, several ``__EVENTTARGET`` values, and both an event target and a
submit button.
"""

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qs, urlsplit

from lineups_agent.browser.guard import (
    DEFAULT_PORTS,
    READ_METHODS,
    RequestInfo,
    Verdict,
    decode_fully,
    normalize_host,
)

__all__ = ["BbmRules", "decide", "is_alarming", "is_login_url"]

# WebForms plumbing fields that carry no event of their own (casefolded).
ALWAYS_ALLOWED_FIELDS = frozenset(
    {
        "__eventtarget",
        "__eventargument",
        "__viewstate",
        "__viewstategenerator",
        "__eventvalidation",
        "__lastfocus",
        "__scrollpositionx",
        "__scrollpositiony",
        "__viewstateencrypted",
    }
)
# Every query key starting with this (casefolded) is denied on a GET: WebForms plumbing
# (__EVENTTARGET, __VIEWSTATE*, __CALLBACKID, __ASYNCPOST, ...) can turn a GET into a
# postback or callback, and the session never sends any of it on a GET.
QUERY_DENIED_PREFIX = "__"
# Path fragments denied whatever the rules file says: path-info after an ASP.NET page or
# handler, and generic / web-service handlers, which can act on a GET.
DENIED_PATH_PARTS = (".aspx/", ".axd/", ".ashx", ".asmx")
LOGIN_PATH = "/login"


@dataclass(frozen=True)
class BbmRules:
    hosts: frozenset[str]
    deny_path_patterns: tuple[str, ...]
    get_pages: frozenset[str]  # lowercased exact paths a GET/HEAD may fetch
    get_static_suffixes: tuple[str, ...]  # lowercased; page assets a GET may fetch
    post_pages: frozenset[str]
    post_event_targets: frozenset[str]
    post_submit_buttons: frozenset[str]  # casefolded field names
    post_fields: Mapping[str, frozenset[str]]  # lowercased path -> casefolded names
    # lowercased path -> patterns for numbered field families (fullmatch, casefolded names)
    post_field_patterns: Mapping[str, tuple[re.Pattern[str], ...]]
    # Fields the session may set to a chosen value (casefolded). Every other field is
    # posted exactly as the browser rendered it; the guard only sees names, so the session
    # enforces this list before any postback.
    post_settable_fields: frozenset[str]
    # A field name or __EVENTTARGET value fullmatching one of these is always denied.
    deny_field_patterns: tuple[re.Pattern[str], ...]
    blocked_resources: frozenset[str]

    @classmethod
    def load(cls, path: Path | None = None) -> "BbmRules":
        """Load rules from ``path`` or the packaged ``bbm_guard_rules.toml``. Every key is
        required, and allowlists that contradict each other fail here, not at run time."""
        if path is None:
            text = (
                resources.files("lineups_agent.browser")
                .joinpath("bbm_guard_rules.toml")
                .read_text(encoding="utf-8")
            )
        else:
            text = path.read_text(encoding="utf-8")
        return cls.from_dict(tomllib.loads(text))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BbmRules":
        bbm = data["bbm"]
        rules = cls(
            hosts=_lower_set(data["hosts"]["bbm"]),
            deny_path_patterns=tuple(p.lower() for p in bbm["deny_path_patterns"]),
            get_pages=_lower_set(bbm["get_pages"]),
            get_static_suffixes=tuple(x.lower() for x in bbm["get_static_suffixes"]),
            post_pages=_lower_set(bbm["post_pages"]),
            post_event_targets=frozenset(bbm["post_event_targets"]),
            post_submit_buttons=_fold_set(bbm["post_submit_buttons"]),
            post_fields=MappingProxyType(
                {path.lower(): _fold_set(names) for path, names in bbm["post_fields"].items()}
            ),
            post_field_patterns=MappingProxyType(
                {
                    path.lower(): tuple(_compile(p) for p in patterns)
                    for path, patterns in bbm["post_field_patterns"].items()
                }
            ),
            post_settable_fields=_fold_set(bbm["post_settable_fields"]),
            deny_field_patterns=tuple(_compile(p) for p in bbm["deny_field_patterns"]),
            blocked_resources=_lower_set(data["resources"]["block"]),
        )
        if not rules.hosts:
            raise ValueError("bbm hosts must not be empty")
        _check_consistency(rules)
        return rules


def _lower_set(values: list[str]) -> frozenset[str]:
    return frozenset(v.lower() for v in values)


def _fold_set(values: list[str]) -> frozenset[str]:
    return frozenset(v.casefold() for v in values)


def _compile(pattern: str) -> re.Pattern[str]:
    """A field-name pattern that can't be dodged. DOTALL: ``.*`` also spans a newline
    smuggled into a name. ASCII: ``\\d`` accepts no other script's digits. IGNORECASE: a
    pattern written with a capital letter still matches a casefolded name."""
    try:
        return re.compile(pattern, re.ASCII | re.DOTALL | re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid regex {pattern!r} in bbm rules: {exc}") from exc


def _matches_any(patterns: tuple[re.Pattern[str], ...], name: str) -> bool:
    return any(p.fullmatch(name) for p in patterns)


def _check_consistency(rules: BbmRules) -> None:
    """Refuse rules whose allowlists contradict each other."""
    pages = rules.post_pages
    for path in pages:
        if path not in rules.post_fields:
            raise ValueError(f"bbm post_pages entry {path!r} has no post_fields entry")
        if path not in rules.get_pages:
            raise ValueError(f"bbm post_pages entry {path!r} is not in get_pages")
    for table, keys in (
        ("post_fields", rules.post_fields),
        ("post_field_patterns", rules.post_field_patterns),
    ):
        for path in keys:
            if path not in pages:
                raise ValueError(f"bbm {table} key {path!r} is not in post_pages")
    exact = frozenset().union(*rules.post_fields.values())
    targets = frozenset(t.casefold() for t in rules.post_event_targets)
    for table, names in (
        ("post_submit_buttons", rules.post_submit_buttons),
        ("post_event_targets", targets),
        ("post_settable_fields", rules.post_settable_fields),
    ):
        for name in sorted(names - exact):
            raise ValueError(f"bbm {table} entry {name!r} is not an exact post_fields name")
    allowlisted = exact | rules.post_submit_buttons | rules.post_settable_fields | targets
    for name in sorted(allowlisted):
        if _matches_any(rules.deny_field_patterns, name):
            raise ValueError(f"bbm allowlisted name {name!r} matches a deny pattern")


def _deny(reason: str) -> Verdict:
    return Verdict(False, reason)


def _allow(reason: str) -> Verdict:
    return Verdict(True, reason)


def is_login_url(url: str, rules: BbmRules) -> bool:
    """A Basketball Monster login page: where a logged-out session is sent."""
    try:
        parts = urlsplit(url)
        host = normalize_host(parts.hostname)
    except ValueError:
        return False
    path = decode_fully(parts.path)
    return host in rules.hosts and path is not None and LOGIN_PATH in path.lower()


def decide(req: RequestInfo, rules: BbmRules, *, top_frame: bool = False) -> Verdict:
    """``top_frame``: the request is the page's own top-level navigation; a postback is
    allowed only as that."""
    try:
        return _decide(req, rules, top_frame)
    except Exception as exc:  # noqa: BLE001 - fail closed: a guard bug must never allow
        return _deny(f"guard error ({type(exc).__name__})")


def is_alarming(req: RequestInfo, rules: BbmRules, *, top_frame: bool) -> bool:
    """For a denied request: did the agent itself try something forbidden? True for any
    non-GET/HEAD to Basketball Monster, any request there on a denied path (or whose URL
    hides its path behind unstable encoding), and a top-frame navigation off Basketball
    Monster (a Yahoo page, say). Everything else (foreign scripts, ads) is routine. Never
    raises."""
    try:
        method = req.method.strip().upper()
        parts = urlsplit(req.url)
        host = normalize_host(parts.hostname)
    except Exception:  # noqa: BLE001 - an unparsable URL is suspicious only up top
        return bool(req.is_navigation and top_frame)
    if host in rules.hosts:
        path = decode_fully(parts.path)
        if path is None or method not in READ_METHODS:
            return True
        lowered = path.lower()
        if any(p in lowered for p in (*rules.deny_path_patterns, *DENIED_PATH_PARTS)):
            return not is_login_url(req.url, rules)  # a login redirect is a logout, not ours
        return False
    return bool(req.is_navigation and top_frame)


def _decide(req: RequestInfo, rules: BbmRules, top_frame: bool) -> Verdict:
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
    if host not in rules.hosts:
        return _deny(f"foreign host {host} (the bbm profile reaches Basketball Monster only)")
    if scheme != "https":
        return _deny("Basketball Monster requests must use https")
    if req.resource_type.lower() in rules.blocked_resources:
        return _deny(f"blocked resource type {req.resource_type.lower()}")

    # Match against the percent-decoded form so %2fLogin cannot slip through.
    decoded_path = decode_fully(parts.path)
    decoded_query = decode_fully(parts.query)
    if decoded_path is None or decoded_query is None:
        return _deny("URL percent-encoding does not decode to a stable form")
    path, query = decoded_path.lower(), decoded_query.lower()

    matched = [p for p in rules.deny_path_patterns if p in path]
    if matched:
        return _deny(f"bbm deny path pattern '{matched[0]}'")
    handler = [p for p in DENIED_PATH_PARTS if p in path]
    if handler:
        return _deny(f"bbm path-info or handler '{handler[0]}' in path")

    if method in READ_METHODS:
        return _decide_read(path, query, rules)
    if method != "POST":
        return _deny(f"bbm method {method or '<empty>'} not allowed")
    if path not in rules.post_pages:
        return _deny(f"bbm POST to {path} not in post_pages")
    if parts.query:
        # The form action carries no query; one here is an attempt to smuggle fields.
        return _deny("bbm POST URL has a query string")
    if not (req.is_navigation and top_frame):
        return _deny("bbm POST is not the top frame's own navigation")
    return _decide_post_body(req.post_data, path, rules)


def _decide_read(path: str, query: str, rules: BbmRules) -> Verdict:
    """GET/HEAD: allowlisted pages and assets only, and never a GET-borne postback."""
    page = path or "/"
    if page not in rules.get_pages and not page.endswith(rules.get_static_suffixes):
        return _deny(f"bbm GET {page} not in get_pages or a static asset")
    for key in parse_qs(query, keep_blank_values=True):
        if _is_denied_query_key(key.casefold(), rules):
            return _deny(f"bbm GET query field '{key}' is a form or event field")
    return _allow("bbm GET read")


def _is_denied_query_key(key: str, rules: BbmRules) -> bool:
    return (
        key.startswith(QUERY_DENIED_PREFIX)
        or _matches_any(rules.deny_field_patterns, key)
        or key in rules.post_submit_buttons
        or key in {t.casefold() for t in rules.post_event_targets}
        or key in rules.post_settable_fields
    )


def _decide_post_body(post_data: str | None, path: str, rules: BbmRules) -> Verdict:
    page_fields = rules.post_fields[path]  # _check_consistency: every post page has one
    if not post_data:
        return _deny("bbm POST has no form body")
    try:
        raw = parse_qs(post_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return _deny("bbm POST body is not a url-encoded form")

    # ASP.NET reads Request.Form case-insensitively, so fold names before any check.
    fields: dict[str, list[str]] = {}
    for name, values in raw.items():
        fields.setdefault(name.casefold(), []).extend(values)

    # Deny patterns are checked first and override every allow below.
    deny = rules.deny_field_patterns
    for name in fields:
        if _matches_any(deny, name):
            return _deny(f"bbm POST field '{name}' matches a deny pattern")
    for target in fields.get("__eventtarget", []):
        if _matches_any(deny, target.casefold()):
            return _deny(f"bbm POST __EVENTTARGET '{target}' matches a deny pattern")

    # The session always posts an empty __EVENTARGUMENT; anything else is unreviewed.
    if any(fields.get("__eventargument", [])):
        return _deny("bbm POST has a non-empty __EVENTARGUMENT")

    patterns = rules.post_field_patterns.get(path, ())
    for name in fields:
        if (
            name not in ALWAYS_ALLOWED_FIELDS
            and name not in page_fields
            and not _matches_any(patterns, name)
        ):
            return _deny(f"bbm POST field '{name}' not in post_fields for {path}")

    # One entry per posted value, so the same button twice counts as two.
    buttons = [n for n, values in fields.items() if n in rules.post_submit_buttons for _ in values]
    targets = fields.get("__eventtarget", [])
    if len(targets) > 1:
        return _deny("bbm POST has multiple __EVENTTARGET values")
    if targets and targets[0]:
        if targets[0] not in rules.post_event_targets:
            return _deny(f"bbm POST __EVENTTARGET '{targets[0]}' not in post_event_targets")
        if buttons:
            return _deny("bbm POST has both __EVENTTARGET and a submit button field")
        return _allow(f"bbm POST allowlisted __EVENTTARGET {targets[0]}")
    if len(buttons) == 1:
        return _allow(f"bbm POST allowlisted submit button {buttons[0]}")
    return _deny("bbm POST has no allowlisted __EVENTTARGET or single submit button")
