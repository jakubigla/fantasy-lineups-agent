"""Last checks: before a lineup is posted to Yahoo, and on an add Claude chose."""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from urllib.parse import unquote, urlsplit, urlunsplit

from lineups_agent.browser.guard import SLOT_VALUES
from lineups_agent.config import AddsConfig
from lineups_agent.engine.adds import Candidate, droppable_rows, has_open_spot
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.il_swaps import editable_ids, find_swaps, illegal_resolved
from lineups_agent.models import (
    IL_SLOTS,
    AddAnswer,
    FreeAgent,
    LeagueInfo,
    Lineup,
    Move,
    Source,
    TeamPage,
    WebRead,
)

__all__ = [
    "NO_SECOND_SOURCE",
    "NO_SOURCE",
    "NO_WINDOW_SOURCE",
    "POST_HOSTS",
    "add_blocked",
    "add_sources",
    "check_sources",
    "diff",
    "form_fields",
    "normalize_url",
    "second_source",
    "validate",
    "validate_add",
]

NO_SOURCE = "no source backs it"
NO_WINDOW_SOURCE = "no source of the absence it is judged over (the report or the post) backs it"
NO_SECOND_SOURCE = (
    "only a post says he is out, and no page the call fetched backs the absence it is judged over"
)
# Where posts live (each with its subdomains): a page there is a post, never the second source
# a window only a post raised needs (#148). X, its mirrors and its link shortener, Bluesky,
# Reddit and its shortener, Threads, Instagram and Facebook (#166).
POST_HOSTS = frozenset(
    {
        "x.com",
        "twitter.com",
        "nitter.net",
        "xcancel.com",
        "fxtwitter.com",
        "vxtwitter.com",
        "fixupx.com",
        "t.co",
        "bsky.app",
        "reddit.com",
        "redd.it",
        "threads.net",
        "threads.com",
        "instagram.com",
        "facebook.com",
    }
)
# A link in a post's text, with its scheme or without: "https://t.co/x", "espn.com/nba/a",
# less what ends the sentence around it.
_TRAILING = ".,;:!?)]}\"'*_\u201d\u2019\u2026"
_URL = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/[^\s<>\"']*)?", re.IGNORECASE
)
# What no host holds once decoded (a backslash, whitespace and controls: ``_unsure``).
_NOT_IN_HOST = frozenset("%/?#@:[]")


def validate(page: TeamPage, lineup: Lineup) -> list[str]:
    """Problems with saving ``lineup`` over ``page``; empty means it may be posted.

    IL / IL+ change only through the page's own swaps (``find_swaps``), each
    applied in full (the out player into the slot, the player leaving it to an
    ordinary slot he can play) or not at all. An illegal roster passes only when
    the swaps fix it and every one is applied.
    """
    problems: list[str] = []
    swaps = find_swaps(page)
    into = {s.out_id: s.slot for s in swaps}
    leaving = {s.il_id for s in swaps}
    if page.form is None:
        problems.append("page has no lineup form")
    applied = [
        lineup.get(s.out_id) == s.slot and lineup.get(s.il_id) not in IL_SLOTS for s in swaps
    ]
    if page.roster_illegal and not (illegal_resolved(page) and all(applied)):
        problems.append("roster is illegal on Yahoo")
    known = {r.yahoo_id for r in page.rows}
    problems.extend(f"player {y} is not on the page" for y in lineup if y not in known)
    for r in page.rows:
        new = lineup.get(r.yahoo_id)
        if new is None:
            problems.append(f"player {r.yahoo_id} missing from lineup")
            continue
        if new == r.slot:
            continue
        if r.locked:
            problems.append(f"player {r.yahoo_id} is locked")
        elif r.slot in IL_SLOTS and r.yahoo_id not in leaving:
            problems.append(f"player {r.yahoo_id} is in {r.slot} and must not move")
        elif new in IL_SLOTS:
            if into.get(r.yahoo_id) != new:
                problems.append(f"player {r.yahoo_id} must not move into {new}")
        elif new not in SLOT_VALUES:
            problems.append(f"player {r.yahoo_id}: slot {new} is not allowed")
        elif new not in r.allowed_slots:
            problems.append(f"player {r.yahoo_id} cannot play {new}")
    for s, done in zip(swaps, applied, strict=True):
        untouched = lineup.get(s.il_id) == s.slot and lineup.get(s.out_id) != s.slot
        if not (done or untouched):
            problems.append(f"IL swap {s.out_id}/{s.il_id} only partly applied")
    counts = Counter(s for y, s in lineup.items() if y in known)
    for slot, n in counts.items():
        cap = page.slot_counts.get(slot, 0)
        if n > cap:
            problems.append(f"slot {slot} has {n} players, limit {cap}")
    return problems


def form_fields(page: TeamPage, lineup: Lineup) -> list[tuple[str, str]]:
    """Hidden fields in order, then (id, slot) per editable row: not locked, and
    not in IL unless ``lineup`` moves him out in one of the page's swaps."""
    fields = list(page.form.hidden) if page.form else []
    slot = {r.yahoo_id: r.slot for r in page.rows}
    fields.extend(
        (pid, lineup[pid])
        for pid in editable_ids(page)
        if slot[pid] not in IL_SLOTS or lineup[pid] != slot[pid]
    )
    return fields


def diff(page: TeamPage, lineup: Lineup) -> list[Move]:
    return [
        Move(r.yahoo_id, r.name, r.slot, lineup[r.yahoo_id])
        for r in page.rows
        if r.yahoo_id in lineup and lineup[r.yahoo_id] != r.slot
    ]


def add_blocked(
    league: LeagueInfo,
    page: TeamPage,
    *,
    adds_today: int,
    adds_tonight: int,
    caps: AddsConfig,
) -> list[str]:
    """Why no add can happen in ``league`` now, whoever is chosen; empty means one may.
    Shadow mode may decide (it writes nothing); off may not.

    ``page`` is the team page just read; ``adds_today`` the adds made in this league this
    fantasy day, ``adds_tonight`` those made in every league tonight.
    """
    problems: list[str] = []
    if caps.mode == "off":
        problems.append("adds are off")
    if league.account != "roto" or league.scoring != "roto":
        problems.append(f"league {league.league_id} is not a roto league in the roto account")
    if page.league_id != league.league_id:
        problems.append(f"team page is for league {page.league_id}, not {league.league_id}")
    if adds_today >= caps.adds_per_league_day:
        problems.append(f"{adds_today} adds in this league today, cap {caps.adds_per_league_day}")
    if caps.adds_per_night is not None and adds_tonight >= caps.adds_per_night:
        problems.append(f"{adds_tonight} adds tonight, cap {caps.adds_per_night}")
    return problems


def normalize_url(url: str) -> str | None:
    """``url`` as citations are compared: https for http, the host in lower case, no
    trailing slash and no fragment. None for anything but an http or https URL with a host."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return urlunsplit(("https", parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


def _normalized(urls: Iterable[object]) -> frozenset[str]:
    return frozenset(n for u in urls if isinstance(u, str) and (n := normalize_url(u)))


def _refs(packet: Mapping, key: str, field: str) -> list[object]:
    items = packet.get(key)
    return (
        [i.get(field) for i in items if isinstance(i, Mapping)] if isinstance(items, list) else []
    )


def check_sources(
    sources: Sequence[Source], packet: Mapping, web: Sequence[WebRead]
) -> tuple[Source, ...]:
    """``sources``, each marked verified or not, whatever it was marked before.

    A ``post`` must cite the URL of a post in ``packet`` (the packet Claude was sent); a
    ``web`` source a URL the call itself fetched or a search in it returned (``web``, its
    tool log), both compared by ``normalize_url``; a ``projection`` the ``ref`` of a
    projection in ``packet``, an ``absence`` the ``ref`` of a window in it. An unverified
    source is kept, to be shown as unverified.
    """
    posts = _normalized(_refs(packet, "posts", "url"))
    seen = _normalized(w.url for w in web)
    refs = {
        kind: {r for r in _refs(packet, key, "ref") if isinstance(r, str)}
        for kind, key in (("projection", "projections"), ("absence", "windows"))
    }
    urls = {"post": posts, "web": seen}

    def verified(s: Source) -> bool:
        if s.kind in refs:
            return s.ref in refs[s.kind]
        url = normalize_url(s.ref)
        return url is not None and url in urls.get(s.kind, frozenset())

    return tuple(replace(s, verified=verified(s)) for s in sources)


def _bare(url: str) -> str | None:
    """``url`` as one page however it is linked: https, the host alone (no user, port,
    trailing dot or leading www.) folded as a browser reads it (``_fold``), the path
    unquoted, no trailing slash, query or fragment. Read as ``normalize_url`` reads it, or
    as a link without its scheme when that can't, whatever its query holds. None when its
    host can't be folded."""
    normal = normalize_url(url) or normalize_url(f"https://{url}")
    if normal is None:
        return None
    parts = urlsplit(normal)
    host = _fold((parts.hostname or "").rstrip("."))
    if host is None:
        return None
    host = host.rstrip(".")  # a dot IDNA reads as one: x.com\u3002
    while host.startswith("www."):  # every one: \uff57\uff57\uff57. folds to one more
        host = host.removeprefix("www.")
    return urlunsplit(("https", host, unquote(parts.path).rstrip("/"), "", ""))


def _fold(host: str) -> str | None:
    """``host`` as a browser reads it: percent-decoded, NFKC, lower case, then IDNA, so
    ``%78.com``, ``\uff58.com`` and ``t\u3002co`` are ``x.com`` and ``t.co``. None when,
    so far folded, it holds what no host holds (``_NOT_IN_HOST`` or what ``_unsure``
    refuses), or IDNA can't read it (bytes that are no UTF-8 among them)."""
    folded = unicodedata.normalize("NFKC", unquote(host)).lower()
    if _unsure(folded) or any(c in _NOT_IN_HOST for c in folded):
        return None
    try:
        return folded.encode("idna").decode("ascii")
    except UnicodeError:
        return None


def _unsure(url: str) -> bool:
    """Whether a browser and ``urlsplit`` may read ``url`` as different pages: it holds a
    backslash (a browser's path, ``urlsplit``'s host end), whitespace or a control
    character (``urlsplit`` strips some and drops others), anywhere."""
    return any(c == "\\" or c.isspace() or unicodedata.category(c) == "Cc" for c in url)


def _on_post_host(bare: str) -> bool:
    host = urlsplit(bare).hostname or ""
    return any(host == h or host.endswith(f".{h}") for h in POST_HOSTS)


def _post_urls(packet: Mapping, texts: Iterable[str]) -> set[str]:
    """The packet's posts' URLs and every URL in the packet's posts' and windows' sources'
    text or in ``texts``: what a post links to, bare."""
    said = [
        *_refs(packet, "posts", "untrusted_text"),
        *(
            s.get("untrusted_text")
            for s in _refs(packet, "windows", "source")
            if isinstance(s, Mapping)
        ),
        *texts,
    ]
    found = [m for t in said if isinstance(t, str) for m in _URL.findall(t)]
    links = [*found, *(m.rstrip(_TRAILING) for m in found)]  # its last ")" may be its own
    urls = (*_refs(packet, "posts", "url"), *links)
    return {b for u in urls if isinstance(u, str) and (b := _bare(u))}


def second_source(sources: Sequence[Source], packet: Mapping, texts: Iterable[str] = ()) -> bool:
    """Whether a verified ``web`` source among ``sources`` is a page of its own: not a post
    in ``packet``, not on a post host (``POST_HOSTS``), and no link any post or window source
    (or ``texts``, the windows' sources in full) holds, with its scheme or without. Compared
    bare (``_bare``): scheme, host case, user, port, a trailing dot, www., percent-encoding,
    a trailing slash, the query and the fragment aside. A URL ``_unsure`` holds is none
    (#166): whitespace, a control character or a backslash leaves its host unsure."""
    posted = _post_urls(packet, texts)
    return any(
        not _unsure(s.ref)
        and (b := _bare(s.ref)) is not None
        and not _on_post_host(b)
        and b not in posted
        for s in sources
        if s.kind == "web" and s.verified
    )


def _played(candidate: Candidate | None) -> set[str]:
    """The windows (event keys) ``candidate`` has a game in."""
    spans = candidate.windows if candidate is not None else ()
    return {w.window.event for w in spans if w.games}


def add_sources(
    sources: Sequence[Source],
    packet: Mapping,
    web: Sequence[WebRead],
    candidate: Candidate | None,
) -> tuple[Source, ...]:
    """``check_sources`` for an add of ``candidate``: an ``absence`` source is verified only
    when it cites a window he has a game in. Another absence's source backs nothing of his."""
    played = _played(candidate)
    return tuple(
        s if s.kind != "absence" or s.ref in played else replace(s, verified=False)
        for s in check_sources(sources, packet, web)
    )


def validate_add(
    answer: AddAnswer,
    league: LeagueInfo,
    page: TeamPage,
    *,
    candidates: Sequence[Candidate],
    free_agents: Sequence[FreeAgent],
    droppable: Sequence[Droppable],
    adds_today: int,
    adds_tonight: int,
    caps: AddsConfig,
    packet: Mapping | None,
) -> list[str]:
    """Problems with Claude's add; empty means it may go on to the write.

    The add must be one of this pass's ``candidates`` and still a free agent (``FA``, not
    out) on ``free_agents``, the list just read. The drop must be on the roster in ``page``
    (the team page just read), on ``droppable`` (the league's list), not locked and not in
    IL (dropping him would leave the added player no spot); with no drop the roster needs
    an open spot. Any such player will do: the packet lists the weakest first and the
    prompt prefers him, but which one goes is Claude's choice (ADR 0002, #132).
    ``add_blocked`` must hold nothing.

    An add whose candidate gains in an absence's window (``Candidate.windows``, #148) is judged
    over it: he must have a game in one of them, and, with a packet, a verified ``absence``
    source must cite one he has a game in (``NO_WINDOW_SOURCE``), on top of every other check.
    An ``absence`` source backs no other add: for ``NO_SOURCE`` it counts only so
    (``add_sources``). It stands alone only for a window the NBA's injury report lists him
    ``Out`` or ``Doubtful`` for (``Window.listed``); one only a post raised also needs a
    verified ``web`` source, a page the call fetched or a search in it returned, that says he
    is out (``NO_SECOND_SOURCE``; the owner's rule on #148). A post is no such page: not one
    in the packet, nor one on a post host, nor a link a post or a window's source holds
    (``second_source``).

    ``packet`` is the packet Claude was sent: at least one of the answer's sources must
    check out against it and the call's tool log (``check_sources``), else ``NO_SOURCE``.
    Our own data (the minutes history, Yahoo's box scores and ranks) is no source. None
    only for the owner's own pair (``lineups adds-once``), which Claude did not choose, and
    for a replay of an answer kept before Claude cited sources (``adds-replay``, no write).
    """
    problems = add_blocked(
        league, page, adds_today=adds_today, adds_tonight=adds_tonight, caps=caps
    )
    if answer.league_id != league.league_id:
        problems.append(f"answer is for league {answer.league_id}, not {league.league_id}")
    add = answer.add_id
    if add is None:
        return [*problems, "no player to add"]
    if add not in {c.agent.yahoo_id for c in candidates}:
        problems.append(f"add {add} is not one of this pass's candidates")
    listed = next((a for a in free_agents if a.yahoo_id == add), None)
    if listed is None or listed.availability != "FA":
        shown = "not listed" if listed is None else f"availability {listed.availability}"
        problems.append(f"add {add} is not a free agent on the page just read ({shown})")
    elif listed.status in OUT_STATUSES:
        problems.append(f"add {add} is out ({listed.status})")
    if any(r.yahoo_id == add for r in page.rows):
        problems.append(f"add {add} is already on the roster")
    chosen = next((c for c in candidates if c.agent.yahoo_id == add), None)
    spans = chosen.windows if chosen is not None else ()
    played = _played(chosen)
    cited = add_sources(answer.sources, packet, answer.web, chosen) if packet is not None else ()
    backing = [s for s in cited if s.verified]
    absences = {s.ref for s in backing if s.kind == "absence"}
    if packet is not None and not backing:
        problems.append(NO_SOURCE)
    if spans and not played:
        outs = ", ".join(f"{w.window.out}'s" for w in spans)
        problems.append(f"add {add} has no game in the window of {outs} absence")
    elif played and packet is not None and not absences:
        problems.append(NO_WINDOW_SOURCE)
    elif played and packet is not None:
        # Only a post says he is out: a page of its own the call fetched must say so too.
        on_report = any(w.window.listed for w in spans if w.window.event in absences)
        texts = [w.window.source.text for w in spans]
        if not on_report and not second_source(backing, packet, texts):
            problems.append(NO_SECOND_SOURCE)

    drop = answer.drop_id
    if drop is None:
        if not has_open_spot(page):
            problems.append("no drop, and the roster has no open spot")
        return problems
    row = next((r for r in page.rows if r.yahoo_id == drop), None)
    if row is None:
        problems.append(f"drop {drop} is not on the roster")
    elif drop not in {r.yahoo_id for r in droppable_rows(page, droppable)}:
        problems.append(f"drop {drop} ({row.name}) is not on the droppable list")
    elif row.locked:
        problems.append(f"drop {drop} ({row.name}) is locked")
    elif row.slot in IL_SLOTS:
        problems.append(f"drop {drop} ({row.name}) is in {row.slot}, which frees no roster spot")
    return problems
