"""The cockpit's HTML: view models in, one page out. Three pages under one top bar (the name,
Tonight and Who gains, the agent's status as pills, the alerts that need the owner):

- ``home``: Tonight. What needs the owner, four numbers, every league as one table row
  (``?show=`` filters it), and the night's sources in a line.
- ``league``: one league in tabs (``?tab=``): tonight's decisions as cards, the history a line
  a save, the droppable list; a side panel with the adds cap, the last lineup pass, the
  droppable list in short and any failing source.
- ``gains``: who gains when a regular is out: the night's absences, then one NBA team
  (``?team=``) or a search (``?q=``), a regular a row, each folded in ``<details>``.

Every decision reads as the action the agent took, tagged "Dry run" when it only skipped the
Yahoo step (shadow). Every value from the model goes through ``_e`` (``html.escape``). One
inline stylesheet, system fonts only, nothing from the network. Tabs, filters and search are
links and GET forms, folding is ``<details>``; a few lines of progressive JavaScript reload
the page every minute while nothing is being typed or opened, none of it needed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from html import escape
from urllib.parse import quote

from lineups_agent.dashboard.model import (
    SHOWS,
    AddCard,
    BbmView,
    Card,
    Cockpit,
    EventView,
    GainsView,
    Header,
    Judged,
    LeagueView,
    LineupCard,
    MoveView,
    OutCard,
    Outcome,
    PostView,
    ReasonGroup,
    RegularView,
    RowView,
    Side,
    SourceHealthView,
    SourceView,
    TeamGains,
    pick_show,
)
from lineups_agent.engine.hints import Hint
from lineups_agent.models import Backup, Beneficiaries, Gain
from lineups_agent.signals import health

ARROWS = {"sit": "↓", "start": "↑", "shift": "↔", "il": "⇄"}
MOVE_WORDS = {"sit": "benched", "start": "started", "shift": "moved", "il": "IL swap"}
OUTCOME_TAGS: dict[Outcome, tuple[str, str]] = {
    "dry_run": ("Dry run", "t-dry"),
    "on_yahoo": ("On Yahoo", "t-saved"),
    "rejected": ("Yahoo rejected", "t-bad"),
    "unconfirmed": ("Unconfirmed", "t-live"),
    "not_sent": ("Not sent", "t-live"),
}
PARTLY = ("Partly on Yahoo", "t-saved")  # a lineup card saved as the part Yahoo kept
OUT_STATUSES = frozenset({"O", "INJ", "OUT", "SUSP", "NA"})
SHOW_WORDS = {"all": "All", "roto": "Roto", "h2h": "Head to head", "judge": "To judge"}
TAB_WORDS = {"tonight": "Tonight", "history": "History", "droppable": "Droppable"}
LOGO = (
    '<svg class="logo" width="20" height="20" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9">'
    '</circle><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"></path></svg>'
)
CHEVRON = (
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2" aria-hidden="true"><path d="M9 6l6 6-6 6"></path></svg>'
)


def _e(value: object) -> str:
    return escape("" if value is None else str(value))


def card_id(key: str) -> str:
    """A card's anchor, so a verdict's redirect lands back on it."""
    return "c-" + hashlib.sha256(key.encode()).hexdigest()[:12]


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def _long_day(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B}"


def _when(at: datetime, now: datetime) -> str:
    return f"{at:%H:%M}" if at.date() == now.date() else f"{_day(at.date())}, {at:%H:%M}"


def _ago(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds}s ago"
    if seconds < 5400:
        return f"{round(seconds / 60)} min ago"
    return f"{round(seconds / 3600)} h ago"


def _w(pct: int) -> str:
    """A bar's width class, in steps of 5 (the CSP allows no inline style)."""
    return f"w-{5 * round(pct / 5)}"


def _s(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _passes(n: int) -> str:
    return f"{n} watch pass{'' if n == 1 else 'es'}"


def league_href(account: str, league: str) -> str:
    return f"/league/{account}/{league}"


# -- the top bar ---------------------------------------------------------------------------


def _lamp(state: str) -> str:
    return {"ok": "on", "running": "on", "busy": "busy"}.get(state, "off")


def _mode(h: Header) -> str:
    """The mode pill: one word when lineups and adds share it."""
    if h.mode == h.adds_mode:
        words = f"{h.mode.capitalize()} · lineups & adds"
    else:
        words = f"{h.mode.capitalize()} lineups · adds {h.adds_mode}"
    return (
        f'<li class="pill mode mode-{_e(h.mode)}"><span class="lamp on" aria-hidden="true">'
        f"</span>{_e(words)}</li>"
    )


def _pills(cp: Cockpit) -> str:
    h = cp.header
    if h.error is not None:
        return f'<li class="pill bad">Status could not be read: {_e(h.error)}</li>'
    daemon = "Daemon" if h.daemon == "running" else f"Daemon {h.daemon}"
    if h.daemon_detail:
        daemon += f": {h.daemon_detail}"
    beat = (
        f' <span class="dim">{_e(_ago(h.heartbeat_age_s))}</span>'
        if h.heartbeat_age_s is not None
        else ""
    )
    tone = "" if h.daemon in ("running", "busy") else " bad"
    pages = " · ".join(str(n) for _, n in h.pages)
    each = ", ".join(f"{a} {n}" for a, n in h.pages)
    failing = sum(1 for v in cp.source_health if v.health.failing)
    down = (
        f'<li class="pill bad"><span class="lamp off" aria-hidden="true"></span>'
        f"{_e(_s(failing, 'source'))} failing</li>"
        if failing
        else ""
    )
    return (
        _mode(h)
        + f'<li class="pill{tone}"><span class="lamp {_lamp(h.daemon)}" aria-hidden="true">'
        f"</span>{_e(daemon)}{beat}</li>"
        f'<li class="pill" title="Claude calls today, of the daily cap">Claude'
        f' <span class="dim">{h.claude_used} / {h.claude_cap}</span></li>'
        f'<li class="pill" title="{_e(f"Yahoo pages today: {each}, of {h.page_cap}")}">Yahoo'
        f' <span class="dim">{_e(pages)} / {h.page_cap}</span></li>' + down
    )


def _alerts(h: Header, now: datetime) -> str:
    if not h.must_act:
        return ""
    items = "".join(
        f"<li><strong>{_e(a.title)}</strong> {_e(a.body)}"
        f' <span class="dim">{_e(_when(a.at, now))}</span></li>'
        for a in h.must_act
    )
    return f'<div class="alerts"><ul class="must-act" role="alert">{items}</ul></div>'


def _topbar(cp: Cockpit, here: str) -> str:
    nav = "".join(
        f'<a href="{href}"{' aria-current="page"' if key == here else ""}>{word}</a>'
        for key, href, word in (("tonight", "/", "Tonight"), ("gains", "/gains", "Who gains"))
    )
    return f"""<header class="bar"><div class="bar-in">
<div class="bar-l"><a class="brand" href="/">{LOGO}Lineups cockpit</a>
<nav class="nav" aria-label="Main">{nav}</nav></div>
<ul class="pills" aria-label="Agent status">{_pills(cp)}</ul>
</div>{_alerts(cp.header, cp.now)}</header>"""


# -- cards ---------------------------------------------------------------------------------


def _verdict_line(v: Judged | None, now: datetime) -> str:
    if v is None:
        return '<p class="verdict"><span class="dim">Not judged yet</span></p>'
    word = "You agreed" if v.verdict == "agree" else "You'd do it differently"
    note = f'<span class="vnote">{_e(v.note)}</span>' if v.note else ""
    return (
        f'<p class="verdict v-{_e(v.verdict)}"><strong>{word}</strong>'
        f'<span class="dim">{_e(_when(v.at, now))}</span>{note}</p>'
    )


def _judge(card: Card, back: str, now: datetime) -> str:
    """The judge bar: Agree, I'd do it differently and a note, posted as a form, then what
    the owner said."""
    v = card.verdict
    pressed = {"agree": "", "disagree": ""}
    if v is not None:
        pressed[v.verdict] = ' aria-pressed="true"'
    return f"""<div class="judge-bar"><form class="judge" method="post" action="/verdict">
<input type="hidden" name="key" value="{_e(card.key)}">
<input type="hidden" name="back" value="{_e(back)}">
<button class="b-agree" name="verdict" value="agree"{pressed["agree"]}>Agree</button>
<button class="b-disagree" name="verdict" value="disagree"{pressed["disagree"]}>I'd do it differently</button>
<label class="note-in"><span class="sr">Note</span><input name="note" maxlength="500" placeholder="Note, optional" value="{_e(v.note if v else "")}"></label>
</form>{_verdict_line(v, now)}</div>"""


def _slot(slot: str) -> str:
    return f'<span class="slot s-{_e(slot.replace("+", "p"))}">{_e(slot)}</span>'


def _move(m: MoveView) -> str:
    why = f'<span class="why">{_e(m.reason)}</span>' if m.reason else ""
    return (
        f'<li class="move m-{m.direction}"><span class="arrow" aria-hidden="true">'
        f"{ARROWS[m.direction]}</span>"
        f'<span class="who">{_e(m.name)}<span class="sr"> {MOVE_WORDS[m.direction]}</span></span>'
        f'<span class="slots">{_slot(m.from_slot)}<span class="to" aria-label="to">→</span>'
        f"{_slot(m.to_slot)}</span>{why}</li>"
    )


def _pairs(first: MoveView, then: MoveView) -> bool:
    """``then`` takes the slot ``first`` leaves: a sit and its start, or an IL swap."""
    kinds = (first.direction, then.direction)
    return kinds in (("sit", "start"), ("il", "il")) and then.to_slot == first.from_slot


def _moves(moves: Sequence[MoveView]) -> str:
    """The moves, a line each: each player who sits grouped with the one who takes his
    slot, and each IL swap's two players together."""
    groups: list[list[MoveView]] = []
    for m in moves:
        prev = groups[-1] if groups else None
        if prev is not None and len(prev) == 1 and _pairs(prev[0], m):
            prev.append(m)
        else:
            groups.append([m])
    body = "".join(
        f'<li class="group"><ol>{"".join(_move(m) for m in g)}</ol></li>' for g in groups
    )
    return f'<ol class="moves">{body}</ol>'


def _status(s: str | None) -> str:
    if not s:
        return ""
    tone = "out" if s.upper() in OUT_STATUSES else "doubt"
    return f'<span class="status st-{tone}">{_e(s)}</span>'


def _game(r: RowView) -> str:
    if not r.opponent and r.tip is None:
        return '<span class="dim">no game</span>'
    tip = f' <span class="num">{r.tip:%H:%M}</span>' if r.tip else ""
    return f"{_e(r.opponent or '')}{tip}"


def _roster(rows: Sequence[RowView], retried: bool = False) -> str:
    """The whole roster, folded: one slot column, ``before → after`` where it changed; after a
    re-planned retry, the roster as saved."""
    body = "".join(
        f'<tr class="{"changed" if r.changed else ""}"><td class="c-slot">'
        + (
            f'{_slot(r.before)}<span class="to" aria-label="to">→</span>{_slot(r.after)}'
            if r.changed
            else _slot(r.after)
        )
        + f'</td><th scope="row" class="c-name">{_e(r.name)} <span class="dim">{_e(r.team)}</span>'
        f"{' <span class=lock>locked</span>' if r.locked else ''}</th>"
        f"<td>{_game(r)}</td><td>{_status(r.status)}</td>"
        f'<td class="num">{_e(r.rank if r.rank is not None else "")}</td></tr>'
        for r in rows
    )
    changed = sum(1 for r in rows if r.changed)
    saved = " as saved" if retried else ""
    return f"""<details class="roster"><summary>Show the whole roster{saved}
<span class="dim">· {_e(_s(len(rows), "player"))}, {changed} changed</span></summary>
<div class="table-wrap"><table>
<thead><tr><th>Slot</th><th>Player</th><th>Game</th><th>Status</th><th class="num">Rank</th></tr></thead>
<tbody>{body}</tbody></table></div></details>"""


def _outcome_tag(c: Card) -> tuple[str, str]:
    """A card's tag word and tone: its outcome's, or partly on Yahoo for a lineup Yahoo kept
    only part of (counted as saved)."""
    if isinstance(c, LineupCard) and c.partial:
        return PARTLY
    return OUTCOME_TAGS[c.outcome]


def _tag(c: Card) -> str:
    word, cls = _outcome_tag(c)
    return f'<span class="tag {cls}">{word}</span>'


def _move_words(m: MoveView) -> str:
    if m.direction == "sit":
        return f"benched {m.name}"
    if m.direction == "start":
        return f"started {m.name}"
    if m.direction == "shift":
        return f"moved {m.name} to {m.to_slot}"
    if m.to_slot in ("IL", "IL+"):
        return f"put {m.name} on {m.to_slot}"
    return f"took {m.name} off {m.from_slot}"


def lineup_words(moves: Sequence[MoveView], most: int = 3) -> str:
    """A lineup change as the action it is: "Benched A, started B", the first ``most``
    moves named."""
    words = [_move_words(m) for m in moves[:most]]
    if len(moves) > most:
        words.append(f"{len(moves) - most} more")
    text = ", ".join(words)
    return text[:1].upper() + text[1:]


def lineup_title(c: LineupCard) -> str:
    """A lineup card's title: its date, then "B in for A at PG" for one sit and the start
    that takes his slot, else the lineup words."""
    m = c.shown_moves
    if len(m) == 2 and m[0].direction == "sit" and _pairs(m[0], m[1]):
        words = f"{m[1].name} in for {m[0].name} at {m[0].from_slot}"
    else:
        words = lineup_words(m)
    return f"{_day(c.fdate)}: {words}"


def add_words(add: str, drop: str | None) -> str:
    return f"Added {add}, dropped {drop}" if drop else f"Added {add} into an open spot"


def _add_title(c: AddCard) -> str:
    if c.drop:
        return f"Add {c.add.name}, drop {c.drop.name}"
    return f"Add {c.add.name} into an open spot"


def _card_head(kind: str, c: Card, extra: str, meta: str, title: str) -> str:
    return f"""<header class="card-head"><p class="tags"><span class="kind k-{kind.lower()}">{kind}</span>{_tag(c)}{extra}<span class="dim">{_e(meta)}</span></p>
<h2>{_e(title)}</h2></header>"""


def _lineup_moves(c: LineupCard) -> str:
    """A card's moves; after a re-planned retry, what Yahoo kept (with the retry's reasons
    when it logged them), then the plan it rejected; partly on Yahoo, the moves Yahoo kept,
    then the rest of the plan."""
    if not c.retried:
        return _moves(c.moves)
    words = lineup_words(c.retried, most=len(c.retried))
    if c.partial:
        kept = {(m.id, m.from_slot, m.to_slot) for m in c.retried}
        rest = [m for m in c.moves if (m.id, m.from_slot, m.to_slot) not in kept]
        return (
            f'<p class="flag">Partly on Yahoo: {_e(words)}. Yahoo kept only these moves of the '
            "first save, and the re-read found nothing more the agent could change, so no "
            "second save was sent.</p>"
            f"{_moves(c.retried)}"
            + (f'<p class="aside">Not kept on Yahoo:</p>{_moves(rest)}' if rest else "")
        )
    unexplained = (
        "" if any(m.reason for m in c.retried) else " No reason was recorded for the retry's moves."
    )
    return (
        f'<p class="flag">Saved on Yahoo after a retry: {_e(words)}.{unexplained}</p>'
        f"{_moves(c.retried)}"
        f'<p class="aside">Yahoo rejected the first plan:</p>{_moves(c.moves)}'
    )


def _lineup_card(c: LineupCard, back: str, now: datetime) -> str:
    meta = f"set {_when(c.at, now)} · {_s(len(c.shown_moves), 'change')}"
    parts = [_card_head("LINEUP", c, "", meta, lineup_title(c))]
    if c.replaced_judged is not None and c.verdict is None:
        word = "agreed with" if c.replaced_judged.verdict == "agree" else "disagreed with"
        parts.append(
            f'<p class="flag">This lineup replaces the one you {word}. Judge it again.</p>'
        )
    elif c.replaced:
        parts.append(
            f'<p class="flag soft">Replaces {_s(c.replaced, "earlier lineup")} for this date.</p>'
        )
    parts.append(_lineup_moves(c))
    if not c.detailed:
        parts.append('<p class="older">Recorded before reasons were logged: moves only.</p>')
    if c.advice:
        parts.append(f'<blockquote class="advice"><span>Claude</span>{_e(c.advice)}</blockquote>')
    extra = []
    if c.notes_applied:
        extra.append(f"Your notes: {_e('; '.join(c.notes_applied))}")
    if c.kept_benched:
        extra.append(f"Kept on the bench as you set: {_e(', '.join(c.kept_benched))}")
    if c.kept_started:
        extra.append(f"Kept in as you set: {_e(', '.join(c.kept_started))}")
    parts += [f'<p class="aside">{x}</p>' for x in extra]
    if c.rows:
        parts.append(_roster(c.rows, bool(c.retried)))
    parts.append(_judge(c, back, now))
    return _article(c, parts)


def _rank(n: int | None) -> str:
    return _e(n) if n is not None else "–"


def _rostered(s: Side) -> str:
    if s.rostered is None:
        return "–"
    pct = f"{s.rostered:g}%"
    if not s.rostered_change:
        return pct
    sign = "up" if s.rostered_change > 0 else "down"
    return f'{pct} <span class="trend t-{sign}">{s.rostered_change:+g}</span>'


BBM_WORDS = {"today": "BBM today", "ros": "BBM rest of season"}


def _bbm(b: BbmView, now: datetime) -> str:
    """One BBM projection line: minutes, the stat line and the read time."""
    minutes = f' <span class="num">{b.minutes:g} min</span>' if b.minutes is not None else ""
    read = f' <span class="dim">read {_e(_when(b.read_at, now))}</span>' if b.read_at else ""
    tags = f' <span class="dim">{_e("; ".join(b.tags))}</span>' if b.tags else ""
    return (
        f'<p class="line bbm"><span class="dim">{_e(BBM_WORDS.get(b.scope, b.scope))}</span>'
        f"{minutes}: {_e(b.line)}{read}{tags}</p>"
    )


def _side_in(c: AddCard, s: Side | None, now: datetime) -> str:
    """IN: the player, his team and positions, tonight's line, rostered and ranks, BBM."""
    if s is None:
        return (
            f'<div class="side side-in"><p class="role">IN</p><p class="side-name">'
            f'{_e(c.add.name)}</p><p class="dim">Not in what Claude saw</p></div>'
        )
    where = " · ".join(_e(x) for x in (s.team, s.where) if x)
    lines = []
    if s.tonight:
        lines.append(f'<p class="line">Tonight: <strong>{_e(s.tonight)}</strong></p>')
    lines.append(
        f'<p class="line dim">Rostered {_rostered(s)} · rank {_rank(s.rank_season)} this'
        f" season, {_rank(s.rank_l14)} over the last 14 days</p>"
    )
    lines += [_bbm(b, now) for b in s.bbm]
    if s.news:
        lines.append(f'<p class="news">{_e(s.news)}</p>')
    return f"""<div class="side side-in"><p class="role">IN</p>
<p class="side-name">{_e(s.name)} <span class="where">{where}</span> {_status(s.status)}</p>
{"".join(lines)}</div>"""


def _side_out(c: AddCard, s: Side | None, now: datetime) -> str:
    """OUT: the player, his ranks this season and over the last 14 days, and why he goes."""
    if c.drop is None:
        return '<div class="side side-out side-none"><p class="role">OUT</p><p class="dim">Open roster spot: nobody dropped</p></div>'
    why = f'<p class="line dim">{_e(c.drop_reason)}</p>' if c.drop_reason else ""
    if s is None:
        return (
            f'<div class="side side-out"><p class="role">OUT</p><p class="side-name">'
            f'{_e(c.drop.name)}</p><p class="dim">Not in what Claude saw</p>{why}</div>'
        )
    where = " · ".join(_e(x) for x in (s.team, s.where) if x)
    game = ""
    if s.opponent or s.tip:
        tip = f" {_e(_when(s.tip, now))}" if s.tip else ""
        game = f'<p class="line dim">Next game {_e(s.opponent or "")}{tip}</p>'
    return f"""<div class="side side-out"><p class="role">OUT</p>
<p class="side-name">{_e(s.name)} <span class="where">{where}</span> {_status(s.status)}</p>
<p class="line">Rank <strong>{_rank(s.rank_season)}</strong> this season, {_rank(s.rank_l14)} over the last 14 days</p>
{why}{game}{"".join(_bbm(b, now) for b in s.bbm)}</div>"""


def _post(p: PostView, now: datetime) -> str:
    when = f'<span class="dim">{_e(_when(p.at, now))}</span>' if p.at else ""
    link = (
        f'<a href="{_e(p.url)}" target="_blank" rel="noopener noreferrer">Open the post</a>'
        if p.url
        else ""
    )
    return (
        f'<li class="post"><p class="post-by"><strong>{_e(p.author)}</strong>'
        f'<span class="dim">{_e(p.source)}</span>{when}{link}</p>'
        f"<blockquote>{_e(p.text)}</blockquote></li>"
    )


SOURCE_WORDS = {"post": "Post", "web": "Web page", "projection": "Projection", "absence": "Absence"}


def _source(s: SourceView, now: datetime) -> str:
    """One cited source: a tick when the daemon verified it, its host (or author) linked,
    and what it says."""
    mark = (
        '<span class="tick" role="img" aria-label="verified">✓</span>'
        if s.verified
        else '<span class="cross" role="img" aria-label="not verified">✗</span>'
    )
    by = (
        f'<a href="{_e(s.url)}" target="_blank" rel="noopener noreferrer">{_e(s.by)}</a>'
        if s.url
        else f"<strong>{_e(s.by)}</strong>"
    )
    kind = f'<span class="kind-s">{_e(SOURCE_WORDS.get(s.kind, s.kind))}</span>'
    when = f' <span class="dim">{_e(_when(s.at, now))}</span>' if s.at else ""
    title = f' <span class="dim">{_e(s.title)}</span>' if s.title else ""
    unverified = "" if s.verified else ' <span class="tag t-bad">Not verified</span>'
    return (
        f'<li class="source{"" if s.verified else " unverified"}">{mark}'
        f'<span class="src-by">{kind}{by}{title}{when}{unverified}</span>'
        f'<span class="says">{_e(s.says)}</span></li>'
    )


def _sources(c: AddCard, now: datetime) -> str:
    if c.sources is None:
        return '<p class="older">Recorded before sources were kept.</p>'
    if not c.sources:
        return '<p class="flag">No source cited.</p>'
    items = "".join(_source(s, now) for s in c.sources)
    return f'<ul class="srcs" aria-label="Sources">{items}</ul>'


def _event(e: EventView) -> str:
    line = f"<li><strong>{_e(e.player)}</strong> {_e(e.team)}: {_e(e.reason)}"
    if e.history:
        basis = f", {_e(e.basis)}" if e.basis else ""
        line += (
            f'<p class="history"><span class="dim">Minutes history, our own box scores'
            f"{basis}:</span> {_e(e.history)}</p>"
        )
    return line + "</li>"


def _acted_on(c: AddCard, now: datetime) -> str:
    """What the add acted on, folded: the events and the posts Claude read (the evidence
    lines for an add logged before inputs were)."""
    i = c.inputs
    parts = []
    if i is None:
        if c.evidence:
            items = "".join(f"<li>{_e(x)}</li>" for x in c.evidence)
            parts.append(f'<div class="evidence"><ul>{items}</ul></div>')
    else:
        if i.events:
            trending = '<span class="tag t-trend">Trending on Yahoo</span>' if i.trending else ""
            items = "".join(_event(e) for e in i.events)
            parts.append(f'<div class="evidence"><h3>Events {trending}</h3><ul>{items}</ul></div>')
        if i.posts:
            parts.append(
                f'<div class="posts"><h3>Posts Claude read</h3><ul>'
                f"{''.join(_post(p, now) for p in i.posts)}</ul></div>"
            )
    if not parts:
        return ""
    return f'<details class="acted"><summary>What it acted on</summary>{"".join(parts)}</details>'


def _footer(c: AddCard) -> str:
    """How many free agents Claude chose from, and an input it went without."""
    i = c.inputs
    if i is None:
        return ""
    words = [f"Claude chose from {_s(i.offered, 'free agent')}"]
    if i.open_spot:
        words[0] += ", with an open roster spot"
    if not any(s is not None and s.bbm for s in (i.add, i.drop)):
        words.append("no Basketball Monster projections")
    return f'<p class="aside">{_e(" · ".join(words))}</p>'


def _add_card(c: AddCard, back: str, now: datetime) -> str:
    sure = [f"{c.confidence.capitalize()} confidence"] if c.confidence else []
    if c.horizon_days:
        sure.append(f"~{_s(c.horizon_days, 'day')}")
    extra = f'<span class="tag t-sure">{_e(" · ".join(sure))}</span>' if sure else ""
    meta = f"decided {_when(c.at, now)} for {_day(c.fdate)}"
    parts = [_card_head("ADD", c, extra, meta, _add_title(c))]
    if c.outcome in ("rejected", "unconfirmed", "not_sent") and c.result:
        parts.append(f'<p class="flag">Yahoo: {_e(c.result)}</p>')
    i = c.inputs
    parts.append(
        '<div class="matchup">'
        + _side_in(c, i.add if i else None, now)
        + _side_out(c, i.drop if i else None, now)
        + "</div>"
    )
    if c.reason:
        parts.append(f'<p class="reason">{_e(c.reason)}</p>')
    parts.append(_sources(c, now))
    parts.append(_footer(c))
    parts.append(_acted_on(c, now))
    parts.append(_judge(c, back, now))
    return _article(c, parts)


def _article(c: Card, parts: Iterable[str]) -> str:
    state = "todo" if c.verdict is None else c.verdict.verdict
    return (
        f'<article class="card is-{state}" id="{card_id(c.key)}">'
        f'<div class="card-in">{"".join(parts)}</div></article>'
    )


# -- the night's sources --------------------------------------------------------------------


def _source_lamp(v: SourceHealthView) -> str:
    h = v.health
    return "on" if h.status == "ok" else "off" if h.failing else "none"


def _said(v: SourceHealthView) -> str:
    return v.health.line.removeprefix(f"{v.health.source}: ")


def _health_source(v: SourceHealthView, cp: Cockpit) -> str:
    """One source in the side panel, its times dated as the "Source down" card dates them."""
    h = v.health
    tone = " bad" if h.failing else ""
    carried = ", an earlier night: not read yet tonight" if v.carried else ""
    earlier = "".join(
        f'<span class="dim">Earlier: {_e(f.line)}, {_e(_passes(f.passes))}, the last at '
        f"{_e(health.read_when(f.last, cp.now, cp.fantasy_tz))}</span>"
        for f in v.earlier
    )
    return (
        f'<li class="src{tone}"><span class="who"><span class="lamp {_source_lamp(v)}" '
        f'aria-hidden="true"></span>{_e(h.source)}</span><span class="said">{_e(_said(v))}</span>'
        f'<span class="dim">read at {_e(health.read_when(v.at, cp.now, cp.fantasy_tz))}{carried}'
        f"</span>{earlier}</li>"
    )


# -- Tonight -------------------------------------------------------------------------------


def _night_title(cp: Cockpit) -> tuple[str, date]:
    night = cp.night.fdate or cp.today
    if night == cp.today:
        return "Tonight", night
    if night == cp.today - timedelta(days=1):
        return "Last night", night
    return "The latest night", night


def _login_word(result: str | None) -> str:
    if result is None:
        return "no pass yet"
    return {"ok": "", "needs_login": "login needed"}.get(result, result.replace("_", " "))


def _passes_line(cp: Cockpit) -> str:
    """The watch passes (how many, the last one's time and result) and each account's last
    lineup pass."""
    n = cp.night
    watch = _passes(n.passes)
    if n.last_at is not None:
        watch += f" · last at {_when(n.last_at, cp.now)}, {(n.last_result or '').replace('_', ' ')}"
    lineups = ", ".join(
        " ".join(
            x
            for x in (lg.account, _login_word(lg.result), _when(lg.at, cp.now) if lg.at else "")
            if x
        )
        for lg in cp.header.logins
    )
    return watch + (f" · lineup passes {lineups}" if lineups else "")


def _done(outcomes: Sequence[Outcome]) -> str:
    """What became of a figure's actions: "dry run", "saved", or each counted."""
    n, dry, saved = len(outcomes), outcomes.count("dry_run"), outcomes.count("on_yahoo")
    if dry == n:
        return "dry run"
    if saved == n:
        return "saved"
    counts = ((dry, "dry run"), (saved, "saved"), (n - dry - saved, "not saved"))
    return ", ".join(f"{k} {word}" for k, word in counts if k)


def _needs_you(cp: Cockpit) -> str:
    """A card for each thing that needs the owner: decisions to judge, a source down, a
    league whose Yahoo page could not be read."""
    cards = []
    first = cp.first_to_judge()
    if first is not None:
        adds, lineups, leagues = cp.judge_split()
        href = f"{league_href(first.account, first.league)}?tab={first.judge_tab(cp.today)}"
        cards.append(
            f'<a class="need need-judge" href="{_e(href)}">'
            '<span class="need-k">Judge</span>'
            f'<span class="need-t">{_s(adds + lineups, "decision")} in {_s(leagues, "league")}</span>'
            f'<span class="need-s">{_s(adds, "add")}, {_s(lineups, "lineup")} · start with '
            f"{_e(first.name)} →</span></a>"
        )
    for v in cp.source_health:
        if v.health.failing:
            cards.append(
                '<div class="need need-src"><span class="need-k">Source down</span>'
                f'<span class="need-t">{_e(v.health.source)} failing since '
                f"{_e(health.read_when(v.since or v.at, cp.now, cp.fantasy_tz))}</span>"
                f'<span class="need-s">{_e(_said(v))}</span></div>'
            )
    for lg in cp.leagues:
        if lg.unread:
            cards.append(
                f'<a class="need need-unread" href="{_e(league_href(lg.account, lg.league))}'
                '?tab=tonight">'
                '<span class="need-k">Not read</span>'
                f"<span class=\"need-t\">{_e(lg.name)}: Yahoo's page couldn't be read</span>"
                f'<span class="need-s">{_e(lg.no_adds[0].reason)}</span></a>'
            )
    if not cards:
        return ""
    return (
        '<section class="needs" aria-labelledby="needs-h"><h2 id="needs-h" class="sr">Needs you'
        f"</h2>{''.join(cards)}</section>"
    )


def _numbers(cp: Cockpit) -> str:
    adds = [c for v in cp.leagues for c in v.adds]
    changing = [v for v in cp.leagues if v.lineup]
    nexts = [v.lineup[0] for v in changing]
    judged = sum(v.rate.judged for v in cp.leagues)
    agreed = sum(v.rate.agreed for v in cp.leagues)
    to_judge = cp.to_judge()
    cells = (
        (len(adds), "adds" + (f" · {_done([c.outcome for c in adds])}" if adds else ""), ""),
        (
            sum(len(c.shown_moves) for c in nexts),
            f"lineup changes in {_s(len(changing), 'league')}"
            + (f" · {_done([c.outcome for c in nexts])}" if nexts else ""),
            "",
        ),
        (to_judge, "to judge", " hot" if to_judge else ""),
        (
            f"{agreed} of {judged}" if judged else "–",
            "agreed of judged" if judged else "agreed · none judged yet",
            "",
        ),
    )
    body = "".join(
        f'<div><p class="big num{tone}">{_e(n)}</p><p class="dim">{_e(label)}</p></div>'
        for n, label, tone in cells
    )
    return f'<section class="numbers" aria-label="Tonight in numbers">{body}</section>'


def _add_cell(v: LeagueView) -> str:
    if not v.roto:
        return '<span class="dim">—</span>'
    if v.adds:
        top = v.adds[0]
        more = f" · +{_s(len(v.adds) - 1, 'more add')}" if len(v.adds) > 1 else ""
        drop = f"− {top.drop.name}" if top.drop else "into an open spot"
        return (
            f'<span class="in">+ {_e(top.add.name)}</span>'
            f'<span class="sub">{_e(drop)} · {_e(_done([top.outcome]))}{_e(more)}</span>'
        )
    if v.unread:
        return '<span class="warn">Couldn\'t read Yahoo</span>'
    why = v.no_adds[0].plain if v.no_adds else "the watch made no call here"
    return f'<span class="dim">No add</span><span class="sub">{_e(why)}</span>'


def _lineup_cell(v: LeagueView) -> str:
    if not v.lineup:
        return '<span class="dim">No changes</span>'
    first = v.lineup[0]
    later = len(v.lineup) - 1
    dates = _day(first.fdate) + (f" + {_s(later, 'later date')}" if later else "")
    return (
        f"<strong>{_e(_s(len(first.shown_moves), 'change'))}</strong>"
        f'<span class="sub">for {_e(dates)} · {_e(_done([first.outcome]))}</span>'
    )


def _league_row(v: LeagueView) -> str:
    href = _e(league_href(v.account, v.league))
    kind = "Roto" if v.roto else "Head to head"
    teams = f" · {v.teams} teams" if v.teams else ""
    judge = f'<span class="count">{v.rate.to_judge}</span>' if v.rate.to_judge else "–"
    return f"""<tr{' class="quiet"' if v.quiet else ""}>
<th scope="row"><a href="{href}">{_e(v.name)}</a><span class="sub">{kind}{_e(teams)}</span></th>
<td>{_add_cell(v)}</td><td>{_lineup_cell(v)}</td><td class="num">{judge}</td>
<td class="go"><a href="{href}" aria-label="Open {_e(v.name)}">{CHEVRON}</a></td></tr>"""


def _leagues(cp: Cockpit, show: str) -> str:
    if not cp.leagues:
        return (
            '<p class="empty">No leagues yet. They appear here after the agent\'s first lineup'
            " pass reads them.</p>"
        )
    filters = "".join(
        f'<a href="/?show={k}"{' aria-current="true"' if k == show else ""}>{SHOW_WORDS[k]}'
        f' <span class="n">{len(cp.shown(k))}</span></a>'
        for k in SHOWS
    )
    rows = "".join(_league_row(v) for v in cp.shown(show)) or (
        '<tr><td colspan="5" class="dim">No league here.</td></tr>'
    )
    return f"""<section class="panel leagues" aria-labelledby="leagues-h">
<div class="panel-head"><h2 id="leagues-h">Leagues</h2><nav class="seg" aria-label="Show">{filters}</nav></div>
<div class="table-wrap"><table class="league-table">
<thead><tr><th scope="col">League</th><th scope="col">Tonight's add</th><th scope="col">Lineup</th><th scope="col" class="num">To judge</th><th scope="col"><span class="sr">Open</span></th></tr></thead>
<tbody>{rows}</tbody></table></div></section>"""


def _sources_line(cp: Cockpit) -> str:
    """The night's sources in a line, then the count of the alerts that need nobody."""
    items = "".join(
        f'<span class="src-i{" bad" if v.health.failing else ""}"><span class="lamp '
        f'{_source_lamp(v)}" aria-hidden="true"></span>{_e(v.health.source)} '
        f'<span class="dim">{_e(_said(v))}</span></span>'
        for v in cp.source_health
    )
    n = cp.header.other_alerts
    quiet = (
        f'<span class="dim">{_e(_s(n, "other alert"))} in 24 h, none needing you</span>'
        if n
        else ""
    )
    if not (items or quiet):
        return ""
    at = max((v.at for v in cp.source_health), default=None)
    title = f"Sources at {_e(_when(at, cp.now))}" if at else "Alerts"
    return (
        f'<section class="sources-line" id="sources" aria-labelledby="sources-h">'
        f'<h2 id="sources-h">{title}</h2>{items}{quiet}</section>'
    )


def home(cp: Cockpit, *, nonce: str, show: str = "") -> str:
    """Tonight: the night and its passes, what needs the owner, four numbers, the leagues
    (filtered by ``show``) and the night's sources."""
    title, night = _night_title(cp)
    head = (
        f'<div class="page-head"><h1>{title} <span class="dim">{_e(_long_day(night))}</span>'
        f'</h1><p class="dim">{_e(_passes_line(cp))}</p></div>'
    )
    body = head + _needs_you(cp) + _numbers(cp) + _leagues(cp, pick_show(show))
    return _shell(cp, "Lineups cockpit", body + _sources_line(cp), nonce, "tonight")


# -- one league ----------------------------------------------------------------------------


def _reason(g: ReasonGroup, now: datetime) -> str:
    """One reason once: the plain words, its passes and when, and the full text only when
    it says more."""
    full = f'<span class="full">{_e(g.detail)}</span>' if g.detail else ""
    return (
        f'<li><strong>{_e(g.plain)}</strong> <span class="dim">{_e(_passes(g.count))}, '
        f"{_e(_when(g.first, now))}"
        f"{_e(' to ' + _when(g.last, now)) if g.last != g.first else ''}</span>{full}</li>"
    )


def _no_add(v: LeagueView, now: datetime) -> str:
    """The night's passes that added nobody, as one compact card: how many and why, each
    reason once. Beside an add it is titled for those passes; the side panel links here."""
    if not v.no_adds:
        body = '<p class="dim">The adds watch made no call in this league on this night.</p>'
    else:
        items = "".join(_reason(g, now) for g in v.no_adds)
        passes = _passes(sum(g.count for g in v.no_adds))
        body = (
            f'<p class="dim">{_e(passes)} looked at this league and added nobody:</p>'
            f'<ul class="reasons">{items}</ul>'
        )
    return (
        '<article class="card noadd" id="no-add"><div class="card-in"><header class="card-head">'
        '<p class="tags"><span class="kind k-add">ADD</span></p>'
        f"<h2>{'Passes that added nobody' if v.adds else 'No add tonight'}</h2>"
        f"</header>{body}</div></article>"
    )


def _claims(v: LeagueView, now: datetime) -> str:
    """The night's waiver players worth a claim: the owner's to claim, never the agent's."""
    items = "".join(
        f'<li><strong>{_e(c.line)}</strong> <span class="dim">{_e(c.out)} out, '
        f"{_e(_when(c.at, now))}</span></li>"
        for c in v.claims
    )
    return (
        '<article class="card claims" id="claims"><div class="card-in"><header class="card-head">'
        '<p class="tags"><span class="kind k-add">CLAIM</span></p><h2>Worth a claim</h2>'
        '</header><p class="dim">On waivers, so the agent never claims them: a claim is yours'
        f' to make on Yahoo.</p><ul class="reasons">{items}</ul></div></article>'
    )


def _droppable(v: LeagueView) -> str:
    if v.droppable is None:
        return '<p class="note bad">The droppable list could not be read.</p>'
    how = (
        "Change the list by telling Claude in chat, for example “Player X is droppable in "
        f"{_e(v.name)}”."
    )
    if not v.droppable:
        return (
            '<p class="note">Nobody here is droppable, so the agent can only add into an open'
            f" roster spot. {how}</p>"
        )
    items = "".join(
        f'<li><span class="who">{_e(d.player)}</span>'
        f'<span class="dim">{"you listed him" if d.added_by == "owner" else "the agent added him"}'
        f"{_e(', until ' + _day(d.until)) if d.until else ''}</span></li>"
        for d in v.droppable
    )
    return f'<p class="dim">The adds may drop only these. {how}</p><ul class="drops">{items}</ul>'


def _verdict_word(c: Card) -> str:
    v = c.verdict
    if v is None:
        return "not judged"
    return "you agreed" if v.verdict == "agree" else "you'd do it differently"


def _history_row(
    fdate: date, words: str, count: str, status: str, tone: str, body: str, anchor: str = ""
) -> str:
    id_ = f' id="{anchor}"' if anchor else ""
    return f"""<details class="hrow"{id_}><summary><span class="d">{_e(_day(fdate))}</span>
<span class="what">{_e(words)} <span class="dim">· {_e(count)}</span></span>
<span class="tag {tone}">{_e(status)}</span></summary><div class="hbody">{body}</div></details>"""


def _history(v: LeagueView, back: str, now: datetime) -> str:
    """One line per day and save, newest first; each opens its moves (and for a decision,
    its judge bar)."""
    rows: list[tuple[date, datetime, str]] = []
    for c in v.history:
        word, tone = _outcome_tag(c)
        status = f"{word} · {_verdict_word(c)}"
        if isinstance(c, LineupCard):
            shown = c.shown_moves
            words, count, body = lineup_words(shown), _s(len(shown), "change"), _lineup_moves(c)
        else:
            words = add_words(c.add.name, c.drop.name if c.drop else None)
            count = "roto add"
            reason = f'<p class="reason">{_e(c.reason)}</p>' if c.reason else ""
            body = reason + (_sources(c, now) if c.sources else "")
        body += _judge(c, back, now)
        rows.append(
            (c.fdate, c.at, _history_row(c.fdate, words, count, status, tone, body, card_id(c.key)))
        )
    for s in v.saves:
        row = _history_row(
            s.fdate,
            lineup_words(s.moves),
            _s(len(s.moves), "change"),
            "On Yahoo",
            "t-saved",
            _moves(s.moves) + f'<p class="aside">Saved {_e(_when(s.at, now))}.</p>',
        )
        rows.append((s.fdate, s.at, row))
    for o in v.supervised:
        words = add_words(o.add.name, o.drop.name if o.drop else None)
        row = _history_row(
            o.fdate,
            words,
            "by you, with adds-once",
            "On Yahoo",
            "t-saved",
            f'<p class="aside">Made by you at {_e(_when(o.at, now))}.</p>',
        )
        rows.append((o.fdate, o.at, row))
    if not rows:
        return '<p class="note">Nothing earlier in the last two weeks.</p>'
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    return f'<section class="panel history" aria-label="History">{"".join(r[2] for r in rows)}</section>'


def _meter(v: LeagueView, cap: int, night: date) -> str:
    pips = "".join(
        f'<span class="pip{" on" if i < v.adds_used else ""}"></span>'
        for i in range(max(cap, v.adds_used))
    )
    full = " full" if v.adds_used >= cap else ""
    others = ""
    if v.no_adds:  # the reasons are the card's, on Tonight
        href = f"{league_href(v.account, v.league)}?tab=tonight#no-add"
        others = (
            f'<p class="dim">{_e(_passes(sum(g.count for g in v.no_adds)))} added nobody, see '
            f'<a href="{_e(href)}">Tonight</a>.</p>'
        )
    return (
        f'<div class="box"><h2>Adds for {_e(_day(night))}</h2>'
        f'<p class="meter{full}" aria-hidden="true">{pips}</p>'
        f"<p><strong>{v.adds_used} of {cap}</strong> used</p>{others}</div>"
    )


def _last_pass(v: LeagueView, now: datetime) -> str:
    p = v.last_pass
    if p is None:
        body = '<p class="dim">No lineup pass in the last two weeks.</p>'
    elif not p.problems:
        body = (
            f"<p>{_e(_when(p.at, now))} for {_e(_day(p.fdate))} · "
            '<span class="good">no problems</span></p>'
        )
    else:
        items = "".join(f"<li>{_e(x)}</li>" for x in p.problems)
        body = (
            f"<p>{_e(_when(p.at, now))} for {_e(_day(p.fdate))}, raised:</p>"
            f'<ul class="problems">{items}</ul>'
        )
    return f'<div class="box"><h2>Last lineup pass</h2>{body}</div>'


def _drop_short(v: LeagueView) -> str:
    if v.droppable is None:
        body, n = '<p class="bad">Could not be read</p>', ""
    elif not v.droppable:
        body, n = '<p class="dim">Nobody: adds go into an open spot only</p>', " · 0"
    else:
        body = f"<p>{_e(', '.join(d.player for d in v.droppable))}</p>"
        n = f" · {len(v.droppable)}"
    return f'<div class="box"><h2>Droppable{n}</h2>{body}</div>'


def _side_panel(cp: Cockpit, v: LeagueView) -> str:
    parts = []
    if v.roto:
        parts.append(_meter(v, cp.adds_cap, cp.night.fdate or cp.today))
    parts.append(_last_pass(v, cp.now))
    if v.roto:
        parts.append(_drop_short(v))
    if any(s.health.failing for s in cp.source_health):
        items = "".join(_health_source(s, cp) for s in cp.source_health)
        parts.append(f'<div class="box"><h2>Sources</h2><ul class="src-health">{items}</ul></div>')
    return f'<aside class="side-col" aria-label="This league tonight">{"".join(parts)}</aside>'


def _tonight_tab(cp: Cockpit, v: LeagueView, back: str) -> str:
    now = cp.now
    parts = []
    if v.roto:
        parts += [_add_card(c, back, now) for c in v.adds]
        if v.no_adds or not v.adds:
            parts.append(_no_add(v, now))
        if v.claims:
            parts.append(_claims(v, now))
    if v.lineup:
        parts += [_lineup_card(c, back, now) for c in v.lineup]
    else:
        parts.append(f'<p class="note">No lineup changes from {_e(_day(cp.today))} on.</p>')
    return "".join(parts)


def _tab_todo(n: int) -> str:
    return f' <span class="todo">· {n} to judge</span>' if n else ""


def league(cp: Cockpit, v: LeagueView, *, back: str, nonce: str, tab: str = "") -> str:
    """One league in tabs (``tab``: tonight, history, droppable for roto), with its side
    panel."""
    tab = v.tab(tab, cp.today)
    tonight = (*v.adds, *v.lineup)
    total = len(tonight) + v.to_judge_on("history", cp.today)
    n = v.rate.to_judge
    judge = f"{n} of {total} to judge" if n else "all judged" if total else "nothing to judge"
    counts = {
        "tonight": len(tonight),
        "history": len(v.history) + len(v.saves) + len(v.supervised),
        "droppable": len(v.droppable or ()),
    }
    tabs = "".join(
        f'<a href="{_e(back)}?tab={t}"'
        f"{' aria-current="page"' if t == tab else ''}>{TAB_WORDS[t]}"
        f' <span class="n">{counts[t]}</span>{_tab_todo(v.to_judge_on(t, cp.today))}</a>'
        for t in v.tabs
    )
    kind = "Roto" if v.roto else "Head to head"
    teams = f" · {v.teams} teams" if v.teams else ""
    head = f"""<nav class="crumb" aria-label="Breadcrumb"><a href="/">Tonight</a><span aria-hidden="true"> / </span><span>{_e(v.name)}</span></nav>
<div class="page-head"><div><h1>{_e(v.name)}</h1>
<p class="dim">{kind}{_e(teams)} · <span class="{"todo" if n else ""}">{_e(judge)}</span></p></div>
<nav class="seg tabs" aria-label="Sections">{tabs}</nav></div>"""
    if tab == "history":
        main = _history(v, f"{back}?tab=history", cp.now)
    elif tab == "droppable":
        main = f'<section class="panel pad" aria-label="Droppable list">{_droppable(v)}</section>'
    else:
        main = _tonight_tab(cp, v, f"{back}?tab=tonight")
    body = head + f'<div class="split"><div class="main-col">{main}</div>{_side_panel(cp, v)}</div>'
    return _shell(cp, f"{v.name}: lineups cockpit", body, nonce, "tonight")


# -- who gains ------------------------------------------------------------------------------

CONFIDENCE_TAGS = {"high": "t-saved", "medium": "t-live", "low": "t-dry"}
# A teammate's per-game gain: column, field, the good direction (TO counts the other way).
GAIN_COLUMNS = (
    ("Min", "minutes", 1),
    ("Pts", "points", 1),
    ("Reb", "rebounds", 1),
    ("Ast", "assists", 1),
    ("3PM", "threes", 1),
    ("Stl", "steals", 1),
    ("Blk", "blocks", 1),
    ("TO", "turnovers", -1),
)
FLAT = 0.05  # a per-game change this small reads as none
NOT_BUILT = (
    "The who-gains map is not built yet: the daemon builds it at a day pass once it holds box"
    " scores."
)
NO_REGULAR = (
    "No regular here yet: nobody on this team has played 20+ minutes a game over 3+ games this"
    " season."
)
CHIPS = 3  # gainers shown on a regular's row and an out-tonight card


def regular_id(r: RegularView) -> str:
    """A regular's row anchor on the who-gains page."""
    return f"r-{r.entry.person_id}"


def gains_href(team: str, open_: str = "") -> str:
    """The who-gains page on ``team``, with a regular's row open."""
    href = f"/gains?team={quote(team)}"
    return f"{href}&open={quote(open_)}#r-{quote(open_)}" if open_ else href


def _confidence(c: str) -> str:
    return f'<span class="tag {CONFIDENCE_TAGS.get(c, "t-dry")}">{_e(c)}</span>'


def _games(without: int, with_: int) -> str:
    return f"{without} vs {with_}" if without or with_ else "–"


def _signed(value: float, digits: int = 1) -> str:
    return f"{round(value, digits) + 0.0:+.{digits}f}"  # + 0.0: -0.04 reads +0.0, not -0.0


def _value(g: Gain) -> str:
    """His gain's 9-cat value shrunk by sample, which the map ranks by, the unshrunk one in
    its title; "–" for a gain ranked by minutes."""
    if g.value is None or g.shrunk is None:
        return '<td class="num">–</td>'
    sample = g.sample()
    games = "game" if sample == 1 else "games"
    why = f"9-cat {_signed(g.value, 2)}, shrunk for {sample:g} {games}"
    return f'<td class="num val" title="{_e(why)}">{_e(_signed(g.shrunk, 2))}</td>'


def _cell(value: float, good: int) -> str:
    """A per-game change: a gain in plain ink, a loss in the alarm colour, none muted."""
    signed = value * good
    tone = "" if signed > FLAT else " loss" if signed < -FLAT else " flat"
    return f'<td class="num{tone}">{_e(_signed(value))}</td>'


def _gain_row(g: Gain) -> str:
    cells = "".join(_cell(getattr(g, f), good) for _, f, good in GAIN_COLUMNS)
    return (
        f'<tr><th scope="row" class="who">{_e(g.name)}</th>{_value(g)}{cells}'
        f'<td class="num nowrap">{_e(_games(g.games_without, g.games_with))}</td>'
        f'<td class="num nowrap">{_e(_games(g.past_without, g.past_with))}</td>'
        f"<td>{_confidence(g.confidence)}</td></tr>"
    )


def _hint(h: Hint, *, named: bool) -> str:
    """One of the owner's hints; ``named`` says who is out, outside his own block."""
    said = f"When {h.out} is out, {h.gains} gains" if named else f"{h.gains} gains"
    note = f'<span class="dim">{_e(h.note)}</span>' if h.note else ""
    until = f'<span class="dim">until {_e(_day(h.until))}</span>' if h.until else ""
    return (
        f'<li><span class="tag t-trend">your hint</span><span>{_e(said)}</span>{note}{until}</li>'
    )


def _hints(hints: Sequence[Hint], *, named: bool) -> str:
    if not hints:
        return ""
    return f'<ul class="hints">{"".join(_hint(h, named=named) for h in hints)}</ul>'


def _chip_value(g: Gain) -> str:
    return _signed(g.shrunk, 2) if g.shrunk is not None else f"{_signed(g.minutes)} min"


def _chips(found: Beneficiaries) -> str:
    """His top gainers as chips with their value, low confidence muted; with no learned
    gain, his position backups as dashed chips."""
    if found.gains:
        return "".join(
            f'<span class="chip{" low" if g.confidence == "low" else ""}">{_e(g.name)}'
            f" <b>{_e(_chip_value(g))}</b></span>"
            for g in found.gains[:CHIPS]
        )
    if found.backups:
        return "".join(
            f'<span class="chip dashed">{_e(b.name)} <span class="dim">{_e(b.position or "")}'
            "</span></span>"
            for b in found.backups[:CHIPS]
        )
    return '<span class="dim">nobody listed</span>'


def _backups(found: Beneficiaries, backups: Sequence[Backup]) -> str:
    """The position backups as dashed chips, each with ``who_gains``'s line as its title,
    under the words that say where the map puts them."""
    if not backups:
        return ""
    if not found.gains:
        label = "No games without him yet. At his position:"
    elif found.backups_first:
        label = "Listed first, as every learned gain is of low confidence. At his position:"
    else:
        label = "Then, at his position:"
    items = "".join(
        f'<span class="chip dashed" title="{_e(found.line(b))}">{_e(b.name)} <span class="dim">'
        f"{_e(' · '.join(x for x in (b.position, f'{b.minutes:.1f} min') if x))}</span></span>"
        for b in backups
    )
    return f'<div class="backups"><span class="dim">{label}</span>{items}</div>'


def _regular(r: RegularView, *, team: str = "", open_: bool = False) -> str:
    """One regular as a folded row: who he is and his games, his top gainers; open, the
    whole table, his backups and the owner's hints. ``team`` names his team (a search)."""
    e = r.entry
    found = e.found
    games = f"missed {e.missed} of {e.missed + e.played} this season"
    if e.past_missed or e.past_played:
        games += f" · {e.past_missed} last season"
    pos = " · ".join(x for x in (e.position, team) if x)
    if not found.gains:  # basis "position": no sample
        table = f'<p class="note">No sample to learn from: {_e(found.note)}</p>'
    else:
        head = "".join(f'<th class="num">{c}</th>' for c, _, _ in GAIN_COLUMNS)
        rows = "".join(_gain_row(g) for g in found.gains)
        table = f"""<div class="table-wrap"><table class="gains">
<thead><tr><th>Teammate</th><th class="num">Value</th>{head}<th class="num">This season</th><th class="num">Last season</th><th>Confidence</th></tr></thead>
<tbody>{rows}</tbody></table></div>"""
    return f"""<details class="reg" id="{regular_id(r)}"{" open" if open_ else ""}><summary>
<span class="reg-who"><span class="dot c-{_e(e.confidence)}" title="{_e(e.confidence)} confidence"></span><strong>{_e(e.player)}</strong> <span class="dim">{_e(pos)}</span>
<span class="reg-games dim">{_e(games)}</span></span>
<span class="chips">{_chips(found)}</span></summary>
<div class="reg-body">{table}{_backups(found, found.backups)}{_hints(r.hints, named=False)}</div></details>"""


def _out_card(o: OutCard, top: float) -> str:
    a = o.absence
    yours = '<span class="tag t-trend">your player</span>' if a.yours else ""
    if a.may_miss:
        yours += '<span class="tag t-live">may miss</span>'
    why = f'<span class="out-why dim">{_e(a.reason)}</span>' if a.may_miss and a.reason else ""
    if o.regular is None:
        href = gains_href(a.team)
        body = '<span class="dim">Not in the who-gains map</span>'
        pos = a.team
    else:
        e = o.regular.entry
        href = gains_href(a.team, str(e.person_id))
        pos = " · ".join(x for x in (a.team, e.position) if x)
        bars = "".join(
            f'<span class="bar-row"><span>{_e(g.name)}</span><span class="gbar"><span class="'
            f'{_w(max(5, round(100 * max(g.shrunk or 0, 0) / top)))}"></span></span>'
            f'<span class="num">{_e(_chip_value(g))}</span></span>'
            for g in e.found.gains[:CHIPS]
        )
        body = bars or f'<span class="chips">{_chips(e.found)}</span>'
    return f"""<a class="out" href="{_e(href)}"><span class="out-h"><strong>{_e(a.player)}</strong>{yours}
<span class="dim">{_e(pos)}</span></span>{why}{body}</a>"""


def _out_tonight(g: GainsView) -> str:
    if not g.out_tonight:
        return ""
    top = max(
        (x.shrunk or 0 for o in g.out_tonight if o.regular for x in o.regular.entry.found.gains),
        default=0,
    )
    cards = "".join(_out_card(o, top or 1) for o in g.out_tonight)
    return f"""<section class="outs" aria-labelledby="out-h">
<h2 id="out-h" class="kicker">Out tonight <span class="dim">who the add calls saw out, and who may miss the next games</span></h2>
<div class="out-grid">{cards}</div></section>"""


def _finder(g: GainsView, current: TeamGains | None, q: str) -> str:
    teams = "".join(
        f'<a href="{_e(gains_href(t.team))}"'
        f"{' aria-current="page"' if t is current else ''}>{_e(t.team)}"
        f' <span class="n">{len(t.regulars)}</span></a>'
        for t in g.teams
    )
    return f"""<section class="finder" aria-label="Find a player or team">
<nav class="team-links" aria-label="Teams">{teams}</nav>
<form class="search" method="get" action="/gains" role="search"><label><span class="sr">Search players</span>
<input type="search" name="q" value="{_e(q)}" placeholder="Search any player, all teams"></label>
<button type="submit">Search</button></form></section>"""


def _gains_panel(g: GainsView, current: TeamGains | None, q: str, open_: str) -> str:
    """Every regular the search ``q`` matches, else the ``current`` team's; none without
    either."""
    if q:
        found = g.search(q)
        title, sub, extra = f"Matches for “{q}”", _s(len(found), "regular"), ""
        rows = "".join(_regular(r, team=t, open_=str(r.entry.person_id) == open_) for t, r in found)
        rows = rows or '<p class="note">No regular, gainer or backup matches that name.</p>'
    elif current is not None:
        title = current.team
        sub = f"{_s(len(current.regulars), 'regular')} · most games missed first"
        rows = "".join(_regular(r, open_=str(r.entry.person_id) == open_) for r in current.regulars)
        rows = rows or f'<p class="note">{NO_REGULAR}</p>'
        extra = _hints(current.hints, named=True)
    else:
        return ""
    return f"""<section class="panel team" aria-labelledby="team-h">
<div class="panel-head"><h2 id="team-h">{_e(title)}</h2><span class="dim">{_e(sub)}</span></div>
<div class="regs">{rows}</div>{extra}</section>"""


def gains(
    cp: Cockpit, g: GainsView, *, nonce: str, team: str = "", q: str = "", open_: str = ""
) -> str:
    """Who gains: the night's absences, then one NBA team (``team``, by default the first
    absent player's) or every regular a search (``q``) matches, a regular a folded row
    (``open_``: the person id of the one shown open), and the owner's hints marked as
    theirs."""
    if g.unreadable:
        state = '<p class="note bad">The who-gains map could not be read.</p>'
    elif not g.built:
        state = f'<p class="note">{NOT_BUILT}</p>'
    else:
        state = ""
    if g.hints_unreadable:
        state += '<p class="note bad">Your hints could not be read.</p>'
    built = f" · built {_when(g.computed_at, cp.now)}" if g.computed_at else ""
    head = f"""<div class="page-head"><h1>Who gains</h1>
<p class="dim">Two seasons of box scores · last season at half weight · value = 9-cat gain shrunk by sample{_e(built)}</p></div>"""
    q = q.strip()
    current = None if q else g.team(team)
    panel = _gains_panel(g, current, q, open_)
    unplaced = (
        '<section class="panel pad" aria-labelledby="unplaced-h"><h2 id="unplaced-h">Your other'
        ' hints</h2><p class="dim">The latest box scores don\'t show both players of these on one'
        f" team yet.</p>{_hints(g.unplaced, named=True)}</section>"
        if g.unplaced
        else ""
    )
    legend = (
        '<p class="legend dim"><span><span class="dot c-high"></span>high confidence</span>'
        '<span><span class="dot c-medium"></span>medium</span><span><span class="dot c-low">'
        "</span>low</span><span>Dashed chips: bench players at his position with no learned"
        " gain yet.</span></p>"
    )
    finder = _finder(g, current, q) if g.teams else ""
    body = head + state + _out_tonight(g) + finder + panel + unplaced + legend
    return _shell(cp, "Who gains: lineups cockpit", body, nonce, "gains")


# -- the page --------------------------------------------------------------------------------


def _shell(cp: Cockpit, title: str, body: str, nonce: str, here: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>{_e(title)}</title>
<style nonce="{nonce}">{CSS}</style></head>
<body>
{_topbar(cp, here)}
<main>{body}</main>
<script nonce="{nonce}">{JS}</script>
</body></html>"""


def message(title: str, text: str, nonce: str) -> str:
    """A bare page: a refused request or an error."""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="color-scheme" content="dark light">
<title>{_e(title)}</title><style nonce="{nonce}">{CSS}</style></head>
<body><main><p class="empty"><strong>{_e(title)}</strong><br>{_e(text)}</p></main></body></html>"""


JS = """
(function () {
  function busy() {
    var a = document.activeElement;
    if (a && a.form) return true;
    if (document.querySelector('details[open]')) return true;
    return Array.prototype.some.call(document.querySelectorAll('input[name=note]'),
      function (i) { return i.value !== i.defaultValue; });
  }
  var here = new URL(location.href);
  if (here.searchParams.has('auto')) {  // the owner's own reloads count as activity again
    here.searchParams.delete('auto');
    history.replaceState(null, '', here.toString());
  }
  setInterval(function () {
    if (busy()) return;
    var u = new URL(location.href);
    u.searchParams.set('auto', '1');  // the server's idle clock ignores its own reloads
    location.replace(u.toString());
  }, 60000);
})();
"""

CSS = """
:root {
  --bg: #0e1621; --panel: #142031; --panel-2: #192839; --inset: #0e1621; --line: #243448; --line-2: #2f425a;
  --text: #e7edf4; --muted: #8e9cb0; --accent: #f28c38; --accent-soft: #f6a764; --accent-ink: #1b0f04;
  --agree: #35c4a5; --agree-line: #35644f; --disagree: #f2688c; --disagree-soft: #f58aa6; --disagree-line: #5a3340;
  --warn: #f0b442; --blue: #9db9ec;
  --board: #0a111a; --board-line: #1d2b3c; --board-text: #eef3f8; --board-dim: #7f8ea3; --board-pill: #121d2a;
  --changed: rgba(242, 140, 56, .10); --radius: 14px;
  color-scheme: dark;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f4efe4; --panel: #fffcf6; --panel-2: #f8f2e6; --inset: #f4efe4; --line: #e3d9c6; --line-2: #d4c7ae;
    --text: #1c2531; --muted: #667183; --accent: #c4600f; --accent-soft: #a8520c; --accent-ink: #fff8f0;
    --agree: #0e8a71; --agree-line: #8fcabb; --disagree: #c52d59; --disagree-soft: #c52d59; --disagree-line: #e7a9bb;
    --warn: #9a6400; --blue: #2f5fb3;
    --changed: rgba(196, 96, 15, .09);
    color-scheme: light;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", "Segoe UI",
    Roboto, "Helvetica Neue", Arial, sans-serif;
  -webkit-font-smoothing: antialiased; font-variant-numeric: tabular-nums;
}
.dim { color: var(--muted); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
a { color: inherit; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 6px; }
h1, h2, h3, p { margin: 0; }

/* the top bar: ink in both schemes */
.bar { background: var(--board); color: var(--board-text); border-bottom: 1px solid var(--board-line); }
.bar .dim { color: var(--board-dim); }
.bar-in, main { max-width: 1180px; margin: 0 auto; padding-left: 28px; padding-right: 28px; }
.bar-in { padding-top: 12px; padding-bottom: 12px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px 24px; }
.bar-l { display: flex; align-items: center; gap: 24px; flex-wrap: wrap; }
.brand { display: inline-flex; align-items: center; gap: 8px; font-weight: 700; font-size: 17px; letter-spacing: -.01em; text-decoration: none; color: var(--board-text); }
.logo { color: #f28c38; }
.nav { display: flex; gap: 4px; }
.nav a { color: var(--board-dim); text-decoration: none; padding: 8px 12px; border-radius: 8px; font-weight: 600; font-size: 14px; }
.nav a:hover { color: var(--board-text); }
.nav a[aria-current] { color: var(--board-text); background: #192839; }
.pills { list-style: none; margin: 0 0 0 auto; padding: 0; display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 6px; font-size: 13px; }
.pill { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--board-line); background: var(--board-pill); }
.pill.mode-shadow { color: #f6a764; border-color: rgba(242, 140, 56, .45); background: rgba(242, 140, 56, .08); }
.pill.mode-live { color: #5fe0c1; border-color: rgba(53, 196, 165, .5); background: rgba(53, 196, 165, .1); }
.pill.bad { color: #f58aa6; border-color: rgba(242, 104, 140, .5); background: rgba(242, 104, 140, .08); }
.lamp { width: 8px; height: 8px; border-radius: 50%; background: #4b5a6e; flex: none; display: inline-block; }
.lamp.on { background: #35c4a5; }
.mode-shadow .lamp.on { background: #f28c38; }
.lamp.busy { background: #f0b442; }
.lamp.off { background: #f2688c; }
.lamp.none { background: transparent; border: 1px solid var(--muted); }
.alerts { max-width: 1180px; margin: 0 auto; padding: 0 28px 12px; }
.must-act { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.must-act li { padding: 10px 14px; border-radius: 10px; background: rgba(242, 104, 140, .12); border: 1px solid rgba(242, 104, 140, .45); font-size: 14px; }
.must-act strong { color: #ff9bb4; margin-right: 6px; }

main { padding-top: 24px; padding-bottom: 64px; display: flex; flex-direction: column; gap: 24px; }
.page-head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 8px 24px; }
.page-head h1 { font-size: 28px; font-weight: 650; letter-spacing: -.02em; line-height: 1.2; }
.page-head h1 .dim { font-weight: 500; }
.page-head p { font-size: 14px; margin-top: 2px; }
.crumb { font-size: 14px; margin-bottom: -12px; }
.crumb a { color: var(--muted); text-decoration: none; }
.crumb a:hover { color: var(--text); }
.panel { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
.panel.pad { padding: 16px 20px; display: flex; flex-direction: column; gap: 10px; }
.panel.pad h2 { font-size: 16px; }
.panel-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 12px; padding: 14px 20px; border-bottom: 1px solid var(--line); }
.panel-head h2 { font-size: 18px; font-weight: 650; }
.kicker { font-size: 13px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--accent); }
.kicker .dim { text-transform: none; letter-spacing: 0; font-weight: 500; margin-left: 8px; }
.todo { color: var(--accent-soft); font-weight: 600; }
.seg a[aria-current] .todo { color: inherit; }
.good { color: var(--agree); }
.bad { color: var(--disagree); }
.warn { color: var(--warn); font-weight: 600; }
.n { opacity: .7; font-size: 12px; margin-left: 2px; }

/* segmented links: filters and tabs */
.seg { display: flex; flex-wrap: wrap; gap: 4px; background: var(--inset); border: 1px solid var(--line-2); border-radius: 10px; padding: 3px; }
.seg a { min-height: 36px; display: inline-flex; align-items: center; gap: 4px; padding: 0 12px; border-radius: 8px; text-decoration: none; font-size: 14px; font-weight: 600; }
.seg a[aria-current] { background: var(--accent); color: var(--accent-ink); }
.seg a:not([aria-current]):hover { background: var(--panel-2); }
.tabs { background: var(--panel); }

/* tonight */
.needs { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }
.need { display: flex; flex-direction: column; gap: 4px; padding: 16px 18px; border-radius: var(--radius); background: var(--panel); border: 1px solid var(--line-2); text-decoration: none; }
.need-judge { border-color: var(--accent); background: var(--panel-2); }
a.need:hover { background: var(--panel-2); }
.need-k { font-size: 12px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; }
.need-judge .need-k { color: var(--accent); }
.need-src .need-k { color: var(--disagree-soft); }
.need-unread .need-k { color: var(--warn); }
.need-t { font-size: 17px; font-weight: 600; }
.need-judge .need-t { font-size: 20px; font-weight: 650; }
.need-s { color: var(--muted); font-size: 14px; overflow-wrap: anywhere; }
.numbers { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 1px; background: var(--line); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
.numbers > div { background: var(--panel); padding: 16px 18px; }
.big { font-size: 30px; font-weight: 650; line-height: 1.15; letter-spacing: -.02em; }
.big.hot { color: var(--accent); }
.numbers .dim { font-size: 13px; }
.league-table { min-width: 760px; }
.league-table th, .league-table td { padding: 12px; border-bottom: 0; border-top: 1px solid var(--line); vertical-align: top; }
.league-table thead th { font-size: 12px; text-transform: uppercase; letter-spacing: .06em; padding-top: 10px; padding-bottom: 10px; border-top: 0; }
.league-table th:first-child { padding-left: 20px; }
.league-table th[scope=row] { text-align: left; font-weight: 600; color: var(--text); font-size: 14px; }
.league-table th[scope=row] a { text-decoration: none; }
.league-table th[scope=row] a:hover { text-decoration: underline; }
.league-table tbody tr:hover { background: var(--panel-2); }
.league-table tr.quiet { opacity: .6; }
.sub { display: block; color: var(--muted); font-size: 12px; font-weight: 400; }
.in { color: var(--agree); font-weight: 650; }
.count { display: inline-block; min-width: 28px; text-align: center; padding: 2px 8px; border-radius: 999px; background: color-mix(in srgb, var(--accent) 15%, transparent); color: var(--accent-soft); font-weight: 700; }
.go { width: 56px; padding-right: 20px !important; }
.go a { display: inline-flex; width: 36px; height: 36px; align-items: center; justify-content: center; border-radius: 8px; color: var(--muted); }
.go a:hover { background: var(--panel); color: var(--text); }
.sources-line { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; font-size: 14px; }
.sources-line h2 { font-size: 13px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
.src-i { display: inline-flex; align-items: center; gap: 6px; }
.src-i.bad .dim { color: var(--disagree-soft); }

/* tags */
.tags { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; font-size: 12px; }
.tag { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; line-height: 1.5; white-space: nowrap; vertical-align: middle; }
.kind { padding: 2px 8px; border-radius: 999px; font-weight: 700; letter-spacing: .04em; }
.k-add { color: var(--agree); background: color-mix(in srgb, var(--agree) 14%, transparent); }
.k-lineup { color: var(--blue); background: color-mix(in srgb, var(--blue) 15%, transparent); }
.t-dry { color: var(--muted); border: 1px solid var(--line-2); }
.t-saved { color: var(--agree); border: 1px solid var(--agree-line); }
.t-live { color: var(--warn); border: 1px solid color-mix(in srgb, var(--warn) 55%, transparent); }
.t-bad { color: var(--disagree); border: 1px solid var(--disagree-line); }
.t-sure { color: var(--warn); border: 1px solid var(--warn); }
.t-trend { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }

/* one league */
.split { display: flex; flex-wrap: wrap; gap: 20px; align-items: flex-start; }
.main-col { flex: 999 1 600px; min-width: 0; display: flex; flex-direction: column; gap: 16px; }
.side-col { flex: 1 1 280px; min-width: 0; display: flex; flex-direction: column; gap: 12px; }
.box { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 16px 18px; display: flex; flex-direction: column; gap: 8px; font-size: 14px; }
.box h2 { font-size: 13px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
.box .dim { font-size: 13px; }
.meter { display: flex; gap: 4px; }
.pip { flex: 1; height: 8px; border-radius: 4px; background: var(--line); }
.pip.on { background: var(--agree); }
.meter.full .pip.on { background: var(--warn); }
.problems { margin: 0; padding-left: 18px; color: var(--warn); }
.note { padding: 12px 16px; border-radius: 10px; background: var(--panel); border: 1px solid var(--line); color: var(--muted); font-size: 14px; }
.note.bad { color: var(--disagree); }
.drops { list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 8px; }
.drops li { display: flex; flex-direction: column; padding: 6px 14px; border-radius: 12px; border: 1px solid var(--line-2); }
.drops .who { font-weight: 600; }
.drops .dim { font-size: 12px; }
.src-health { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.src-health li { display: flex; flex-direction: column; gap: 2px; }
.src-health .who { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.src-health li.bad .said { color: var(--disagree); }
.src-health .dim { font-size: 12.5px; }

/* a decision card */
.card { background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
.card.is-agree { border-color: var(--agree-line); }
.card.is-disagree { border-color: var(--disagree-line); }
.card-in { padding: 16px 20px 0; display: flex; flex-direction: column; gap: 12px; }
.noadd .card-in, .claims .card-in { padding-bottom: 16px; }
.card-head { display: flex; flex-direction: column; gap: 6px; }
.card-head h2 { font-size: 20px; font-weight: 650; letter-spacing: -.01em; line-height: 1.3; }
.flag { padding: 8px 12px; border-radius: 9px; font-size: 13.5px; background: color-mix(in srgb, var(--warn) 13%, transparent); }
.flag.soft { background: var(--panel-2); color: var(--muted); }
.reasons { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 14px; }
.reasons .full { display: block; color: var(--muted); font-size: 12.5px; }
.moves, .moves ol { list-style: none; margin: 0; padding: 0; }
.moves { display: flex; flex-direction: column; gap: 6px; }
.group li + li { margin-top: 6px; }
.move { display: grid; grid-template-columns: 24px minmax(150px, 1fr) 130px minmax(0, 2fr); gap: 10px; align-items: baseline; font-size: 14px; }
.arrow { font-weight: 700; text-align: center; }
.m-sit .arrow { color: var(--disagree-soft); }
.m-start .arrow { color: var(--agree); }
.m-shift .arrow, .m-il .arrow { color: var(--warn); }
.who { font-weight: 600; }
.slots { display: inline-flex; align-items: center; gap: 6px; }
.to { color: var(--muted); margin: 0 4px; }
.slot { display: inline-block; min-width: 34px; padding: 0 6px; border-radius: 6px; text-align: center; font-size: 12.5px; font-weight: 650; border: 1px solid var(--line-2); }
.slot.s-BN { color: var(--muted); border-style: dashed; }
.slot.s-IL, .slot.s-ILp { color: var(--disagree); }
.why { color: var(--muted); }
.older { font-size: 13px; color: var(--muted); font-style: italic; }
.advice { margin: 0; padding: 12px 16px; border-radius: 10px; background: var(--panel-2); font-size: 14px; }
.advice span { display: block; font-size: 12px; font-weight: 650; color: var(--muted); }
.aside { font-size: 13px; color: var(--muted); }
.reason { font-size: 15px; line-height: 1.6; max-width: 80ch; }
.matchup { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; }
.side { background: var(--inset); border: 1px solid var(--agree-line); border-radius: 12px; padding: 14px 16px; display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.side-out { border-color: var(--disagree-line); }
.side-none { border-color: var(--line-2); }
.role { font-size: 12px; font-weight: 700; letter-spacing: .08em; color: var(--agree); }
.side-out .role { color: var(--disagree-soft); }
.side-name { font-size: 18px; font-weight: 650; }
.where { font-size: 13px; color: var(--muted); font-weight: 500; }
.line { font-size: 14px; }
.line.dim, .news { font-size: 13px; color: var(--muted); }
.trend { font-size: 12px; font-weight: 650; }
.t-up { color: var(--agree); }
.t-down { color: var(--disagree); }
.srcs { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 14px; }
.source { display: grid; grid-template-columns: 16px auto minmax(0, 1fr); gap: 4px 10px; align-items: baseline; }
.source .says { color: var(--muted); overflow-wrap: anywhere; }
.src-by { display: inline-flex; flex-wrap: wrap; gap: 4px 6px; align-items: baseline; }
.src-by a { color: var(--accent); }
.kind-s { font-size: 11px; font-weight: 650; color: var(--muted); text-transform: uppercase; letter-spacing: .05em; }
.tick { color: var(--agree); font-weight: 700; }
.cross { color: var(--disagree); font-weight: 700; }
details > summary { cursor: pointer; }
.acted { font-size: 14px; }
.acted summary { color: var(--muted); font-weight: 600; }
.acted h3 { margin: 12px 0 6px; font-size: 12.5px; font-weight: 650; color: var(--muted); }
.evidence ul { margin: 0; padding-left: 18px; }
.history { font-size: 13px; }
.posts ul { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
.post { padding: 10px 14px; border-left: 3px solid var(--line-2); background: var(--panel-2); border-radius: 0 10px 10px 0; }
.post-by { display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: 13px; align-items: baseline; }
.post-by a { margin-left: auto; color: var(--accent); font-size: 12.5px; }
.post blockquote { margin: 4px 0 0; font-size: 13.5px; overflow-wrap: anywhere; }
.roster summary { display: inline-flex; align-items: center; gap: 6px; min-height: 40px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--line-2); font-size: 14px; }
.roster[open] summary { margin-bottom: 8px; }
.table-wrap { overflow-x: auto; position: relative; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; font-weight: 600; color: var(--muted); font-size: 12px; padding: 6px 8px; }
td, tbody th { padding: 6px 8px; border-top: 1px solid var(--line); }
tbody th { color: var(--text); font-weight: 500; font-size: 13px; }
th.num, td.num { text-align: right; }
tr.changed td, tr.changed th { background: var(--changed); font-weight: 600; }
.c-slot { white-space: nowrap; }
.lock { font-size: 11px; color: var(--muted); border: 1px solid var(--line-2); border-radius: 4px; padding: 0 4px; margin-left: 4px; }
.status { font-size: 11.5px; font-weight: 700; padding: 1px 6px; border-radius: 5px; }
.st-out { color: var(--disagree); background: color-mix(in srgb, var(--disagree) 14%, transparent); }
.st-doubt { color: var(--warn); background: color-mix(in srgb, var(--warn) 16%, transparent); }
.judge-bar { margin: 0 -20px; padding: 12px 20px; border-top: 1px solid var(--line); background: var(--panel-2); display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; justify-content: space-between; }
.judge { display: flex; flex-wrap: wrap; gap: 8px; flex: 1 1 420px; }
.judge button { min-height: 40px; padding: 0 14px; border-radius: 8px; font: inherit; font-size: 14px; font-weight: 600; cursor: pointer; border: 1px solid var(--line-2); background: transparent; color: var(--text); }
.b-agree:hover, .b-agree[aria-pressed] { border-color: var(--agree); color: var(--agree); }
.b-agree[aria-pressed] { background: color-mix(in srgb, var(--agree) 16%, transparent); }
.b-disagree:hover, .b-disagree[aria-pressed] { border-color: var(--accent); color: var(--accent); }
.b-disagree[aria-pressed] { background: color-mix(in srgb, var(--accent) 16%, transparent); }
.note-in { flex: 1 1 180px; display: flex; }
.note-in input { flex: 1; min-width: 0; min-height: 40px; font: inherit; font-size: 14px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--line-2); background: var(--inset); color: var(--text); }
.verdict { display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline; font-size: 13px; }
.v-agree strong { color: var(--agree); }
.v-disagree strong { color: var(--accent); }
.vnote { flex-basis: 100%; color: var(--muted); }

/* history */
.hrow + .hrow { border-top: 1px solid var(--line); }
.hrow summary { display: grid; grid-template-columns: 96px minmax(0, 1fr) auto; gap: 16px; align-items: baseline; padding: 12px 20px; list-style: none; }
.hrow summary::-webkit-details-marker { display: none; }
.hrow summary:hover { background: var(--panel-2); }
.hrow .d { color: var(--muted); font-size: 13px; }
.hrow .dim { font-size: 13px; }
.hbody { padding: 4px 20px 0; display: flex; flex-direction: column; gap: 10px; }

/* who gains */
.outs { display: flex; flex-direction: column; gap: 12px; }
.out-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }
.out { display: flex; flex-direction: column; gap: 10px; padding: 14px 16px; border-radius: var(--radius); background: var(--panel); border: 1px solid var(--line-2); text-decoration: none; }
.out:hover { background: var(--panel-2); }
.out-h { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.out-h strong { font-size: 16px; font-weight: 650; }
.out-h .dim { margin-left: auto; font-size: 12px; }
.out-why { font-size: 12px; overflow-wrap: anywhere; }
.bar-row { display: grid; grid-template-columns: 1fr 56px 52px; align-items: center; gap: 10px; font-size: 14px; }
.gbar { height: 6px; background: var(--line); border-radius: 3px; overflow: hidden; }
.gbar span { display: block; height: 100%; border-radius: 3px; background: var(--agree); }
.bar-row .num { text-align: right; font-weight: 600; color: var(--agree); }
.finder { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }
.team-links { display: flex; flex-wrap: wrap; gap: 6px; flex: 1 1 520px; }
.team-links a { min-height: 36px; display: inline-flex; align-items: center; padding: 0 10px; border-radius: 8px; background: var(--panel); border: 1px solid var(--line-2); text-decoration: none; font-size: 13px; font-weight: 600; }
.team-links a[aria-current] { background: var(--accent); color: var(--accent-ink); border-color: var(--accent); }
.search { display: flex; gap: 6px; flex: 0 1 360px; }
.search label { flex: 1; display: flex; }
.search input { flex: 1; min-width: 0; min-height: 40px; padding: 0 12px; border-radius: 10px; border: 1px solid var(--line-2); background: var(--panel); color: var(--text); font: inherit; }
.search button { min-height: 40px; padding: 0 14px; border-radius: 10px; border: 1px solid var(--line-2); background: var(--panel-2); color: var(--text); font: inherit; font-weight: 600; cursor: pointer; }
.reg + .reg { border-top: 1px solid var(--line); }
.reg summary { display: grid; grid-template-columns: minmax(200px, 1.1fr) minmax(0, 2.4fr); gap: 8px 16px; align-items: center; padding: 12px 20px; }
.reg summary:hover { background: var(--panel-2); }
.reg-who { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 8px; min-width: 0; }
.reg-who .dim { font-size: 12px; }
.reg-games { flex-basis: 100%; font-size: 13px; }
.reg[open] summary { background: var(--panel-2); }
.reg-body { padding: 4px 20px 20px; display: flex; flex-direction: column; gap: 14px; background: var(--panel-2); }
.chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chip { display: inline-flex; align-items: center; gap: 8px; padding: 4px 10px; border-radius: 999px; font-size: 13px; background: var(--inset); border: 1px solid var(--agree-line); }
.chip b { font-weight: 650; color: var(--agree); }
.chip.low { border-color: var(--line-2); }
.chip.low b { color: var(--muted); }
.chip.dashed { background: transparent; border: 1px dashed var(--line-2); }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex: none; }
.c-high { background: var(--agree); }
.c-medium { background: var(--warn); }
.c-low { border: 1px solid var(--muted); }
.gains { min-width: 760px; }
.gains td.val { font-weight: 650; color: var(--agree); }
.gains td.loss { color: var(--disagree); }
.gains td.flat { color: var(--muted); }
.backups { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; }
.hints { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 14px; }
.team > .hints { padding: 12px 20px; border-top: 1px solid var(--line); }
.hints li { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
.legend { display: flex; flex-wrap: wrap; gap: 16px; align-items: center; font-size: 13px; }
.legend > span { display: inline-flex; align-items: center; gap: 6px; }
.nowrap { white-space: nowrap; }
.empty { margin: 40px 0; padding: 32px; text-align: center; color: var(--muted); border: 1px dashed var(--line-2); border-radius: var(--radius); }

@media (max-width: 720px) {
  .bar-in, main, .alerts { padding-left: 16px; padding-right: 16px; }
  .page-head h1 { font-size: 24px; }
  .move { grid-template-columns: 24px 1fr; }
  .move .slots, .move .why { grid-column: 2; }
  .hrow summary { grid-template-columns: 1fr auto; }
  .hrow .what { grid-column: 1 / -1; grid-row: 2; }
  .reg summary { grid-template-columns: 1fr; }
  .card-in { padding-left: 16px; padding-right: 16px; }
  .judge-bar { margin: 0 -16px; padding-left: 16px; padding-right: 16px; }
  .league-table { min-width: 0; }
  .league-table thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
  .league-table tbody tr { display: grid; grid-template-columns: 1fr auto auto; column-gap: 8px; border-top: 1px solid var(--line); padding: 10px 0; }
  .league-table tbody th, .league-table tbody td { border-top: 0; padding: 2px 12px; }
  .league-table tbody th[scope=row] { grid-column: 1; grid-row: 1; padding-left: 16px; }
  .league-table tbody td.num { grid-column: 2; grid-row: 1; }
  .league-table tbody td.go { grid-column: 3; grid-row: 1; padding-right: 16px; }
  .league-table tbody td:nth-child(2), .league-table tbody td:nth-child(3) { grid-column: 1 / -1; padding-left: 16px; }
  .league-table tbody td[colspan] { grid-column: 1 / -1; padding-left: 16px; }
}
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
""" + "".join(f".w-{n} {{ width: {n}%; }}" for n in range(0, 101, 5))
