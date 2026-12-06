"""MCP server (stdio) for talking to the lineup agent: notes, the droppable list, who gains
when a player is out and the owner's hints, status, last night, mode, and opening the cockpit.

Local files and the state database only. It has no tool that touches Yahoo and it
must never import the browser package (a test pins that).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer

from lineups_agent import paths, tested_chrome
from lineups_agent.config import SETTABLE_ADDS_MODES, Limits, load_config
from lineups_agent.config import set_adds_mode as _set_adds_mode
from lineups_agent.config import set_mode as _set_mode
from lineups_agent.engine.droppable import Droppable, DroppableStore
from lineups_agent.engine.hints import Hint, HintStore
from lineups_agent.engine.notes import Note, NotesStore
from lineups_agent.gains_map import GainsMap, MapRow
from lineups_agent.scheduler import fantasy_date
from lineups_agent.signals import health
from lineups_agent.signals.nba_history import GAMES_PER_SEASON
from lineups_agent.state import StateStore, watch_pages

HEARTBEAT_MAX_AGE_S = 300
# A step shows as busy once it has run this long; a shorter one is just running.
BUSY_AFTER_S = 60
# A step that has made no progress for ``hung_after_s`` is hung, though its heartbeat thread
# still beats: longer than one account pass could take reading the whole day's page budget.
HUNG_FLOOR_S = 2 * 3600
PAGE_LOAD_S = 3  # a page's own load, on top of the pacing delay
HUNG_MARGIN_S = 30 * 60  # Claude calls (three of day_timeout_s) and the rest of the pass
_PICKUP = "The daemon picks it up at its next day pass (12:00 or 20:00) or on restart."
ADDS_OWN_MODE = (
    "This mode governs lineup saves only: overnight roto adds keep their own mode, {adds}"
    ' (set_mode with target="adds" changes it).'
)
ADDS_LIVE_NOTE = (
    "In live the agent adds free agents in the roto account and drops only players on your"
    " droppable list, at most [adds] adds_per_league_day per league a day: keep it at 1 in"
    " config.toml for the first week."
)
KINDS = ("bench", "start", "guidance")
ACCOUNTS = ("h2h", "roto")

mcp = MCPServer(
    "fantasy-lineups",
    instructions=(
        "Talk to the fantasy lineups agent: store notes, keep the droppable list, check "
        "status, read last night's summary, switch shadow/live. Nothing here touches Yahoo."
    ),
)


def _now() -> datetime:
    return datetime.now(UTC)


def _note(n: Note) -> dict[str, Any]:
    d = asdict(n)
    d["created"] = n.created.isoformat()
    d["until"] = n.until.isoformat()
    return d


def _resolve_until(until: str | None, now: datetime) -> date | None:
    if until is None or not until.strip():
        return None
    word = until.strip().lower()
    if word in ("tonight", "today"):
        return fantasy_date(now, load_config().fantasy_day_tz)
    return date.fromisoformat(word)


@mcp.tool()
def add_note(
    kind: str,
    text: str,
    player: str | None = None,
    league: str | None = None,
    until: str | None = None,
) -> dict:
    """Store a note: kind is bench, start or guidance. player is required for bench/start,
    as the user typed it or the full name. league (id) is optional: omit for all leagues.
    until is an ISO date, "tonight" or "today"; omit for two weeks."""
    if kind not in KINDS:
        return {"error": f"invalid kind {kind!r}: use one of {', '.join(KINDS)}"}
    now = _now()
    try:
        end = _resolve_until(until, now)
        fdate = fantasy_date(now, load_config().fantasy_day_tz)
        if end is not None and end < fdate:
            return {"error": f"until {end.isoformat()} is already past"}
        note = NotesStore(paths.notes_file()).add(
            kind, player or None, league or None, text, fdate, end
        )
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - tools never raise
        return {"error": f"could not store note: {exc}"}
    return {"note": _note(note)}


@mcp.tool()
def list_notes() -> dict:
    """List the active notes (id, kind, player, league, text, expiry)."""
    try:
        cfg = load_config()
        today = fantasy_date(_now(), cfg.fantasy_day_tz)
        notes = NotesStore(paths.notes_file()).all(today)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {"notes": [_note(n) for n in notes]}


@mcp.tool()
def remove_note(id: int) -> dict:
    """Remove a note by id."""
    try:
        return {"removed": NotesStore(paths.notes_file()).remove(id), "id": id}
    except Exception as exc:  # noqa: BLE001
        return {"removed": False, "id": id, "error": str(exc)}


def _droppable(e: Droppable) -> dict[str, Any]:
    d = asdict(e)
    d["until"] = e.until.isoformat() if e.until else None
    return d


@mcp.tool()
def set_droppable(player: str, league: str, until: str | None = None) -> dict:
    """Mark a player droppable in one league (id required): once overnight adds are on, the
    agent may drop him to add a free agent. until is an ISO date, "tonight" or "today"; omit
    to keep him on the list until removed. Writes a local file only, never Yahoo."""
    now = _now()
    try:
        end = _resolve_until(until, now)
        fdate = fantasy_date(now, load_config().fantasy_day_tz)
        entry = DroppableStore(paths.droppable_file()).add(league, player, fdate, end)
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - tools never raise
        return {"error": f"could not store droppable player: {exc}"}
    return {"droppable": _droppable(entry)}


@mcp.tool()
def list_droppable() -> dict:
    """List the droppable players still in force (id, league, player, added_by, until)."""
    try:
        today = fantasy_date(_now(), load_config().fantasy_day_tz)
        entries = DroppableStore(paths.droppable_file()).all(today)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {"droppable": [_droppable(e) for e in entries]}


@mcp.tool()
def remove_droppable(id: int) -> dict:
    """Take a player off the droppable list by id."""
    try:
        return {"removed": DroppableStore(paths.droppable_file()).remove(id), "id": id}
    except Exception as exc:  # noqa: BLE001
        return {"removed": False, "id": id, "error": str(exc)}


def _hint(h: Hint) -> dict[str, Any]:
    d = asdict(h)
    d["until"] = h.until.isoformat() if h.until else None
    d["by"] = "owner"
    return d


def _hints() -> HintStore:
    return HintStore(paths.hints_file())


@mcp.tool()
def add_hint(out: str, gains: str, note: str | None = None, until: str | None = None) -> dict:
    """Store the owner's who-gains hint: when ``out`` is out, ``gains`` (his teammate) gains,
    shown beside the learned map in who_gains and marked as the owner's. Full names. note is
    optional; until is an ISO date, "tonight" or "today", omit to keep it until removed. It
    goes once either player leaves the team. Writes a local file only, never Yahoo."""
    now = _now()
    try:
        end = _resolve_until(until, now)
        fdate = fantasy_date(now, load_config().fantasy_day_tz)
        hint = _hints().add(out, gains, fdate, GainsMap().rosters(), note=note, until=end)
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - tools never raise
        return {"error": f"could not store hint: {exc}"}
    return {"hint": _hint(hint)}


@mcp.tool()
def list_hints() -> dict:
    """List the owner's who-gains hints still in force (id, out, gains, note, until, team)."""
    try:
        today = fantasy_date(_now(), load_config().fantasy_day_tz)
        store = _hints()
        store.retire(GainsMap().rosters())
        hints = store.all(today)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {"hints": [_hint(h) for h in hints]}


@mcp.tool()
def remove_hint(id: int) -> dict:
    """Remove one of the owner's who-gains hints by id."""
    try:
        return {"removed": _hints().remove(id), "id": id}
    except Exception as exc:  # noqa: BLE001
        return {"removed": False, "id": id, "error": str(exc)}


def _map_row(row: MapRow) -> dict[str, Any]:
    e = row.entry
    return {
        "player": e.player,
        "team": e.team,
        "position": e.position,
        "basis": e.found.basis,
        "note": e.found.note,
        "lines": list(e.found.lines()),
        "sample": {
            "this_season": {"missed": e.missed, "played": e.played},
            "last_season": {"missed": e.past_missed, "played": e.past_played},
        },
        "confidence": e.confidence,
        "computed_at": row.computed_at.isoformat(),
    }


@mcp.tool()
def who_gains(player: str) -> dict:
    """Who gains when ``player`` (full name) is out: the map's learned teammates, best first by
    9-cat value shrunk by sample, each as a "(learned)" line (the value, minutes, the 9
    categories, usage, over how many games without him this season and last, confidence), and up
    to 2 "(position)" lines: bench teammates at his position (under 20 minutes a game this
    season; at most 1 start and under 25 minutes a game over his latest 5 games with him) with
    no learned gain, by minutes, with either no games without him yet or too few to learn from
    (the line says which); none for a regular with no known position. The position lines come
    after the learned ones, or first when every learned line is of low confidence (one of no
    known position stays last). His own position, sample and confidence, and the owner's hints
    marked as the owner's. Says so for a player who is not a regular or has no sample. Learned
    from NBA box scores on this Mac; reads local files only."""
    try:
        today = fantasy_date(_now(), load_config().fantasy_day_tz)
        gains_map = GainsMap()
        rosters = gains_map.rosters()
        hints = _hints()
        hints.retire(rosters)
        owner = [_hint(h) for h in hints.when_out(player, today)]
        if gains_map.empty():
            return {
                "player": player,
                "map": None,
                "message": "the who-gains map is not built yet: the daemon builds it at a day"
                " pass once it holds box scores",
                "hints": owner,
            }
        rows = gains_map.find(player)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    if not rows:
        return {
            "player": player,
            "map": [],
            "message": f"{player} is not a regular in the map (20+ minutes a game over 3+"
            " games this season, for the team he is on now), or not a name NBA.com uses",
            "hints": owner,
        }
    found = [_map_row(r) for r in rows]
    for f in found:
        if f["basis"] == "position":
            f["message"] = f"no sample to learn from: {f['note']}"
    return {"player": player, "map": found, "hints": owner}


def hung_after_s(limits: Limits) -> int:
    """How long a step may go without progress before it is hung: the whole day's Yahoo
    pages at the slowest pacing plus each page's load, a margin, and never under two hours.
    400 pages (the default) gives the floor; 600 gives 2.5 hours."""
    pages = limits.yahoo_daily_pages * (limits.delay_max_s + PAGE_LOAD_S)
    return max(HUNG_FLOOR_S, round(pages) + HUNG_MARGIN_S)


def daemon_state(beat: dict | None, now: datetime, hung_after: int) -> Any:
    """The daemon from its last heartbeat (None: none in the last five minutes, so the
    process is gone): ``running``, ``busy`` with a step that has run over ``BUSY_AFTER_S``,
    or ``not running`` when that step has made no progress for ``hung_after`` seconds,
    since the heartbeat thread beats on through a hang. A beat without ``busy_s`` (a daemon
    from before it) is running."""
    if beat is None:
        return "not running"
    age = max(0, round((now - beat["at"]).total_seconds()))
    what, busy_s = beat["payload"].get("busy"), beat["payload"].get("busy_s") or 0
    if busy_s > hung_after:
        return {
            "state": "not running",
            "hung": what or "the main loop",
            "hung_s": busy_s,
            "heartbeat_age_s": age,
        }
    if what is not None and busy_s > BUSY_AFTER_S:
        return {"state": "busy", "busy": what, "busy_s": busy_s, "heartbeat_age_s": age}
    return {"state": "running", "heartbeat_age_s": age}


@mcp.tool()
def status() -> dict:
    """Mode, adds mode, daemon heartbeat, last login per account, Claude calls today, the
    adds watch passes' Yahoo pages today against the roto budget and the lineups' reserve
    (``watch_shut_out``: the reserve leaves the watch passes no page today),
    what each post source gave the last watch pass that read them, how far the box-score
    history holds last season (``last_season``: games held of 1230, the last error),
    the Chrome the sessions run against the one the browser tests passed on, alerts (24h)."""
    try:
        cfg = load_config()
        now = _now()
        local = ZoneInfo(cfg.local_tz)
        store = StateStore(paths.state_db())
        try:
            beats = store.events(now - timedelta(seconds=HEARTBEAT_MAX_AGE_S), ["heartbeat"])
            daemon = daemon_state(beats[-1] if beats else None, now, hung_after_s(cfg.limits))
            logins: dict[str, Any] = dict.fromkeys(ACCOUNTS)
            for e in store.events(now - timedelta(days=7), ["pass"]):
                acct = e["payload"].get("account")
                logins[acct] = {
                    "result": e["payload"].get("result"),
                    "at": e["at"].astimezone(local).isoformat(),
                }
            today = fantasy_date(now, cfg.fantasy_day_tz)
            used = store.count("claude", today)
            adds_used = store.count("claude_adds", today)
            last_watch = store.value("adds:last_pass")
            last_backfill = store.value("adds:backfill")
            day = now.astimezone(local).date()  # the page counters' day
            cap = cfg.limits.yahoo_daily_pages
            reserve = store.lineup_reserve(
                "roto", day, cfg.adds.page_reserve, cfg.adds.page_reserve_margin
            )
            pages = {
                "watch_today": store.count(watch_pages("roto"), day),
                "roto_today": store.count("pages:roto", day),
                "cap": cap,
                "reserve": reserve,
                "watch_shut_out": reserve >= cap,  # the reserve leaves the watch passes no page
            }
            sources = _sources(store, now, local, ZoneInfo(cfg.fantasy_day_tz))
            chrome = store.value(tested_chrome.VERSION_KEY)
            alerts = [
                {
                    "key": e["payload"].get("key"),
                    "title": e["payload"].get("title"),
                    "body": e["payload"].get("body"),
                    "sent": bool(e["payload"].get("sent")),
                    # Older rows predate quiet alerts: then every sent alert was notified.
                    "notified": bool(e["payload"].get("notified", e["payload"].get("sent"))),
                    "at": e["at"].astimezone(local).isoformat(),
                }
                for e in store.events(now - timedelta(hours=24), ["alert"])
            ]
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {
        "mode": cfg.mode,
        "adds_mode": cfg.adds.mode,
        "daemon": daemon,
        "logins": logins,
        "claude": {"used_today": used, "cap": cfg.claude.daily_cap},
        "adds": {
            "claude_used_today": adds_used,
            "claude_cap": cfg.adds.claude_daily_cap,
            "last_watch_pass": json.loads(last_watch) if last_watch else None,
            "pages": pages,
            "sources": sources,
            "last_season": _last_season(last_backfill),
        },
        "chrome": {
            "version": chrome,
            "tested_major": tested_chrome.TESTED_CHROME_MAJOR,
            "untested": tested_chrome.untested(chrome) if chrome else None,
        },
        "alerts": alerts,
    }


def _last_season(record: str | None) -> dict | None:
    """The previous season's games held, of ``GAMES_PER_SEASON``, and the last run's
    error, from the day pass's last backfill record; None before one reached it."""
    past = json.loads(record).get("past") if record else None
    if not isinstance(past, dict):
        return None
    return {
        "season": past.get("season"),
        "held": past.get("held", 0),
        "of": GAMES_PER_SEASON,
        "error": past.get("error"),
    }


def _sources(
    store: StateStore, now: datetime, local: ZoneInfo, fantasy_tz: ZoneInfo
) -> dict | None:
    """Each post source's latest line over the last week's watch passes (``adds_sources``),
    the most recently read first, each with when it was read: a pass that stopped before a
    source keeps that source's earlier line, and a ``not read`` (BBM, no add call) keeps the
    last real read, unless it failed before the daemon's latest start (``health.as_of``)."""
    events = store.events(now - timedelta(days=7), [health.EVENT])
    if not events:
        return None
    latest: dict[str, tuple[datetime, dict]] = {}  # in the order a pass reads them
    for e in events:
        for raw in e["payload"].get("sources") or []:
            if isinstance(raw, dict) and "source" in raw:
                old = latest.get(str(raw["source"]))
                if old is None or health.supersedes(raw.get("status"), old[1].get("status")):
                    latest[str(raw["source"])] = (e["at"], raw)
    newest = sorted(latest.values(), key=lambda line: line[0], reverse=True)
    started = health.started_at(store.value(health.STARTED))
    lines = []
    for at, raw in newest:
        h = health.SourceHealth.from_json(raw)
        stood = health.as_of(h, at.astimezone(local), started, now, fantasy_tz) if h else None
        if stood is not None and stood is not h:
            raw = stood.to_json()  # a failure from before the restart: not read since
        lines.append({**raw, "at": at.astimezone(local).isoformat()})
    return {"at": events[-1]["at"].astimezone(local).isoformat(), "lines": lines}


@mcp.tool()
def last_night() -> dict:
    """The latest nightly summary: its Markdown and path."""
    try:
        files = sorted(paths.summaries_dir().glob("*.md"))
    except OSError as exc:
        return {"error": str(exc)}
    if not files:
        return {"summary": None, "message": "no summaries yet"}
    latest = files[-1]
    return {"path": str(latest), "date": latest.stem, "markdown": latest.read_text()}


@mcp.tool()
def set_mode(mode: str, target: str = "lineups") -> dict:
    """Switch a mode, only when the user explicitly asks. target "lineups" (the default):
    "live" or "shadow". target "adds" (overnight roto adds): "off", "shadow" or "live";
    "live" lets the agent add free agents and drop players from the droppable list on
    Yahoo, so set it only on the user's explicit word for adds."""
    if target == "adds":
        if mode not in SETTABLE_ADDS_MODES:
            return {"error": f"adds mode must be 'off', 'shadow' or 'live', got {mode!r}"}
        try:
            _set_adds_mode(mode)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)}
        message = f"{_PICKUP} {ADDS_LIVE_NOTE}" if mode == "live" else _PICKUP
        return {"target": "adds", "mode": mode, "message": message}
    if target != "lineups":
        return {"error": f"target must be 'lineups' or 'adds', got {target!r}"}
    if mode not in ("live", "shadow"):
        return {"error": f"mode must be 'live' or 'shadow', got {mode!r}"}
    try:
        _set_mode(mode)  # type: ignore[arg-type]
        adds = load_config().adds.mode
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    message = _PICKUP
    if adds != "off":
        # The lineups mode governs lineup saves only: say what the adds keep doing.
        message += f" {ADDS_OWN_MODE.format(adds=adds)}"
    return {"target": "lineups", "mode": mode, "message": message}


@mcp.tool()
def open_dashboard() -> dict:
    """Open the cockpit in the user's browser: every league, roto first, and a page per league
    with each roto add and lineup change the agent made (a dry run in shadow), its reasons and
    what it decided on, for the user to judge (Agree / I'd do it differently). Starts its local
    server if none runs and
    returns the URL. Reads and writes local state only, never Yahoo."""
    from lineups_agent.dashboard.launch import open_dashboard as _open

    return _open()


def serve() -> None:
    mcp.run("stdio")
