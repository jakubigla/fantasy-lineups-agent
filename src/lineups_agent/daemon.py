"""The always-on loop: day passes, pre-game checks, the night's caffeinate hold
and the summary. Thin wiring over ``run_pass``, ``plan_events``, ``Alerts``,
``Caffeinate`` and ``write_summary``.

Time: ``clock()`` is epoch seconds; every datetime is aware, shown in
``cfg.local_tz`` and compared as an instant. The loop naps in 1 s steps so a
stop request is seen within a second; a tick runs every 30 s. Sleep is seen as
drift between the wall clock and ``monotonic()`` (which stops while macOS
sleeps): drift growing by more than 120 s runs a catch-up day pass, even when
the Mac slept in the middle of a pass.

Planning: after a day pass the events are re-planned from the pass's start, and
overdue pre-game checks of the old plan are kept, so a check that fell due while
a pass ran still runs late. Overdue offsets of one ``(account, tip)`` collapse
into one run; a check is stale only once its tip has passed. Due pre-game checks
also run between the accounts of a day pass. A full day pass absorbs scheduled
day passes that fell due while it ran; a single-account retry does not.

A night starts at the evening day pass (or a start/wake after it) when the plan
holds a summary for that night, and ends at that summary. While it lasts the
daemon collects every outcome for the summary, and on a night with games it
holds ``caffeinate`` and checks the power source.

Adds watch passes (``adds_runner``, only while ``[adds] mode`` is not ``off``) run
with each full day pass and then on their own clock (``scheduler.next_watch``):
every 15 minutes from an hour before the scoreboard's first tip until an hour
after its last final. Pre-game checks due at the same time run first. In
``live`` the watch pass's roto session alone carries adds mode ``live`` (every
other session is ``off``), and a league where it kept an add gets its lineup
pass next (``_after_adds``), once no lineup check is due soon, so the new player
starts if he plays.

Heartbeat: a ``heartbeat`` row at most once a minute, from the loop between ticks and from
a thread while a step runs, so a long step (the season's box scores, a long pass) never
reads as a dead daemon. Each row says what the loop is doing (``busy``: the innermost
step's name, None between steps) and for how long it has made no progress (``busy_s``,
on the monotonic clock, so a sleeping Mac adds nothing). The thread beats on through a
hang, so ``busy_s`` keeps growing and ``lineups status`` calls a step that has run far too
long hung.
"""

import contextlib
import logging
import signal
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from lineups_agent import adds_runner, paths, runner, tested_chrome
from lineups_agent.adds_writer import LiveWriter
from lineups_agent.adviser.claude import Adviser
from lineups_agent.browser.session import (
    BrowserBusy,
    BrowserSession,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
)
from lineups_agent.config import AddsConfig, AddsMode, Config, load_config
from lineups_agent.engine.droppable import DroppableStore
from lineups_agent.engine.notes import NotesStore
from lineups_agent.models import LeagueInfo, TeamPage
from lineups_agent.notify import Alerts, write_summary
from lineups_agent.paths import BBM, Account, Profile
from lineups_agent.power import Caffeinate, on_ac_power
from lineups_agent.runner import LeagueOutcome
from lineups_agent.scheduler import (
    Event,
    Slate,
    Tips,
    fantasy_date,
    next_watch,
    night_of,
    plan_events,
)
from lineups_agent.signals import health
from lineups_agent.signals.nba_history import BoxScoreStore
from lineups_agent.state import StateStore
from lineups_agent.yahoo.parsers import ParseError

__all__ = [
    "ACCOUNTS",
    "Daemon",
    "GuardBlocks",
    "configure_logging",
    "flush_blocks",
    "main",
    "make_session_factory",
]

log = logging.getLogger(__name__)

ACCOUNTS: tuple[Account, ...] = ("h2h", "roto")
TICK_S = 30
NAP_S = 1.0
WAKE_JUMP_S = 120
BUSY_RETRY_S = 60
MAX_BUSY_RETRIES = 15
HEARTBEAT_S = 60
BEAT_WAKE_S = 30.0  # how often (real seconds) the heartbeat thread wakes to beat if due
# A watch pass yields to a lineup check due within an add call's timeout plus this: the
# Yahoo reads and the rest of the pass fit in it, so the check runs on time.
WATCH_YIELD_SLACK = timedelta(minutes=2)
MAX_ALARMS_KEPT = 50
BATTERY_BODY = "Laptop on battery: plug it in so tonight's checks run"
_TB_TAIL = 2000
_ORDER = {"day_pass": 0, "pregame": 1, "summary": 2}
_RAN_KEEP = timedelta(days=1)

# ``factory(account)``, or ``factory("roto", adds_mode="live")`` for a live watch pass.
SessionFactory = Callable[..., AbstractContextManager[Any]]
BlockSink = Callable[[str, str, str, bool], None]


@dataclass(frozen=True)
class _Retry:
    """A BrowserBusy retry: ``event`` keeps its original time (a pre-game retry
    goes stale once its tip passes); ``due`` is when to try again."""

    event: Event
    attempt: int
    due: datetime


class GuardBlocks:
    """``on_block`` reports per account during a pass.

    Called from Playwright route callbacks, so it only counts and queues: no
    rows, no notifications. The daemon flushes it after each pass: one
    ``guard_blocks`` event for the routine ones, an alert for alarming ones.
    """

    def __init__(self) -> None:
        self._routine: dict[str, Counter[str]] = {}
        self._alarming: dict[str, list[dict]] = {}

    def recorder(self, account: Profile) -> BlockSink:
        def record(method: str, url: str, reason: str, alarming: bool) -> None:
            if alarming:
                queue = self._alarming.setdefault(account, [])
                if len(queue) < MAX_ALARMS_KEPT:
                    queue.append({"method": method, "url": url[:500], "reason": reason})
                return
            try:
                host = urlsplit(url).hostname or "?"
            except ValueError:
                host = "?"
            self._routine.setdefault(account, Counter())[host] += 1

        return record

    def drain(self, account: Profile) -> tuple[Counter[str], list[dict]]:
        return self._routine.pop(account, Counter()), self._alarming.pop(account, [])


def flush_blocks(
    blocks: GuardBlocks,
    account: Profile,
    log: Callable[[str, dict], None],
    alert: Callable[[str, str, str], None],
) -> None:
    """After a pass: one summary row for routine blocks, an alert for alarming ones."""
    routine, alarming = blocks.drain(account)
    if routine:
        log(
            "guard_blocks",
            {
                "account": account,
                "count": sum(routine.values()),
                "hosts": dict(routine.most_common(20)),
            },
        )
    for block in alarming:
        log("guard_block", {"account": account, **block})
    if alarming:
        first = alarming[0]
        more = f" (+{len(alarming) - 1} more)" if len(alarming) > 1 else ""
        alert(
            f"guard:{account}",
            "Request blocked",
            f"{first['method']} {first['url']}: {first['reason']}{more}",
        )


class RequestLog:
    """While a log is open for an account (a watch pass's), every request its guarded
    session let out (``sent``, as handed on) or the guard blocked, as
    ``(method, url, "sent" | "blocked: <reason>")``. Called from Playwright callbacks: it
    only appends."""

    def __init__(self) -> None:
        self._open: dict[Profile, list[tuple[str, str, str]]] = {}

    def sent(self, account: Profile) -> Callable[[str, str], None]:
        def record(method: str, url: str) -> None:
            if (entries := self._open.get(account)) is not None:
                entries.append((method, url, "sent"))

        return record

    def blocked(self, account: Profile) -> BlockSink:
        def record(method: str, url: str, reason: str, alarming: bool) -> None:
            if (entries := self._open.get(account)) is not None:
                entries.append((method, url, f"blocked: {reason}"))

        return record

    @contextmanager
    def collect(self, account: Profile) -> Iterator[list[tuple[str, str, str]]]:
        entries: list[tuple[str, str, str]] = []
        self._open[account] = entries
        try:
            yield entries
        finally:
            self._open.pop(account, None)


def make_session_factory(
    limits: Callable[[], Any],
    store: StateStore,
    blocks: Callable[[], GuardBlocks],
    requests: Callable[[], RequestLog] = RequestLog,
    bbm_pages: Callable[[], int] = lambda: AddsConfig().bbm_daily_pages,
) -> SessionFactory:
    """The one way a BrowserSession is built: persistent page counter, guard recorder and
    request log. ``limits`` is called per session so a reloaded config applies. Adds mode
    is ``off`` for every session but the roto account's asked for ``live`` (a live watch
    pass's): the guard lets the add/drop POST out of no other. Each session's Chrome
    version is kept for ``lineups status``; one the browser tests never passed on is a
    quiet alert, throttled as every alert is. The ``bbm`` profile's session (Basketball
    Monster, never Yahoo) has its own daily page cap, ``bbm_pages()``."""
    tz = ZoneInfo(load_config().local_tz)
    page_counter = store.page_counter(lambda: datetime.now(tz).date())
    alerts = Alerts(store)

    def on_chrome(version: str) -> None:
        store.set_value(tested_chrome.VERSION_KEY, version)
        problem = tested_chrome.untested(version)
        if problem is not None:
            alerts.alert(tested_chrome.ALERT_KEY, "Chrome untested", problem, datetime.now(tz))

    def sessions(account: Profile, adds_mode: AddsMode = "off") -> BrowserSession:
        guard = blocks().recorder(account)
        logged = requests().blocked(account)

        def on_block(method: str, url: str, reason: str, alarming: bool) -> None:
            guard(method, url, reason, alarming)
            logged(method, url, reason, alarming)

        return BrowserSession(
            account,
            frozenset(),  # load_leagues / the daemon set the user's teams
            limits(),
            on_block,
            page_counter=page_counter,
            on_request=requests().sent(account),
            adds_mode="live" if account == "roto" and adds_mode == "live" else "off",
            on_chrome=on_chrome,
            daily_pages=bbm_pages() if account == BBM else None,
        )

    return sessions


class Daemon:
    def __init__(
        self,
        cfg: Config,
        store: StateStore,
        notes: NotesStore,
        sessions_factory: SessionFactory,
        adviser: Adviser | None,
        alerts: Alerts,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        *,
        # Side effects on the real Mac: required, so a test can't reach them by default.
        caffeinate: Any,
        ac_power: Callable[[], bool],
        reload_config: Callable[[], Config] | None,
        monotonic: Callable[[], float] = time.monotonic,
        run_pass: Callable[..., list[LeagueOutcome]] = runner.run_pass,
        load_leagues: Callable[..., list[LeagueInfo]] = runner.load_leagues,
        summaries_dir: Path | None = None,
        accounts: Sequence[Account] = ACCOUNTS,
        watcher: Any = None,
        droppable: DroppableStore | None = None,
    ) -> None:
        self._cfg = cfg
        self._store = store
        self._notes = notes
        self._sessions = sessions_factory
        self._adviser = adviser
        self._alerts = alerts
        self._clock = clock
        self._sleep = sleep
        self._monotonic = monotonic
        self._run_pass = run_pass
        self._load_leagues = load_leagues
        self._reload = reload_config
        self._caffeinate = caffeinate
        self._ac_power = ac_power
        self._summaries_dir = summaries_dir
        self._accounts = tuple(accounts)
        self._watcher = watcher  # an AddsWatcher; None: no adds watch passes
        self._droppable = droppable  # None: no droppable upkeep on roster reads
        self.blocks = GuardBlocks()
        self.requests = RequestLog()  # a watch pass's Yahoo requests, as sent or blocked
        self._watch_at: datetime | None = None
        self._watch_backfill = False  # a day pass's backfill still to run
        self._after_adds: set[str] = set()  # roto leagues a live add changed: lineups next
        self._slate: Slate | None = None

        self._stop = False
        self._events: list[Event] = []
        self._retries: list[_Retry] = []
        self._ran: dict[tuple[Account | None, datetime], datetime] = {}
        self._tips: Tips = {}
        self._leagues: dict[Account, tuple[date, list[LeagueInfo]]] = {}
        self._night: date | None = None
        self._night_fdate: date | None = None
        self._night_games = False
        self._power_checked: date | None = None
        self._night_outcomes: list[tuple[Account, LeagueOutcome, bool]] = []
        self._collecting: list[tuple[Account, LeagueOutcome, bool]] | None = None
        self._summarised: date | None = None
        self._last_beat: float | None = None
        self._beat_failing = False  # a beat failed and was logged; the next good one clears it
        # What the loop is doing (the innermost step, None between steps) and since when
        # (monotonic): read by the heartbeat thread, replaced whole, never mutated.
        self._doing: tuple[str | None, float] = (None, monotonic())
        self._drift: float | None = None

    # -- control -----------------------------------------------------------------

    @property
    def cfg(self) -> Config:
        return self._cfg

    @property
    def stopping(self) -> bool:
        return self._stop

    def request_stop(self) -> None:
        """Set the stop flag and stop a running Claude child. Signal-safe."""
        self._stop = True
        for adviser in (self._adviser, self._watcher):
            if adviser is not None:
                with contextlib.suppress(Exception):
                    adviser.terminate_running()

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.request_stop())

    def run_forever(self) -> None:
        """Day pass now, then a tick every 30 s until the stop flag is set. A heartbeat
        thread runs alongside, for the steps that outlast a heartbeat."""
        stop_beats = threading.Event()
        beats = threading.Thread(
            target=self._beat_while, args=(stop_beats,), name="heartbeat", daemon=True
        )
        self._record_start()
        self._heartbeat()
        beats.start()
        try:
            self._guard("restore", self._restore)
            self._slept()  # baseline drift
            if not self._stop:
                self._guard("start", lambda: self._day_pass("start"))
            while not self._stop:
                self._nap(TICK_S)
                if self._stop:
                    break
                self._heartbeat()
                self._guard("tick", self._tick)
        finally:
            stop_beats.set()
            beats.join(timeout=5)
            self._caffeinate.release()
            log.info("daemon stopped")

    def _record_start(self) -> None:
        """When this run started, as a state value: a source's failure read before it is shown
        as not read since the restart (``signals.health.as_of``). Never raises."""
        with contextlib.suppress(Exception):
            self._store.set_value(health.STARTED, self._now().isoformat())

    def _beat_while(self, stop: threading.Event) -> None:
        """The heartbeat thread: a beat when one is due, until ``stop`` is set."""
        while not stop.wait(BEAT_WAKE_S):
            self._heartbeat()

    def _restore(self) -> None:
        """The last summarised night, so a restart never reopens it."""
        since = self._now() - timedelta(days=3)
        for e in self._store.events(since, ["summary"]):
            night = e["payload"].get("night")
            if night:
                self._summarised = date.fromisoformat(night)

    def _nap(self, seconds: float) -> None:
        slept = 0.0
        while slept < seconds and not self._stop:
            step = min(NAP_S, seconds - slept)
            self._sleep(step)
            slept += step

    def _slept(self) -> float:
        """Seconds the Mac slept since the last call: growth of wall - monotonic."""
        drift = self._clock() - self._monotonic()
        previous, self._drift = self._drift, drift
        return 0.0 if previous is None else drift - previous

    # -- the loop ----------------------------------------------------------------

    def _tick(self) -> None:
        slept = self._slept()
        if slept > WAKE_JUMP_S:
            self._log("wake", {"slept_s": round(slept)})
            log.info("slept %.0f s: catch-up day pass", slept)
            self._day_pass("wake")
        if self._cfg.schedule.day_passes and not any(e.kind == "day_pass" for e in self._events):
            self._replan(self._now(), full=True)  # e.g. a crash before the re-plan
        self._run_due()
        self._guard("after adds", self._after_adds_pass)
        if self._watch_at is not None and not self._stop and self._now() >= self._watch_at:
            self._watch(backfill=False)

    def _heartbeat(self) -> None:
        """A ``heartbeat`` row, unless one went out in the last minute. Called from the
        loop and from the heartbeat thread, so it never raises; the first of a run of failed
        beats is a warning in agent.log, since status then says the daemon is not running."""
        try:
            ts = self._clock()
            if self._last_beat is not None and ts - self._last_beat < HEARTBEAT_S:
                return
            self._last_beat = ts
            what, since = self._doing
            upcoming = sorted(e.at for e in self._events)
            self._store.log(
                "heartbeat",
                {
                    "events": len(self._events),
                    "retries": len(self._retries),
                    "next": upcoming[0].isoformat() if upcoming else None,
                    "night": self._night.isoformat() if self._night else None,
                    "busy": what,
                    "busy_s": max(0, round(self._monotonic() - since)),
                },
                self._now(),
            )
            self._beat_failing = False
        except Exception as exc:
            if not self._beat_failing:
                log.warning("heartbeat not written, so status may say not running: %r", exc)
            self._beat_failing = True

    def _pop_due(self, kinds: Iterable[str] | None = None) -> tuple[Event, int] | None:
        """The earliest due event (or retry), removed. Due pre-game checks of the
        same ``(account, tip)`` are removed with it and run as one."""
        now = self._now()
        wanted = set(kinds) if kinds is not None else None
        due: list[tuple[datetime, Event, _Retry | None]] = [
            (e.at, e, None) for e in self._events if e.at <= now
        ]
        due += [(r.due, r.event, r) for r in self._retries if r.due <= now]
        if wanted is not None:
            due = [d for d in due if d[1].kind in wanted]
        if not due:
            return None
        first = min(due, key=lambda d: (d[0], _ORDER[d[1].kind]))
        group = [first]
        if first[1].kind == "pregame":
            key = (first[1].account, first[1].tip)
            group = [d for d in due if d[1].kind == "pregame" and (d[1].account, d[1].tip) == key]
        for _, event, retry in group:
            if retry is None:
                self._events.remove(event)
            else:
                self._retries.remove(retry)
        event = first[1]
        if len(group) > 1:
            leagues = frozenset().union(*(d[1].leagues for d in group))
            event = replace(event, leagues=leagues, at=max(d[1].at for d in group))
        attempt = max((d[2].attempt for d in group if d[2] is not None), default=0)
        return event, attempt

    def _run_due(self, kinds: Iterable[str] | None = None) -> None:
        while not self._stop:
            popped = self._pop_due(kinds)
            if popped is None:
                return
            event, attempt = popped
            self._guard(
                f"{event.kind} {event.account or ''}".strip(),
                lambda e=event, n=attempt: self._run_event(e, n),
            )

    def _run_event(self, event: Event, attempt: int) -> None:
        if event.kind == "day_pass":
            accounts = (event.account,) if event.account else None
            self._day_pass("retry" if attempt else "scheduled", accounts, attempt)
        elif event.kind == "pregame":
            self._pregame(event, attempt)
        else:
            self._summary()

    # -- passes ------------------------------------------------------------------

    def _reload_config(self) -> None:
        if self._reload is None:
            return
        try:
            self._cfg = self._reload()
        except Exception as exc:  # noqa: BLE001 - keep the last good config
            self._log("config_error", {"error": repr(exc)})
            self._alert("config", "Config error", f"Config not reloaded: {exc}")

    def _fdates(self, now: datetime) -> list[date]:
        fd = fantasy_date(now, self._cfg.fantasy_day_tz)
        return [fd + timedelta(days=i) for i in range(self._cfg.schedule.presets_days + 1)]

    def _day_pass(
        self,
        reason: str,
        accounts: Sequence[Account] | None = None,
        attempt: int = 0,
    ) -> None:
        self._reload_config()
        start = self._now()
        full = accounts is None
        accounts = tuple(accounts or self._accounts)
        fdates = self._fdates(start)
        self._log("day_pass", {"reason": reason, "accounts": list(accounts)})
        log.info("day pass (%s) for %s, fdates %s", reason, accounts, fdates)
        if (self._night is not None and self._night_games) or self._in_window(start):
            self._caffeinate.hold()  # the pass itself must not be slept through
        self._collecting = []  # outcomes until we know whether the night starts
        try:
            for i, account in enumerate(accounts):
                if i:
                    self._run_due(kinds={"pregame"})  # between accounts
                if self._stop:
                    break
                self._retries = [
                    r
                    for r in self._retries
                    if not (r.event.kind == "day_pass" and r.event.account == account)
                ]
                event = Event(start, "day_pass", account, frozenset(), fdates[0])
                outcomes = self._guard(
                    f"day_pass {account}",
                    lambda a=account, e=event: self._account_pass(
                        a, fdates, pregame=False, only=None, event=e, attempt=attempt
                    ),
                )
                if outcomes is None:
                    continue
                self._set_tips(account, outcomes, fdates[0])
                self._collect([(account, o, False) for o in outcomes])
            self._replan(start, full=full)
            self._update_night(fdates[0])
        finally:
            self._collecting = None
        if full and not self._stop:
            self._watch(backfill=True)

    def _pregame(self, event: Event, attempt: int) -> None:
        now = self._now()
        assert event.account is not None
        if event.tip is not None and now >= event.tip:
            self._log(
                "event_skipped",
                {
                    "kind": "pregame",
                    "account": event.account,
                    "at": event.at.isoformat(),
                    "tip": event.tip.isoformat(),
                    "reason": "tip passed",
                },
            )
            return
        if event.tip is not None:
            key = (event.account, event.tip)
            self._ran[key] = max(self._ran.get(key, event.at), event.at)
        if self._night is not None and self._night_games:
            self._caffeinate.hold()  # re-held if caffeinate died
            self._check_power()
        outcomes = self._account_pass(
            event.account,
            [event.fdate],
            pregame=True,
            only=set(event.leagues),
            event=event,
            attempt=attempt,
        )
        if outcomes is not None:
            self._collect([(event.account, o, True) for o in outcomes])

    def _collect(self, items: list[tuple[Account, LeagueOutcome, bool]]) -> None:
        if self._night is not None:
            self._night_outcomes += items
        elif self._collecting is not None:  # inside a day pass that may start the night
            self._collecting += items

    def _account_pass(
        self,
        account: Account,
        fdates: list[date],
        *,
        pregame: bool,
        only: set[str] | None,
        event: Event,
        attempt: int,
    ) -> list[LeagueOutcome] | None:
        """One session, one ``run_pass``. None when the pass did not run."""
        now = self._now()
        try:
            with self._sessions(account) as session:
                leagues = self._leagues_or_alert(session, account, now, pregame)
                if leagues is None:
                    return None
                return self._run_pass(
                    session,
                    account,
                    leagues,
                    fdates,
                    now,
                    store=self._store,
                    notes=self._notes,
                    adviser=self._adviser,
                    alerts=self._alerts,
                    cfg=self._cfg,
                    pregame=pregame,
                    only_leagues=only,
                    **({"on_roster": self._roster_seen} if self._droppable is not None else {}),
                )
        except BrowserBusy:
            self._busy(account, event, attempt, now)
        except NeedsLogin as exc:
            self._log("needs_login", {"account": account, "reason": exc.reason})
            self._alert(
                f"login:{account}",
                "Yahoo login needed",
                f"The {account} account needs a login: run `lineups login {account}`. "
                f"({exc.reason})",
            )
        finally:
            self._flush_blocks(account)
        return None

    def _leagues_or_alert(
        self, session: Any, account: Account, now: datetime, pregame: bool
    ) -> list[LeagueInfo] | None:
        """The account's leagues; known Yahoo failures get their own alert."""
        try:
            return self._leagues_for(session, account, now, refresh=not pregame)
        except PageBudgetExceeded:
            self._log("leagues_failed", {"account": account, "error": "page budget"})
            self._alert(
                f"budget:{account}",
                "Yahoo page budget spent",
                f"The {account} account used its daily page budget; lineups wait until tomorrow.",
            )
        except FetchFailed as exc:
            self._log("leagues_failed", {"account": account, "error": str(exc)})
            self._alert(f"fetch:{account}:home", "Yahoo page failed", f"{account} home: {exc}")
        except ParseError as exc:
            self._log("leagues_failed", {"account": account, "error": str(exc)})
            self._alert(f"parse:{account}:home", "Yahoo page changed", f"{account} home: {exc}")
        return None

    def _flush_blocks(self, account: Profile) -> None:
        flush_blocks(self.blocks, account, self._log, self._alert)

    def _busy(self, account: Account, event: Event, attempt: int, now: datetime) -> None:
        self._log("browser_busy", {"account": account, "attempt": attempt + 1})
        if attempt + 1 > MAX_BUSY_RETRIES:
            self._log("retry_gave_up", {"account": account, "kind": event.kind})
            self._alert(
                f"busy:{account}",
                "Lineups: browser busy",
                f"The {account} browser profile stayed busy; a {event.kind} was "
                "skipped. Close any `lineups login` or other lineups window.",
            )
            return
        due = now + timedelta(seconds=BUSY_RETRY_S)
        self._retries.append(_Retry(event, attempt + 1, due))

    def _leagues_for(
        self, session: Any, account: Account, now: datetime, *, refresh: bool
    ) -> list[LeagueInfo]:
        """Leagues once per account and local day (the day's first day pass)."""
        today = now.date()
        cached = self._leagues.get(account)
        if cached is None or (refresh and cached[0] != today):
            leagues = self._load_leagues(
                session,
                account,
                self._store,
                today,
                now=now,
                skip=self._cfg.skip_leagues,
            )
            self._leagues[account] = (today, leagues)
        else:
            leagues = cached[1]
        # Each pass opens a fresh session: hand it the write guard's allow-list.
        session.set_own_teams(frozenset((lg.league_id, lg.team_id) for lg in leagues))
        return leagues

    def _set_tips(self, account: Account, outcomes: list[LeagueOutcome], fdate: date) -> None:
        """Tips of ``fdate`` from pages read now. A league whose page was not read
        (``tips is None``) or that has no outcome keeps its earlier tips; only a
        page read with no games clears them. Tips of earlier dates are dropped."""
        tips: Tips = {}
        for key, entries in self._tips.items():
            kept = [(d, t) for d, t in entries if d >= fdate]
            if kept:
                tips[key] = kept
        for o in outcomes:
            if o.fdate != fdate or o.tips is None:
                continue
            if o.tips:
                tips[(account, o.league_id)] = [(fdate, tip) for tip in o.tips]
            else:
                tips.pop((account, o.league_id), None)
        self._tips = tips

    def _replan(self, since: datetime, *, full: bool) -> None:
        """Plan from ``since`` (the pass's start) and keep the old plan's overdue
        events, so nothing that fell due during the pass is lost. A full day pass
        absorbs day passes due by now; a single-account retry keeps them."""
        now = self._now()
        new = plan_events(since, self._tips, self._cfg)
        if full:
            new = [e for e in new if not (e.kind == "day_pass" and e.at <= now)]
        carry = {"pregame", "summary"} if full else {"pregame", "summary", "day_pass"}
        merged = new + [e for e in self._events if e.at <= now and e.kind in carry and e not in new]
        self._ran = {k: v for k, v in self._ran.items() if k[1] > now - _RAN_KEEP}
        self._events = sorted(
            (e for e in merged if not self._already_ran(e)),
            key=lambda e: (e.at, _ORDER[e.kind], e.account or ""),
        )

    def _already_ran(self, e: Event) -> bool:
        if e.kind != "pregame" or e.tip is None:
            return False
        ran = self._ran.get((e.account, e.tip))
        return ran is not None and e.at <= ran

    # -- adds watch passes ---------------------------------------------------------

    def _watch(self, *, backfill: bool) -> None:
        """One adds watch pass, then when the next one is due. Lineup checks come first: a
        pass waits while one is due soon (``_must_yield``) and stops when one falls due, and
        then runs again as soon as the checks have run."""
        self._watch_at = None
        if self._watcher is None or self._cfg.adds.mode == "off":
            self._watch_backfill = False
            return
        self._watch_backfill |= backfill
        if self._must_yield():
            self._watch_at = self._now()  # at the next tick, after the due checks
            return
        backfill, self._watch_backfill = self._watch_backfill, False
        now = self._now()
        # A crash is the adds feature's own: logged for the summary and a quiet alert, never
        # the lineup passes' notifying ``crash`` (nor its throttle).
        result = self._guard(
            "watch",
            lambda: self._watcher.run(
                now,
                self._cfg,
                self._adds_yahoo,
                backfill=backfill,
                must_yield=self._must_yield,
                bbm=self._adds_bbm,
            ),
            event=adds_runner.CRASH,
            alert=adds_runner.CRASH_ALERT,
            payload={"fdate": fantasy_date(now, self._cfg.fantasy_day_tz).isoformat()},
        )
        if result is not None:
            self._after_adds |= set(result.added)
            self._guard("after adds", self._after_adds_pass)
        if result is not None and result.slate is not None:
            self._slate = result.slate.after(self._slate)
        if result is not None and result.backfill_left:
            self._watch_backfill = True  # stopped for a check: the next pass goes on with it
        if result is not None and result.result == adds_runner.YIELDED_RESULT:
            self._watch_at = self._now()
            return
        self._watch_at = self._next_watch()

    def _next_watch(self) -> datetime | None:
        """When the next pass is due: from NBA.com's slate, or, when that slate is not
        tonight's (empty, failed, or still last night's), from tonight's tips as Yahoo showed
        them, so one bad scoreboard read never costs the night."""
        now = self._now()
        at = next_watch(now, self._slate)
        if at is not None:
            return at
        fdate = fantasy_date(now, self._cfg.fantasy_day_tz)
        tips = [t for entries in self._tips.values() for d, t in entries if d == fdate]
        if not tips:
            return None
        tonight = Slate(frozenset(), min(tips), max(tips))
        nba = self._slate
        if nba is not None and nba.last_tip is not None and nba.last_tip >= min(tips):
            return None  # NBA.com's slate is tonight's, and its window is over
        return next_watch(now, tonight)

    def _must_yield(self) -> bool:
        """A lineup check (or day pass, or summary) is due before an add call started now
        could end: within the Claude timeout plus ``WATCH_YIELD_SLACK``."""
        horizon = (
            self._now() + timedelta(seconds=self._cfg.claude.day_timeout_s) + WATCH_YIELD_SLACK
        )
        return any(e.at <= horizon for e in self._events) or any(
            r.due <= horizon for r in self._retries
        )

    def _after_adds_pass(self) -> None:
        """The lineup pass of each roto league a live add changed, as a day pass runs it
        for one league, so the new player starts if he plays: only once no lineup check is
        due soon (``_must_yield``), else at a later tick."""
        if not self._after_adds or self._stop or self._must_yield():
            return
        leagues, self._after_adds = frozenset(self._after_adds), set()
        now = self._now()
        fdates = self._fdates(now)
        event = Event(now, "day_pass", "roto", leagues, fdates[0])
        self._log("after_adds", {"account": "roto", "leagues": sorted(leagues)})
        outcomes = self._account_pass(
            "roto", fdates, pregame=False, only=set(leagues), event=event, attempt=0
        )
        if outcomes is not None:
            self._collect([("roto", o, False) for o in outcomes])

    @contextmanager
    def _adds_yahoo(self) -> Iterator[tuple[Any, list[LeagueInfo], list[tuple[str, str, str]]]]:
        """The roto session, its leagues and the session's request log (every request as
        sent or blocked), for a watch pass that needs Yahoo. In adds mode ``live`` the
        session carries it, so the guard can let the registered add/drop out; in any other
        mode the session is the lineup passes' (adds ``off``)."""
        live = self._cfg.adds.mode == "live"
        try:
            opened = self._sessions("roto", adds_mode="live") if live else self._sessions("roto")
            with self.requests.collect("roto") as sent, opened as session:
                leagues = self._leagues_for(session, "roto", self._now(), refresh=False)
                yield session, leagues, sent
        finally:
            self._flush_blocks("roto")

    @contextmanager
    def _adds_bbm(self) -> Iterator[tuple[Any, list[tuple[str, str, str]]]]:
        """The bbm profile's session and its request log, for a watch pass about to ask
        Claude: Basketball Monster's projections (``bbm.reader``). Its alarming blocks are a
        ``guard:bbm`` alert, as every profile's are."""
        try:
            with self.requests.collect(BBM) as sent, self._sessions(BBM) as session:
                yield session, sent
        finally:
            self._flush_blocks(BBM)

    def _roster_seen(self, league: LeagueInfo, page: TeamPage) -> None:
        """Droppable upkeep on every team page a lineup pass reads."""
        assert self._droppable is not None
        rows = [r.name for r in page.rows]
        for entry in self._droppable.retire(league.league_id, rows, page.date):
            self._log(
                "droppable_retired",
                {"league": league.league_id, "player": entry.player, "id": entry.id},
            )

    # -- the night ----------------------------------------------------------------

    def _in_window(self, now: datetime) -> bool:
        """Between the evening pass time on day D and night D's summary."""
        tonight = night_of(now, self._cfg)
        if tonight == self._summarised:
            return False
        if tonight == now.date():
            return True  # at or after the evening pass time today
        return any(
            e.kind == "summary" and night_of(e.at, self._cfg) == tonight and now < e.at
            for e in self._events
        )

    def _update_night(self, fdate: date) -> None:
        """Start the night when the plan holds its summary; end it when it was missed.
        Hold caffeinate only on a night with games."""
        now = self._now()
        nights = {night_of(e.at, self._cfg) for e in self._events if e.kind == "summary"}
        tonight = night_of(now, self._cfg)
        if self._night is None and tonight in nights and tonight != self._summarised:
            self._night, self._night_fdate = tonight, fdate
            self._night_outcomes = list(self._collecting or [])
            self._collecting = None  # from here on _collect adds to the night
            self._log("night_start", {"night": tonight.isoformat()})
        if self._night is None:
            self._caffeinate.release()
            return
        self._night_games = any(
            d == self._night_fdate for entries in self._tips.values() for d, _ in entries
        )
        if self._night_games:
            self._caffeinate.hold()
            if self._power_checked != self._night:
                self._power_checked = self._night
                self._check_power()
        else:
            self._caffeinate.release()  # no games: the summary still comes at 08:00
        if self._night not in nights:
            # Its summary time passed (asleep, all games over): write it now.
            self._events.insert(0, Event(now, "summary", None, frozenset(), fdate))

    def _check_power(self) -> None:
        if not self._ac_power():
            self._alert("battery", "Laptop on battery", BATTERY_BODY)

    def _summary(self) -> None:
        now = self._now()
        if self._night is None:
            self._log("summary_skipped", {"reason": "no night"})
            return
        night = self._night
        try:
            items = self._summary_items()
            out_dir = self._summaries_dir or paths.summaries_dir()
            adds = self._adds_lines(now)
            path = write_summary(items, night, out_dir, adds, self._cfg.adds.mode)
            moves = sum(len(i["moves"]) + len(i["late_swaps"]) for i in items)
            unsaved = sum(len(i["not_saved"]) for i in items)
            problems = sum(len(i["problems"]) for i in items)
            line = f"{len(items)} leagues, {moves} moves, {unsaved} not saved, {problems} problems"
            self._log("summary", {"night": night.isoformat(), "path": str(path), "line": line})
        finally:
            # A failed write must not keep the Mac awake or the night open.
            self._summarised, self._night = night, None
            self._night_games = False
            self._night_outcomes = []
            self._caffeinate.release()
            log.info("night %s summarised at %s", night, now)

    def _adds_lines(self, now: datetime) -> list[str]:
        """The night's adds for the summary, from the state DB (they survive a restart)."""
        assert self._night_fdate is not None  # set with the night
        kinds = [
            adds_runner.DECISION,
            adds_runner.PASS,
            adds_runner.CRASH,
            adds_runner.SKIP,
            adds_runner.MAY_MISS,
        ]
        events = self._store.events(now - timedelta(days=2), kinds)
        return adds_runner.summary_lines(events, self._night_fdate, ZoneInfo(self._cfg.local_tz))

    def _summary_items(self) -> list[dict]:
        names = {
            (account, lg.league_id): lg.name
            for account, (_, leagues) in self._leagues.items()
            for lg in leagues
        }
        items: dict[tuple[Account, str], dict] = {}
        kept: dict[tuple[Account, str], dict[str, str]] = {}
        for account, o, pregame in self._night_outcomes:
            if o.fdate != self._night_fdate:
                continue  # pre-sets for later dates
            item = items.setdefault(
                (account, o.league_id),
                {
                    "league_id": o.league_id,
                    "league_name": names.get((account, o.league_id), o.league_id),
                    "account": account,
                    "moves": [],
                    "late_swaps": [],
                    "not_saved": [],
                    "kept_manual": [],
                    "used_claude": False,
                    "fallback_reason": None,
                    "problems": [],
                    "shadow": False,
                },
            )
            # Moves count only once saved (in shadow: the would-be moves); of a save
            # that failed, those Yahoo holds anyway count and the rest are not saved.
            landed = o.wrote or o.shadow
            moves = [{"name": m.name, "from": m.from_slot, "to": m.to_slot} for m in o.moves]
            on_yahoo = [{"name": m.name, "from": m.from_slot, "to": m.to_slot} for m in o.landed]
            bucket = item["late_swaps"] if pregame else item["moves"]
            bucket += [m for m in [*(moves if landed else []), *on_yahoo] if m not in bucket]
            if o.tips is not None:  # the page was read: this is the latest word
                item["not_saved"] = [] if landed else moves
            labels = kept.setdefault((account, o.league_id), {})
            for pid in o.kept.benched:
                label = "benched by you"
                if pid in o.overridden and landed:
                    label += ", started anyway: nobody else could fill the slot"
                labels[pid] = f"{o.names.get(pid, pid)} ({label})"
            for pid in o.kept.started:
                labels[pid] = f"{o.names.get(pid, pid)} (started by you)"
            item["kept_manual"] = sorted(labels.values())
            item["used_claude"] |= o.used_claude
            item["fallback_reason"] = o.fallback_reason or item["fallback_reason"]
            item["problems"] += [p for p in o.problems if p not in item["problems"]]
            item["shadow"] |= o.shadow
        return list(items.values())

    # -- plumbing -----------------------------------------------------------------

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), ZoneInfo(self._cfg.local_tz))

    def _log(self, kind: str, payload: dict) -> None:
        with contextlib.suppress(Exception):
            self._store.log(kind, payload, self._now())

    def _alert(self, key: str, title: str, body: str) -> None:
        with contextlib.suppress(Exception):
            self._alerts.alert(key, title, body, self._now())

    def _guard(
        self,
        where: str,
        step: Callable[[], Any],
        *,
        event: str = "crash",
        alert: str = "crash",
        payload: dict | None = None,
    ) -> Any:
        """Run ``step``; any Exception is logged as ``event``, alerted as ``alert`` and
        swallowed.

        KeyboardInterrupt and SystemExit are BaseExceptions and pass through. While it
        runs, ``where`` is what the heartbeat says the loop is busy with; once it ends, the
        step around it is again, with its clock restarted, since the loop made progress.
        """
        outer = self._doing[0]
        self._doing = (where, self._monotonic())
        try:
            return step()
        except Exception as exc:  # the loop must survive
            tail = traceback.format_exc()[-_TB_TAIL:]
            log.exception("crash in %s", where)
            row = {"where": where, "error": repr(exc), "traceback": tail, **(payload or {})}
            self._log(event, row)
            self._alert(alert, "Lineups agent error", f"{where}: {exc!r}"[:300])
            return None
        finally:
            self._doing = (outer, self._monotonic())


# --- entry point ---------------------------------------------------------------


def configure_logging() -> logging.Handler:
    path = paths.log_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return handler


def main() -> int:
    """Build the real objects and run until SIGTERM/SIGINT."""
    configure_logging()
    cfg = load_config()
    store = StateStore(paths.state_db())
    notes = NotesStore(paths.notes_file())
    alerts = Alerts(store)
    adviser = Adviser(cfg.claude, store)
    sessions = make_session_factory(
        lambda: daemon.cfg.limits,
        store,
        lambda: daemon.blocks,
        lambda: daemon.requests,
        lambda: daemon.cfg.adds.bbm_daily_pages,
    )
    droppable = DroppableStore(paths.droppable_file())
    watcher = adds_runner.AddsWatcher(
        store,
        droppable=droppable,
        history=BoxScoreStore(),
        alert=alerts.alert,
        writer=LiveWriter(store, droppable, alerts.alert),
    )

    daemon = Daemon(
        cfg,
        store,
        notes,
        sessions,
        adviser,
        alerts,
        caffeinate=Caffeinate(),
        ac_power=on_ac_power,
        reload_config=load_config,
        watcher=watcher,
        droppable=droppable,
    )
    daemon.install_signal_handlers()
    log.info("daemon starting (mode %s)", cfg.mode)
    try:
        daemon.run_forever()
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
