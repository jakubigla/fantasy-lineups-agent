"""The cockpit's HTML: view models in, one page out.

Every value from the model goes through ``_e`` (``html.escape``). One inline stylesheet,
system fonts only, nothing from the network, and a few lines of progressive JavaScript
(a reload every minute while nothing is being typed or opened), none of it needed to judge.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from html import escape
from typing import Literal
from urllib.parse import urlencode

from lineups_agent.dashboard.model import (
    AddCard,
    Card,
    Cockpit,
    Header,
    Judged,
    LineupCard,
    MoveView,
    Rate,
    RowView,
    SavedView,
    Show,
    select,
)

View = Literal["would", "saved", "leagues"]
ARROWS = {"sit": "↓", "start": "↑", "shift": "↔", "il": "⇄"}
MOVE_WORDS = {"sit": "sits", "start": "starts", "shift": "moves", "il": "IL swap"}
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


def _href(path: str, **query: str | None) -> str:
    q = {k: v for k, v in query.items() if v}
    return path + ("?" + urlencode(q) if q else "")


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
<h1>Lineups cockpit</h1>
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


def _card_head(card: Card, tag: str, tag_class: str, count: str, now: datetime) -> str:
    verb = "planned" if isinstance(card, LineupCard) else "decided"
    return f"""<header class="card-head">
<div><h3>{_e(card.league_name)}</h3>
<p class="meta"><span>{_e(card.account)}</span><span>{_e(_day(card.fdate))}</span><span>{verb} {_e(_when(card.at, now))}</span></p></div>
<p class="tags"><span class="tag {tag_class}">{_e(tag)}</span><span class="count">{_e(count)}</span></p>
</header>"""


def _lineup_card(c: LineupCard, back: str, now: datetime) -> str:
    if c.live:
        tag, tag_class = ("Saved on Yahoo", "t-saved") if c.saved else ("Live, not saved", "t-live")
    else:
        tag, tag_class = "Would do", "t-would"
    n = len(c.moves)
    parts = [_card_head(c, tag, tag_class, f"{n} move{'s' if n != 1 else ''}", now)]
    if c.replaced_judged is not None and c.verdict is None:
        word = "agreed with" if c.replaced_judged.verdict == "agree" else "disagreed with"
        parts.append(f'<p class="flag">This plan replaces the one you {word}. Judge it again.</p>')
    elif c.replaced:
        parts.append(
            f'<p class="flag soft">Replaces {c.replaced} earlier plan'
            f"{'s' if c.replaced != 1 else ''} for this date.</p>"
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


def _add_card(c: AddCard, back: str, now: datetime) -> str:
    if c.saved:
        tag, tag_class = "Added on Yahoo", "t-saved"
    elif c.sent:
        tag, tag_class = "Sent, not kept", "t-live"
    else:
        tag, tag_class = "Would add", "t-would"
    conf = f"{c.confidence} confidence" if c.confidence else "roto add"
    parts = [_card_head(c, tag, tag_class, conf, now)]
    out = (
        f'<li class="move m-sit"><span class="arrow" aria-hidden="true">−</span>'
        f'<span class="who">{_e(c.drop.name)}<span class="sr"> dropped</span></span>'
        '<span class="slots"><span class="slot s-drop">drop</span></span></li>'
        if c.drop
        else '<li class="move m-open"><span class="arrow" aria-hidden="true">○</span>'
        '<span class="who dim">Open roster spot, nobody dropped</span></li>'
    )
    horizon = (
        f'<span class="why">for about {c.horizon_days} day{"s" if c.horizon_days != 1 else ""}</span>'
        if c.horizon_days
        else ""
    )
    parts.append(
        '<ol class="moves"><li class="group"><ol>'
        '<li class="move m-start"><span class="arrow" aria-hidden="true">+</span>'
        f'<span class="who">{_e(c.add.name)}<span class="sr"> added</span></span>'
        f'<span class="slots"><span class="slot s-add">add</span></span>{horizon}</li>{out}</ol></li></ol>'
    )
    if c.reason:
        parts.append(f'<p class="reason">{_e(c.reason)}</p>')
    if c.evidence:
        items = "".join(f"<li>{_e(x)}</li>" for x in c.evidence)
        parts.append(f'<div class="evidence"><h4>Evidence</h4><ul>{items}</ul></div>')
    parts.append(_verdict_line(c.verdict, now))
    parts.append(_judge(c, back))
    return _article(c, parts)


def _article(c: Card, parts: Iterable[str]) -> str:
    return (
        f'<article class="card is-{_state_class(c.verdict)}" id="{card_id(c.key)}">'
        f"{''.join(parts)}</article>"
    )


# -- views ---------------------------------------------------------------------------------


def _scoreline(cp: Cockpit, show: Show, fdate: date | None) -> str:
    pct = cp.overall.pct
    big = f"{pct}<small>%</small>" if pct is not None else '<span class="none">\u2013</span>'
    width = pct if pct is not None else 0
    tabs = "".join(
        f'<a href="{_e(_href("/", show=s, date=fdate.isoformat() if fdate else None))}"'
        f"{' aria-current=page' if s == show else ''}>{label}</a>"
        for s, label in (("todo", "To judge"), ("judged", "Judged"), ("all", "All"))
    )
    chips = [
        f'<a href="{_e(_href("/", show=show))}"{" aria-current=page" if fdate is None else ""}>'
        "Every date</a>"
    ] + [
        f'<a href="{_e(_href("/", show=show, date=d.isoformat()))}"'
        f"{' aria-current=page' if d == fdate else ''}>{_e(_day(d))}</a>"
        for d in cp.fdates
    ]
    detail = (
        f"You agreed with {cp.overall.agreed} of {cp.overall.judged} decisions you judged."
        if cp.overall.judged
        else "Judge a decision to start your agreement rate."
    )
    return f"""<section class="score" aria-label="Agreement">
<div class="rate"><p class="big num">{big}</p>
<div><p class="rate-label">Agreement</p><p class="dim">{_e(detail)}</p>
<div class="bar" role="presentation"><span class="{_w(width)}"></span></div></div></div>
<div class="queue"><p class="big num">{cp.to_judge()}</p><p class="rate-label">to judge</p></div>
<nav class="filters" aria-label="Filter"><div class="seg">{tabs}</div><div class="chips">{"".join(chips)}</div></nav>
</section>"""


def _would(cp: Cockpit, show: Show, fdate: date | None, back: str, now: datetime) -> str:
    cards = select(cp.cards, show, fdate, cp.today)
    if not cards:
        empty = {
            "todo": "Nothing left to judge. New plans appear here after the agent's next pass.",
            "judged": "No judged decisions here yet.",
            "all": "No decisions recorded in the last two weeks.",
        }[show]
        return f'<p class="empty">{_e(empty)}</p>'
    out: list[str] = []
    day: date | None = None
    for c in cards:
        if c.fdate != day:
            if day is not None:
                out.append("</section>")
            day = c.fdate
            out.append(f'<section class="day"><h2>{_e(_long_day(day))}</h2>')
        out.append(
            _lineup_card(c, back, now) if isinstance(c, LineupCard) else _add_card(c, back, now)
        )
    out.append("</section>")
    return "".join(out)


def _saved_entry(s: SavedView, now: datetime) -> str:
    if s.add is not None:
        drop = f"dropped {_e(s.drop.name)}" if s.drop else "open spot"
        who = "you, supervised" if s.supervised else "the agent"
        what = f'<p class="what">Added <strong>{_e(s.add.name)}</strong>, {drop} <span class="dim">by {who}</span></p>'
    else:
        what = _moves(s.moves)
    return f"""<li class="saved-item"><div class="saved-when"><span class="num">{_e(_when(s.at, now))}</span></div>
<div><h3>{_e(s.league_name)}</h3><p class="meta"><span>{_e(s.account)}</span><span>for {_e(_day(s.fdate))}</span></p>{what}</div></li>"""


def _saved(cp: Cockpit, now: datetime) -> str:
    if not cp.saved:
        return (
            '<p class="empty">Nothing saved on Yahoo in the last two weeks. In shadow mode the'
            " agent only plans: its plans are under Would do.</p>"
        )
    return f'<ul class="saved">{"".join(_saved_entry(s, now) for s in cp.saved)}</ul>'


def _rate_row(r: Rate) -> str:
    pct = r.pct
    cell = (
        f'<span class="num">{pct}%</span><span class="bar"><span class="{_w(pct)}"></span></span>'
        if pct is not None
        else '<span class="dim">not judged</span>'
    )
    return (
        f"<tr><td>{_e(r.league_name)}</td><td>{_e(r.account)}</td>"
        f'<td class="num">{r.agreed}</td><td class="num">{r.judged - r.agreed}</td>'
        f'<td><div class="rate-cell">{cell}</div></td><td class="num">{r.to_judge}</td></tr>'
    )


def _leagues(cp: Cockpit) -> str:
    if not cp.leagues:
        return '<p class="empty">No decisions yet.</p>'
    rows = "".join(_rate_row(r) for r in (*cp.leagues, cp.overall))
    return f"""<div class="table-wrap"><table class="rates">
<thead><tr><th>League</th><th>Account</th><th class="num">Agreed</th><th class="num">Differently</th><th>Rate</th><th class="num">To judge</th></tr></thead>
<tbody>{rows}</tbody></table></div>"""


def page(
    cp: Cockpit,
    *,
    view: View,
    show: Show,
    fdate: date | None,
    back: str,
    nonce: str,
) -> str:
    """The whole page for one view. ``back`` is where a verdict's form returns to."""
    now = cp.now
    tabs = "".join(
        f'<a href="{href}"{" aria-current=page" if v == view else ""}>{label}</a>'
        for v, href, label in (
            ("would", "/", "Would do"),
            ("saved", "/saved", "Saved on Yahoo"),
            ("leagues", "/leagues", "By league"),
        )
    )
    if view == "would":
        body = _scoreline(cp, show, fdate) + _would(cp, show, fdate, back, now)
    elif view == "saved":
        body = _saved(cp, now)
    else:
        body = _leagues(cp)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Lineups cockpit</title>
<style nonce="{nonce}">{CSS}</style></head>
<body>
{_header(cp.header, now)}
<nav class="views" aria-label="Views"><div class="views-in">{tabs}</div></nav>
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
.num, .slot, .meta, .stats, table, .big, .count, .saved-when { font-variant-numeric: tabular-nums; }
.dim { color: var(--muted); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
a { color: inherit; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 6px; }

/* the scoreboard: ink in both modes */
.board { background: var(--board); color: var(--board-text); border-bottom: 1px solid var(--board-line); }
.board .dim { color: var(--board-dim); }
.board-in, .views-in, main { max-width: 1000px; margin: 0 auto; padding: 0 28px; }
.board-in { padding-top: 22px; padding-bottom: 20px; }
.board-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px 24px; }
h1 { margin: 0; font-size: 19px; font-weight: 650; letter-spacing: -.01em; }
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

.views { border-bottom: 1px solid var(--line); background: var(--bg); position: sticky; top: 0; z-index: 2; }
.views-in { display: flex; gap: 26px; }
.views a { display: block; padding: 14px 0 12px; text-decoration: none; color: var(--muted); font-weight: 550;
  border-bottom: 2px solid transparent; }
.views a:hover { color: var(--text); }
.views a[aria-current] { color: var(--text); border-bottom-color: var(--accent); }

main { padding-top: 28px; padding-bottom: 80px; }
.score { display: grid; grid-template-columns: 1fr auto; gap: 18px 28px; align-items: center;
  padding: 22px 24px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); }
.rate { display: flex; align-items: center; gap: 20px; min-width: 0; }
.big { margin: 0; font-size: 46px; line-height: 1; font-weight: 680; letter-spacing: -.03em; }
.big small { font-size: 22px; font-weight: 600; color: var(--muted); margin-left: 2px; }
.rate .big { color: var(--agree); min-width: 1.6em; flex: none; white-space: nowrap; }
.big .none { color: var(--muted); }
.queue { text-align: right; }
.queue .big { color: var(--accent); }
.rate-label { margin: 0; font-weight: 600; }
.rate p.dim { margin: 2px 0 10px; font-size: 13.5px; }
.bar { display: block; height: 6px; width: 220px; max-width: 100%; border-radius: 99px; background: var(--line); overflow: hidden; }
.bar span { display: block; height: 100%; border-radius: 99px; background: var(--agree); }
.filters { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 12px 18px; align-items: center;
  padding-top: 18px; border-top: 1px solid var(--line); }
.seg { display: inline-flex; padding: 3px; border-radius: 10px; background: var(--panel-2); border: 1px solid var(--line); }
.seg a { padding: 6px 14px; border-radius: 7px; text-decoration: none; font-size: 13.5px; font-weight: 550; color: var(--muted); }
.seg a[aria-current] { background: var(--bg); color: var(--text); box-shadow: 0 1px 0 var(--line-2); }
.chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chips a { padding: 5px 11px; border-radius: 999px; border: 1px solid var(--line); text-decoration: none;
  font-size: 13px; color: var(--muted); font-variant-numeric: tabular-nums; }
.chips a[aria-current] { border-color: var(--accent); color: var(--accent); }

.day h2 { display: flex; align-items: center; gap: 14px; margin: 40px 0 14px; font-size: 15px; font-weight: 650; }
.day h2::after { content: ""; flex: 1; height: 1px; background: var(--line); }
.card { position: relative; margin: 0 0 16px; padding: 22px 24px 20px 28px; background: var(--panel);
  border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; }
.card::before { content: ""; position: absolute; left: 0; top: 0; bottom: 0; width: 4px; background: var(--accent); }
.card.is-agree::before { background: var(--agree); }
.card.is-disagree::before { background: var(--disagree); }
.card-head { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; }
.card-head h3, .saved-item h3 { margin: 0; font-size: 17px; font-weight: 650; letter-spacing: -.01em; }
.meta { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 3px 0 0; color: var(--muted); font-size: 13px; }
.tags { display: flex; flex-direction: column; align-items: flex-end; gap: 4px; margin: 0; flex: none; }
.tag { padding: 3px 10px; border-radius: 999px; font-size: 12.5px; font-weight: 650; }
.t-would { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
.t-saved { color: var(--agree); background: color-mix(in srgb, var(--agree) 14%, transparent); }
.t-live { color: var(--warn); background: color-mix(in srgb, var(--warn) 14%, transparent); }
.count { font-size: 12.5px; color: var(--muted); }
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
.m-open .arrow { color: var(--muted); }
.m-open .who { grid-column: span 3; }
.who { font-weight: 600; }
.slots { display: inline-flex; align-items: center; gap: 6px; }
.to { color: var(--muted); }
.slot { display: inline-block; min-width: 40px; padding: 2px 7px; border-radius: 6px; text-align: center;
  font-size: 12.5px; font-weight: 650; border: 1px solid var(--line-2); background: var(--bg); }
.slot.s-BN { color: var(--muted); border-style: dashed; }
.slot.s-IL, .slot.s-ILp, .slot.s-drop { color: var(--disagree); }
.slot.s-add { color: var(--agree); }
.why { color: var(--muted); font-size: 13.5px; }
.older { margin: 12px 0 0; font-size: 13px; color: var(--muted); font-style: italic; }
.advice { margin: 16px 0 0; padding: 12px 16px; border-radius: 10px; background: var(--panel-2);
  border: 1px solid var(--line); font-size: 14px; }
.advice span { display: block; font-size: 12px; font-weight: 650; color: var(--muted); margin-bottom: 2px; }
.aside { margin: 10px 0 0; font-size: 13.5px; color: var(--muted); }
.reason { margin: 16px 0 0; max-width: 72ch; }
.evidence h4 { margin: 14px 0 6px; font-size: 12.5px; font-weight: 650; color: var(--muted); }
.evidence ul { margin: 0; padding-left: 18px; color: var(--muted); font-size: 13.5px; }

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
.verdict .note { flex-basis: 100%; }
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

.saved { list-style: none; margin: 0; padding: 0; }
.saved-item { display: grid; grid-template-columns: 120px 1fr; gap: 16px; padding: 18px 0; border-bottom: 1px solid var(--line); }
.saved-when { color: var(--muted); font-size: 13.5px; padding-top: 2px; }
.what { margin: 10px 0 0; }
.rates td:first-child { font-weight: 600; }
.rates tr:last-child td { font-weight: 700; border-bottom: 0; }
.rate-cell { display: flex; align-items: center; gap: 10px; }
.rate-cell .bar { width: 120px; }

@media (max-width: 720px) {
  .board-in, .views-in, main { padding-left: 16px; padding-right: 16px; }
  .score { grid-template-columns: 1fr; }
  .stats { grid-template-columns: 1fr 1fr; }
  .queue { text-align: left; }
  .move { grid-template-columns: 22px 1fr; }
  .move .slots, .move .why { grid-column: 2; }
  .card-head { flex-direction: column; }
  .tags { align-items: flex-start; flex-direction: row; }
  .saved-item { grid-template-columns: 1fr; gap: 4px; }
}
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
""" + "".join(f".w-{n} {{ width: {n}%; }}" for n in range(0, 101, 5))
