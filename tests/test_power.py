"""Power: pmset parsing and the caffeinate assertion, with fake runners only."""

import os
import subprocess

from lineups_agent.power import Caffeinate, on_ac_power

BATTERY = (
    "Now drawing from 'Battery Power'\n"
    " -InternalBattery-0 (id=4653155)\t87%; discharging; 6:12 remaining present: true\n"
)
AC = (
    "Now drawing from 'AC Power'\n"
    " -InternalBattery-0 (id=4653155)\t100%; charged; 0:00 remaining present: true\n"
)


class FakeRun:
    def __init__(self, stdout: str = "", exc: BaseException | None = None):
        self.stdout = stdout
        self.exc = exc
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(cmd, 0, stdout=self.stdout, stderr="")


def test_on_ac_power_parses_pmset():
    run = FakeRun(BATTERY)
    assert on_ac_power(runner=run) is False
    cmd, kwargs = run.calls[0]
    assert cmd == ["pmset", "-g", "batt"]
    assert kwargs["timeout"] and kwargs["check"] is False
    assert on_ac_power(runner=FakeRun(AC)) is True


def test_on_ac_power_unknown_counts_as_ac():
    """No battery line (desktop) or a failing pmset must not raise a battery alert."""
    assert on_ac_power(runner=FakeRun("")) is True
    assert on_ac_power(runner=FakeRun(exc=FileNotFoundError("pmset"))) is True
    assert (
        on_ac_power(runner=FakeRun(exc=subprocess.TimeoutExpired("pmset", 10))) is True
    )


class FakeProc:
    def __init__(self, cmd):
        self.cmd = cmd
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class FakePopen:
    def __init__(self, exc: BaseException | None = None):
        self.procs: list[FakeProc] = []
        self.exc = exc

    def __call__(self, cmd, **kwargs):
        if self.exc is not None:
            raise self.exc
        proc = FakeProc(cmd)
        self.procs.append(proc)
        return proc


def test_caffeinate_hold_starts_once_and_release_stops():
    popen = FakePopen()
    caf = Caffeinate(popen=popen)
    assert not caf.held
    caf.hold()
    caf.hold()  # already running: no second process
    assert len(popen.procs) == 1 and caf.held
    cmd = popen.procs[0].cmd
    assert cmd[:3] == ["caffeinate", "-i", "-s"]
    assert cmd[3:] == ["-w", str(os.getpid())]  # dies with the daemon
    caf.release()
    assert popen.procs[0].terminated and not caf.held
    caf.release()  # idempotent


def test_caffeinate_restarts_after_the_process_died():
    popen = FakePopen()
    caf = Caffeinate(popen=popen)
    caf.hold()
    popen.procs[0].returncode = 1  # caffeinate exited on its own
    assert not caf.held
    caf.hold()
    assert len(popen.procs) == 2 and caf.held


def test_caffeinate_missing_binary_never_raises():
    caf = Caffeinate(popen=FakePopen(exc=FileNotFoundError("caffeinate")))
    caf.hold()
    assert not caf.held
    caf.release()
