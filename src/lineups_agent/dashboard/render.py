"""The cockpit's HTML: view models in, one page out. Three pages: every league as a tile
(``home``), one league (``league``) and who gains when a regular is out (``gains``). Every
decision reads as the action the agent took,
tagged "Dry run" when it only skipped the Yahoo step (shadow).

Every value from the model goes through ``_e`` (``html.escape``). One inline stylesheet,
system fonts only, nothing from the network, and a few lines of progressive JavaScript
(a reload every minute while nothing is being typed or opened), none of it needed to judge.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from html import escape

from lineups_agent.dashboard.model import (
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
    LineupSave,
    MoveView,
    Outcome,
    PostView,
    RegularView,
    RowView,
    Side,
    SourceHealthView,
    SourceView,
    Supervised,
    TeamGains,
)
from lineups_agent.engine.hints import Hint
from lineups_agent.models import Backup, Beneficiaries, Gain

ARROWS = {"sit": "↓", "start": "↑", "shift": "↔", "il": "⇄"}
MOVE_WORDS = {"sit": "benched", "start": "started", "shift": "moved", "il": "IL swap"}
OUTCOME_TAGS: dict[Outcome, tuple[str, str]] = {
    "dry_run": ("Dry run", "t-dry"),
    "on_yahoo": ("On Yahoo", "t-saved"),
    "rejected": ("Yahoo rejected", "t-bad"),
    "unconfirmed": ("Unconfirmed", "t-live"),
    "not_sent": ("Not sent", "t-live"),
}
OUT_STATUSES = frozenset({"O", "INJ", "OUT", "SUSP", "NA"})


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


def league_href(account: str, league: str) -> str:
    return f"/league/{account}/{league}"


# -- header --------------------------------------------------------------------------------


def _lamp(state: str) -> str:
    return {"ok": "on", "running": "on", "busy": "busy"}.get(state, "off")


def _header(h: Header, now: datetime) -> str:
    if h.error is not None:
        return (
            '<header class="board"><div class="board-in"><h1>Lineups cockpit</h1>'
            f'<p class="board-error">Status could not be read: {_e(h.error)}</p></div></header>'
        )
    daemon = h.daemon
    if h.daemon_detail:
        daemon += f": {h.daemon_detail}"
    beat = f" {_ago(h.heartbeat_age_s)}" if h.heartbeat_age_s is not None else ""
    logins = "".join(
        f'<span class="pair"><span class="lamp {_lamp(lg.result or "")}"></span>'
        f'<span class="v">{_e(lg.account)}</span><span class="dim">{_e(_login_word(lg.result))}'
        f"{_e(' · ' + _when(lg.at, now)) if lg.at else ''}</span></span>"
        for lg in h.logins
    )
    pages = "".join(
        f'<span class="pair"><span class="v num">{n}</span><span class="dim">{_e(a)}</span></span>'
        for a, n in h.pages
    )
    watch = (
        f'<span class="pair"><span class="v num">{_e(_when(h.last_watch_at, now))}</span>'
        f'<span class="dim">{_e((h.last_watch_result or "").replace("_", " "))}</span></span>'
        if h.last_watch_at
        else '<span class="dim">no pass yet</span>'
    )
    alerts = "".join(
        f"<li><strong>{_e(a.title)}</strong> {_e(a.body)}"
        f' <span class="dim">{_e(_when(a.at, now))}</span></li>'
        for a in h.must_act
    )
    quiet = (
        f'<p class="quiet">{h.other_alerts} other alert{"s" if h.other_alerts != 1 else ""}'
        " in the last 24 hours, none needing you</p>"
        if h.other_alerts
        else ""
    )
    must = f'<ul class="must-act" role="alert">{alerts}</ul>' if alerts else ""
    return f"""<header class="board"><div class="board-in">
<div class="board-top">
<h1><a href="/">Lineups cockpit</a></h1>
<ul class="lights">
<li class="mode mode-{_e(h.mode)}"><span class="lamp on"></span>{_e(h.mode)}</li>
<li><span class="dim">adds</span> {_e(h.adds_mode)}</li>
<li><span class="lamp {_lamp(h.daemon)}"></span>daemon {_e(daemon)}<span class="dim">{_e(beat)}</span></li>
</ul>
</div>
<dl class="stats">
<div><dt>Last lineup pass</dt><dd>{logins}</dd></div>
<div><dt>Claude calls today</dt><dd><span class="v num">{h.claude_used}</span><span class="of">of {h.claude_cap}</span></dd></div>
<div><dt>Yahoo pages today</dt><dd>{pages}<span class="of">of {h.page_cap} each</span></dd></div>
<div><dt>Last adds watch</dt><dd>{watch}</dd></div>
</dl>
{must}{quiet}
</div></header>"""


def _login_word(result: str | None) -> str:
    if result is None:
        return "no pass yet"
    return {"ok": "logged in", "needs_login": "login needed"}.get(result, result.replace("_", " "))


# -- cards ---------------------------------------------------------------------------------


def _state_class(verdict: Judged | None) -> str:
    return "todo" if verdict is None else verdict.verdict


def _verdict_line(v: Judged | None, now: datetime) -> str:
    if v is None:
        return ""
    word = "You agreed" if v.verdict == "agree" else "You'd do it differently"
    note = f'<span class="note">{_e(v.note)}</span>' if v.note else ""
    return (
        f'<p class="verdict v-{_e(v.verdict)}"><strong>{word}</strong>'
        f'<span class="dim">{_e(_when(v.at, now))}</span>{note}</p>'
    )


def _judge(card: Card, back: str) -> str:
    v = card.verdict
    pressed = {"agree": "", "disagree": ""}
    if v is not None:
        pressed[v.verdict] = ' aria-pressed="true"'
    return f"""<form class="judge" method="post" action="/verdict">
<input type="hidden" name="key" value="{_e(card.key)}">
<input type="hidden" name="back" value="{_e(back)}">
<button class="b-agree" name="verdict" value="agree"{pressed["agree"]}>Agree</button>
<button class="b-disagree" name="verdict" value="disagree"{pressed["disagree"]}>I'd do it differently</button>
<label class="note-in"><span class="sr">Note</span><input name="note" maxlength="500" placeholder="Note, optional" value="{_e(v.note if v else "")}"></label>
</form>"""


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
    """The moves, each player who sits grouped with the one who takes his slot, and each
    IL swap's two players together."""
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


def _roster(rows: Sequence[RowView]) -> str:
    body = "".join(
        f'<tr class="{"changed" if r.changed else ""}">'
        f'<td class="c-slot">{_slot(r.before)}</td>'
        f'<td class="c-slot">{_slot(r.after)}</td>'
        f'<td class="c-name">{_e(r.name)}{" <span class=lock>locked</span>" if r.locked else ""}</td>'
        f"<td>{_e(r.team)}</td><td>{_game(r)}</td><td>{_status(r.status)}</td>"
        f'<td class="num">{_e(r.rank if r.rank is not None else "")}</td></tr>'
        for r in rows
    )
    changed = sum(1 for r in rows if r.changed)
    return f"""<details class="roster"><summary>Roster before and after
<span class="dim">{len(rows)} players, {changed} changed</span></summary>
<div class="table-wrap"><table>
<thead><tr><th>Before</th><th>After</th><th>Player</th><th>Team</th><th>Game</th><th>Status</th><th class="num">Rank</th></tr></thead>
<tbody>{body}</tbody></table></div></details>"""


def _tag(outcome: Outcome) -> str:
    word, cls = OUTCOME_TAGS[outcome]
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


def add_words(add: str, drop: str | None) -> str:
    return f"Added {add}, dropped {drop}" if drop else f"Added {add} into an open spot"


def _card_head(card: Card, title: str, count: str, now: datetime) -> str:
    verb = "set" if isinstance(card, LineupCard) else "decided"
    return f"""<header class="card-head">
<div><h3>{_e(title)}</h3>
<p class="meta"><span>for {_e(_day(card.fdate))}</span><span>{verb} {_e(_when(card.at, now))}</span><span>{_e(count)}</span></p></div>
<p class="tags">{_tag(card.outcome)}</p>
</header>"""


def _lineup_card(c: LineupCard, back: str, now: datetime) -> str:
    n = len(c.moves)
    parts = [_card_head(c, lineup_words(c.moves), _s(n, "change"), now)]
    if c.replaced_judged is not None and c.verdict is None:
        word = "agreed with" if c.replaced_judged.verdict == "agree" else "disagreed with"
        parts.append(
            f'<p class="flag">This lineup replaces the one you {word}. Judge it again.</p>'
        )
    elif c.replaced:
        parts.append(
            f'<p class="flag soft">Replaces {_s(c.replaced, "earlier lineup")} for this date.</p>'
        )
    parts.append(_moves(c.moves))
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
        parts.append(_roster(c.rows))
    parts.append(_verdict_line(c.verdict, now))
    parts.append(_judge(c, back))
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


def _side(s: Side | None, role: str, now: datetime) -> str:
    if s is None:
        word = "Open roster spot" if role == "drop" else "Not in what Claude saw"
        return f'<div class="side side-{role} side-none"><p class="role">{role}</p><p class="dim">{word}</p></div>'
    where = " ".join(_e(x) for x in (s.team, s.where) if x)
    lines = []
    if s.news:
        lines.append(f'<p class="news">{_e(s.news)}</p>')
    if s.tonight:
        lines.append(f'<p class="line"><span class="dim">Tonight</span> {_e(s.tonight)}</p>')
    lines += [_bbm(b, now) for b in s.bbm]
    if s.opponent or s.tip:
        tip = f" {_e(_when(s.tip, now))}" if s.tip else ""
        lines.append(
            f'<p class="line"><span class="dim">Next game</span> {_e(s.opponent or "")}{tip}</p>'
        )
    rostered = f"<div><dt>Rostered</dt><dd>{_rostered(s)}</dd></div>" if role == "add" else ""
    return f"""<div class="side side-{role}"><p class="role">{role}</p>
<p class="side-name">{_e(s.name)} {_status(s.status)}</p><p class="dim where">{where}</p>
<dl class="ranks"><div><dt>Season</dt><dd class="num">{_rank(s.rank_season)}</dd></div>
<div><dt>Last 14</dt><dd class="num">{_rank(s.rank_l14)}</dd></div>{rostered}</dl>
{"".join(lines)}</div>"""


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


SOURCE_WORDS = {"post": "Post", "web": "Web page", "projection": "Projection"}


def _source(s: SourceView, now: datetime) -> str:
    when = f'<span class="dim">{_e(_when(s.at, now))}</span>' if s.at else ""
    unverified = "" if s.verified else '<span class="tag t-bad">Not verified</span>'
    title = f'<span class="dim">{_e(s.title)}</span>' if s.title else ""
    link = (
        f'<a href="{_e(s.url)}" target="_blank" rel="noopener noreferrer">Open</a>' if s.url else ""
    )
    return (
        f'<li class="source{"" if s.verified else " unverified"}"><p class="post-by">'
        f'<span class="kind">{_e(SOURCE_WORDS.get(s.kind, s.kind))}</span>'
        f"<strong>{_e(s.by)}</strong>{title}{when}{unverified}{link}</p>"
        f"<blockquote>{_e(s.says)}</blockquote></li>"
    )


def _sources(c: AddCard, now: datetime) -> str:
    if c.sources is None:
        return '<p class="older">Recorded before sources were kept.</p>'
    if not c.sources:
        return '<p class="flag">No source cited.</p>'
    items = "".join(_source(s, now) for s in c.sources)
    return f'<div class="posts sources"><h4>Sources</h4><ul>{items}</ul></div>'


def _event(e: EventView) -> str:
    line = f"<li><strong>{_e(e.player)}</strong> {_e(e.team)}: {_e(e.reason)}"
    if e.history:
        basis = f", {_e(e.basis)}" if e.basis else ""
        line += (
            f'<p class="history"><span class="dim">Minutes history, our own box scores'
            f"{basis}:</span> {_e(e.history)}</p>"
        )
    return line + "</li>"


def _inputs(c: AddCard, now: datetime) -> str:
    i = c.inputs
    if i is None:
        if not c.evidence:
            return ""
        items = "".join(f"<li>{_e(x)}</li>" for x in c.evidence)
        return f'<div class="evidence"><h4>Events</h4><ul>{items}</ul></div>'
    out = [
        '<div class="matchup">' + _side(i.add, "add", now) + _side(i.drop, "drop", now) + "</div>"
    ]
    if i.events:
        trending = '<span class="tag t-trend">Trending on Yahoo</span>' if i.trending else ""
        items = "".join(_event(e) for e in i.events)
        out.append(
            f'<div class="evidence"><h4>What it acted on {trending}</h4><ul>{items}</ul></div>'
        )
    if i.posts:
        out.append(
            f'<div class="posts"><h4>Posts Claude read</h4><ul>'
            f"{''.join(_post(p, now) for p in i.posts)}</ul></div>"
        )
    out.append(
        f'<p class="aside">Claude chose from {_s(i.offered, "free agent")}'
        f"{', with an open roster spot' if i.open_spot else ''}.</p>"
    )
    return "".join(out)


def _add_card(c: AddCard, back: str, now: datetime) -> str:
    sure = [f"{c.confidence} confidence"] if c.confidence else []
    if c.horizon_days:
        sure.append(f"for about {_s(c.horizon_days, 'day')}")
    title = add_words(c.add.name, c.drop.name if c.drop else None)
    parts = [_card_head(c, title, ", ".join(sure) or "roto add", now)]
    if c.outcome in ("rejected", "unconfirmed", "not_sent") and c.result:
        parts.append(f'<p class="flag">Yahoo: {_e(c.result)}</p>')
    if c.reason:
        parts.append(f'<p class="reason">{_e(c.reason)}</p>')
    if c.drop and c.drop_reason:
        parts.append(
            f'<p class="aside"><strong>Drop {_e(c.drop.name)}:</strong> {_e(c.drop_reason)}</p>'
        )
    parts.append(_sources(c, now))
    parts.append(_inputs(c, now))
    parts.append(_verdict_line(c.verdict, now))
    parts.append(_judge(c, back))
    return _article(c, parts)


def _article(c: Card, parts: Iterable[str]) -> str:
    return (
        f'<article class="card is-{_state_class(c.verdict)}" id="{card_id(c.key)}">'
        f"{''.join(parts)}</article>"
    )


# -- home: every league as a tile ----------------------------------------------------------


def _night_title(cp: Cockpit) -> tuple[str, date]:
    night = cp.night.fdate or cp.today
    if night == cp.today:
        return "Tonight", night
    if night == cp.today - timedelta(days=1):
        return "Last night", night
    return "The latest night", night


def _league_links(views: Sequence[LeagueView], anchor: str = "") -> str:
    if not views:
        return ""
    links = "".join(
        f'<a href="{_e(league_href(v.account, v.league))}{anchor}">{_e(v.name)}</a>' for v in views
    )
    return f'<span class="links">{links}</span>'


def _dry(outcomes: Sequence[Outcome]) -> str:
    """The dry-run tag for a figure: every action in it a dry run, or some."""
    dry = sum(1 for o in outcomes if o == "dry_run")
    if not dry:
        return ""
    word = "Dry run" if dry == len(outcomes) else f"{dry} dry run"
    return f'<span class="tag t-dry">{word}</span>'


def _digest(cp: Cockpit) -> str:
    title, night = _night_title(cp)
    n = cp.night
    if n.last_at is not None:
        result = (n.last_result or "").replace("_", " ")
        watch = f'<span class="dim">the last at {_e(_when(n.last_at, cp.now))}: {_e(result)}</span>'
    else:
        watch = '<span class="dim">none yet</span>'
    adding = [v for v in cp.leagues if v.adds]
    adds = [c for v in adding for c in v.adds]
    changing = [v for v in cp.leagues if v.lineup]
    nexts = [v.lineup[0] for v in changing]
    moves = sum(len(c.moves) for c in nexts)
    judging = [v for v in cp.leagues if v.rate.to_judge]
    unread = [v for v in cp.leagues if v.unread]
    rows = (
        ("Watch passes", f'<a class="n" href="#roto">{n.passes}</a>{watch}'),
        (
            "Adds",
            f'<span class="n{" hot" if adds else ""}">{len(adds)}</span>'
            + _dry([c.outcome for c in adds])
            + _league_links(adding, "#adds"),
        ),
        (
            "Lineup changes",
            f'<span class="n">{moves}</span>{_dry([c.outcome for c in nexts])}'
            f'<span class="dim">in {_s(len(changing), "league")}</span>'
            + _league_links(changing, "#lineup"),
        ),
        ("Not judged yet", f'<span class="n">{cp.to_judge()}</span>{_league_links(judging)}'),
        (
            "Could not read",
            f'<span class="n{" bad" if unread else ""}">{len(unread)}</span>'
            + _league_links(unread, "#adds"),
        ),
    )
    cells = "".join(f"<div><dt>{label}</dt><dd>{value}</dd></div>" for label, value in rows)
    return f"""<section class="tonight" aria-labelledby="tonight">
<h2 id="tonight">{title}<span class="when">{_e(_long_day(night))}</span></h2>
<dl class="digest">{cells}</dl>
</section>"""


def _add_call(v: LeagueView) -> str:
    if v.adds:
        top = v.adds[0]
        drop = f"dropped {_e(top.drop.name)}" if top.drop else "into an open spot"
        more = (
            f'<span class="more">+{_e(_s(len(v.adds) - 1, "more add"))}</span>'
            if len(v.adds) > 1
            else ""
        )
        return (
            '<div class="call call-add"><span class="lamp on" aria-hidden="true"></span>'
            f'<p class="call-main">Added <strong>{_e(top.add.name)}</strong></p>'
            f'<p class="call-sub">{drop}{more}{_tag(top.outcome)}</p></div>'
        )
    why = v.no_adds[0].plain if v.no_adds else "the watch made no call here"
    tone = " call-bad" if v.unread else ""
    return (
        f'<div class="call call-none{tone}"><span class="lamp" aria-hidden="true"></span>'
        f'<p class="call-main">No add</p><p class="call-sub">{_e(why)}</p></div>'
    )


def _lineup_line(v: LeagueView) -> str:
    if not v.lineup:
        return '<span class="dim">no changes</span>'
    first = v.lineup[0]
    later = len(v.lineup) - 1
    extra = f' <span class="dim">+{_e(_s(later, "later date"))}</span>' if later else ""
    dry = " " + _tag("dry_run") if first.outcome == "dry_run" else ""
    return f"{_e(_s(len(first.moves), 'change'))} for {_e(_day(first.fdate))}{extra}{dry}"


def _tile(v: LeagueView) -> str:
    if v.unread:
        tone = "unread"
    elif v.adds:
        tone = "add"
    elif v.rate.to_judge:
        tone = "judge"
    else:
        tone = "quiet"
    teams = f'<span class="teams">{_e(v.teams)} teams</span>' if v.teams else ""
    pct = v.rate.pct
    agreed = f"{pct}%" if pct is not None else '<span class="dim">none judged</span>'
    judge = f'<span class="todo">{v.rate.to_judge}</span>' if v.rate.to_judge else "0"
    return f"""<li><a class="tile tone-{tone}" href="{_e(league_href(v.account, v.league))}">
<div class="tile-head"><h3>{_e(v.name)}</h3>{teams}</div>
{_add_call(v) if v.roto else ""}
<dl class="facts">
<div class="wide"><dt>Lineup</dt><dd>{_lineup_line(v)}</dd></div>
<div><dt>Not judged yet</dt><dd class="num">{judge}</dd></div>
<div><dt>Agreed</dt><dd class="num">{agreed}</dd></div>
</dl></a></li>"""


def _league_grid(cp: Cockpit) -> str:
    out = []
    for kind, title in (("roto", "Roto"), ("h2h", "Head to head")):
        views = [v for v in cp.leagues if v.roto == (kind == "roto")]
        if not views:
            continue
        out.append(
            f'<section class="kind" id="{kind}" aria-labelledby="{kind}-h">'
            f'<h2 id="{kind}-h">{title}<span class="when">{_e(_s(len(views), "league"))}</span></h2>'
            f'<ul class="tiles">{"".join(_tile(v) for v in views)}</ul></section>'
        )
    if not out:
        return (
            '<p class="empty">No leagues yet. They appear here after the agent\'s first lineup'
            " pass reads them.</p>"
        )
    return "".join(out)


GAINS_LINK = (
    '<p class="gains-link"><a href="/gains">Who gains when a regular is out</a>'
    '<span class="dim">the who-gains map by NBA team, with your hints</span></p>'
)


def home(cp: Cockpit, *, nonce: str) -> str:
    """Home: the status strip, the night's digest, its sources once a pass read them, the
    link to who gains, and every league as a tile."""
    sources = _health_section(cp) if cp.source_health else ""
    body = _digest(cp) + sources + GAINS_LINK + _league_grid(cp)
    return _shell(cp, "Lineups cockpit", body, nonce)


# -- the night's sources --------------------------------------------------------------------


def _health_source(v: SourceHealthView, now: datetime) -> str:
    h = v.health
    lamp = "on" if h.status == "ok" else "off" if h.failing else "none"
    tone = " bad" if h.failing else ""
    said = h.line.removeprefix(f"{h.source}: ")
    carried = ", an earlier night: not read yet tonight" if v.carried else ""
    earlier = "".join(
        f'<span class="dim">Earlier: {_e(f.line)}, {_e(_passes(f.passes))}, the last at '
        f"{_e(_when(f.last, now))}</span>"
        for f in v.earlier
    )
    return (
        f'<li class="src{tone}"><span class="who"><span class="lamp {lamp}" aria-hidden="true">'
        f"</span>{_e(h.source)}</span><span>{_e(said)}</span>"
        f'<span class="dim">read at {_e(_when(v.at, now))}{carried}</span>{earlier}</li>'
    )


def _health_section(cp: Cockpit) -> str:
    """What each post source gave the night's watch passes: the latest line, a failing one
    in red, and the failures earlier that night."""
    if not cp.source_health:
        body = '<p class="note">No watch pass has read the post sources on this night.</p>'
    else:
        body = f'<ul class="src-health">{"".join(_health_source(v, cp.now) for v in cp.source_health)}</ul>'
    failing = sum(1 for v in cp.source_health if v.health.failing)
    return _section("sources", "Sources", body, f"{failing} failing" if failing else "")


# -- one league --------------------------------------------------------------------------


def _section(id_: str, title: str, body: str, when: str = "") -> str:
    sub = f'<span class="when">{_e(when)}</span>' if when else ""
    return (
        f'<section class="part" id="{id_}" aria-labelledby="{id_}-h">'
        f'<h2 id="{id_}-h">{title}{sub}</h2>{body}</section>'
    )


def _meter(v: LeagueView, cap: int, night: date) -> str:
    pips = "".join(
        f'<span class="pip{" on" if i < v.adds_used else ""}"></span>'
        for i in range(max(cap, v.adds_used))
    )
    full = " full" if v.adds_used >= cap else ""
    return (
        f'<p class="meter{full}"><span class="pips" aria-hidden="true">{pips}</span>'
        f"<span><strong>{v.adds_used} of {cap}</strong> adds used for {_e(_day(night))}</span></p>"
    )


def _no_add(v: LeagueView, now: datetime) -> str:
    if not v.no_adds:
        return (
            '<div class="noadd"><h3>No add tonight</h3>'
            '<p class="dim">The adds watch made no call in this league on this night.</p></div>'
        )
    rows = "".join(
        f'<tr><td class="num">{g.count}</td><td><span class="plain">{_e(g.plain)}</span>'
        f'<span class="full">{_e(g.reason)}</span></td>'
        f'<td class="num nowrap">{_e(_when(g.first, now))}'
        f"{_e(' to ' + _when(g.last, now)) if g.last != g.first else ''}</td></tr>"
        for g in v.no_adds
    )
    passes = _passes(sum(g.count for g in v.no_adds))
    return f"""<div class="noadd"><h3>No add tonight</h3>
<p class="dim">{_e(passes)} looked at this league and added nobody:</p>
<div class="table-wrap"><table class="reasons">
<thead><tr><th class="num">Passes</th><th>Why</th><th class="num">When</th></tr></thead>
<tbody>{rows}</tbody></table></div></div>"""


def _passes(n: int) -> str:
    return f"{n} watch pass{'' if n == 1 else 'es'}"


def _other_passes(v: LeagueView) -> str:
    """Beside the night's adds, the passes that added nobody, in a line."""
    if not v.no_adds:
        return ""
    why = ", ".join(f"{g.plain} ({g.count})" for g in v.no_adds)
    n = _passes(sum(g.count for g in v.no_adds))
    return f'<p class="note">The other {_e(n)} added nobody: {_e(why)}.</p>'


def _droppable(v: LeagueView) -> str:
    if v.droppable is None:
        return '<p class="note bad">The droppable list could not be read.</p>'
    if not v.droppable:
        return (
            '<p class="note">Nobody here is droppable, so the agent can only add into an open'
            " roster spot. Tell Claude who it may drop, for example “Player X is droppable in"
            " this league”.</p>"
        )
    items = "".join(
        f'<li><span class="who">{_e(d.player)}</span>'
        f'<span class="dim">{"you listed him" if d.added_by == "owner" else "the agent added him"}'
        f"{_e(', until ' + _day(d.until)) if d.until else ''}</span></li>"
        for d in v.droppable
    )
    return f'<ul class="drops">{items}</ul>'


def _problems(v: LeagueView, now: datetime) -> str:
    p = v.last_pass
    if p is None:
        return ""
    head = f"The last lineup pass, for {_day(p.fdate)} at {_when(p.at, now)}"
    if not p.problems:
        return f'<p class="note">{_e(head)}, raised no problems.</p>'
    items = "".join(f"<li>{_e(x)}</li>" for x in p.problems)
    return f'<div class="problems"><p>{_e(head)}, raised:</p><ul>{items}</ul></div>'


def _cards(cards: Iterable[Card], back: str, now: datetime) -> str:
    return "".join(
        _lineup_card(c, back, now) if isinstance(c, LineupCard) else _add_card(c, back, now)
        for c in cards
    )


def _supervised(s: Supervised, now: datetime) -> str:
    return (
        f'<article class="card is-agree own"><header class="card-head"><div>'
        f"<h3>{_e(add_words(s.add.name, s.drop.name if s.drop else None))}</h3>"
        f'<p class="meta"><span>for {_e(_day(s.fdate))}</span><span>at {_e(_when(s.at, now))}</span>'
        f'<span>by you, with adds-once</span></p></div><p class="tags">{_tag("on_yahoo")}</p>'
        "</header></article>"
    )


def _save(s: LineupSave, now: datetime) -> str:
    return (
        f'<article class="card is-agree own"><header class="card-head"><div>'
        f"<h3>{_e(lineup_words(s.moves))}</h3>"
        f'<p class="meta"><span>for {_e(_day(s.fdate))}</span><span>saved {_e(_when(s.at, now))}</span>'
        f'<span>{_e(_s(len(s.moves), "change"))}</span></p></div><p class="tags">{_tag("on_yahoo")}</p>'
        f"</header>{_moves(s.moves)}</article>"
    )


def _history(v: LeagueView, back: str, now: datetime) -> str:
    days: dict[date, list[str]] = {}
    for c in v.history:
        days.setdefault(c.fdate, []).append(_cards((c,), back, now))
    for save in v.saves:
        days.setdefault(save.fdate, []).append(_save(save, now))
    for s in v.supervised:
        days.setdefault(s.fdate, []).append(_supervised(s, now))
    if not days:
        return '<p class="note">Nothing earlier in the last two weeks.</p>'
    return "".join(
        f'<h3 class="day-h">{_e(_long_day(d))}</h3>{"".join(days[d])}'
        for d in sorted(days, reverse=True)
    )


def league(cp: Cockpit, v: LeagueView, *, back: str, nonce: str) -> str:
    """One league: for roto its adds and drops first, then the droppable list; the lineup and
    the history for both kinds."""
    now = cp.now
    kind = "Roto" if v.roto else "Head to head"
    teams = f", {v.teams} teams" if v.teams else ""
    pct = v.rate.pct
    agreed = (
        f"You agreed with {v.rate.agreed} of {_s(v.rate.judged, 'action')} you judged"
        if v.rate.judged
        else "No action judged yet"
    )
    big = f"{pct}<small>%</small>" if pct is not None else '<span class="none">–</span>'
    hero = f"""<nav class="crumb" aria-label="Breadcrumb"><a href="/#{"roto" if v.roto else "h2h"}">All leagues</a></nav>
<section class="hero"><div><h2 class="league-name">{_e(v.name)}</h2>
<p class="dim">{kind}{_e(teams)}</p></div>
<div class="hero-stats"><div><p class="big num">{big}</p><p class="dim">{_e(agreed)}</p>
<div class="bar" role="presentation"><span class="{_w(pct or 0)}"></span></div></div>
<div><p class="big num todo-n">{v.rate.to_judge}</p><p class="dim">not judged yet</p></div></div></section>"""
    parts = [hero]
    if v.roto:
        night = cp.night.fdate or cp.today
        adds = _cards(v.adds, back, now) + _other_passes(v) if v.adds else _no_add(v, now)
        parts.append(
            _section(
                "adds", "Adds &amp; drops", adds + _meter(v, cp.adds_cap, night), _long_day(night)
            )
        )
        parts.append(_health_section(cp))
        parts.append(_section("droppable", "Droppable list", _droppable(v)))
    lineup = _problems(v, now) + (
        _cards(v.lineup, back, now)
        if v.lineup
        else f'<p class="note">No lineup changes from {_e(_day(cp.today))} on.</p>'
    )
    parts.append(_section("lineup", "Lineup", lineup))
    parts.append(_section("history", "History", _history(v, back, now)))
    return _shell(cp, f"{v.name}: lineups cockpit", "".join(parts), nonce)


# -- who gains ------------------------------------------------------------------------------

CONFIDENCE_TAGS = {"high": "t-saved", "medium": "t-live", "low": "t-dry"}
# A teammate's per-game gain: column, field, scale (the percentages are shares).
GAIN_COLUMNS = (
    ("Min", "minutes", 1),
    ("Pts", "points", 1),
    ("Reb", "rebounds", 1),
    ("Ast", "assists", 1),
    ("3PM", "threes", 1),
    ("Stl", "steals", 1),
    ("Blk", "blocks", 1),
    ("TO", "turnovers", 1),
    ("FG%", "fg_pct", 100),
    ("FT%", "ft_pct", 100),
)
NOT_BUILT = (
    "The who-gains map is not built yet: the daemon builds it at a day pass once it holds box"
    " scores."
)
NO_REGULAR = (
    "No regular here yet: nobody on this team has played 20+ minutes a game over 3+ games this"
    " season."
)


def team_id(team: str) -> str:
    """A team's anchor on the who-gains page."""
    return "t-" + hashlib.sha256(team.encode()).hexdigest()[:8]


def _confidence(c: str) -> str:
    return f'<span class="tag {CONFIDENCE_TAGS.get(c, "t-dry")}">{_e(c)} confidence</span>'


def _games(without: int, with_: int) -> str:
    return f"{without} vs {with_}" if without or with_ else "–"


def _delta(value: float | None, scale: int) -> str:
    if value is None:
        return "–"
    return f"{round(value * scale, 1) + 0.0:+.1f}"  # + 0.0: -0.04 reads +0.0, not -0.0


def _value(g: Gain) -> str:
    """His gain's 9-cat value shrunk by sample, which the map ranks by, the unshrunk one in
    its title; "–" for a gain ranked by minutes."""
    if g.value is None or g.shrunk is None:
        return '<td class="num">–</td>'
    sample = g.sample()
    games = "game" if sample == 1 else "games"
    why = f"9-cat {round(g.value, 2) + 0.0:+.2f}, shrunk for {sample:g} {games}"
    # + 0.0: a value that rounds to 0 reads +0.00, never -0.00
    return f'<td class="num" title="{_e(why)}">{_e(f"{round(g.shrunk, 2) + 0.0:+.2f}")}</td>'


def _gain_row(g: Gain) -> str:
    cells = "".join(
        f'<td class="num">{_e(_delta(getattr(g, f), k))}</td>' for _, f, k in GAIN_COLUMNS
    )
    return (
        f'<tr><td class="who">{_e(g.name)}</td>{_value(g)}{cells}'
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


def _backups(found: Beneficiaries, backups: Sequence[Backup]) -> str:
    """The position backups, each as ``who_gains`` gives his line."""
    if not backups:
        return ""
    items = "".join(
        f'<li><span class="tag t-dry">position</span><span>{_e(found.line(b))}</span></li>'
        for b in backups
    )
    return f'<ul class="hints backups">{items}</ul>'


def _regular(r: RegularView) -> str:
    e = r.entry
    found = e.found
    seasons = [f"missed {e.missed}, played {e.played} this season"]
    if e.past_missed or e.past_played:
        seasons.append(f"missed {e.past_missed}, played {e.past_played} last season")
    meta = "".join(f"<span>{_e(x)}</span>" for x in seasons)
    # The map's order: the backups before the first learned gain come first (every learned
    # gain of low confidence), the others after.
    order = found.ordered()
    cut = next((i for i, x in enumerate(order) if isinstance(x, Gain)), 0)
    lead = [x for x in order[:cut] if isinstance(x, Backup)]
    trail = [x for x in order[cut:] if isinstance(x, Backup)]
    if not found.gains:  # basis "position": no sample
        table = f'<p class="note">No sample to learn from: {_e(found.note)}</p>'
    else:
        head = "".join(f'<th class="num">{c}</th>' for c, _, _ in GAIN_COLUMNS)
        rows = "".join(_gain_row(g) for g in found.gains)
        table = f"""<div class="table-wrap"><table class="gains">
<thead><tr><th>Teammate</th><th class="num">Value</th>{head}<th class="num">This season</th><th class="num">Last season</th><th>Confidence</th></tr></thead>
<tbody>{rows}</tbody></table></div>"""
    body = _backups(found, lead) + table + _backups(found, trail)
    return f"""<article class="card regular"><header class="card-head"><div>
<h3>{_e(e.player)} out</h3><p class="meta">{meta}</p></div>
<p class="tags">{_confidence(e.confidence)}</p></header>{body}{_hints(r.hints, named=False)}</article>"""


def _team(t: TeamGains) -> str:
    regulars = "".join(_regular(r) for r in t.regulars) or f'<p class="note">{NO_REGULAR}</p>'
    return (
        f'<section class="part" id="{team_id(t.team)}" aria-labelledby="{team_id(t.team)}-h">'
        f'<h2 id="{team_id(t.team)}-h">{_e(t.team)}<span class="when">'
        f"{_e(_s(len(t.regulars), 'regular'))}</span></h2>"
        f"{regulars}{_hints(t.hints, named=True)}</section>"
    )


def gains(cp: Cockpit, g: GainsView, *, nonce: str) -> str:
    """Who gains: for each NBA team, each regular's top teammates by value with their games
    and confidence, his position backups as ``who_gains`` lines them, and the owner's hints
    marked as theirs."""
    if g.unreadable:
        state = '<p class="note bad">The who-gains map could not be read.</p>'
    elif not g.built:
        state = f'<p class="note">{NOT_BUILT}</p>'
    else:
        state = ""
    built = f"Built {_when(g.computed_at, cp.now)}" if g.computed_at else ""
    jump = "".join(f'<a href="#{team_id(t.team)}">{_e(t.team)}</a>' for t in g.teams)
    nav = f'<nav class="links team-links" aria-label="Teams">{jump}</nav>' if jump else ""
    hints_bad = (
        '<p class="note bad">Your hints could not be read.</p>' if g.hints_unreadable else ""
    )
    hero = f"""<nav class="crumb" aria-label="Breadcrumb"><a href="/">All leagues</a></nav>
<section class="hero"><div><h2 class="league-name">Who gains</h2>
<p class="dim">When a regular is out: the teammates who gained most in the games he missed, this
season and last (last season's at half weight), ranked by value: their 9-cat gain shrunk by its
sample. Then bench teammates at his position with no games without him yet to learn from, or
first when every learned gain is of low confidence. Learned from NBA box scores on this Mac.
Your hints are marked as yours.</p>
<p class="dim">{_e(built)}</p></div></section>{nav}"""
    unplaced = (
        _section(
            "unplaced",
            "Your other hints",
            '<p class="note">The latest box scores don\'t show both players of these on one team'
            " yet.</p>" + _hints(g.unplaced, named=True),
        )
        if g.unplaced
        else ""
    )
    teams = "".join(_team(t) for t in g.teams)
    return _shell(
        cp, "Who gains: lineups cockpit", hero + state + hints_bad + teams + unplaced, nonce
    )


def _shell(cp: Cockpit, title: str, body: str, nonce: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>{_e(title)}</title>
<style nonce="{nonce}">{CSS}</style></head>
<body>
{_header(cp.header, cp.now)}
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
  --bg: #0e1621; --panel: #142031; --panel-2: #192839; --line: #243448; --line-2: #2f425a;
  --text: #e7edf4; --muted: #8e9cb0; --accent: #f28c38; --accent-ink: #1b0f04;
  --agree: #35c4a5; --disagree: #f2688c; --warn: #f0b442;
  --board: #0a111a; --board-line: #1d2b3c; --board-text: #eef3f8; --board-dim: #7f8ea3;
  --changed: rgba(242, 140, 56, .10); --radius: 14px;
  color-scheme: dark;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f4efe4; --panel: #fffcf6; --panel-2: #f8f2e6; --line: #e3d9c6; --line-2: #d4c7ae;
    --text: #1c2531; --muted: #667183; --accent: #c4600f; --accent-ink: #fff8f0;
    --agree: #0e8a71; --disagree: #c52d59; --warn: #9a6400;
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
  -webkit-font-smoothing: antialiased;
}
.num, .slot, .meta, .stats, table, .big, .digest, .facts, .ranks { font-variant-numeric: tabular-nums; }
.dim { color: var(--muted); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
a { color: inherit; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 6px; }

/* the scoreboard: ink in both modes */
.board { background: var(--board); color: var(--board-text); border-bottom: 1px solid var(--board-line); }
.board .dim { color: var(--board-dim); }
.board-in, main { max-width: 1120px; margin: 0 auto; padding: 0 28px; }
.board-in { padding-top: 22px; padding-bottom: 20px; }
.board-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px 24px; }
h1 { margin: 0; font-size: 19px; font-weight: 650; letter-spacing: -.01em; }
h1 a { text-decoration: none; }
.lights, .must-act { list-style: none; margin: 0; padding: 0; }
.lights { display: flex; flex-wrap: wrap; gap: 8px; font-size: 13px; }
.lights li { display: inline-flex; align-items: center; gap: 7px; padding: 5px 12px; border-radius: 999px;
  background: #121d2a; border: 1px solid var(--board-line); }
.lights .mode { font-weight: 700; text-transform: capitalize; }
.lights .mode-shadow { color: #f6a764; border-color: rgba(242, 140, 56, .45); background: rgba(242, 140, 56, .08); }
.lights .mode-live { color: #5fe0c1; border-color: rgba(53, 196, 165, .5); background: rgba(53, 196, 165, .1); }
.lamp { width: 8px; height: 8px; border-radius: 50%; background: #4b5a6e; flex: none; }
.lamp.on { background: #35c4a5; box-shadow: 0 0 0 3px rgba(53, 196, 165, .18), 0 0 10px rgba(53, 196, 165, .7); }
.mode-shadow .lamp.on { background: #f28c38; box-shadow: 0 0 0 3px rgba(242, 140, 56, .2), 0 0 10px rgba(242, 140, 56, .7); }
.lamp.busy { background: #f0b442; box-shadow: 0 0 8px rgba(240, 180, 66, .7); }
.lamp.off { background: #f2688c; box-shadow: 0 0 8px rgba(242, 104, 140, .6); }
.stats { display: grid; grid-template-columns: repeat(4, auto); justify-content: space-between; gap: 16px 28px;
  margin: 22px 0 0; padding-top: 18px; border-top: 1px solid var(--board-line); }
.stats dt { font-size: 12px; color: var(--board-dim); margin-bottom: 6px; }
.stats dd { margin: 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 16px; font-size: 13px; }
.stats .pair { display: inline-flex; align-items: baseline; gap: 6px; }
.stats .lamp { align-self: center; }
.stats .v { font-weight: 600; }
.stats .v.num { font-size: 22px; letter-spacing: -.01em; line-height: 1; }
.stats .of { color: var(--board-dim); }
.must-act { margin-top: 22px; display: grid; gap: 8px; }
.must-act li { padding: 10px 14px; border-radius: 10px; background: rgba(242, 104, 140, .12);
  border: 1px solid rgba(242, 104, 140, .4); font-size: 14px; }
.must-act strong { color: #ff9bb4; margin-right: 6px; }
.quiet { margin: 12px 0 0; font-size: 12.5px; color: var(--board-dim); }
.board-error { color: #ff9bb4; }

main { padding-top: 8px; padding-bottom: 80px; }
main > section > h2, .part > h2 { display: flex; align-items: baseline; gap: 12px; margin: 36px 0 14px;
  font-size: 20px; font-weight: 700; letter-spacing: -.015em; }
main > section > h2::after, .part > h2::after { content: ""; flex: 1; height: 1px; background: var(--line); align-self: center; }
.when { font-size: 14px; font-weight: 500; color: var(--muted); letter-spacing: 0; }

/* tags: what became of an action */
.tag { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 650;
  line-height: 1.5; white-space: nowrap; vertical-align: middle; }
.t-dry { color: var(--muted); border: 1px dashed var(--line-2); }
.t-saved { color: var(--agree); background: color-mix(in srgb, var(--agree) 14%, transparent); }
.t-live { color: var(--warn); background: color-mix(in srgb, var(--warn) 14%, transparent); }
.t-bad { color: var(--disagree); background: color-mix(in srgb, var(--disagree) 14%, transparent); }
.t-trend { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); margin-left: 6px; }

/* tonight */
.digest { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); margin: 0;
  border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); }
.digest > div { padding: 16px 18px; min-width: 0; }
.digest > div + div { border-left: 1px solid var(--line); }
.digest dt { font-size: 12.5px; color: var(--muted); font-weight: 600; }
.digest dd { margin: 6px 0 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; font-size: 13px; }
.digest .n { font-size: 30px; font-weight: 700; line-height: 1.05; letter-spacing: -.02em; text-decoration: none; }
.digest .n.hot { color: var(--agree); }
.digest .n.bad { color: var(--disagree); }
.links { flex-basis: 100%; display: flex; flex-wrap: wrap; gap: 4px 10px; }
.links a { color: var(--muted); font-size: 12.5px; text-underline-offset: 3px; }
.links a:hover { color: var(--text); }

/* every league as a tile */
.tiles { list-style: none; margin: 0; padding: 0; display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 14px; }
.tile { position: relative; display: flex; flex-direction: column; gap: 14px; height: 100%;
  padding: 16px 18px 14px 22px; background: var(--panel); border: 1px solid var(--line);
  border-radius: var(--radius); text-decoration: none; overflow: hidden; }
.tile::before { content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 4px; background: var(--line-2); }
.tile.tone-add::before { background: var(--agree); }
.tile.tone-judge::before { background: var(--accent); }
.tile.tone-unread::before { background: var(--disagree); }
.tile:hover { border-color: var(--line-2); background: var(--panel-2); }
.tile-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
.tile-head h3 { margin: 0; font-size: 16px; font-weight: 650; letter-spacing: -.01em; line-height: 1.3; }
.teams { flex: none; font-size: 12.5px; color: var(--muted); }

/* the add call: the night's result on a strip of scoreboard */
.call { display: grid; grid-template-columns: auto 1fr; column-gap: 10px; align-items: center;
  padding: 11px 14px; border-radius: 10px; background: var(--board); color: var(--board-text);
  border: 1px solid var(--board-line); }
.call .lamp { grid-row: span 2; }
.call-main { margin: 0; font-size: 15px; font-weight: 600; line-height: 1.3; }
.call-add .call-main strong { color: #5fe0c1; font-size: 17px; }
.call-sub { margin: 2px 0 0; font-size: 13px; color: var(--board-dim); display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: center; }
.call-none .call-main { color: var(--board-dim); }
.call-bad .lamp { background: #f2688c; }
.call-bad .call-sub { color: #ff9bb4; }
.call .t-dry { border-color: #3a4c63; color: var(--board-dim); }
.more { color: var(--board-text); }
.facts { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 14px; margin: auto 0 0; padding-top: 12px;
  border-top: 1px solid var(--line); font-size: 13.5px; }
.facts .wide { grid-column: 1 / -1; }
.facts dt { font-size: 12px; color: var(--muted); }
.facts dd { margin: 1px 0 0; font-weight: 600; }
.todo { color: var(--accent); }

/* one league */
.crumb { margin-top: 22px; font-size: 13.5px; }
.crumb a { color: var(--muted); text-underline-offset: 3px; }
.hero { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end; gap: 18px 32px;
  margin-top: 10px; padding-bottom: 6px; }
.league-name { margin: 0; font-size: 30px; font-weight: 720; letter-spacing: -.025em; line-height: 1.15; }
.hero p { margin: 4px 0 0; }
.hero-stats { display: flex; gap: 32px; align-items: flex-end; }
.hero-stats p.dim { font-size: 13px; margin: 4px 0 8px; }
.big { margin: 0; font-size: 40px; line-height: 1; font-weight: 700; letter-spacing: -.03em; color: var(--agree); }
.big small { font-size: 20px; font-weight: 600; color: var(--muted); margin-left: 2px; }
.big .none { color: var(--muted); }
.todo-n { color: var(--accent); }
.bar { display: block; height: 6px; width: 200px; max-width: 100%; border-radius: 99px; background: var(--line); overflow: hidden; }
.bar span { display: block; height: 100%; border-radius: 99px; background: var(--agree); }
.note { margin: 0 0 14px; padding: 12px 16px; border-radius: 10px; background: var(--panel-2); color: var(--muted); font-size: 14px; }
.note.bad { color: var(--disagree); }
.noadd { padding: 18px 20px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); }
.noadd h3 { margin: 0; font-size: 17px; }
.noadd p { margin: 4px 0 0; font-size: 13.5px; }
.reasons td { vertical-align: top; }
.reasons .plain { display: block; font-weight: 600; }
.reasons .full { display: block; color: var(--muted); font-size: 12.5px; }
.nowrap { white-space: nowrap; }
.meter { display: flex; align-items: center; gap: 12px; margin: 14px 0 0; font-size: 14px; }
.pips { display: inline-flex; gap: 5px; }
.pip { width: 12px; height: 12px; border-radius: 50%; border: 2px solid var(--line-2); }
.pip.on { background: var(--agree); border-color: var(--agree); }
.meter.full .pip.on { background: var(--warn); border-color: var(--warn); }
.src-health { list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 8px; }
.src-health li { display: flex; flex-direction: column; gap: 2px; padding: 10px 14px; border: 1px solid var(--line); border-radius: 10px; background: var(--panel); }
.src-health .who { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.src-health .lamp.none { background: var(--line-2); }
.src-health li.bad { border-color: color-mix(in srgb, var(--disagree) 45%, transparent); }
.src-health li.bad > span:nth-child(2) { color: var(--disagree); }
.src-health .dim { font-size: 12.5px; }
.drops { list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 8px; }
.drops li { display: flex; flex-direction: column; padding: 10px 14px; border: 1px solid var(--line); border-radius: 10px; background: var(--panel); }
.drops .who { font-weight: 600; }
.drops .dim { font-size: 12.5px; }
.problems { margin: 0 0 14px; padding: 12px 16px; border-radius: 10px; font-size: 14px;
  background: color-mix(in srgb, var(--warn) 11%, transparent); border: 1px solid color-mix(in srgb, var(--warn) 35%, transparent); }
.problems p { margin: 0 0 4px; font-weight: 600; }
.problems ul { margin: 0; padding-left: 18px; }
.day-h { margin: 22px 0 10px; font-size: 14px; font-weight: 650; color: var(--muted); }

/* an action card */
.card { position: relative; margin: 0 0 14px; padding: 20px 24px 20px 28px; background: var(--panel);
  border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
.card::before { content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 4px; background: var(--accent); }
.card.is-agree::before { background: var(--agree); }
.card.is-disagree::before { background: var(--disagree); }
.card.own::before { background: var(--line-2); }
.card-head { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; }
.card-head h3 { margin: 0; font-size: 17px; font-weight: 650; letter-spacing: -.01em; line-height: 1.35; }
.meta { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 3px 0 0; color: var(--muted); font-size: 13px; }
.tags { display: flex; gap: 6px; margin: 0; flex: none; }
.flag { margin: 14px 0 0; padding: 8px 12px; border-radius: 9px; font-size: 13.5px;
  background: color-mix(in srgb, var(--warn) 13%, transparent); color: var(--text); }
.flag.soft { background: var(--panel-2); color: var(--muted); }

.moves, .moves ol { list-style: none; margin: 0; padding: 0; }
.moves { margin-top: 16px; display: grid; gap: 8px; }
.group { border: 1px solid var(--line); border-radius: 10px; background: var(--panel-2); padding: 3px 0; }
.move { display: grid; grid-template-columns: 22px minmax(150px, 220px) 130px 1fr; gap: 12px; align-items: center;
  padding: 7px 12px; }
.group li + li { border-top: 1px dashed var(--line); }
.arrow { font-size: 16px; font-weight: 700; text-align: center; }
.m-sit .arrow { color: var(--disagree); }
.m-start .arrow { color: var(--agree); }
.m-shift .arrow, .m-il .arrow { color: var(--warn); }
.who { font-weight: 600; }
.slots { display: inline-flex; align-items: center; gap: 6px; }
.to { color: var(--muted); }
.slot { display: inline-block; min-width: 40px; padding: 2px 7px; border-radius: 6px; text-align: center;
  font-size: 12.5px; font-weight: 650; border: 1px solid var(--line-2); background: var(--bg); }
.slot.s-BN { color: var(--muted); border-style: dashed; }
.slot.s-IL, .slot.s-ILp { color: var(--disagree); }
.why { color: var(--muted); font-size: 13.5px; }
.older { margin: 12px 0 0; font-size: 13px; color: var(--muted); font-style: italic; }
.advice { margin: 16px 0 0; padding: 12px 16px; border-radius: 10px; background: var(--panel-2);
  border: 1px solid var(--line); font-size: 14px; }
.advice span { display: block; font-size: 12px; font-weight: 650; color: var(--muted); margin-bottom: 2px; }
.aside { margin: 10px 0 0; font-size: 13.5px; color: var(--muted); }
.reason { margin: 14px 0 0; max-width: 75ch; font-size: 15px; }
.evidence h4, .posts h4 { margin: 16px 0 6px; font-size: 12.5px; font-weight: 650; color: var(--muted); }
.evidence ul { margin: 0; padding-left: 18px; font-size: 13.5px; }

/* the add and the drop, side by side */
.matchup { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 16px; }
.side { padding: 12px 14px; border-radius: 10px; border: 1px solid var(--line); background: var(--panel-2); min-width: 0; }
.side-add { border-top: 3px solid var(--agree); }
.side-drop { border-top: 3px solid var(--disagree); }
.side .role { margin: 0; font-size: 12px; font-weight: 650; color: var(--muted); text-transform: capitalize; }
.side-name { margin: 2px 0 0; font-size: 16px; font-weight: 650; }
.side .where { margin: 0; font-size: 12.5px; }
.side-none .dim { margin: 6px 0 0; }
.ranks { display: flex; gap: 18px; margin: 10px 0 0; }
.ranks dt { font-size: 11.5px; color: var(--muted); }
.ranks dd { margin: 0; font-size: 17px; font-weight: 650; }
.trend { font-size: 12px; font-weight: 650; }
.t-up { color: var(--agree); }
.t-down { color: var(--disagree); }
.news, .line { margin: 8px 0 0; font-size: 13px; }
.news { color: var(--muted); }
.posts ul { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
.post { padding: 10px 14px; border-left: 3px solid var(--line-2); background: var(--panel-2); border-radius: 0 10px 10px 0; }
.post-by { margin: 0; display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: 13px; align-items: baseline; }
.post-by a { margin-left: auto; color: var(--accent); font-size: 12.5px; text-underline-offset: 3px; }
.post blockquote, .source blockquote { margin: 4px 0 0; font-size: 13.5px; overflow-wrap: anywhere; }
.source { padding: 10px 14px; border-left: 3px solid var(--agree); background: var(--panel-2); border-radius: 0 10px 10px 0; }
.source.unverified { border-left-color: var(--disagree); }
.source .kind { font-size: 12px; font-weight: 650; color: var(--muted); }
.history { margin: 4px 0 0; font-size: 13px; }

.roster { margin-top: 16px; border-top: 1px solid var(--line); padding-top: 12px; }
.roster summary { cursor: pointer; font-weight: 600; font-size: 14px; }
.roster summary .dim { font-weight: 450; margin-left: 8px; font-size: 13px; }
.table-wrap { overflow-x: auto; margin-top: 10px; }
table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
th { text-align: left; font-weight: 600; color: var(--muted); font-size: 12px; padding: 6px 10px; border-bottom: 1px solid var(--line); }
td { padding: 7px 10px; border-bottom: 1px solid var(--line); }
th.num, td.num { text-align: right; }
tr.changed td { background: var(--changed); }
tr.changed td.c-name { font-weight: 650; }
tr.changed td:first-child { box-shadow: inset 3px 0 0 var(--accent); }
.c-slot { width: 64px; }
.lock { font-size: 11px; color: var(--muted); border: 1px solid var(--line-2); border-radius: 4px; padding: 0 4px; margin-left: 4px; }
.status { font-size: 11.5px; font-weight: 700; padding: 1px 6px; border-radius: 5px; }
.st-out { color: var(--disagree); background: color-mix(in srgb, var(--disagree) 14%, transparent); }
.st-doubt { color: var(--warn); background: color-mix(in srgb, var(--warn) 16%, transparent); }

.verdict { margin: 18px 0 0; display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: baseline; font-size: 14px; }
.v-agree strong { color: var(--agree); }
.v-disagree strong { color: var(--disagree); }
.verdict .note { flex-basis: 100%; margin: 0; padding: 0; background: none; }
.judge { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 18px; padding-top: 16px; border-top: 1px solid var(--line); }
.judge button { font: inherit; font-weight: 600; font-size: 14px; padding: 8px 16px; border-radius: 10px; cursor: pointer;
  border: 1px solid var(--line-2); background: var(--panel-2); color: var(--text); }
.b-agree:hover, .b-agree[aria-pressed] { border-color: var(--agree); color: var(--agree); }
.b-agree[aria-pressed] { background: color-mix(in srgb, var(--agree) 14%, transparent); }
.b-disagree:hover, .b-disagree[aria-pressed] { border-color: var(--disagree); color: var(--disagree); }
.b-disagree[aria-pressed] { background: color-mix(in srgb, var(--disagree) 14%, transparent); }
.note-in { flex: 1 1 220px; display: flex; }
.note-in input { flex: 1; font: inherit; font-size: 14px; padding: 8px 12px; border-radius: 10px;
  border: 1px solid var(--line); background: var(--bg); color: var(--text); }
.empty { margin: 40px 0; padding: 32px; text-align: center; color: var(--muted); border: 1px dashed var(--line-2); border-radius: var(--radius); }

@media (max-width: 900px) {
  .digest { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .digest > div + div { border-left: 0; }
  .digest > div { border-top: 1px solid var(--line); }
  .digest > div:nth-child(-n+2) { border-top: 0; }
  .digest > div:nth-child(even) { border-left: 1px solid var(--line); }
}
@media (max-width: 720px) {
  .board-in, main { padding-left: 16px; padding-right: 16px; }
  .stats { grid-template-columns: 1fr 1fr; }
  .tiles { grid-template-columns: 1fr; }
  .move { grid-template-columns: 22px 1fr; }
  .move .slots, .move .why { grid-column: 2; }
  .card { padding: 18px 16px 18px 20px; }
  .card-head { flex-direction: column; gap: 8px; }
  .matchup { grid-template-columns: 1fr; }
  .league-name { font-size: 24px; }
  .hero-stats { gap: 24px; }
}
.gains-link { margin: 28px 0 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; font-size: 14px; }
.gains-link a { font-weight: 600; text-underline-offset: 3px; }
.team-links { margin-top: 18px; }
.card.regular::before { background: var(--line-2); }
.regular .table-wrap { margin-top: 14px; }
.gains td.who { white-space: nowrap; }
.hints { list-style: none; margin: 12px 0 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 14px; }
.hints li { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
.hints .t-trend { margin-left: 0; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
""" + "".join(f".w-{n} {{ width: {n}%; }}" for n in range(0, 101, 5))
