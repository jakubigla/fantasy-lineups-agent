"""Power state (``pmset``) and a ``caffeinate`` assertion that keeps the Mac awake."""

import logging
import os
import subprocess
from collections.abc import Callable

__all__ = ["Caffeinate", "on_ac_power"]

log = logging.getLogger(__name__)

_STOP_GRACE_S = 5


def on_ac_power(
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bool:
    """True unless ``pmset -g batt`` says the Mac draws from its battery.

    Unknown (no battery line, pmset missing or failing) counts as AC so a broken
    probe never raises a battery alert.
    """
    try:
        out = runner(
            ["pmset", "-g", "batt"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("pmset failed: %r", exc)
        return True
    out = out or ""
    if "'AC Power'" in out:
        return True
    return "'Battery Power'" not in out


class Caffeinate:
    """One ``caffeinate -i -s`` child while held.

    ``-w <our pid>`` makes caffeinate exit with the daemon, so a killed daemon
    never leaves the Mac awake for good. ``-s`` only works on AC power; ``-i``
    still prevents idle sleep on battery.
    """

    def __init__(
        self, popen: Callable[..., subprocess.Popen] = subprocess.Popen
    ) -> None:
        self._popen = popen
        self._proc: subprocess.Popen | None = None

    @property
    def held(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def hold(self) -> None:
        """Start caffeinate unless it is already running. Never raises."""
        if self.held:
            return
        try:
            self._proc = self._popen(
                ["caffeinate", "-i", "-s", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._proc = None
            log.warning("caffeinate failed to start: %r", exc)
            return
        log.info("caffeinate held")

    def release(self) -> None:
        """Stop caffeinate if it runs. Idempotent; never raises."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=_STOP_GRACE_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=_STOP_GRACE_S)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("caffeinate failed to stop: %r", exc)
            return
        log.info("caffeinate released")
