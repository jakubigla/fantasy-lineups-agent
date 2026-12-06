"""Scheduler (pure planning) and the daemon loop with a fake clock, sleep,
sessions and run_pass. Nothing here starts a browser, caffeinate, pmset or osascript."""

import contextlib
import itertools
import os
import signal
import threading
import time
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from lineups_agent import chat_server as cs
from lineups_agent import daemon as daemon_module
from lineups_agent import notify as notify_module
from lineups_agent import paths
from lineups_agent.adds_runner import WatchResult
from lineups_agent.adds_writer import LiveWriter
from lineups_agent.browser.session import (
    BrowserBusy,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
)
from lineups_agent.config import AddsConfig, Config, load_config
from lineups_agent.daemon import (
    Daemon,
    GuardBlocks,
    RequestLog,
    _Retry,
    make_session_factory,
)
from lineups_agent.engine.droppable import DroppableStore
from lineups_agent.engine.notes import NotesStore
from lineups_agent.models import KeptChoices, LeagueInfo, Move, RosterRow, TeamPage
from lineups_agent.notify import Alerts
from lineups_agent.runner import LeagueOutcome
from lineups_agent.scheduler import Event, Slate, fantasy_date, next_watch, plan_events
from lineups_agent.signals import health
from lineups_agent.state import StateStore

WARSAW = ZoneInfo("Europe/Warsaw")
CFG = Config()
SINCE = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_real_notifications(monkeypatch):
    """No test here may run osascript: a notification would pop up on the owner's screen."""
    shown: list[tuple[str, str]] = []

    def fake_run(argv, **kw):
        shown.append(tuple(argv))
        raise AssertionError(f"a test tried to run {argv[0]}")

    monkeypatch.setattr(notify_module.notify, "__defaults__", (fake_run,))
    return shown


def dt(y, m, d, h, mi, tz=WARSAW) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=tz)


# --- the brief's scheduler tests ----------------------------------------------


def test_fantasy_date_uses_pacific():
    assert fantasy_date(dt(2026, 11, 26, 1, 0, WARSAW), "America/Los_Angeles") == date(2026, 11, 25)


def test_pregame_offsets():
    ev = plan_events(
        dt(2026, 11, 25, 21, 0, WARSAW),
        {("h2h", "51006"): [(date(2026, 11, 25), dt(2026, 11, 26, 4, 0, WARSAW))]},
        CFG,
    )
    pre = [e.at for e in ev if e.kind == "pregame"]
    assert pre == [
        dt(2026, 11, 26, 3, 0, WARSAW),
        dt(2026, 11, 26, 3, 35, WARSAW),
        dt(2026, 11, 26, 3, 55, WARSAW),
    ]
    p = next(e for e in ev if e.kind == "pregame")
    assert p.account == "h2h" and p.leagues == {"51006"}
    assert p.fdate == date(2026, 11, 25)


def test_same_tip_two_leagues_one_event():
    tip = dt(2026, 11, 26, 4, 0)
    fd = date(2026, 11, 25)
    ev = plan_events(
        dt(2026, 11, 25, 21, 0),
        {("h2h", "51006"): [(fd, tip)], ("h2h", "57007"): [(fd, tip)]},
        CFG,
    )
    pre = [e for e in ev if e.kind == "pregame"]
    assert len(pre) == 3
    assert all(e.leagues == {"51006", "57007"} for e in pre)


def test_same_tip_other_account_is_its_own_event():
    tip = dt(2026, 11, 26, 4, 0)
    fd = date(2026, 11, 25)
    ev = plan_events(
        dt(2026, 11, 25, 21, 0),
        {("h2h", "51006"): [(fd, tip)], ("roto", "83009"): [(fd, tip)]},
        CFG,
    )
    pre = [e for e in ev if e.kind == "pregame"]
    assert sorted((e.account, tuple(e.leagues)) for e in pre if e.at == pre[0].at) == [
        ("h2h", ("51006",)),
        ("roto", ("83009",)),
    ]


def test_summary_after_last_tip():
    fd = date(2026, 11, 25)
    ev = plan_events(
        dt(2026, 11, 25, 21, 0),
        {
            ("h2h", "51006"): [
                (fd, dt(2026, 11, 26, 1, 0)),
                (fd, dt(2026, 11, 26, 4, 0)),
            ],
            ("roto", "83009"): [(fd, dt(2026, 11, 26, 2, 30))],
        },
        CFG,
    )
    (summary,) = [e for e in ev if e.kind == "summary"]
    assert summary.at == dt(2026, 11, 26, 4, 15)
    assert summary.fdate == fd
    assert ev == sorted(ev, key=lambda e: e.at)


def test_no_tips_summary_at_eight_next_morning():
    (summary,) = [e for e in plan_events(dt(2026, 11, 25, 21, 0), {}, CFG) if e.kind == "summary"]
    assert summary.at == dt(2026, 11, 26, 8, 0)
    (summary,) = [e for e in plan_events(dt(2026, 11, 26, 2, 0), {}, CFG) if e.kind == "summary"]
    assert summary.at == dt(2026, 11, 26, 8, 0)


def test_day_passes_tomorrow_when_past():
    ev = plan_events(dt(2026, 11, 25, 21, 0), {}, CFG)
    passes = [e for e in ev if e.kind == "day_pass"]
    assert [e.at for e in passes] == [dt(2026, 11, 26, 12, 0), dt(2026, 11, 26, 20, 0)]
    assert all(e.account is None and e.leagues == frozenset() for e in passes)


def test_day_passes_later_today_and_past_events_dropped():
    fd = date(2026, 11, 25)
    ev = plan_events(
        dt(2026, 11, 25, 19, 40),
        {("h2h", "1"): [(fd, dt(2026, 11, 25, 20, 0))]},  # T-60 and T-25 already past
        CFG,
    )
    assert next(e.at for e in ev if e.kind == "day_pass") == dt(2026, 11, 25, 20, 0)
    assert [e.at for e in ev if e.kind == "pregame"] == [dt(2026, 11, 25, 19, 55)]
    assert all(e.at > dt(2026, 11, 25, 19, 40) for e in ev)


def test_dst_safe():
    # EU clocks go 02:00 CET -> 03:00 CEST on 2026-03-29.
    tip = dt(2026, 3, 29, 3, 30)  # 01:30 UTC
    fd = date(2026, 3, 28)
    ev = plan_events(dt(2026, 3, 28, 21, 0), {("h2h", "1"): [(fd, tip)]}, CFG)
    pre = [e.at for e in ev if e.kind == "pregame"]
    gaps = [(tip.astimezone(UTC) - at.astimezone(UTC)) for at in pre]
    assert gaps == [timedelta(minutes=60), timedelta(minutes=25), timedelta(minutes=5)]
    # 60 real minutes before 03:30 CEST is 01:30 CET on the local clock.
    first = pre[0].astimezone(WARSAW)
    assert (first.hour, first.minute, first.utcoffset()) == (1, 30, timedelta(hours=1))
    passes = [e.at for e in ev if e.kind == "day_pass"]
    assert passes[0] == dt(2026, 3, 29, 12, 0)
    assert passes[0].utcoffset() == timedelta(hours=2)


def test_dst_fall_back_safe():
    # EU clocks go 03:00 CEST -> 02:00 CET on 2026-10-25; 02:30 happens twice.
    tip = datetime(2026, 10, 25, 2, 30, tzinfo=WARSAW, fold=1)  # the CET one
    assert tip.utcoffset() == timedelta(hours=1)  # 01:30 UTC
    ev = plan_events(dt(2026, 10, 24, 21, 0), {("h2h", "1"): [(date(2026, 10, 24), tip)]}, CFG)
    pre = [e for e in ev if e.kind == "pregame"]
    gaps = [tip.astimezone(UTC) - e.at.astimezone(UTC) for e in pre]
    assert gaps == [timedelta(minutes=60), timedelta(minutes=25), timedelta(minutes=5)]
    # T-60 is the first 02:30 (CEST), T-25 and T-5 are 02:05 and 02:25 CET.
    shown = [(e.at.hour, e.at.minute, e.at.utcoffset()) for e in pre]
    assert shown == [
        (2, 30, timedelta(hours=2)),
        (2, 5, timedelta(hours=1)),
        (2, 25, timedelta(hours=1)),
    ]
    assert all(e.tip == tip for e in pre)
    (summary,) = [e for e in ev if e.kind == "summary"]
    assert summary.at.astimezone(UTC) == tip.astimezone(UTC) + timedelta(minutes=15)


def test_local_tz_read_from_toml(tmp_path):
    path = tmp_path / "config.toml"
    assert load_config(path).local_tz == "Europe/Warsaw"
    path.write_text('local_tz = "America/New_York"\n')
    assert load_config(path).local_tz == "America/New_York"
    path.write_text('local_tz = "Mars/Olympus"\n')
    with pytest.raises(ValueError, match="local_tz"):
        load_config(path)


def test_plan_uses_local_tz_from_config():
    cfg = replace(CFG, local_tz="UTC")
    passes = [
        e.at for e in plan_events(dt(2026, 11, 25, 21, 0, UTC), {}, cfg) if e.kind == "day_pass"
    ]
    assert passes[0] == dt(2026, 11, 26, 12, 0, UTC)


# --- daemon harness ---------------------------------------------------------------


def league(lid: str, account: str) -> LeagueInfo:
    return LeagueInfo(
        league_id=lid,
        team_id="1",
        name=f"League {lid}",
        account=account,  # type: ignore[arg-type]
        scoring="h2h" if account == "h2h" else "roto",
        deadline="today",
        slot_counts={"PG": 1, "BN": 1},
        season_start=None,
        season_end=None,
        week=None,
    )


LEAGUES = {
    "h2h": [league("51006", "h2h"), league("57007", "h2h")],
    "roto": [league("83009", "roto")],
}
FD = date(2026, 11, 25)
TIP_H2H = dt(2026, 11, 26, 4, 0)
TIP_ROTO = dt(2026, 11, 26, 2, 0)
TIPS = {
    ("h2h", "51006"): [TIP_H2H],
    ("h2h", "57007"): [TIP_H2H],
    ("roto", "83009"): [TIP_ROTO],
}
NOTHING = KeptChoices(benched=frozenset(), started=frozenset())


@dataclass
class Call:
    account: str
    leagues: list[str]
    fdates: list[date]
    now: datetime
    pregame: bool
    only_leagues: set[str] | None
    cfg: Config


class FakeSession:
    def __init__(self, account, on_block=None):
        self.account = account
        self.own_teams = None
        self.on_block = on_block

    def set_own_teams(self, teams):
        self.own_teams = teams


class FakeCaffeinate:
    def __init__(self, clock):
        self.clock = clock
        self.held = False
        self.log: list[tuple[str, datetime]] = []

    def hold(self):
        if not self.held:
            self.log.append(("hold", self.clock.now()))
        self.held = True

    def release(self):
        if self.held:
            self.log.append(("release", self.clock.now()))
        self.held = False


class FakeClock:
    """Wall clock ``t`` and a monotonic clock ``m``: time passing moves both;
    a sleeping Mac (``jump``) moves only the wall clock."""

    def __init__(self, start: datetime):
        self.t = start.timestamp()
        self.m = 1000.0

    def __call__(self) -> float:
        return self.t

    def mono(self) -> float:
        return self.m

    def advance(self, s: float) -> None:
        self.t += s
        self.m += s

    def jump(self, s: float) -> None:
        self.t += s

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.t, WARSAW)


class H:
    """Builds a Daemon over fakes; ``run(until)`` drives it on the fake clock."""

    def __init__(
        self,
        tmp_path,
        start: datetime,
        *,
        tips=TIPS,
        cfg=CFG,
        ac=True,
        watcher=None,
        droppable=None,
    ):
        self.tmp = tmp_path
        self.clock = FakeClock(start)
        self.tips = dict(tips)
        self.cfg = cfg
        self.ac = ac
        self.calls: list[Call] = []
        self.loads: list[tuple[str, datetime]] = []
        self.sessions: list[tuple[str, str]] = []  # (account, "open"/"close")
        self.adds_modes: list[tuple[str, str]] = []  # (account, adds mode) per session asked
        self.busy: dict[str, int] = {}
        self.enter_exc: dict[str, BaseException] = {}
        self.pass_exc: list[BaseException] = []  # raised by the next run_pass calls
        self.moves: dict[str, list[Move]] = {}
        self.power_checks: list[datetime] = []
        self.alerted: list[tuple[str, str]] = []
        self.reloads = 0
        self.jumps: dict[datetime, float] = {}  # at this time, the next sleep loses N s
        self.sleeps: list[float] = []
        self.stop_at: datetime | None = None
        self.busy_when = None  # (account, now) -> bool
        self.load_exc: dict[str, BaseException] = {}
        self.blocks_per_pass: dict[str, list[tuple]] = {}
        self.caf_dies_at: datetime | None = None
        self.pass_s = lambda account, pregame, now: 120  # a pass takes two minutes
        self.store = StateStore(tmp_path / "state.sqlite3")
        self.notes = NotesStore(tmp_path / "notes.json")
        self.alerts = Alerts(self.store, notifier=lambda t, b: self.alerted.append((t, b)))
        self.caf = FakeCaffeinate(self.clock)
        self.summaries = tmp_path / "summaries"
        self.daemon = Daemon(
            cfg,
            self.store,
            self.notes,
            self.factory,
            None,
            self.alerts,
            clock=self.clock,
            sleep=self.sleep,
            monotonic=self.clock.mono,
            run_pass=self.run_pass,
            load_leagues=self.load_leagues,
            reload_config=self.reload,
            caffeinate=self.caf,
            ac_power=self.ac_power,
            summaries_dir=self.summaries,
            watcher=watcher,
            droppable=droppable,
        )
        self.roster_rows: dict[str, list[str]] = {}  # league -> names a team page shows

    # fakes
    def reload(self) -> Config:
        self.reloads += 1
        return self.cfg

    def ac_power(self) -> bool:
        self.power_checks.append(self.clock.now())
        return self.ac

    @contextlib.contextmanager
    def factory(self, account, adds_mode="off"):
        self.adds_modes.append((account, adds_mode))
        if self.busy.get(account, 0) > 0:
            self.busy[account] -= 1
            raise BrowserBusy()
        if self.busy_when is not None and self.busy_when(account, self.clock.now()):
            raise BrowserBusy()
        if account in self.enter_exc:
            raise self.enter_exc.pop(account)
        self.sessions.append((account, "open"))
        try:
            yield FakeSession(account, self.daemon.blocks.recorder(account))
        finally:
            self.sessions.append((account, "close"))

    def load_leagues(self, session, account, store, today, *, now, skip):
        self.loads.append((account, now))
        if account in self.load_exc:
            raise self.load_exc.pop(account)
        return list(LEAGUES[account])

    def run_pass(
        self,
        session,
        account,
        leagues,
        fdates,
        now,
        *,
        store,
        notes,
        adviser,
        alerts,
        cfg,
        pregame=False,
        only_leagues=None,
        on_roster=None,
    ):
        assert session.account == account
        for lg in leagues:
            if on_roster is not None and lg.league_id in self.roster_rows:
                on_roster(lg, page_of(lg, self.roster_rows[lg.league_id]))
        assert session.own_teams is None or session.own_teams == {
            (lg.league_id, lg.team_id) for lg in leagues
        }
        self.calls.append(
            Call(
                account,
                [lg.league_id for lg in leagues],
                list(fdates),
                now,
                pregame,
                only_leagues,
                cfg,
            )
        )
        if self.pass_exc:
            raise self.pass_exc.pop(0)
        sent = len(self.alerted)
        for block in self.blocks_per_pass.get(account, []):
            session.on_block(*block)  # what Playwright's route callback would report
        assert len(self.alerted) == sent  # no notification from inside the callback
        self.clock.advance(self.pass_s(account, pregame, now))
        out = []
        for lg in leagues:
            if only_leagues is not None and lg.league_id not in only_leagues:
                continue
            for fdate in fdates:
                out.append(
                    LeagueOutcome(
                        league_id=lg.league_id,
                        fdate=fdate,
                        moves=list(self.moves.get(lg.league_id, [])) if fdate == fdates[0] else [],
                        kept=NOTHING,
                        used_claude=False,
                        fallback_reason="no_choice",
                        wrote=False,
                        shadow=True,
                        problems=[],
                        # presets carry tips too; the daemon must use the first date only
                        tips=tuple(
                            t + timedelta(days=(fdate - fdates[0]).days)
                            for t in self.tips.get((account, lg.league_id), [])
                        ),
                    )
                )
        return out

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.clock.advance(s)
        now = self.clock.now()
        for at in list(self.jumps):
            if now >= at:
                self.clock.jump(self.jumps.pop(at))
        if self.caf_dies_at is not None and now >= self.caf_dies_at:
            self.caf_dies_at = None
            self.caf.held = False  # caffeinate exited on its own
        if self.stop_at is not None and self.clock.now() >= self.stop_at:
            self.daemon.request_stop()

    def run(self, until: datetime) -> None:
        self.stop_at = until
        self.daemon.run_forever()

    # views
    def day_passes(self) -> list[Call]:
        return [c for c in self.calls if not c.pregame]

    def pregames(self) -> list[Call]:
        return [c for c in self.calls if c.pregame]

    def events(self, kind: str) -> list[dict]:
        return self.store.events(SINCE, [kind])

    def alert_keys(self) -> list[str]:
        return [e["payload"]["key"] for e in self.events("alert") if e["payload"]["sent"]]


@pytest.fixture
def make(tmp_path):
    made: list[H] = []

    def build(start: datetime, **kw) -> H:
        h = H(tmp_path, start, **kw)
        made.append(h)
        return h

    yield build
    for h in made:
        h.store.close()


# --- daemon tests -----------------------------------------------------------------


def test_immediate_day_pass_on_start(make):
    h = make(dt(2026, 11, 25, 13, 0))
    h.run(dt(2026, 11, 25, 13, 10))
    first, second = h.day_passes()[:2]
    assert (first.account, second.account) == ("h2h", "roto")  # one after the other
    assert first.fdates == [FD, FD + timedelta(days=1), FD + timedelta(days=2)]
    assert first.now == dt(2026, 11, 25, 13, 0) and first.now.tzinfo == WARSAW
    assert len(h.day_passes()) == 2
    # Each pass opens its own session and closes it right after.
    assert h.sessions == [
        ("h2h", "open"),
        ("h2h", "close"),
        ("roto", "open"),
        ("roto", "close"),
    ]
    assert first.leagues == ["51006", "57007"] and second.leagues == ["83009"]


def test_loop_ticks_every_30_seconds(make):
    h = make(dt(2026, 11, 25, 13, 0))
    h.run(dt(2026, 11, 25, 13, 10))
    assert set(h.sleeps) <= {1.0} and len(h.sleeps) >= 30  # 30 s ticks in 1 s naps


def test_pregame_events_planned_from_the_outcomes_tips(make):
    h = make(dt(2026, 11, 25, 21, 0))
    h.run(dt(2026, 11, 26, 4, 10))
    pre = [(c.account, c.now.strftime("%H:%M"), c.only_leagues, c.fdates) for c in h.pregames()]
    assert pre == [
        ("roto", "01:00", {"83009"}, [FD]),
        ("roto", "01:35", {"83009"}, [FD]),
        ("roto", "01:55", {"83009"}, [FD]),
        ("h2h", "03:00", {"51006", "57007"}, [FD]),
        ("h2h", "03:35", {"51006", "57007"}, [FD]),
        ("h2h", "03:55", {"51006", "57007"}, [FD]),
    ]
    # Presets' tips (FD+1, FD+2) were not planned; leagues come from the day's cache.
    assert all(c.leagues == [lg.league_id for lg in LEAGUES[c.account]] for c in h.pregames())


def test_leagues_loaded_once_per_local_day(make):
    h = make(dt(2026, 11, 25, 11, 50), tips={})
    h.run(dt(2026, 11, 26, 12, 5))
    # start 11:50, 12:00 and 20:00 on the 25th: one load per account; 12:00 on the 26th: a new day.
    assert [(a, n.date()) for a, n in h.loads] == [
        ("h2h", date(2026, 11, 25)),
        ("roto", date(2026, 11, 25)),
        ("h2h", date(2026, 11, 26)),
        ("roto", date(2026, 11, 26)),
    ]
    assert len(h.day_passes()) == 2 * 4
    assert h.reloads == 4  # config re-read at every day pass


def test_config_reload_takes_effect_at_the_next_day_pass(make):
    h = make(dt(2026, 11, 25, 11, 59), tips={})
    h.cfg = replace(CFG, mode="live")
    h.run(dt(2026, 11, 25, 12, 5))
    assert {c.cfg.mode for c in h.day_passes()} == {"live"}


def test_browser_busy_retries_that_account_in_60_seconds(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.busy["roto"] = 1
    h.run(dt(2026, 11, 25, 13, 10))
    passes = [(c.account, c.now) for c in h.day_passes()]
    assert passes[0] == ("h2h", dt(2026, 11, 25, 13, 0))
    (roto,) = [n for a, n in passes if a == "roto"]
    assert timedelta(seconds=60) <= roto - dt(2026, 11, 25, 13, 2) <= timedelta(seconds=90)
    assert [a for a, _ in passes].count("h2h") == 1  # the retry is for roto only
    assert [e["payload"]["account"] for e in h.events("browser_busy")] == ["roto"]


def test_needs_login_from_session_start_alerts_and_loop_goes_on(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.enter_exc["h2h"] = NeedsLogin("h2h", "redirected to login")
    h.run(dt(2026, 11, 25, 13, 5))
    assert "login:h2h" in h.alert_keys()
    assert [c.account for c in h.day_passes()] == ["roto"]


def test_crash_is_logged_alerted_and_the_loop_continues(make):
    h = make(dt(2026, 11, 25, 11, 50), tips={})
    h.pass_exc = [RuntimeError("boom")]
    h.run(dt(2026, 11, 25, 12, 10))
    (crash,) = h.events("crash")
    assert "RuntimeError('boom')" in crash["payload"]["error"]
    assert "boom" in crash["payload"]["traceback"]
    assert "crash" in h.alert_keys()
    # roto still ran at start, and the 12:00 pass ran for both accounts.
    assert [c.account for c in h.day_passes()] == ["h2h", "roto", "h2h", "roto"]


def test_crash_in_a_tick_is_survived(make, monkeypatch):
    h = make(dt(2026, 11, 25, 11, 50), tips={})
    boom = iter([RuntimeError("tick")])

    real = h.daemon._run_due

    def flaky(kinds=None):
        exc = next(boom, None) if kinds is None else None  # the tick's call only
        if exc is not None:
            raise exc
        real(kinds)

    monkeypatch.setattr(h.daemon, "_run_due", flaky)
    h.run(dt(2026, 11, 25, 12, 5))
    assert len(h.events("crash")) == 1
    assert len(h.day_passes()) == 4  # the 12:00 pass still ran


def test_keyboard_interrupt_is_not_swallowed(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.pass_exc = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        h.run(dt(2026, 11, 25, 13, 5))
    assert not h.caf.held  # released on the way out


def test_wake_jump_triggers_catch_up(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.jumps[dt(2026, 11, 25, 13, 10)] = 600  # laptop asleep for 10 minutes
    h.run(dt(2026, 11, 25, 13, 40))
    starts = [c.now for c in h.day_passes() if c.account == "h2h"]
    assert len(starts) == 2
    assert dt(2026, 11, 25, 13, 20) <= starts[1] <= dt(2026, 11, 25, 13, 21)
    assert len(h.events("wake")) == 1


def test_long_pass_is_not_a_wake(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.pass_s = lambda account, pregame, now: 600  # ten awake minutes per pass
    h.run(dt(2026, 11, 25, 13, 30))
    assert len([c for c in h.day_passes() if c.account == "h2h"]) == 1
    assert h.events("wake") == []


def test_caffeinate_held_from_the_evening_pass_until_the_summary(make):
    h = make(dt(2026, 11, 25, 19, 50), ac=False)
    h.run(dt(2026, 11, 26, 5, 0))
    # The 19:50 start pass did not hold; the 20:00 pass did; released after the summary.
    (hold, release) = h.caf.log
    assert hold[0] == "hold" and dt(2026, 11, 25, 20, 0) <= hold[1] < dt(2026, 11, 25, 20, 1)
    assert release[0] == "release"
    assert dt(2026, 11, 26, 4, 15) <= release[1] < dt(2026, 11, 26, 4, 16)
    # Power checked once at the evening pass and at each pre-game check while held.
    assert len(h.power_checks) == 1 + 6
    # On battery: alerted at 20:00, then rate-limited (alert_allowed: 6 h) until 03:00.
    battery = [e["payload"] for e in h.events("alert") if e["payload"]["key"] == "battery"]
    assert battery[0]["body"] == "Laptop on battery: plug it in so tonight's checks run"
    assert [b["sent"] for b in battery] == [
        True,
        False,
        False,
        False,
        True,
        False,
        False,
    ]


def test_start_during_the_night_holds_too(make):
    h = make(dt(2026, 11, 26, 1, 30))
    h.run(dt(2026, 11, 26, 4, 30))
    assert h.caf.log[0][0] == "hold" and h.caf.log[0][1] <= dt(2026, 11, 26, 1, 34)
    assert h.caf.log[-1][0] == "release" and not h.caf.held
    assert (h.summaries / "2026-11-25.md").exists()  # the night is the 20:00 date


def test_no_hold_on_the_noon_pass(make):
    h = make(dt(2026, 11, 25, 11, 59))
    h.run(dt(2026, 11, 25, 12, 30))
    assert h.caf.log == [] and h.power_checks == []


def test_summary_written_not_notified(make):
    h = make(dt(2026, 11, 25, 19, 50))
    h.moves["51006"] = [Move("6562", "Johnson", "BN", "Util")]
    h.run(dt(2026, 11, 26, 5, 0))
    path = h.summaries / "2026-11-25.md"
    text = path.read_text()
    assert "## League 51006 (h2h)" in text and "## League 83009 (roto)" in text
    assert "- Johnson: BN → Util" in text  # day-pass move
    assert "### Late swaps" in text  # the same move seen again at the pre-game checks
    (logged,) = h.events("summary")
    assert logged["payload"]["night"] == "2026-11-25"
    assert logged["payload"]["line"] == "3 leagues, 2 moves, 0 not saved, 0 problems"
    assert h.alerted == []  # the summary pops nothing


def _outcome(league_id, *, moves=(), wrote=False, read=True, kept=NOTHING, **kw):
    return LeagueOutcome(
        league_id=league_id,
        fdate=FD,
        moves=list(moves),
        kept=kept,
        used_claude=False,
        fallback_reason="no_choice",
        wrote=wrote,
        shadow=False,
        tips=(TIP_H2H,) if read else None,
        **kw,
    )


def test_summary_items_only_count_saved_moves(make):
    h = make(dt(2026, 11, 25, 19, 50))
    d = h.daemon
    d._leagues = {"h2h": (FD, LEAGUES["h2h"]), "roto": (FD, LEAGUES["roto"])}
    d._night_fdate = FD
    gobert = Move("5197", "Gobert", "BN", "Util")
    smith = Move("6402", "Smith", "F", "BN")
    d._night_outcomes = [
        # 51006: the day pass save was blocked, and so was the pre-game retry;
        # a later pass could not read the page at all.
        ("h2h", _outcome("51006", moves=[gobert]), False),
        ("h2h", _outcome("51006", moves=[gobert]), True),
        ("h2h", _outcome("51006", read=False, problems=["fetch failed"]), True),
        # 57007: blocked at first, saved at the pre-game check.
        ("h2h", _outcome("57007", moves=[smith]), False),
        ("h2h", _outcome("57007", moves=[smith], wrote=True), True),
    ]
    items = {i["league_id"]: i for i in d._summary_items()}
    assert items["51006"]["moves"] == [] and items["51006"]["late_swaps"] == []
    assert items["51006"]["not_saved"] == [{"name": "Gobert", "from": "BN", "to": "Util"}]
    assert items["57007"]["late_swaps"] == [{"name": "Smith", "from": "F", "to": "BN"}]
    assert items["57007"]["moves"] == [] and items["57007"]["not_saved"] == []


def test_summary_items_count_the_moves_a_failed_save_left_on_yahoo(make):
    # #126: Yahoo kept Gobert's move but not Smith's, and the retry failed; at the
    # pre-game check it kept Jones's move but not Brown's
    h = make(dt(2026, 11, 25, 19, 50))
    d = h.daemon
    d._leagues = {"h2h": (FD, LEAGUES["h2h"])}
    d._night_fdate = FD
    gobert = Move("5197", "Gobert", "BN", "Util")
    smith = Move("6402", "Smith", "F", "BN")
    jones = Move("5747", "Jones", "BN", "F")
    brown = Move("10588", "Brown", "G", "BN")
    d._night_outcomes = [
        ("h2h", _outcome("51006", moves=[smith], landed=[gobert]), False),
        ("h2h", _outcome("57007", moves=[brown], landed=[jones]), True),
    ]
    items = {i["league_id"]: i for i in d._summary_items()}
    assert items["51006"]["moves"] == [{"name": "Gobert", "from": "BN", "to": "Util"}]
    assert items["51006"]["not_saved"] == [{"name": "Smith", "from": "F", "to": "BN"}]
    assert items["57007"]["late_swaps"] == [{"name": "Jones", "from": "BN", "to": "F"}]
    assert items["57007"]["moves"] == []
    assert items["57007"]["not_saved"] == [{"name": "Brown", "from": "G", "to": "BN"}]


def test_summary_items_name_kept_choices(make):
    h = make(dt(2026, 11, 25, 19, 50))
    d = h.daemon
    d._leagues = {"h2h": (FD, LEAGUES["h2h"])}
    d._night_fdate = FD
    kept = KeptChoices(benched=frozenset({"5197", "5747"}), started=frozenset({"10588"}))
    names = {"5197": "Rudy Gobert", "5747": "Derrick Jones Jr.", "10588": "Mikel Brown Jr."}
    start_gobert = Move("5197", "Rudy Gobert", "BN", "Util")
    d._night_outcomes = [
        # Overriding a manual bench that never got saved: he is still benched.
        (
            "h2h",
            _outcome(
                "51006",
                moves=[start_gobert],
                kept=kept,
                names=names,
                overridden=frozenset({"5197"}),
            ),
            False,
        ),
        (
            "h2h",
            _outcome(
                "57007",
                moves=[start_gobert],
                wrote=True,
                kept=kept,
                names=names,
                overridden=frozenset({"5197"}),
            ),
            False,
        ),
    ]
    items = {i["league_id"]: i for i in d._summary_items()}
    assert items["51006"]["kept_manual"] == [
        "Derrick Jones Jr. (benched by you)",
        "Mikel Brown Jr. (started by you)",
        "Rudy Gobert (benched by you)",
    ]
    assert items["57007"]["kept_manual"] == [
        "Derrick Jones Jr. (benched by you)",
        "Mikel Brown Jr. (started by you)",
        "Rudy Gobert (benched by you, started anyway: nobody else could fill the slot)",
    ]


def test_summary_at_eight_when_no_tips(make):
    h = make(dt(2026, 11, 25, 19, 50), tips={})
    h.run(dt(2026, 11, 26, 8, 5))
    assert (h.summaries / "2026-11-25.md").exists()
    (summary,) = h.events("summary")
    assert dt(2026, 11, 26, 8, 0) <= summary["at"] < dt(2026, 11, 26, 8, 1)
    # No games: held only while the 20:00 pass ran, not through the night.
    assert [k for k, _ in h.caf.log] == ["hold", "release"]
    assert h.caf.log[1][1] <= dt(2026, 11, 25, 20, 5)
    assert h.power_checks == []


def test_missed_summary_written_at_the_next_day_pass(make):
    h = make(dt(2026, 11, 25, 19, 50))
    h.jumps[dt(2026, 11, 25, 21, 0)] = 12 * 3600  # asleep 21:00 -> 09:00, summary missed
    h.run(dt(2026, 11, 26, 9, 10))
    assert (h.summaries / "2026-11-25.md").exists()
    assert not h.caf.held and len(h.events("summary")) == 1


def test_heartbeat_at_most_once_per_minute(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.run(dt(2026, 11, 25, 13, 30))
    beats = [e["at"] for e in h.events("heartbeat")]
    assert len(beats) >= 20
    assert all(b - a >= timedelta(seconds=60) for a, b in itertools.pairwise(beats))
    # The first comes at the start; the loop's own, between ticks, say it is busy with nothing.
    assert beats[0] == dt(2026, 11, 25, 13, 0)
    assert {e["payload"]["busy"] for e in h.events("heartbeat")} == {None}
    assert all(e["payload"]["busy_s"] <= 30 for e in h.events("heartbeat"))


# --- the heartbeat thread and status (#59) ----------------------------------------


@pytest.fixture
def status_of(tmp_path, monkeypatch):
    """``status()``'s daemon as the plugin and ``lineups status`` read it, from a harness's
    state DB at its fake time; the heartbeat thread wakes every millisecond."""
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(daemon_module, "BEAT_WAKE_S", 0.001)

    def read(h: H):
        monkeypatch.setattr(paths, "state_db", lambda: h.tmp / "state.sqlite3")
        monkeypatch.setattr(cs, "_now", h.clock.now)
        return cs.status()["daemon"]

    return read


def wait_for_beat(h: H, at: datetime) -> bool:
    """Whether the heartbeat thread logs a beat at ``at`` (fake time) within five real
    seconds: the long step itself never beats."""
    deadline = time.monotonic() + 5
    while not any(e["at"] >= at for e in h.store.events(at, ["heartbeat"])):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.001)
    return True


class LongStep:
    """The start's watch pass fetching the season's box scores for ``minutes`` fake
    minutes, in ``step``-minute reads; after each, once the thread has beaten, status as
    the owner would read it ("no beat" if none came). Then the daemon stops, whatever
    happened: the daemon's guard would swallow a failed assert here."""

    def __init__(self, status_of, minutes: int, step: int = 1) -> None:
        self.status_of, self.minutes, self.step = status_of, minutes, step
        self.h: H | None = None
        self.seen: list[tuple[int, object]] = []

    def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
        h = self.h
        assert h is not None
        try:
            for done in range(self.step, self.minutes + 1, self.step):
                h.clock.advance(self.step * 60)
                beat = wait_for_beat(h, h.clock.now())
                self.seen.append((done, self.status_of(h) if beat else "no beat"))
        finally:
            h.daemon.request_stop()
        return WatchResult("ok", None)

    def terminate_running(self):
        pass


def test_a_history_fetch_longer_than_the_heartbeat_window_reads_as_busy(make, status_of):
    w = LongStep(status_of, minutes=17)  # the restart of 2026-12-04: 17 min of box scores
    h = make(dt(2026, 11, 25, 13, 0), tips={}, cfg=SHADOW_CFG, watcher=w)
    w.h = h
    h.daemon.run_forever()
    # Running for the first minute, then busy with the watch pass for the rest.
    assert w.seen[0] == (1, {"state": "running", "heartbeat_age_s": 0})
    assert w.seen[1:] == [
        (m, {"state": "busy", "busy": "watch", "busy_s": m * 60, "heartbeat_age_s": 0})
        for m in range(2, 18)
    ]
    assert cs.HEARTBEAT_MAX_AGE_S < 17 * 60  # past the window the old status allowed
    # Done and stopped: the thread stops with the loop, so the daemon then reads as gone.
    assert not any(t.name == "heartbeat" for t in threading.enumerate())
    h.clock.advance(cs.HEARTBEAT_MAX_AGE_S + 1)
    assert status_of(h) == "not running"


def test_a_step_hung_past_the_limit_reads_as_not_running(make, status_of):
    w = LongStep(status_of, minutes=125, step=5)  # beats on, but never gets anywhere
    h = make(dt(2026, 11, 25, 13, 0), tips={}, cfg=SHADOW_CFG, watcher=w)
    w.h = h
    h.daemon.run_forever()
    seen = dict(w.seen)
    assert seen[120] == {"state": "busy", "busy": "watch", "busy_s": 7200, "heartbeat_age_s": 0}
    assert seen[125] == {
        "state": "not running",
        "hung": "watch",
        "hung_s": 7500,
        "heartbeat_age_s": 0,
    }


def test_a_step_ends_back_in_the_step_around_it_with_its_clock_restarted(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    d = h.daemon

    def beat() -> tuple:
        h.clock.advance(60)
        d._heartbeat()
        p = h.events("heartbeat")[-1]["payload"]
        return p["busy"], p["busy_s"]

    seen = []

    def inner():
        seen.append(beat())
        raise RuntimeError("broke")  # a crash ends the step as well

    def outer():
        seen.append(beat())
        d._guard("inner", inner)
        seen.append(beat())

    d._guard("outer", outer)
    seen.append(beat())
    assert seen == [("outer", 60), ("inner", 60), ("outer", 60), (None, 60)]


def test_the_daemon_records_its_latest_start(make):
    """#105: status and the cockpit read a source's failure from before it as not read."""
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.store.set_value(health.STARTED, dt(2026, 11, 24, 9, 0).isoformat())  # the run before
    h.run(dt(2026, 11, 25, 13, 5))
    assert health.started_at(h.store.value(health.STARTED)) == dt(2026, 11, 25, 13, 0)


def test_a_start_not_recorded_never_stops_the_daemon(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.store.set_value = lambda key, value: 1 / 0
    h.run(dt(2026, 11, 25, 13, 5))
    assert h.store.value(health.STARTED) is None and h.events("heartbeat")


def test_a_heartbeat_never_raises(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.daemon._monotonic = lambda: 1 / 0  # the thread must outlive any one bad beat
    h.daemon._heartbeat()
    assert h.events("heartbeat") == []


def test_a_mac_sleep_mid_step_adds_nothing_to_busy_s(make):
    """Busy time is the monotonic clock's, which stops while the Mac sleeps: a noon pass
    slept through with the lid shut never wakes up reading as hung."""
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    d = h.daemon

    def step():
        h.clock.advance(60)
        h.clock.jump(8 * 3600)  # the Mac sleeps eight hours mid-step
        d._heartbeat()

    d._guard("day_pass h2h", step)
    p = h.events("heartbeat")[-1]["payload"]
    assert (p["busy"], p["busy_s"]) == ("day_pass h2h", 60)


def test_a_failing_heartbeat_is_logged_once_per_run_of_failures(make, caplog):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    d = h.daemon
    real = h.store.log
    failing = True

    def store_log(kind, payload, at):
        if failing and kind == "heartbeat":
            raise OSError("disk full")
        real(kind, payload, at)

    h.store.log = store_log

    def warnings() -> int:
        return sum("heartbeat not written" in r.getMessage() for r in caplog.records)

    with caplog.at_level("WARNING", logger="lineups_agent.daemon"):
        for _ in range(3):
            h.clock.advance(60)
            d._heartbeat()
        assert warnings() == 1 and h.events("heartbeat") == []
        failing = False
        h.clock.advance(60)
        d._heartbeat()
        assert len(h.events("heartbeat")) == 1
        failing = True
        h.clock.advance(60)
        d._heartbeat()
        assert warnings() == 2  # a new run of failures after a good beat is logged again


def test_stop_flag_ends_the_loop(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.run(dt(2026, 11, 25, 13, 0) + timedelta(seconds=5))
    # The start passes took 4 fake minutes; the first nap saw the flag.
    assert h.clock.now() <= dt(2026, 11, 25, 13, 4) + timedelta(seconds=1)
    assert len(h.day_passes()) == 2


def test_stop_skips_the_remaining_accounts(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    real = h.run_pass

    def stopping(*a, **kw):
        h.daemon.request_stop()
        return real(*a, **kw)

    h.daemon._run_pass = stopping
    h.daemon.run_forever()
    assert [c.account for c in h.calls] == ["h2h"]


class RecordingAdviser:
    def __init__(self):
        self.terminated = 0

    def terminate_running(self):
        self.terminated += 1


def test_sigterm_sets_the_stop_flag_and_stops_claude(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    adviser = RecordingAdviser()
    h.daemon._adviser = adviser
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        h.daemon.install_signal_handlers()
        os.kill(os.getpid(), signal.SIGTERM)
        assert h.daemon.stopping and adviser.terminated == 1
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
    h.daemon.run_forever()  # flag already set: returns without a pass
    assert h.calls == []


def test_event_is_frozen_and_hashable():
    e = Event(dt(2026, 11, 25, 12, 0), "day_pass", None, frozenset(), FD)
    assert hash(e) == hash(replace(e))


def test_scheduled_pass_overrun_by_the_start_pass_is_not_repeated(make):
    h = make(dt(2026, 11, 25, 11, 59), tips={})  # start passes run until 12:03
    h.run(dt(2026, 11, 25, 12, 30))
    assert len(h.day_passes()) == 2


def test_restart_after_the_summary_does_not_reopen_the_night(make):
    # The previous process summarised the night at 04:15 and was restarted at 05:00.
    # With no games known now, the plan's summary is 08:00, which belongs to that night.
    h = make(dt(2026, 11, 26, 5, 0), tips={})
    h.store.log("summary", {"night": "2026-11-25"}, dt(2026, 11, 26, 4, 15))
    h.run(dt(2026, 11, 26, 8, 30))
    assert h.caf.log == [] and len(h.events("summary")) == 1


# --- fix round 1 ------------------------------------------------------------------

BASE = "https://basketball.fantasysports.yahoo.com"


def hhmm(calls) -> list[tuple[str, str]]:
    return [(c.account, c.now.strftime("%H:%M")) for c in calls]


def test_routine_guard_blocks_are_one_row_per_pass_alarming_ones_alert(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    routine = [("GET", "https://sp.yimg.com/a.js", "foreign host sp.yimg.com", False)]
    routine += [("POST", "https://geo.yahoo.com/p", "foreign host geo.yahoo.com", False)]
    alarming = (
        "POST",
        BASE + "/nba/51006/9/dropplayer",
        "POST path is not a lineup save",
        True,
    )
    h.blocks_per_pass["h2h"] = routine * 50 + [alarming]
    h.run(dt(2026, 11, 25, 13, 5))
    (summary,) = h.events("guard_blocks")  # one row for the one h2h pass
    assert summary["payload"]["count"] == 100
    assert summary["payload"]["hosts"] == {"sp.yimg.com": 50, "geo.yahoo.com": 50}
    (row,) = h.events("guard_block")
    assert row["payload"]["url"] == BASE + "/nba/51006/9/dropplayer"
    assert h.alert_keys().count("guard:h2h") == 1  # sent after the pass, not in the callback


def test_routine_blocks_alone_never_alert(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.blocks_per_pass["roto"] = [("GET", "https://ads.example.com/x", "foreign host", False)] * 30
    h.run(dt(2026, 11, 25, 13, 5))
    assert not [k for k in h.alert_keys() if k.startswith("guard")]
    assert len(h.events("guard_blocks")) == 1


def test_wake_close_to_tip_runs_the_overdue_check_once_before_tip(make):
    # Reviewer probe 1: roto tip 01:00; asleep 23:00 -> 00:45; a wake pass takes 8 min.
    h = make(dt(2026, 11, 25, 20, 0), tips={("roto", "83009"): [dt(2026, 11, 26, 1, 0)]})
    h.pass_s = lambda account, pregame, now: 120 if pregame else 480
    h.jumps[dt(2026, 11, 25, 23, 0)] = 105 * 60
    h.run(dt(2026, 11, 26, 1, 30))
    # T-60 and T-25 (00:00, 00:35) were overdue: collapsed into one run between the
    # wake pass's accounts, before the tip; then T-5 at its own time.
    assert hhmm(h.pregames()) == [("roto", "00:53"), ("roto", "00:55")]
    assert all(c.only_leagues == {"83009"} for c in h.pregames())
    assert h.events("event_skipped") == []
    roto_day = [c for c in h.day_passes() if c.account == "roto"]
    assert hhmm(roto_day)[-1] == ("roto", "00:57")  # after the checks, not instead


def test_t60_due_with_the_evening_pass_runs_late(make):
    tip = dt(2026, 11, 25, 21, 0)
    h = make(
        dt(2026, 11, 25, 19, 50),
        tips={("h2h", "51006"): [tip], ("roto", "83009"): [tip]},
    )
    h.run(dt(2026, 11, 25, 21, 5))
    assert hhmm(h.pregames()) == [
        ("h2h", "20:02"),  # T-60 (20:00), run between the 20:00 pass's accounts
        ("roto", "20:04"),
        ("h2h", "20:35"),
        ("roto", "20:37"),
        ("h2h", "20:55"),
        ("roto", "20:57"),
    ]


def test_busy_retry_does_not_swallow_the_evening_pass(make):
    h = make(dt(2026, 11, 25, 19, 50), tips={})
    h.busy["roto"] = 7  # busy 19:52..19:58; the 19:59 retry runs until 20:01
    h.run(dt(2026, 11, 25, 20, 10))
    assert hhmm(c for c in h.day_passes() if c.account == "h2h") == [
        ("h2h", "19:50"),
        ("h2h", "20:01"),  # the 20:00 pass still ran for both accounts
    ]
    assert hhmm(c for c in h.day_passes() if c.account == "roto") == [
        ("roto", "19:59"),
        ("roto", "20:03"),
    ]


def _replace_outcome(h, league_id: str, tips, nth: int):
    """Make the nth h2h day pass return ``league_id`` with ``tips``."""
    real, seen = h.run_pass, {"n": 0}

    def patched(*a, **kw):
        out = real(*a, **kw)
        if a[1] == "h2h" and not kw.get("pregame"):
            seen["n"] += 1
            if seen["n"] == nth:
                out = [
                    replace(o, tips=tips, problems=["fetch failed"] if tips is None else [])
                    if o.league_id == league_id
                    else o
                    for o in out
                ]
        return out

    h.daemon._run_pass = patched


def test_failed_league_at_the_evening_pass_keeps_its_tips(make):
    # Reviewer probe 2: 51006's page fails at 20:00 (tips unknown).
    h = make(dt(2026, 11, 25, 19, 50))
    _replace_outcome(h, "51006", None, nth=2)
    h.run(dt(2026, 11, 26, 4, 30))
    h2h = [c for c in h.pregames() if c.account == "h2h"]
    assert len(h2h) == 3 and all(c.only_leagues == {"51006", "57007"} for c in h2h)


def test_page_read_with_no_games_clears_that_leagues_tips(make):
    h = make(dt(2026, 11, 25, 19, 50))
    _replace_outcome(h, "51006", (), nth=2)
    h.run(dt(2026, 11, 26, 4, 30))
    h2h = [c for c in h.pregames() if c.account == "h2h"]
    assert len(h2h) == 3 and all(c.only_leagues == {"57007"} for c in h2h)


def test_sleep_during_a_pass_triggers_catch_up(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    slept = {"done": False}

    def pass_s(account, pregame, now):
        if not slept["done"]:
            slept["done"] = True
            h.clock.jump(600)  # the lid closed mid-pass
        return 120

    h.pass_s = pass_s
    h.run(dt(2026, 11, 25, 13, 30))
    assert len(h.events("wake")) == 1
    assert hhmm(c for c in h.day_passes() if c.account == "h2h") == [
        ("h2h", "13:00"),
        ("h2h", "13:14"),
    ]


def test_busy_give_up_alerts(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.busy_when = lambda account, now: account == "roto"
    h.run(dt(2026, 11, 25, 13, 30))
    assert len(h.events("browser_busy")) == 1 + 15
    assert len(h.events("retry_gave_up")) == 1
    assert "busy:roto" in h.alert_keys()


def test_pregame_retry_keeps_its_time_and_goes_stale_at_tip(make):
    h = make(dt(2026, 11, 26, 1, 0), tips={("roto", "83009"): [dt(2026, 11, 26, 1, 15)]})
    h.busy_when = lambda account, now: account == "roto" and now >= dt(2026, 11, 26, 1, 10)
    h.run(dt(2026, 11, 26, 1, 40))
    busy = [e["at"].astimezone(WARSAW).strftime("%H:%M") for e in h.events("browser_busy")]
    assert busy == ["01:10", "01:11", "01:12", "01:13", "01:14"]
    (skipped,) = h.events("event_skipped")
    assert skipped["payload"]["tip"] == dt(2026, 11, 26, 1, 15).isoformat()
    assert "busy:roto" not in h.alert_keys()


def test_league_list_errors_get_their_own_alerts(make):
    h = make(dt(2026, 11, 25, 13, 0), tips={})
    h.load_exc["h2h"] = PageBudgetExceeded("h2h")
    h.load_exc["roto"] = FetchFailed("roto", 503)
    h.run(dt(2026, 11, 25, 13, 5))
    keys = h.alert_keys()
    assert "budget:h2h" in keys and "fetch:roto:home" in keys
    assert "crash" not in keys and h.events("crash") == []
    assert h.calls == []


def test_caffeinate_reheld_at_a_pregame_check(make):
    h = make(dt(2026, 11, 25, 19, 50))
    h.caf_dies_at = dt(2026, 11, 26, 1, 20)
    h.run(dt(2026, 11, 26, 5, 0))
    holds = [t.strftime("%H:%M") for k, t in h.caf.log if k == "hold"]
    assert holds == ["20:00", "01:35"]  # the roto T-25 check re-held it


def test_start_inside_the_window_holds_before_the_pass(make):
    h = make(dt(2026, 11, 25, 20, 30))
    h.run(dt(2026, 11, 25, 20, 40))
    assert h.caf.log[0] == ("hold", dt(2026, 11, 25, 20, 30))


def test_daemon_needs_its_side_effects_passed_explicitly(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    try:
        with pytest.raises(TypeError, match="caffeinate"):
            Daemon(CFG, store, NotesStore(tmp_path / "n.json"), None, None, Alerts(store))
    finally:
        store.close()


def test_main_smoke_builds_the_real_wiring_without_a_browser(tmp_path, monkeypatch):
    import logging
    from logging.handlers import RotatingFileHandler

    from lineups_agent import daemon as daemon_mod
    from lineups_agent.power import Caffeinate

    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    built: list[dict] = []

    class NoBrowser:
        def __init__(self, account, own_teams, limits, on_block, **kw):
            built.append({"account": account, "limits": limits, "on_block": on_block, **kw})

    seen: dict = {}

    def fake_run_forever(self):
        seen["daemon"] = self
        seen["session"] = self._sessions("roto")
        built[0]["on_block"]("GET", "https://ads.example.com/x", "foreign host", False)

    monkeypatch.setattr(daemon_mod, "BrowserSession", NoBrowser)
    monkeypatch.setattr(daemon_mod.Daemon, "run_forever", fake_run_forever)
    monkeypatch.setattr(
        daemon_mod.Daemon,
        "install_signal_handlers",
        lambda self: seen.setdefault("signals", True),
    )
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        assert daemon_mod.main() == 0
    finally:
        added = [h for h in root.handlers if h not in before]
        for handler in added:
            root.removeHandler(handler)
            handler.close()
    d = seen["daemon"]
    assert seen["signals"] is True
    assert isinstance(d._caffeinate, Caffeinate) and not d._caffeinate.held
    assert d._ac_power is daemon_mod.on_ac_power
    assert d._reload is daemon_mod.load_config
    assert built[0]["account"] == "roto" and callable(built[0]["page_counter"])
    assert built[0]["adds_mode"] == "off"  # the daemon's sessions: off unless a live watch
    assert isinstance(d._watcher._writer, LiveWriter)  # live watch passes save through it
    assert built[0]["limits"] == d.cfg.limits
    assert d.blocks.drain("roto")[0] == {"ads.example.com": 1}
    assert (tmp_path / ".local/share/fantasy-lineups-agent/state.sqlite3").exists()
    assert added and all(isinstance(h, RotatingFileHandler) for h in added)


# --- adds watch passes ----------------------------------------------------------------------


def slate(first: datetime, last: datetime, final: datetime | None = None) -> Slate:
    return Slate(frozenset({"g1", "g2"}), first, last, final)


def test_watch_waits_for_an_hour_before_the_first_tip_then_runs_every_15_minutes():
    s = slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0))
    assert next_watch(dt(2026, 11, 25, 20, 0), s) == dt(2026, 11, 26, 0, 0)
    assert next_watch(dt(2026, 11, 26, 0, 0), s) == dt(2026, 11, 26, 0, 15)
    assert next_watch(dt(2026, 11, 26, 6, 40), s) == dt(2026, 11, 26, 6, 55)


def test_watch_ends_an_hour_after_the_last_final_with_one_pass_at_the_end():
    s = slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0), dt(2026, 11, 26, 6, 20))
    assert next_watch(dt(2026, 11, 26, 7, 0), s) == dt(2026, 11, 26, 7, 15)
    assert next_watch(dt(2026, 11, 26, 7, 10), s) == dt(2026, 11, 26, 7, 20)
    assert next_watch(dt(2026, 11, 26, 7, 20), s) is None


def test_a_game_that_never_reads_final_ends_the_window_three_hours_after_its_tip():
    s = slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0))
    assert next_watch(dt(2026, 11, 26, 7, 50), s) == dt(2026, 11, 26, 8, 0)
    assert next_watch(dt(2026, 11, 26, 8, 0), s) is None


def test_a_night_already_over_or_without_games_has_no_watch():
    over = slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0), dt(2026, 11, 26, 12, 0))
    assert next_watch(dt(2026, 11, 26, 12, 0), over) is None
    assert next_watch(dt(2026, 11, 26, 12, 0), Slate(frozenset(), None, None)) is None
    assert next_watch(dt(2026, 11, 26, 12, 0), None) is None


def test_a_slate_keeps_when_its_games_were_first_seen_final():
    first = slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0), dt(2026, 11, 26, 6, 20))
    later = replace(first, all_final_at=dt(2026, 11, 26, 6, 35))
    assert later.after(first).all_final_at == dt(2026, 11, 26, 6, 20)
    assert later.after(None) == later
    other = replace(later, game_ids=frozenset({"g3"}))
    assert other.after(first) == other
    still = replace(first, all_final_at=None)
    assert still.after(first) == still


def page_of(lg: LeagueInfo, names: list[str]) -> TeamPage:
    rows = tuple(
        RosterRow(str(i), n, "MIL", "BN", ("BN",), None, None, False, None, None)
        for i, n in enumerate(names)
    )
    return TeamPage(lg.league_id, lg.team_id, FD, rows, {"BN": len(rows)}, None, False)


class Watcher:
    """A fake AddsWatcher: the slate it reads, and the calls the daemon made."""

    def __init__(
        self,
        h_ref: list,
        final_at: datetime | None = None,
        crash_at=None,
        open_yahoo=False,
        added: tuple[str, ...] = (),
        outcome: dict | None = None,
    ):
        self.h_ref = h_ref
        self.outcome = outcome or {"outcome": "shadow"}  # what the recorded decision did
        self.added = added  # leagues the first pass kept an add in
        self.runs: list[tuple[datetime, bool]] = []
        self.final_at = final_at
        self.crash_at = crash_at
        self.open_yahoo = open_yahoo
        self.stopped = 0
        self.leagues: list = []

    def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
        self.runs.append((now, backfill))
        if self.crash_at is not None and now >= self.crash_at:
            raise RuntimeError("watch broke")
        if self.open_yahoo:
            with yahoo() as (session, leagues, sent):
                assert session.account == "roto"
                self.leagues.append([lg.league_id for lg in leagues])
                h = self.h_ref[0]
                h.daemon.requests.sent("roto")("GET", "https://yahoo.example/team")
                h.daemon.requests.sent("h2h")("GET", "https://yahoo.example/other")
                self.sent = list(sent)
        h = self.h_ref[0]
        if not self.runs[1:]:  # the first pass: a league is skipped for the night
            payload = {"fdate": FD.isoformat(), "league": "9", "league_name": "League 9"}
            h.store.log("adds_skip", {**payload, "reason": "team 9/1: missing table"}, now)
            standing = [
                {
                    "player": "Alex Fakename",
                    "team": "MIL",
                    "reason": "may miss his team's next games, no game missed yet; post 1",
                    "beneficiaries": ["Carl Backupson"],
                }
            ]
            h.store.log("adds_may_miss", {"fdate": FD.isoformat(), "standing": standing}, now)
        h.store.log(
            "adds_decision",
            {
                "fdate": FD.isoformat(),
                "league": "83009",
                "league_name": "League 83009",
                "add": {"id": "1", "name": "A B"},
                "drop": {"id": "2", "name": "C D"},
                "reason": "starts tonight",
                **self.outcome,
            },
            now,
        )
        final = self.final_at is not None and now >= self.final_at
        added, self.added = self.added, ()
        return WatchResult(
            "ok",
            slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0), now if final else None),
            added=added,
        )

    def terminate_running(self):
        self.stopped += 1


SHADOW_CFG = replace(CFG, adds=AddsConfig(mode="shadow"))
LIVE_CFG = replace(CFG, adds=AddsConfig(mode="live"))


def test_watch_passes_run_with_the_day_pass_and_every_15_minutes_in_the_window(make):
    ref: list = []
    w = Watcher(ref, final_at=dt(2026, 11, 26, 6, 30))
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 11, 0))
    times = [(n.strftime("%H:%M"), b) for n, b in w.runs]
    assert times[0] == ("21:04", True)  # after both accounts' two-minute passes
    assert times[1][0] == "00:00" and not times[1][1]
    window = [n for n, _ in w.runs[1:]]
    # Every 15 minutes, a little later where a pass waited for a lineup check.
    assert all(
        timedelta(minutes=15) <= b - a <= timedelta(minutes=20)
        for a, b in itertools.pairwise(window)
    )
    assert dt(2026, 11, 26, 7, 30) <= window[-1] < dt(2026, 11, 26, 7, 46)
    assert len(window) == 29
    summary = (h.summaries / "2026-11-25.md").read_text()
    assert "## Overnight adds (shadow)" in summary
    assert "would add A B for C D in League 83009 — starts tonight" in summary
    assert (
        "League 9: not read again tonight, its team page could not be read in 2 passes in a row: team 9/1: "
        in summary
    )
    # The regulars who may miss their team's next games, as the night's passes left them.
    assert (
        "- Alex Fakename (MIL) may miss his team's next games, no game missed yet; post 1; "
        "Carl Backupson gain" in summary
    )


def test_adds_off_runs_no_watch_pass(make):
    ref: list = []
    w = Watcher(ref)
    h = make(dt(2026, 11, 25, 21, 0), watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 2, 0))
    assert w.runs == []
    assert (
        "Overnight adds" not in (h.summaries / "2026-11-25.md").read_text()
        if (h.summaries / "2026-11-25.md").exists()
        else True
    )


def test_a_crashing_watch_pass_is_logged_and_the_watch_goes_on(make):
    ref: list = []
    w = Watcher(ref, crash_at=dt(2026, 11, 26, 0, 30))
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 1, 10))
    crashes = h.events("adds_crash")
    assert crashes and {e["payload"]["where"] for e in crashes} == {"watch"}
    assert {e["payload"]["fdate"] for e in crashes} == {"2026-11-25"}
    assert h.events("crash") == [] and h.alerted == []  # quiet: status and the summary
    assert len([n for n, _ in w.runs if n >= dt(2026, 11, 26, 0, 30)]) >= 3


def test_a_watch_pass_gets_the_roto_session_and_its_leagues(make):
    ref: list = []
    w = Watcher(ref, open_yahoo=True)
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 25, 21, 10))
    assert w.leagues == [["83009"]]
    assert h.sessions[-2:] == [("roto", "open"), ("roto", "close")]
    assert w.sent == [("GET", "https://yahoo.example/team", "sent")]  # roto's, as sent


def test_stopping_the_daemon_stops_a_running_add_call(make):
    ref: list = []
    w = Watcher(ref)
    h = make(dt(2026, 11, 25, 21, 0), watcher=w)
    h.daemon.request_stop()
    assert w.stopped == 1


def test_lineup_passes_retire_droppable_players_who_left_the_team(make, tmp_path):
    store = DroppableStore(tmp_path / "d.json")
    store.add("83009", "Gone Player", FD)
    store.add("83009", "Stays", FD)
    h = make(dt(2026, 11, 25, 13, 0), droppable=store)
    h.roster_rows["83009"] = ["Gone Player", "Stays"]
    h.run(dt(2026, 11, 25, 13, 5))
    h.roster_rows["83009"] = ["Stays"]
    h.daemon._stop = False
    h.daemon._day_pass("scheduled")
    assert [e.player for e in store.all(FD)] == ["Stays"]
    (retired,) = h.events("droppable_retired")
    assert retired["payload"]["player"] == "Gone Player"


def test_a_lineup_pass_read_before_an_agent_add_shows_keeps_him_listed(make, tmp_path):
    # A Daily-Tomorrow league: the add shows on the next day's page, not on FD's (#135).
    store = DroppableStore(tmp_path / "d.json")
    store.mark_agent_added("83009", "Added Today", FD + timedelta(days=1))
    h = make(dt(2026, 11, 25, 13, 0), droppable=store)
    h.roster_rows["83009"] = ["Stays"]
    h.run(dt(2026, 11, 25, 13, 5))
    assert [e.player for e in store.all(FD)] == ["Added Today"]
    assert h.events("droppable_retired") == []


# --- a watch pass never holds up a lineup check ----------------------------------------------


class SteppedWatcher:
    """A watch pass of ``minutes``, in add calls of up to three minutes (each roto league's
    Claude call), asking ``must_yield`` before each one as AddsWatcher does."""

    def __init__(self, minutes: int, step: int = 3) -> None:
        self.minutes, self.step = minutes, step
        self.runs: list[tuple[datetime, bool]] = []
        self.h: H | None = None

    def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
        self.runs.append((now, backfill))
        assert self.h is not None
        left, result = self.minutes, "ok"
        while left > 0:
            if must_yield():
                result = "yielded"
                break
            self.h.clock.advance(min(self.step, left) * 60)
            left -= self.step
        return WatchResult(result, slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0)))

    def terminate_running(self):
        pass


@pytest.mark.parametrize("minutes", [4, 6, 8, 10, 12, 14])
def test_a_long_watch_pass_never_pushes_a_pregame_check_past_its_time(make, minutes):
    w = SteppedWatcher(minutes)
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    w.h = h
    h.run(dt(2026, 11, 26, 2, 30))
    roto = [c.now for c in h.pregames() if c.account == "roto" and c.now < TIP_ROTO]
    # T-60, T-25 and T-5 of the 02:00 tip, each on time.
    assert roto == [dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 1, 35), dt(2026, 11, 26, 1, 55)]
    assert h.events("event_skipped") == []
    assert len(w.runs) > 5


class LaidOutWatcher:
    """A watch pass laid out as AddsWatcher.run is, each step at its worst and ``must_yield``
    asked before each: 15 hung box scores (a 10 s timeout and one retry), X's five hung
    calls, Bluesky's and Reddit's hung reads, the Yahoo session's start and league list,
    three league reads and three add calls of the whole Claude timeout. The first pass of the night runs ``shift`` seconds
    long, which moves every later pass's start."""

    STEPS = (*[20] * 15, 100, 20, 20, 60, 40, 40, 40, 180, 180, 180)

    def __init__(self, shift: int) -> None:
        self.shift, self.runs, self.h = shift, [], None

    def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
        self.runs.append(now)
        clock = self.h.clock
        if len(self.runs) == 2:
            clock.advance(self.shift)
        result = "ok"
        for step in self.STEPS:
            if must_yield():
                result = "yielded"
                break
            clock.advance(step)
        return WatchResult(result, slate(dt(2026, 11, 26, 1, 0), dt(2026, 11, 26, 4, 0)))

    def terminate_running(self):
        pass


def test_a_pass_that_asks_before_every_step_never_makes_a_check_late(make):
    base = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=None)
    base.run(dt(2026, 11, 26, 6, 0))
    due = sorted((c.account, c.now) for c in base.pregames())
    assert len(due) >= 6
    worst = 0.0
    for shift in range(0, 900, 20):  # a pass starting anywhere in the 15-minute cycle
        w = LaidOutWatcher(shift)
        h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
        w.h = h
        h.run(dt(2026, 11, 26, 6, 0))
        assert h.events("event_skipped") == [], shift
        ran = sorted((c.account, c.now) for c in h.pregames())
        for account, at in due:
            mine = [t for a, t in ran if a == account and t >= at]
            worst = max(worst, (min(mine) - at).total_seconds())
        assert len(w.runs) > 10
    # A tick at most: no step outlasts the horizon it was asked at. With no ask before the
    # signals and the session (500 s), a check ran 50 s late.
    assert worst <= 30


def test_the_watch_pass_due_with_a_check_runs_right_after_it_in_the_same_tick(make):
    ref: list = []
    w = Watcher(ref)
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 2, 0))
    # The 01:55 check ends at 01:57 (two-minute passes); the waiting pass follows at once.
    assert dt(2026, 11, 26, 1, 55) in [c.now for c in h.pregames()]
    assert dt(2026, 11, 26, 1, 57) in [n for n, _ in w.runs]


def test_a_backfill_a_check_stopped_goes_on_with_the_next_pass_until_done(make):
    class StoppedOnce(Watcher):
        def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
            out = super().run(now, cfg, yahoo, backfill=backfill, must_yield=must_yield)
            if backfill and sum(b for _, b in self.runs) < 3:  # done on the third try
                # As AddsWatcher: a backfill stopped for a check comes with a yielded pass.
                return replace(out, result="yielded", backfill_left=True)
            return out

    ref: list = []
    w = StoppedOnce(ref)
    h = make(dt(2026, 11, 26, 0, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 1, 50))
    assert [b for _, b in w.runs[:4]] == [True, True, True, False]
    assert [b for _, b in w.runs[4:]] == [False] * (len(w.runs) - 4)


def test_a_day_pass_backfill_waits_for_the_checks_due_and_runs_with_the_next_pass(make):
    ref: list = []
    w = Watcher(ref)
    h = make(dt(2026, 11, 26, 0, 57), cfg=SHADOW_CFG, watcher=w)  # the 01:00 check is close
    ref.append(h)
    h.run(dt(2026, 11, 26, 1, 20))
    assert w.runs and w.runs[0][1] is True  # the start pass's backfill, after the check
    assert w.runs[0][0] >= dt(2026, 11, 26, 1, 2)
    assert [b for _, b in w.runs[1:]] == [False] * (len(w.runs) - 1)


def test_a_pass_that_yielded_runs_again_once_the_checks_have_run(make):
    class YieldsOnce(Watcher):
        def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
            result = super().run(now, cfg, yahoo, backfill=backfill, must_yield=must_yield)
            if len(self.runs) == 2:
                return replace(result, result="yielded")
            return result

    ref: list = []
    w = YieldsOnce(ref)
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 0, 20))
    assert [n.strftime("%H:%M:%S") for n, _ in w.runs][1:4] == ["00:00:00", "00:00:30", "00:15:30"]


def test_turning_adds_off_drops_a_waiting_backfill(make):
    ref: list = []
    w = Watcher(ref)
    h = make(dt(2026, 11, 26, 0, 57), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    check = Event(dt(2026, 11, 26, 1, 0), "pregame", "roto", frozenset({"83009"}), FD, TIP_ROTO)
    h.daemon._events = [check]
    h.daemon._watch(backfill=True)  # a check is due within the add call's timeout: wait
    assert w.runs == [] and h.daemon._watch_backfill is True
    assert h.daemon._watch_at == dt(2026, 11, 26, 0, 57)
    h.daemon._cfg = CFG
    h.daemon._watch(backfill=False)
    assert h.daemon._watch_backfill is False and h.daemon._watch_at is None


# --- a bad scoreboard read never costs the night ---------------------------------------------


class FirstReadFails(Watcher):
    """The 20:00 day pass's read gives ``first`` (no games, or last night's); every later
    read sees tonight's games."""

    def __init__(self, h_ref: list, first: Slate | None, crash: bool = False) -> None:
        super().__init__(h_ref)
        self.first, self.crash = first, crash

    def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
        result = super().run(now, cfg, yahoo, backfill=backfill, must_yield=must_yield)
        if len(self.runs) == 1:
            if self.crash:
                raise RuntimeError("scoreboard broke")
            return replace(result, slate=self.first)
        return result


YESTERDAY = Slate(
    frozenset({"old1"}), dt(2026, 11, 25, 1, 0), dt(2026, 11, 25, 4, 30), dt(2026, 11, 25, 7, 0)
)


@pytest.mark.parametrize(
    ("first", "crash"),
    [
        (Slate(frozenset(), None, None), False),  # NBA.com failed: no games read
        (YESTERDAY, False),  # the scoreboard has not rolled over to tonight yet
        (None, True),  # the pass crashed
    ],
)
def test_tonights_yahoo_tips_keep_the_watch_going_after_a_bad_scoreboard_read(make, first, crash):
    ref: list = []
    w = FirstReadFails(ref, first, crash)
    h = make(dt(2026, 11, 25, 20, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 8, 0))
    times = [n for n, _ in w.runs]
    assert times[0] == dt(2026, 11, 25, 20, 4)
    # From Yahoo's 02:00 roto tip: from 01:00, after that minute's two-minute check; then
    # NBA.com's slate (first tip 01:00) takes over.
    assert times[1] == dt(2026, 11, 26, 1, 2)
    assert len(times) > 20 and times[-1] < dt(2026, 11, 26, 7, 46)


def test_no_yahoo_tips_tonight_and_no_slate_means_no_watch(make):
    ref: list = []
    w = FirstReadFails(ref, Slate(frozenset(), None, None))
    h = make(dt(2026, 11, 25, 20, 0), cfg=SHADOW_CFG, watcher=w, tips={})
    ref.append(h)
    h.run(dt(2026, 11, 26, 8, 0))
    assert [n for n, _ in w.runs] == [dt(2026, 11, 25, 20, 4)]


def test_a_request_the_guard_blocks_in_a_watch_pass_alerts_at_the_end_of_that_pass(make):
    class Blocked(Watcher):
        def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
            with yahoo() as (session, leagues, _sent):
                h = self.h_ref[0]
                h.daemon.blocks.recorder("roto")(
                    "POST", "https://basketball.fantasysports.yahoo.com/nba/83009/x", "denied", True
                )
                assert h.alerted == []  # nothing from inside the session
            return WatchResult("ok", None)

    ref: list = []
    w = Blocked(ref)
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.daemon._watch(backfill=False)
    assert h.alerted == [
        ("Request blocked", "POST https://basketball.fantasysports.yahoo.com/nba/83009/x: denied")
    ]
    (block,) = h.events("guard_block")
    assert block["payload"]["account"] == "roto"


def test_a_watch_pass_gets_the_bbm_session_with_its_own_log_and_guard_alert(make):
    class ReadsBbm(Watcher):
        def run(self, now, cfg, yahoo, *, backfill=False, must_yield=lambda: False, bbm=None):
            h = self.h_ref[0]
            with bbm() as (session, sent):
                assert session.account == "bbm"
                h.daemon.requests.sent("bbm")("GET", "https://basketballmonster.com/")
                h.daemon.requests.sent("roto")("GET", "https://yahoo.example/team")
                h.daemon.blocks.recorder("bbm")(
                    "GET", "https://basketball.fantasysports.yahoo.com/nba", "foreign host", True
                )
                assert h.alerted == []
                self.sent = list(sent)
            return WatchResult("ok", None)

    ref: list = []
    w = ReadsBbm(ref)
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    h.daemon._watch(backfill=False)
    assert w.sent == [("GET", "https://basketballmonster.com/", "sent")]
    assert ("bbm", "open") in h.sessions and ("bbm", "close") in h.sessions
    assert h.alert_keys() == ["guard:bbm"]
    (block,) = h.events("guard_block")
    assert block["payload"]["account"] == "bbm"


def test_the_bbm_session_has_its_own_page_cap_and_never_adds(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    store = StateStore(tmp_path / "state.sqlite3")
    sessions = make_session_factory(lambda: CFG.limits, store, GuardBlocks, RequestLog, lambda: 7)
    bbm = sessions("bbm", adds_mode="live")
    assert (bbm._daily_pages, bbm._adds_mode, bbm._bbm_rules is not None) == (7, "off", True)
    assert sessions("roto")._daily_pages == CFG.limits.yahoo_daily_pages
    default = make_session_factory(lambda: CFG.limits, store, GuardBlocks)("bbm")
    assert default._daily_pages == 40  # [adds] bbm_daily_pages' default
    store.close()


def test_watch_crashes_never_silence_a_lineup_crash(make):
    """Watch passes crash all night; the roto pre-game pass's crash still notifies."""
    ref: list = []
    w = Watcher(ref, crash_at=dt(2026, 11, 26, 0, 0))
    h = make(dt(2026, 11, 25, 21, 0), cfg=SHADOW_CFG, watcher=w)
    ref.append(h)
    run_pass = h.run_pass

    def crashing(session, account, *a, pregame=False, **kw):
        if pregame and account == "roto" and h.clock.now() >= dt(2026, 11, 26, 1, 50):
            raise RuntimeError("lineup pass crashed")
        return run_pass(session, account, *a, pregame=pregame, **kw)

    h.daemon._run_pass = crashing
    h.run(dt(2026, 11, 26, 8, 30))
    assert len(h.events("adds_crash")) > 5
    assert [body for _, body in h.alerted] == ["pregame roto: RuntimeError('lineup pass crashed')"]
    keys = {(e["payload"]["key"], e["payload"]["notified"]) for e in h.events("alert")}
    assert keys == {("adds:crash", False), ("crash", True)}  # status shows the quiet one
    summary = (h.summaries / "2026-11-25.md").read_text()
    assert "- watch pass: crashed: RuntimeError('watch broke') (00:00, then " in summary


def test_the_request_log_keeps_what_an_open_accounts_session_sent_or_blocked():
    requests = RequestLog()
    requests.sent("roto")("GET", "https://a.example")  # no log open: not kept
    with requests.collect("roto") as sent:
        requests.sent("roto")("GET", "https://b.example")
        requests.blocked("roto")("POST", "https://c.example", "not a lineup save", True)
        requests.sent("h2h")("GET", "https://d.example")
    requests.sent("roto")("GET", "https://e.example")
    assert requests._open == {}  # nothing held once no log is open
    assert sent == [
        ("GET", "https://b.example", "sent"),
        ("POST", "https://c.example", "blocked: not a lineup save"),
    ]


def test_every_session_reports_to_the_guard_record_and_the_request_log(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    store = StateStore(tmp_path / "state.sqlite3")
    blocks, requests = GuardBlocks(), RequestLog()
    sessions = make_session_factory(lambda: CFG.limits, store, lambda: blocks, lambda: requests)
    session = sessions("roto")
    with requests.collect("roto") as sent:
        session._on_request("GET", "https://a.example")
        session._on_block("POST", "https://b.example", "denied", True)
    assert sent == [
        ("GET", "https://a.example", "sent"),
        ("POST", "https://b.example", "blocked: denied"),
    ]
    assert blocks.drain("roto")[1] == [
        {"method": "POST", "url": "https://b.example", "reason": "denied"}
    ]
    plain = make_session_factory(lambda: CFG.limits, store, lambda: blocks)("h2h")
    plain._on_request("GET", "https://c.example")  # its own log, never open: nothing kept
    store.close()


def test_every_session_records_its_chrome_and_alerts_quietly_on_an_untested_one(
    tmp_path, monkeypatch
):
    from lineups_agent import tested_chrome

    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(tested_chrome, "TESTED_CHROME_MAJOR", 158)
    store = StateStore(tmp_path / "state.sqlite3")
    sessions = make_session_factory(lambda: CFG.limits, store, GuardBlocks)
    since = datetime.now(UTC) - timedelta(minutes=1)
    sessions("h2h")._on_chrome("158.0.8127.108")
    assert store.value("chrome:version") == "158.0.8127.108"
    assert store.events(since, ["alert"]) == []
    for _ in range(2):  # the second is throttled
        sessions("roto")._on_chrome("159.0.1.2")
    assert store.value("chrome:version") == "159.0.1.2"
    alerts = [e["payload"] for e in store.events(since, ["alert"])]
    assert [(a["key"], a["sent"], a["notified"]) for a in alerts] == [
        ("chrome:untested", True, False),  # quiet: status shows it
        ("chrome:untested", False, False),
    ]
    assert alerts[0]["body"] == tested_chrome.untested("159.0.1.2")
    store.close()


def test_a_watch_pass_waits_for_a_check_due_within_the_add_calls_timeout_and_slack(make):
    h = make(dt(2026, 11, 26, 0, 50), cfg=SHADOW_CFG)
    now = dt(2026, 11, 26, 0, 50)
    check = Event(now, "pregame", "roto", frozenset({"83009"}), FD, TIP_ROTO)
    for minutes, waits in [(4, True), (5, True), (6, False)]:  # 180 s timeout + 2 min slack
        h.daemon._events = [replace(check, at=now + timedelta(minutes=minutes))]
        assert h.daemon._must_yield() is waits, minutes
    h.daemon._events = []
    assert h.daemon._must_yield() is False
    retry = _Retry(check, 1, now + timedelta(minutes=4))  # a BrowserBusy retry counts too
    h.daemon._retries = [retry]
    assert h.daemon._must_yield() is True


def test_a_one_game_nights_watch_ends_with_nba_coms_slate_not_yahoos_tips(make):
    h = make(dt(2026, 11, 26, 5, 0), cfg=SHADOW_CFG)
    h.daemon._tips = {("roto", "83009"): [(FD, TIP_ROTO)]}
    # NBA.com's slate is tonight's one game, its last tip the same as Yahoo's earliest; it
    # went final at 03:30, so the watch ended at 04:30.
    h.daemon._slate = Slate(frozenset({"g1"}), TIP_ROTO, TIP_ROTO, dt(2026, 11, 26, 3, 30))
    assert h.daemon._next_watch() is None


# --- live adds (#20) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("account", "asked", "mode"),
    [
        ("roto", "live", "live"),
        ("roto", "off", "off"),
        ("roto", "shadow", "off"),
        ("h2h", "live", "off"),
        ("h2h", "off", "off"),
    ],
)
def test_only_the_roto_session_asked_for_live_carries_adds_mode_live(
    tmp_path, monkeypatch, account, asked, mode
):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    store = StateStore(tmp_path / "state.sqlite3")
    sessions = make_session_factory(lambda: CFG.limits, store, GuardBlocks)
    assert sessions(account, adds_mode=asked)._adds_mode == mode
    assert sessions(account)._adds_mode == "off"  # the lineup passes' sessions
    store.close()


@pytest.mark.parametrize(("cfg", "watch_mode"), [(LIVE_CFG, "live"), (SHADOW_CFG, "off")])
def test_a_live_watch_pass_alone_gets_a_session_in_adds_mode_live(make, cfg, watch_mode):
    ref: list = []
    w = Watcher(ref, open_yahoo=True)
    h = make(dt(2026, 11, 25, 21, 0), cfg=cfg, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 2, 30))
    assert w.runs and h.pregames()  # watch passes and lineup checks both ran
    # Each watch pass opened the roto session in its mode; every lineup pass (both
    # accounts' day passes and pre-game checks) asked for nothing, so got adds off.
    watch = [("roto", watch_mode)] * len(w.runs)
    lineups = [(c.account, "off") for c in h.calls]
    assert sorted(h.adds_modes) == sorted(watch + lineups)


def test_a_kept_add_gets_its_leagues_lineup_pass_next(make):
    ref: list = []
    w = Watcher(ref, added=("83009",))
    h = make(dt(2026, 11, 25, 21, 0), cfg=LIVE_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 25, 21, 20))
    [first_watch, *_] = w.runs
    after = [c for c in h.calls if c.only_leagues == {"83009"} and not c.pregame]
    assert len(after) == 1
    (call,) = after
    assert (call.account, call.fdates[0]) == ("roto", FD) and call.now >= first_watch[0]
    assert [e["payload"]["leagues"] for e in h.events("after_adds")] == [["83009"]]
    assert ("roto", "off") in h.adds_modes  # the lineup pass's own session


def test_the_lineup_pass_after_an_add_waits_while_a_check_is_due(make):
    h = make(dt(2026, 11, 26, 0, 50), cfg=LIVE_CFG)
    now = dt(2026, 11, 26, 0, 50)
    h.daemon._after_adds = {"83009"}
    h.daemon._events = [
        Event(now + timedelta(minutes=4), "pregame", "h2h", frozenset({"51006"}), FD, TIP_H2H)
    ]
    h.daemon._after_adds_pass()
    assert h.calls == [] and h.daemon._after_adds == {"83009"}
    h.daemon._events = []
    h.daemon._after_adds_pass()
    assert [(c.account, c.only_leagues) for c in h.calls] == [("roto", {"83009"})]
    assert h.daemon._after_adds == set()
    h.daemon._after_adds_pass()  # nothing left: nothing runs
    assert len(h.calls) == 1


def test_the_morning_summary_lists_the_nights_live_adds(make):
    ref: list = []
    w = Watcher(ref, outcome={"outcome": "saved", "sent": True, "saved": True})
    h = make(dt(2026, 11, 25, 21, 0), cfg=LIVE_CFG, watcher=w)
    ref.append(h)
    h.run(dt(2026, 11, 26, 11, 0))
    summary = (h.summaries / "2026-11-25.md").read_text()
    assert "## Overnight adds (live)" in summary and "nothing was added" not in summary
    assert "added A B for C D in League 83009 — starts tonight (saved)" in summary
