"""Command line entry point (``lineups``): login, discover, run-once, adds-once,
daemon, status, mode, adds-mode, adds-replay, notes, droppable, install/uninstall,
chat-serve and dashboard."""

from __future__ import annotations

import argparse
import contextlib
import os
import plistlib
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, get_args
from zoneinfo import ZoneInfo

from lineups_agent import adds_once, adds_runner, daemon, paths, runner
from lineups_agent.adviser.claude import AddAdviser, Adviser
from lineups_agent.browser.login import login
from lineups_agent.browser.session import (
    AddDropUnconfirmed,
    BrowserBusy,
    BrowserSession,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
)
from lineups_agent.config import load_config
from lineups_agent.discover import discover
from lineups_agent.engine.droppable import DroppableStore
from lineups_agent.engine.notes import NotesStore
from lineups_agent.notify import Alerts
from lineups_agent.paths import Account, Profile
from lineups_agent.scheduler import fantasy_date
from lineups_agent.signals.nba_history import BoxScoreStore
from lineups_agent.state import StateStore
from lineups_agent.yahoo.parsers import ParseError

LABEL = "com.fantasy-lineups-agent"
Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _team(value: str) -> tuple[str, str]:
    league, sep, team = value.partition(":")
    if not (sep and league.isdigit() and team.isdigit()):
        raise argparse.ArgumentTypeError(
            f"--team must look like LEAGUE:TEAM (digits), got {value!r}"
        )
    return league, team


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lineups")
    sub = parser.add_subparsers(dest="command", required=True)
    # Always headed: a human has to type credentials.
    login_cmd = sub.add_parser(
        "login", help="log in to Yahoo (h2h, roto) or Basketball Monster (bbm) in its Chrome"
    )
    login_cmd.add_argument("account", choices=get_args(Profile))
    disc = sub.add_parser("discover", help="save sanitized Yahoo pages for fixtures")
    disc.add_argument("account", choices=get_args(Account))
    disc.add_argument("--team", action="append", default=[], metavar="L:T", type=_team)
    disc.add_argument("--out", type=Path, default=None)
    sub.add_parser("chat-serve", help="run the chat MCP server over stdio")
    once = sub.add_parser("run-once", help="run one day pass now and print the plan")
    once.add_argument("--account", choices=get_args(Account), default=None)
    once.add_argument("--live-ok", action="store_true", help="allow writes if mode is live")
    adds = sub.add_parser(
        "adds-once",
        help="one supervised roto add/drop you choose, saved on Yahoo now (needs --live-ok)",
    )
    adds.add_argument("league", help="roto league id")
    adds.add_argument("add", help="Yahoo id of the free agent to add")
    adds.add_argument("drop", help="Yahoo id of the player to drop (on the droppable list)")
    adds.add_argument("--live-ok", action="store_true", help="confirm: this writes to Yahoo")
    adds.add_argument("--out", type=Path, default=None, help="where to keep the pages read")
    sub.add_parser("daemon", help="run the always-on loop")
    sub.add_parser("status", help="show mode, heartbeat, logins and alerts")
    dash = sub.add_parser("dashboard", help="open the local cockpit to judge the agent's decisions")
    dash.add_argument("--no-open", action="store_true", help="print the URL, open no browser")
    mode = sub.add_parser("mode", help="switch between shadow and live")
    mode.add_argument("mode", choices=("shadow", "live"))
    adds_mode = sub.add_parser(
        "adds-mode", help="switch overnight roto adds off, to shadow or live"
    )
    adds_mode.add_argument("mode", choices=("off", "shadow", "live"))
    replay = sub.add_parser("adds-replay", help="re-run the add decisions of a recorded night")
    replay.add_argument("date", help="the fantasy date (YYYY-MM-DD) of the night")
    replay.add_argument(
        "--claude", action="store_true", help="ask the real Claude (counts against its cap)"
    )
    notes = sub.add_parser("notes", help="manage notes").add_subparsers(
        dest="notes_command", required=True
    )
    add = notes.add_parser("add", help="add a note")
    add.add_argument("kind", choices=("bench", "start", "guidance"))
    add.add_argument("player", nargs="?", default=None)
    add.add_argument("--league", default=None)
    add.add_argument("--until", default=None, help="ISO date or 'tonight'")
    add.add_argument("--text", default=None)
    notes.add_parser("list", help="list active notes")
    rm = notes.add_parser("remove", help="remove a note")
    rm.add_argument("id", type=int)
    drop = sub.add_parser(
        "droppable", help="manage the players the agent may drop (local only)"
    ).add_subparsers(dest="droppable_command", required=True)
    dadd = drop.add_parser("add", help="mark a player droppable in one league")
    dadd.add_argument("player")
    dadd.add_argument("--league", required=True)
    dadd.add_argument("--until", default=None, help="ISO date or 'tonight'; omit for no expiry")
    drop.add_parser("list", help="list droppable players")
    drm = drop.add_parser("remove", help="take a player off the list")
    drm.add_argument("id", type=int)
    inst = sub.add_parser("install", help="install the LaunchAgent")
    inst.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall", help="remove the LaunchAgent")
    return parser


def _discover(args: argparse.Namespace) -> int:
    teams = args.team or None
    out = args.out or Path("tests/fixtures/yahoo") / args.account
    try:
        with BrowserSession(
            args.account, own_teams=frozenset(), limits=load_config().limits
        ) as session:
            written = discover(args.account, session, out, teams, today=date.today())
    except NeedsLogin:
        print(f"log in first: uv run lineups login {args.account}")
        return 1
    for path in written:
        print(path)
    return 0


def _sessions(cfg: Any, store: StateStore, blocks: daemon.GuardBlocks) -> Any:
    """Same session wiring as the daemon (page counter, guard recorder)."""
    return daemon.make_session_factory(lambda: cfg.limits, store, lambda: blocks)


def _row(account: str, o: Any, name: str) -> list[str]:
    on_yahoo = [f"{m.name}: {m.from_slot}\u2192{m.to_slot} (on Yahoo)" for m in o.landed]
    tried = [f"{m.name}: {m.from_slot}\u2192{m.to_slot}" for m in o.moves]
    moves = ", ".join([*on_yahoo, *tried]) or "-"
    kept = len(o.kept.benched) + len(o.kept.started)
    ai = "claude" if o.used_claude else f"fallback ({o.fallback_reason or 'rules'})"
    return [
        account,
        name,
        o.fdate.isoformat(),
        moves,
        str(kept),
        "; ".join(o.problems) or "-",
        ai,
        "shadow" if o.shadow else "LIVE",
    ]


def _print_table(rows: list[list[str]]) -> None:
    head = ["account", "league", "fdate", "moves", "kept", "problems", "advice", "mode"]
    table = [head, *rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(head))]
    for r in table:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=False)).rstrip())


_PASS_PROBLEMS = {
    "needs_login": "needs login (run `lineups login {a}`, then quit Chrome with Cmd+Q)",
    "page_budget": "page budget spent",
    "browser_busy": "browser busy (a login window is open or the daemon is mid-pass; "
    "try again in a few minutes)",
}


def _pass_problem(store: StateStore, account: Account, since: datetime) -> str | None:
    results = [
        e["payload"].get("result")
        for e in store.events(since, ["pass"])
        if e["payload"].get("account") == account
    ]
    if not results or results[-1] == "ok":
        return None
    return _PASS_PROBLEMS.get(results[-1], f"pass ended with {results[-1]}").format(a=account)


def _run_once(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not (cfg.mode == "live" and args.live_ok):
        if cfg.mode == "live":
            print("mode is live but --live-ok not given: running in shadow")
        cfg = replace(cfg, mode="shadow")
    accounts = [args.account] if args.account else list(get_args(Account))
    daemon.configure_logging()
    tz = ZoneInfo(cfg.local_tz)
    store = StateStore(paths.state_db())
    notes = NotesStore(paths.notes_file())
    alerts = Alerts(store)
    adviser = Adviser(cfg.claude, store)
    blocks = daemon.GuardBlocks()
    sessions = _sessions(cfg, store, blocks)
    rows: list[list[str]] = []
    failed = False

    def log(kind: str, payload: dict) -> None:
        store.log(kind, payload, datetime.now(tz))

    def alert(key: str, title: str, body: str) -> None:
        alerts.alert(key, title, body, datetime.now(tz))

    try:
        for account in accounts:
            now = datetime.now(tz)
            fd = fantasy_date(now, cfg.fantasy_day_tz)
            fdates = [fd + timedelta(days=i) for i in range(cfg.schedule.presets_days + 1)]
            outcomes: list[Any] = []
            raised = False
            names: dict[str, str] = {}
            try:
                with sessions(account) as session:
                    leagues = runner.load_leagues(
                        session, account, store, now.date(), now=now, skip=cfg.skip_leagues
                    )
                    names = {lg.league_id: lg.name for lg in leagues}
                    outcomes = runner.run_pass(
                        session,
                        account,
                        leagues,
                        fdates,
                        now,
                        store=store,
                        notes=notes,
                        adviser=adviser,
                        alerts=alerts,
                        cfg=cfg,
                    )
            except NeedsLogin:
                print(f"{account}: {_PASS_PROBLEMS['needs_login'].format(a=account)}")
                raised = failed = True
            except BrowserBusy:
                print(f"{account}: {_PASS_PROBLEMS['browser_busy']}")
                raised = failed = True
            except (FetchFailed, PageBudgetExceeded, ParseError) as exc:
                print(f"{account}: {exc}")
                raised = failed = True
            finally:
                with contextlib.suppress(Exception):
                    daemon.flush_blocks(blocks, account, log, alert)
            if not raised:
                problem = _pass_problem(store, account, now - timedelta(seconds=1))
                if problem or not outcomes:
                    print(f"{account}: {problem or 'no leagues planned'}")
                    failed = True
            rows += [_row(account, o, names.get(o.league_id, o.league_id)) for o in outcomes]
    finally:
        store.close()
    if rows:
        _print_table(rows)
    return 1 if failed else 0


ADDS_ONCE_REFUSED = (
    "adds-once adds and drops a player on Yahoo. Run it only with the owner present, "
    "and pass --live-ok to confirm."
)
ADDS_ONCE_SANITIZE = "(sanitize with scripts/sanitize_fixture.py before a fixture)"


def _adds_once(args: argparse.Namespace) -> int:
    """The supervised first save (#20): never run by the daemon. The session gets adds
    mode live for this one command, on the owner's --live-ok."""
    if not args.live_ok:
        print(ADDS_ONCE_REFUSED)
        return 1
    cfg = load_config()
    daemon.configure_logging()
    tz = ZoneInfo(cfg.local_tz)
    now = datetime.now(tz)
    out = args.out or paths.data_dir() / "adds-once" / now.strftime("%Y%m%dT%H%M%S")
    store = StateStore(paths.state_db())
    alerts = Alerts(store)
    blocks = daemon.GuardBlocks()
    droppable = DroppableStore(paths.droppable_file()).all(fantasy_date(now, cfg.fantasy_day_tz))

    def alert(key: str, title: str, body: str) -> None:
        alerts.alert(key, title, body, datetime.now(tz))

    def log(kind: str, payload: dict) -> None:
        store.log(kind, payload, datetime.now(tz))

    session = BrowserSession(
        "roto",
        frozenset(),  # load_leagues sets the account's own teams
        cfg.limits,
        blocks.recorder("roto"),
        page_counter=store.page_counter(lambda: datetime.now(tz).date()),
        adds_mode="live",
    )
    try:
        with session:
            done = adds_once.run_adds_once(
                session,
                args.league,
                args.add,
                args.drop,
                cfg=cfg,
                store=store,
                droppable=droppable,
                now=now,
                alert=alert,
                out_dir=out,
            )
    except AddDropUnconfirmed as exc:
        print(f"UNCONFIRMED: {exc}. Check the roster on Yahoo now.")
        if out.is_dir():
            print(f"pages kept in {out} {ADDS_ONCE_SANITIZE}")
        return 1
    except NeedsLogin:
        print(f"roto: {_PASS_PROBLEMS['needs_login'].format(a='roto')}")
        return 1
    except BrowserBusy:
        print(f"roto: {_PASS_PROBLEMS['browser_busy']}")
        return 1
    except (FetchFailed, PageBudgetExceeded, ParseError, ValueError) as exc:
        print(f"roto: {exc}")
        return 1
    finally:
        with contextlib.suppress(Exception):
            daemon.flush_blocks(blocks, "roto", log, alert)
        store.close()
    for problem in done.problems:
        print(f"not sent: {problem}")
    if done.result is not None:
        r = done.result
        print("saved" if r.saved else f"not saved: {r.problem}")
        print(f"POSTs sent: {r.posts}")
    if done.saved_pages:
        print(f"pages kept in {out} {ADDS_ONCE_SANITIZE}")
    if done.keep_problem is not None:
        print(f"pages not kept: {done.keep_problem}")
    return 0 if done.saved else 1


def _notes(args: argparse.Namespace) -> int:
    from lineups_agent import chat_server as cs

    if args.notes_command == "add":
        text = args.text or f"{args.kind} {args.player or ''}".strip()
        r = cs.add_note(args.kind, text, args.player, args.league, args.until)
        if "error" in r:
            print(f"error: {r['error']}")
            return 1
        n = r["note"]
        print(f"note {n['id']} added (until {n['until']})")
        return 0
    if args.notes_command == "list":
        r = cs.list_notes()
        if "error" in r:
            print(f"error: {r['error']}")
            return 1
        if not r["notes"]:
            print("no active notes")
        for n in r["notes"]:
            print(
                f"{n['id']}  {n['kind']}  {n['player'] or '-'}  "
                f"league={n['league'] or 'all'}  until {n['until']}  {n['text']}"
            )
        return 0
    r = cs.remove_note(args.id)
    if r.get("error"):
        print(f"error: {r['error']}")
        return 1
    print(f"note {args.id} removed" if r["removed"] else f"no note {args.id}")
    return 0 if r["removed"] else 1


def _droppable(args: argparse.Namespace) -> int:
    from lineups_agent import chat_server as cs

    if args.droppable_command == "add":
        r = cs.set_droppable(args.player, args.league, args.until)
        if "error" in r:
            print(f"error: {r['error']}")
            return 1
        e = r["droppable"]
        print(
            f"droppable {e['id']}: {e['player']} in league {e['league']} until {e['until'] or 'removed'}"
        )
        return 0
    if args.droppable_command == "list":
        r = cs.list_droppable()
        if "error" in r:
            print(f"error: {r['error']}")
            return 1
        if not r["droppable"]:
            print("no droppable players")
        for e in r["droppable"]:
            print(
                f"{e['id']}  {e['player']}  league={e['league']}  by {e['added_by']}  "
                f"until {e['until'] or 'removed'}"
            )
        return 0
    r = cs.remove_droppable(args.id)
    if r.get("error"):
        print(f"error: {r['error']}")
        return 1
    print(f"droppable {args.id} removed" if r["removed"] else f"no droppable {args.id}")
    return 0 if r["removed"] else 1


def _sources_line(sources: dict | None) -> None:
    """Each post source's latest line, a failing one first with its reason, and when it was
    read if an earlier pass than the last read it."""
    from lineups_agent.signals.health import SourceHealth

    if not sources:
        print("adds sources: no watch pass has read them yet")
        return
    lines = [
        (h, raw.get("at"))
        for raw in sources["lines"]
        if (h := SourceHealth.from_json(raw)) is not None
    ]
    lines.sort(key=lambda line: not line[0].failing)
    failing = sum(1 for h, _ in lines if h.failing)
    head = f"{failing} failing, " if failing else ""
    said = [h.line if at == sources["at"] else f"{h.line} (read {at})" for h, at in lines]
    print(f"adds sources: {head}last read {sources['at']}: " + "; ".join(said))


def _status() -> int:
    from lineups_agent import chat_server as cs

    r = cs.status()
    if "error" in r:
        print(f"error: {r['error']}")
        return 1
    print(f"mode:    {r['mode']}")
    print(f"adds:    {r['adds_mode']}")
    print(f"daemon:  {_daemon_line(r['daemon'])}")
    for acct, v in r["logins"].items():
        print(f"login {acct}: " + (f"{v['result']} at {v['at']}" if v else "no pass yet"))
    print(f"claude:  {r['claude']['used_today']}/{r['claude']['cap']} calls today")
    a = r["adds"]
    last = a["last_watch_pass"]
    if last:
        leagues = last.get("leagues", 0)
        read = last.get("leagues_read", leagues)  # a pass from before #57 read them all
        print(
            f"adds watch: last pass {last['at']} ({last['result']}): "
            f"{last.get('events', 0)} events, {read} leagues read, "
            f"{leagues - read} on their last read, "
            f"{last.get('adds', 0)} adds decided; Claude {a['claude_used_today']}/"
            f"{a['claude_cap']} add calls today"
        )
        if last.get("bbm"):  # the pass's Basketball Monster read, when it asked for one
            print(f"adds BBM:  {last['bbm']}")
    else:
        print("adds watch: no pass yet")
    p = a["pages"]
    shut = ": the watch passes can read no Yahoo page today" if p.get("watch_shut_out") else ""
    print(
        f"adds pages: {p['watch_today']} Yahoo pages read by watch passes today; roto "
        f"{p['roto_today']} of {p['cap']}, the last {p['reserve']} kept for lineups{shut}"
    )
    _sources_line(a.get("sources"))
    x = a["x"]  # what X's reads cost this month: the wider vocabulary's price (#87)
    print(
        f"adds X: ${x['spent_usd']:.2f} of ${x['budget_usd']:.2f} in {x['month']}: "
        f"{x['posts']} posts read, {x['users']} accounts looked up"
    )
    past = a.get("last_season")
    if past is None:
        print("history: last season: no day pass has reached it yet")
    else:
        error = f" (last error: {past['error']})" if past["error"] else ""
        print(f"history: last season: {past['held']}/{past['of']}{error}")
    c = r["chrome"]
    tested = f"the browser tests last passed on Chrome {c['tested_major']}"
    if not c["version"]:
        print(f"chrome:  no session yet ({tested})")
    else:
        print(f"chrome:  {c['untested'] or c['version'] + ' (' + tested + ')'}")
    print(f"alerts (24h): {len(r['alerts'])}")
    for a in r["alerts"]:
        tag = "" if a["notified"] else (" (quiet)" if a["sent"] else " (repeat)")
        print(f"  {a['at']}  {a['title']}{tag}: {a.get('body') or ''}")
    return 0


def _dashboard(open_browser: bool) -> int:
    from lineups_agent.dashboard.launch import open_dashboard

    r = open_dashboard(open_browser)
    if "error" in r:
        print(f"error: {r['error']}")
        return 1
    how = "reused the running cockpit" if r["reused"] else "started the cockpit"
    print(f"{how}: {r['url']}")
    if r["opened"]:
        print("opened in your browser")
    return 0


def _daemon_line(d: Any) -> str:
    """``status()``'s daemon as one line: running, busy with a step, hung, or not running."""
    if not isinstance(d, dict):
        return str(d)
    beat = f"heartbeat {d['heartbeat_age_s']}s ago"
    if d["state"] == "busy":
        return f"busy: {d['busy']} for {d['busy_s'] // 60} min ({beat})"
    if d["state"] == "not running":
        return f"not running: {d['hung']} hung for {d['hung_s'] // 60} min ({beat})"
    return f"running ({beat})"


def _mode(value: str) -> int:
    from lineups_agent import chat_server as cs

    r = cs.set_mode(value)
    if "error" in r:
        print(f"error: {r['error']}")
        return 1
    print(f"mode is now {r['mode']}. {r['message']}")
    return 0


def _adds_mode(value: str) -> int:
    from lineups_agent import chat_server as cs

    r = cs.set_mode(value, target="adds")
    if "error" in r:
        print(f"error: {r['error']}")
        return 1
    print(f"adds mode is now {r['mode']}. {r['message']}")
    return 0


def _adds_replay(args: argparse.Namespace) -> int:
    cfg = load_config()
    fdate = date.fromisoformat(args.date)
    store = StateStore(paths.state_db()) if args.claude else None
    try:
        adviser = (
            AddAdviser(cfg.claude, store, cfg.adds.claude_daily_cap) if store is not None else None
        )
        passes = adds_runner.replay(
            paths.data_dir() / "nights",
            fdate,
            BoxScoreStore().seasons(2),
            adviser,
            timeout_s=cfg.claude.day_timeout_s,
        )
    finally:
        if store is not None:
            store.close()
    if not passes:
        print(f"no recorded watch passes for {fdate.isoformat()}")
        return 1
    for line in adds_runner.replay_lines(passes):
        print(line)
    return 0


# --- LaunchAgent -----------------------------------------------------------


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def launch_agents_dir() -> Path:
    return Path.home() / "Library/LaunchAgents"


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _plist_dict() -> dict[str, Any]:
    root = repo_root()
    if not (root / "pyproject.toml").exists():
        raise RuntimeError(f"{root} is not a source checkout (no pyproject.toml)")
    cfg = load_config()
    uv, claude = cfg.claude.uv, cfg.claude.executable
    if not (os.path.isfile(uv) and os.access(uv, os.X_OK)):
        raise RuntimeError(f"uv not found or not executable at {uv}")
    if not os.path.isfile(claude):
        print(f"warning: claude not found at {claude}; Claude advice will fall back to rules")
    dirs = [str(Path(uv).parent), str(Path(claude).parent)]
    dirs += ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    dirs = list(dict.fromkeys(dirs))
    env = {"PATH": ":".join(dirs)}
    if "LINEUPS_AGENT_HOME" in os.environ:
        env["LINEUPS_AGENT_HOME"] = os.environ["LINEUPS_AGENT_HOME"]
    log = str(paths.data_dir() / "daemon.log")
    return {
        "Label": LABEL,
        "ProgramArguments": [uv, "run", "--directory", str(root), "lineups", "daemon"],
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ExitTimeOut": 180,
        "ProcessType": "Background",
        "EnvironmentVariables": env,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _target() -> str:
    return f"gui/{os.getuid()}/{LABEL}"


def _loaded(run: Runner) -> bool:
    return run(["launchctl", "print", _target()]).returncode == 0


NOT_LOADED_RC = (3, 113)
NOT_LOADED_TEXT = ("no such process", "could not find", "not found")


def install(
    *,
    dry_run: bool = False,
    run: Runner = _run,
    agents_dir: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    try:
        data = _plist_dict()
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}")
        return 1
    plist = (agents_dir or launch_agents_dir()) / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    cmds = [
        f"launchctl bootout {_target()}  (only if already loaded)",
        f"launchctl bootstrap {domain} {plist}",
    ]
    if dry_run:
        print(plistlib.dumps(data).decode())
        print(f"would write {plist}")
        for c in cmds:
            print(f"would run: {c}")
        return 0
    for acct in get_args(Account):
        if not paths.profile_dir(acct).exists():
            print(f"warning: no login profile for {acct}: run `lineups login {acct}`")
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(data))
    if _loaded(run):
        run(["launchctl", "bootout", _target()])
        for _ in range(20):  # bootout is asynchronous: wait for it (~10 s)
            if not _loaded(run):
                break
            sleep(0.5)
    res = run(["launchctl", "bootstrap", domain, str(plist)])
    if res.returncode != 0:
        plist.unlink(missing_ok=True)
        msg = (res.stderr or res.stdout or "").strip()
        print(f"error: launchctl bootstrap failed: {msg}")
        return 1
    print(f"installed {plist}")
    return 0


def _not_loaded(res: subprocess.CompletedProcess) -> bool:
    text = f"{res.stdout or ''} {res.stderr or ''}".lower()
    return res.returncode in NOT_LOADED_RC or any(t in text for t in NOT_LOADED_TEXT)


def uninstall(*, run: Runner = _run, agents_dir: Path | None = None) -> int:
    plist = (agents_dir or launch_agents_dir()) / f"{LABEL}.plist"
    res = run(["launchctl", "bootout", _target()])
    if res.returncode != 0:
        if not _not_loaded(res):
            msg = (res.stderr or res.stdout or "").strip()
            print(f"error: launchctl bootout failed: {msg}; plist kept")
            return 1
        print("agent was not loaded")
    try:
        plist.unlink(missing_ok=True)
    except OSError as exc:
        print(f"error: could not remove {plist}: {exc}")
        return 1
    print("uninstalled")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args)
    except Exception as exc:  # noqa: BLE001 - expected failures print one line
        print(f"error: {exc}")
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "login":
        return login(args.account)
    if args.command == "discover":
        return _discover(args)
    if args.command == "run-once":
        return _run_once(args)
    if args.command == "adds-once":
        return _adds_once(args)
    if args.command == "daemon":
        return daemon.main()
    if args.command == "status":
        return _status()
    if args.command == "dashboard":
        return _dashboard(not args.no_open)
    if args.command == "mode":
        return _mode(args.mode)
    if args.command == "adds-mode":
        return _adds_mode(args.mode)
    if args.command == "adds-replay":
        return _adds_replay(args)
    if args.command == "notes":
        return _notes(args)
    if args.command == "droppable":
        return _droppable(args)
    if args.command == "install":
        return install(dry_run=args.dry_run)
    if args.command == "uninstall":
        return uninstall()
    if args.command == "chat-serve":
        from lineups_agent.chat_server import (
            serve,  # lazy: keeps mcp off other commands
        )

        serve()
        return 0
    raise AssertionError(f"unhandled command {args.command}")  # argparse prevents it
