"""The cockpit's read model: events, verdicts and status in, view models out.

Pure apart from ``snapshot``, which reads the state DB. No HTTP and no HTML here.

- A lineup card is the latest plan per account, league and fantasy date (``plan_detail``,
  or an older ``shadow_moves`` with the moves only); older different plans for that key
  count as replaced.
- An add card is an ``adds_decision`` that would add a player.
- "Saved on Yahoo" lists the verified lineup writes and the add/drops that held.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from lineups_agent.models import BENCH, IL_SLOTS, Verdict
from lineups_agent.notify import NOTIFY_KEYS
from lineups_agent.state import StateStore

# ponytail: two weeks of events per page view; a date picker over older nights if wanted
WINDOW = timedelta(days=14)
FANTASY_TZ = ZoneInfo("America/Los_Angeles")  # Yahoo's fantasy day, as config's default
KINDS = (
    "plan_detail",
    "shadow_moves",
    "adds_decision",
    "lineup_write",
    "lineup_write_confirmed",
    "add_drop",
)
ACCOUNTS = ("h2h", "roto")
# Alerts shown in full: the ones the owner must act on (design.md, Quiet by default).
MUST_ACT_PREFIXES = ("login:", "guard:")
SLOT_ORDER = ("PG", "SG", "G", "SF", "PF", "F", "C", "Util", BENCH, "IL", "IL+")
Show = Literal["todo", "judged", "all"]
Direction = Literal["sit", "start", "shift", "il"]


def lineup_key(account: str, league: str, fdate: str, moves: Iterable[dict]) -> str:
    """A lineup decision's identity: account, league, fantasy date and the sorted moves."""
    parts = sorted(f"{m['id']}:{m['from']}>{m['to']}" for m in moves)
    return f"lineup|{account}|{league}|{fdate}|{';'.join(parts)}"


def add_key(account: str, league: str, fdate: str, add: str, drop: str | None) -> str:
    """An add decision's identity: account, league, fantasy date, the add and the drop."""
    return f"add|{account}|{league}|{fdate}|{add}|{drop or ''}"


@dataclass(frozen=True)
class Judged:
    verdict: str  # agree | disagree
    note: str
    at: datetime


@dataclass(frozen=True)
class MoveView:
    id: str
    name: str
    from_slot: str
    to_slot: str
    direction: Direction
    reason: str | None


@dataclass(frozen=True)
class RowView:
    id: str
    name: str
    team: str
    status: str | None
    opponent: str | None
    tip: datetime | None
    locked: bool
    rank: int | None
    before: str
    after: str

    @property
    def changed(self) -> bool:
        return self.before != self.after


@dataclass(frozen=True)
class LineupCard:
    key: str
    account: str
    league: str
    league_name: str
    fdate: date
    at: datetime
    live: bool
    saved: bool  # live only: a verified save for this league and date followed the plan
    moves: tuple[MoveView, ...]
    rows: tuple[RowView, ...]
    detailed: bool  # False: recorded before reasons were logged (moves only)
    advice: str | None
    notes_applied: tuple[str, ...]
    kept_benched: tuple[str, ...]
    kept_started: tuple[str, ...]
    replaced: int  # older different plans for this league and date
    replaced_judged: Judged | None  # the owner's verdict on a plan this one replaced
    verdict: Judged | None
    kind: Literal["lineup"] = "lineup"


@dataclass(frozen=True)
class PlayerRef:
    id: str
    name: str


@dataclass(frozen=True)
class AddCard:
    key: str
    account: str
    league: str
    league_name: str
    fdate: date
    at: datetime
    live: bool
    add: PlayerRef
    drop: PlayerRef | None
    reason: str
    evidence: tuple[str, ...]
    confidence: str | None
    horizon_days: int | None
    sent: bool
    saved: bool
    verdict: Judged | None
    kind: Literal["add"] = "add"


Card = LineupCard | AddCard


@dataclass(frozen=True)
class SavedView:
    at: datetime
    account: str
    league: str
    league_name: str
    fdate: date
    moves: tuple[MoveView, ...]  # a lineup save
    add: PlayerRef | None  # an add/drop
    drop: PlayerRef | None
    supervised: bool


@dataclass(frozen=True)
class Rate:
    account: str
    league: str
    league_name: str
    judged: int
    agreed: int
    to_judge: int

    @property
    def pct(self) -> int | None:
        return round(100 * self.agreed / self.judged) if self.judged else None


@dataclass(frozen=True)
class Login:
    account: str
    result: str | None  # the last pass's result: ok, needs_login, …; None: no pass yet
    at: datetime | None


@dataclass(frozen=True)
class AlertView:
    key: str
    title: str
    body: str
    at: datetime


@dataclass(frozen=True)
class Header:
    error: str | None  # status could not be read
    mode: str
    adds_mode: str
    daemon: str  # running | busy | not running
    daemon_detail: str | None  # busy with / hung in
    heartbeat_age_s: int | None
    logins: tuple[Login, ...]
    claude_used: int
    claude_cap: int
    pages: tuple[tuple[str, int], ...]  # account, Yahoo pages today
    page_cap: int
    last_watch_at: datetime | None
    last_watch_result: str | None
    must_act: tuple[AlertView, ...]
    other_alerts: int


@dataclass(frozen=True)
class Cockpit:
    header: Header
    cards: tuple[Card, ...]  # newest fantasy date first
    saved: tuple[SavedView, ...]  # newest first
    overall: Rate
    leagues: tuple[Rate, ...]
    fdates: tuple[date, ...]  # newest first
    now: datetime  # local
    today: date  # the fantasy date now: older plans can no longer happen

    def card(self, key: str) -> Card | None:
        return next((c for c in self.cards if c.key == key), None)

    def to_judge(self) -> int:
        return sum(1 for c in self.cards if _open(c, self.today))


@dataclass(frozen=True)
class Snapshot:
    """What one page view reads: the window's events, every verdict, ``status()`` and the
    Yahoo pages of today per account."""

    events: Sequence[dict]
    verdicts: Sequence[Verdict]
    status: dict
    pages: dict[str, int]
    now: datetime
    tz: ZoneInfo
    fantasy_tz: ZoneInfo = FANTASY_TZ


def snapshot(
    store: StateStore,
    status: dict,
    now: datetime,
    tz: ZoneInfo,
    fantasy_tz: ZoneInfo = FANTASY_TZ,
) -> Snapshot:
    """Read the cockpit's inputs from the state DB."""
    day = now.astimezone(tz).date()  # the page counters' day
    return Snapshot(
        events=store.events(now - WINDOW, KINDS),
        verdicts=store.verdicts(),
        status=status,
        pages={a: store.count(f"pages:{a}", day) for a in ACCOUNTS},
        now=now,
        tz=tz,
        fantasy_tz=fantasy_tz,
    )


def _open(card: Card, today: date) -> bool:
    """Still to judge: no verdict, and its fantasy date has not passed. A past plan the
    owner never judged stays under All."""
    return card.verdict is None and card.fdate >= today


def select(cards: Iterable[Card], show: Show, fdate: date | None, today: date) -> list[Card]:
    """The cards a filter shows: to judge, judged or all, on one fantasy date or all."""
    return [
        c
        for c in cards
        if (fdate is None or c.fdate == fdate)
        and (
            show == "all"
            or (show == "todo" and _open(c, today))
            or (show == "judged" and c.verdict is not None)
        )
    ]


def build(snap: Snapshot) -> Cockpit:
    tz = snap.tz
    events = [{**e, "at": e["at"].astimezone(tz)} for e in snap.events]
    names = _league_names(events)
    players = _player_names(events)
    judged = {v.key: Judged(v.verdict, v.note, v.at.astimezone(tz)) for v in snap.verdicts}
    cards: list[Card] = [
        *_lineup_cards(events, names, judged, tz),
        *_add_cards(events, names, judged),
    ]
    cards.sort(key=lambda c: (-c.fdate.toordinal(), c.account, c.league_name.lower(), c.kind))
    today = snap.now.astimezone(snap.fantasy_tz).date()
    overall, leagues = _rates(snap.verdicts, cards, names, today)
    return Cockpit(
        header=_header(snap, tz),
        cards=tuple(cards),
        saved=tuple(_saved(events, names, players)),
        overall=overall,
        leagues=leagues,
        fdates=tuple(sorted({c.fdate for c in cards}, reverse=True)),
        now=snap.now.astimezone(tz),
        today=today,
    )


# -- lineups -------------------------------------------------------------------------------


def _league_names(events: Iterable[dict]) -> dict[tuple[str, str], str]:
    names: dict[tuple[str, str], str] = {}
    for e in events:
        p = e["payload"]
        if p.get("league_name") and p.get("league"):
            names[(p.get("account", ""), p["league"])] = p["league_name"]
    return names


def _name(names: dict[tuple[str, str], str], account: str, league: str) -> str:
    return names.get((account, league), f"League {league}")


def _player_names(events: Iterable[dict]) -> dict[str, str]:
    players: dict[str, str] = {}
    for e in events:
        p = e["payload"]
        for m in p.get("moves") or ():
            players[m["id"]] = m["name"]
        for side in ("add", "drop"):
            if isinstance(p.get(side), dict):
                players[p[side]["id"]] = p[side]["name"]
    return players


def _benchish(slot: str) -> bool:
    return slot == BENCH or slot in IL_SLOTS


def _direction(m: dict) -> Direction:
    off, on = _benchish(m["from"]), _benchish(m["to"])
    if off and on:
        return "il"
    if on:
        return "sit"
    return "start" if off else "shift"


def _paired(moves: Sequence[dict]) -> list[dict]:
    """The moves as pairs: each player who sits, then who takes his slot; the rest after."""
    sits = [m for m in moves if _direction(m) == "sit"]
    starts = [m for m in moves if _direction(m) == "start"]
    rest = [m for m in moves if _direction(m) in ("shift", "il")]
    out: list[dict] = []
    for s in sits:
        out.append(s)
        taker = next((m for m in starts if m["to"] == s["from"]), None)
        if taker is not None:
            starts.remove(taker)
            out.append(taker)
    return [*out, *starts, *rest]


def _moves(moves: Sequence[dict], reasons: dict[str, str]) -> tuple[MoveView, ...]:
    return tuple(
        MoveView(m["id"], m["name"], m["from"], m["to"], _direction(m), reasons.get(m["id"]))
        for m in _paired(moves)
    )


def _slot_rank(slot: str) -> float:
    """Where a slot sits in a lineup: active slots in Yahoo's order, an unknown active slot
    just before the bench, then the bench and IL."""
    return SLOT_ORDER.index(slot) if slot in SLOT_ORDER else SLOT_ORDER.index(BENCH) - 0.5


def _rows(raw: Sequence[dict], tz: ZoneInfo) -> tuple[RowView, ...]:
    rows = [
        RowView(
            id=r["id"],
            name=r["name"],
            team=r.get("team") or "",
            status=r.get("status"),
            opponent=r.get("opponent"),
            tip=datetime.fromisoformat(r["tip"]).astimezone(tz) if r.get("tip") else None,
            locked=bool(r.get("locked")),
            rank=r.get("rank"),
            before=r["before"],
            after=r["after"],
        )
        for r in raw
    ]
    return tuple(sorted(rows, key=lambda r: _slot_rank(r.after)))


def _lineup_cards(
    events: Sequence[dict],
    names: dict[tuple[str, str], str],
    judged: dict[str, Judged],
    tz: ZoneInfo,
) -> list[LineupCard]:
    plans: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    writes: dict[tuple[str, str, str], list[datetime]] = defaultdict(list)
    for e in events:
        p = e["payload"]
        where = (p.get("account", ""), p.get("league", ""), p.get("fdate", ""))
        if e["kind"] in ("plan_detail", "shadow_moves") and p.get("moves"):
            plans[where].append(e)
        elif (e["kind"] == "lineup_write" and p.get("verified")) or (
            e["kind"] == "lineup_write_confirmed"
        ):
            writes[where].append(e["at"])
    cards = []
    for (account, league, fdate), group in plans.items():
        keys = [lineup_key(account, league, fdate, e["payload"]["moves"]) for e in group]
        key, latest = keys[-1], group[-1]
        same = [e for e, k in zip(group, keys, strict=True) if k == key]
        detail = next((e for e in reversed(same) if e["kind"] == "plan_detail"), None)
        chosen = detail or latest
        p = chosen["payload"]
        older = [k for k in dict.fromkeys(keys) if k != key]
        older_judged = [judged[k] for k in older if k in judged]
        live = detail is not None and p.get("shadow") is False
        rows = _rows(p.get("rows") or (), tz) if detail else ()
        by_id = {r.id: r.name for r in rows}
        kept = p.get("kept") or {}
        cards.append(
            LineupCard(
                key=key,
                account=account,
                league=league,
                league_name=_name(names, account, league),
                fdate=date.fromisoformat(fdate),
                at=latest["at"],
                live=live,
                saved=live and any(at >= chosen["at"] for at in writes[(account, league, fdate)]),
                moves=_moves(p["moves"], p.get("reasons") or {}),
                rows=rows,
                detailed=detail is not None,
                advice=p.get("advice"),
                notes_applied=tuple(p.get("notes_applied") or ()),
                kept_benched=tuple(by_id.get(i, i) for i in kept.get("benched") or ()),
                kept_started=tuple(by_id.get(i, i) for i in kept.get("started") or ()),
                replaced=len(older),
                replaced_judged=max(older_judged, key=lambda j: j.at) if older_judged else None,
                verdict=judged.get(key),
            )
        )
    return cards


# -- adds ----------------------------------------------------------------------------------


def _ref(raw: Any) -> PlayerRef | None:
    return PlayerRef(raw["id"], raw["name"]) if isinstance(raw, dict) else None


def _add_cards(
    events: Sequence[dict], names: dict[tuple[str, str], str], judged: dict[str, Judged]
) -> list[AddCard]:
    latest: dict[str, dict] = {}
    for e in events:
        p = e["payload"]
        if e["kind"] == "adds_decision" and p.get("add"):
            drop = p["drop"]["id"] if isinstance(p.get("drop"), dict) else None
            latest[
                add_key(p.get("account", "roto"), p["league"], p["fdate"], p["add"]["id"], drop)
            ] = e
    cards = []
    for key, e in latest.items():
        p = e["payload"]
        account = p.get("account", "roto")
        cards.append(
            AddCard(
                key=key,
                account=account,
                league=p["league"],
                league_name=_name(names, account, p["league"]),
                fdate=date.fromisoformat(p["fdate"]),
                at=e["at"],
                live=p.get("outcome") not in (None, "shadow"),
                add=PlayerRef(p["add"]["id"], p["add"]["name"]),
                drop=_ref(p.get("drop")),
                reason=p.get("reason") or "",
                evidence=tuple(p.get("evidence") or ()),
                confidence=p.get("confidence"),
                horizon_days=p.get("horizon_days"),
                sent=bool(p.get("sent")),
                saved=bool(p.get("saved")),
                verdict=judged.get(key),
            )
        )
    return cards


# -- saved on Yahoo ------------------------------------------------------------------------


def _saved(
    events: Sequence[dict], names: dict[tuple[str, str], str], players: dict[str, str]
) -> list[SavedView]:
    out: list[SavedView] = []
    sent: dict[tuple, dict] = {}  # the last write per league, date and attempt
    for e in events:
        p, kind = e["payload"], e["kind"]
        account, league = p.get("account", ""), p.get("league", "")
        where = (account, league, p.get("fdate"), p.get("attempt"))
        moves: list[dict] | None = None
        add = drop = None
        supervised = False
        if kind == "lineup_write":
            sent[where] = p
            moves = p.get("moves") if p.get("verified") else None
        elif kind == "lineup_write_confirmed" and where in sent:
            moves = sent[where].get("moves")
        elif kind == "adds_decision" and p.get("saved"):
            add, drop = _ref(p.get("add")), _ref(p.get("drop"))
        elif kind == "add_drop" and p.get("saved"):
            add = PlayerRef(p["add"], players.get(p["add"], f"player {p['add']}"))
            drop_id = p.get("drop")
            drop = (
                PlayerRef(drop_id, players.get(drop_id, f"player {drop_id}")) if drop_id else None
            )
            supervised = bool(p.get("supervised"))
        if moves is None and add is None:
            continue
        out.append(
            SavedView(
                at=e["at"],
                account=account,
                league=league,
                league_name=_name(names, account, league),
                fdate=date.fromisoformat(p["fdate"]),
                moves=_moves(moves or (), {}),
                add=add,
                drop=drop,
                supervised=supervised,
            )
        )
    return sorted(out, key=lambda s: s.at, reverse=True)


# -- agreement -----------------------------------------------------------------------------


def _rates(
    verdicts: Sequence[Verdict],
    cards: Sequence[Card],
    names: dict[tuple[str, str], str],
    today: date,
) -> tuple[Rate, tuple[Rate, ...]]:
    judged: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for v in verdicts:
        tally = judged[(v.account, v.league)]
        tally[0] += 1
        tally[1] += v.verdict == "agree"
    for c in cards:
        if _open(c, today):
            judged[(c.account, c.league)][2] += 1
    leagues = tuple(
        sorted(
            (Rate(a, lg, _name(names, a, lg), *t) for (a, lg), t in judged.items()),
            key=lambda r: (r.account, r.league_name.lower()),
        )
    )
    overall = Rate(
        "",
        "",
        "All leagues",
        sum(r.judged for r in leagues),
        sum(r.agreed for r in leagues),
        sum(r.to_judge for r in leagues),
    )
    return overall, leagues


# -- header --------------------------------------------------------------------------------


def _at(raw: str | None, tz: ZoneInfo) -> datetime | None:
    return datetime.fromisoformat(raw).astimezone(tz) if raw else None


def _must_act(key: str) -> bool:
    return key in NOTIFY_KEYS or key.startswith(MUST_ACT_PREFIXES)


def _resolved(key: str, at: datetime, ok_since: dict[str, datetime]) -> bool:
    """A login alert is over once a later pass of that account went through."""
    account = key.removeprefix("login:")
    return key.startswith("login:") and account in ok_since and ok_since[account] > at


def _header(snap: Snapshot, tz: ZoneInfo) -> Header:
    s = snap.status
    if "error" in s:
        return Header(
            s["error"], "?", "?", "unknown", None, None, (), 0, 0, (), 0, None, None, (), 0
        )
    d = s["daemon"]
    state = d if isinstance(d, str) else d["state"]
    detail = None if isinstance(d, str) else d.get("busy") or d.get("hung")
    age = None if isinstance(d, str) else d.get("heartbeat_age_s")
    logins = tuple(
        Login(a, (v or {}).get("result"), _at((v or {}).get("at"), tz))
        for a, v in s["logins"].items()
    )
    ok_since = {lg.account: lg.at for lg in logins if lg.result == "ok" and lg.at}
    latest: dict[str, dict] = {}
    others = 0
    for a in s["alerts"]:
        key = a["key"] or ""
        if not _must_act(key):
            others += 1
        elif not _resolved(key, _at(a["at"], tz), ok_since):  # type: ignore[arg-type]
            latest[key] = a
    must = tuple(
        AlertView(a["key"], a["title"] or "", a.get("body") or "", _at(a["at"], tz))  # type: ignore[arg-type]
        for a in sorted(latest.values(), key=lambda a: a["at"], reverse=True)
    )
    watch = s["adds"]["last_watch_pass"] or {}
    return Header(
        error=None,
        mode=s["mode"],
        adds_mode=s["adds_mode"],
        daemon=state,
        daemon_detail=detail,
        heartbeat_age_s=age,
        logins=logins,
        claude_used=s["claude"]["used_today"],
        claude_cap=s["claude"]["cap"],
        pages=tuple((a, snap.pages.get(a, 0)) for a in ACCOUNTS),
        page_cap=s["adds"]["pages"]["cap"],
        last_watch_at=_at(watch.get("at"), tz),
        last_watch_result=watch.get("result"),
        must_act=must,
        other_alerts=others,
    )
