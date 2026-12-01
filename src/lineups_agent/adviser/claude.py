"""Headless `claude -p` adviser. Any failure returns None so the rules decide.

Probe of the real CLI (Claude Code 2.1.332, `--output-format json`): stdout is one
JSON object with ``type: "result"``, ``subtype``, ``is_error``, ``result`` (the
answer as a string) and ``structured_output`` (the parsed object that matches
``--json-schema``). Exit code 0 on success.

Isolation: ``--allowedTools``/``--disallowedTools``/``dontAsk`` only gate
permissions; they do not remove tools. So the run also drops every built-in tool
(``--tools ""``), loads no settings, plugins, hooks or claude.ai connectors, and
gets exactly one MCP server, h2h-advisor, from a config file it writes itself.
Re-probed with the full flag set: every flag accepted, ``structured_output``
still returned with ``--tools ""`` (no built-in needed for it).
"""

import contextlib
import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from lineups_agent import paths
from lineups_agent.config import ClaudeConfig
from lineups_agent.state import StateStore

__all__ = [
    "ALLOWED_TOOLS",
    "ANSWER_SCHEMA",
    "DISALLOWED_TOOLS",
    "INSTRUCTIONS",
    "NO_H2H_ADVISOR",
    "AdviceAnswer",
    "Adviser",
]

COUNTER = "claude"
NO_H2H_ADVISOR = "h2h-advisor is unavailable; decide from ranks and statuses."

MCP_SERVER = "h2h-advisor"
MCP_CONFIG_FILE = "claude-mcp.json"
_H2H = f"mcp__{MCP_SERVER}__"
ALLOWED_TOOLS = tuple(
    _H2H + t
    for t in (
        "analyze_week",
        "get_projections",
        "get_roster",
        "get_league_settings",
        "get_schedule",
    )
)
DISALLOWED_TOOLS = (
    "Bash",
    "Edit",
    "Write",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    "Agent",
    _H2H + "add_note",
    _H2H + "remove_note",
)
# Removed from the child env: claude.ai connectors (Gmail, Drive, Calendar, ...)
# are switched off; markers of a parent Claude Code session are dropped.
_ENV_SET = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
_ENV_DROP = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
_GRACE_S = 5

_IDS = {"type": "array", "items": {"type": "string"}}
ANSWER_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "leagues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "league_id": {"type": "string"},
                    "start_priority": _IDS,
                    "bench": _IDS,
                    "reason": {"type": "string"},
                },
                "required": ["league_id", "start_priority", "bench", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["leagues"],
    "additionalProperties": False,
}

INSTRUCTIONS = """\
You set today's Yahoo Fantasy NBA starters. For each league in the packet below, \
order its candidates for the open active slots (start_priority, best first). \
You only order starters and may suggest benching (bench); you never add, drop or \
trade players.
The players under "fixed" keep their slots (the user's starters, locked and \
forced starts). Never suggest benching one unless the user's notes ask for it.
H2H leagues: fill every slot that a candidate can fill. Pick by build fit: use the \
h2h-advisor tools analyze_week (that league's build and punts) and get_projections \
(today's projections) for that league.
Roto leagues: honour the games-played pace given in "pace"; never bench a player \
ranked in the top 100 (Yahoo rank; preseason rank in the first 3 weeks) when he has a game. \
Players ranked below the league's rank floor are never candidates; leaving a slot \
empty is better than starting one.
Follow the user's notes for each league.
Use only ids from that league's candidates. Reply with the JSON schema only, one \
entry per league, with a one-sentence reason."""

Reason = Literal["cap", "timeout", "exit", "unparsable", "usage_limit", "schema"]

_LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|quota", re.IGNORECASE)
_DETAIL_MAX = 500


@dataclass(frozen=True)
class AdviceAnswer:
    league_id: str
    start_priority: tuple[str, ...]
    bench: tuple[str, ...]
    reason: str


class _Fallback(Exception):
    def __init__(self, reason: Reason, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail[:_DETAIL_MAX]


def _keep(ids: list[str], allowed: set[str]) -> tuple[str, ...]:
    """Ids in ``allowed``, order preserved, duplicates dropped."""
    return tuple(dict.fromkeys(i for i in ids if i in allowed))


def _is_ids(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(i, str) for i in value)


def _parse_answers(structured: object) -> list[dict]:
    if not isinstance(structured, dict) or not isinstance(
        structured.get("leagues"), list
    ):
        raise _Fallback("schema", "missing 'leagues' list")
    entries = structured["leagues"]
    for e in entries:
        if not (
            isinstance(e, dict)
            and isinstance(e.get("league_id"), str)
            and _is_ids(e.get("start_priority"))
            and _is_ids(e.get("bench"))
            and isinstance(e.get("reason"), str)
        ):
            raise _Fallback("schema", f"bad league entry: {json.dumps(e)[:200]}")
    return entries


def _structured(out: dict) -> object:
    if "structured_output" in out:
        return out["structured_output"]
    result = out.get("result")
    if isinstance(result, str):
        try:
            return json.loads(result)
        except json.JSONDecodeError:
            pass
    raise _Fallback("unparsable", "no structured_output in reply")


def child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_DROP}
    env.update(_ENV_SET)
    return env


class Adviser:
    def __init__(
        self,
        cfg: ClaudeConfig,
        store: StateStore,
        cwd: Path | None = None,
        executable: str | None = None,
    ) -> None:
        self._cfg = cfg
        self._store = store
        self._cwd = cwd
        self._exe = executable or cfg.executable
        self._running: subprocess.Popen | None = None

    def terminate_running(self) -> None:
        """Stop the process group of a running ``claude`` child; no-op when idle.

        Safe to call from a signal handler or another thread: it only signals
        and waits; the pipes stay with ``advise``, which then returns None
        (logged as a ``claude_fallback``).
        """
        proc = self._running
        if proc is None or proc.poll() is not None:
            return
        _stop_group(proc, drain=False)

    def mcp_config(self) -> dict | None:
        """Only h2h-advisor, or None when the plugin is not installed."""
        if self._cfg.h2h_advisor_dir is None:
            return None
        args = ["run", "--directory", self._cfg.h2h_advisor_dir, "h2h-advisor", "serve"]
        return {"mcpServers": {MCP_SERVER: {"command": self._cfg.uv, "args": args}}}

    def command(self, packet: dict, mcp_config_path: Path | None) -> list[str]:
        """argv; ``mcp_config_path`` is None when h2h-advisor is unavailable."""
        instructions = INSTRUCTIONS
        if mcp_config_path is None:
            instructions += "\n" + NO_H2H_ADVISOR
        prompt = instructions + "\n\n" + json.dumps(packet)
        mcp = ["--mcp-config", str(mcp_config_path)] if mcp_config_path else []
        return [
            self._exe,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(ANSWER_SCHEMA, separators=(",", ":")),
            "--model",
            self._cfg.model,
            "--permission-mode",
            "dontAsk",
            "--tools",
            "",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            *mcp,
            "--no-chrome",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--allowedTools",
            ",".join(ALLOWED_TOOLS),
            "--disallowedTools",
            ",".join(DISALLOWED_TOOLS),
        ]

    def advise(
        self, packet: dict, timeout_s: int, today: date
    ) -> dict[str, AdviceAnswer] | None:
        """Ask Claude to order each league's candidates; None means use the rules.

        Never raises: every failure is logged as ``claude_fallback``.
        """
        try:
            return self._advise(packet, timeout_s, today)
        except _Fallback as fb:
            self._log("claude_fallback", {"reason": fb.reason, "detail": fb.detail})
        except Exception as e:  # noqa: BLE001 - any failure means "use the rules"
            self._log(
                "claude_fallback", {"reason": "exit", "detail": repr(e)[:_DETAIL_MAX]}
            )
        return None

    def _advise(
        self, packet: dict, timeout_s: int, today: date
    ) -> dict[str, AdviceAnswer]:
        leagues = {lp["league_id"]: lp for lp in packet.get("leagues", [])}
        if not leagues:
            return {}
        started = time.monotonic()
        entries = self._call(packet, timeout_s, today)

        answers: dict[str, AdviceAnswer] = {}
        for e in entries:
            part = leagues.get(e["league_id"])
            if part is None or e["league_id"] in answers:
                continue
            allowed = {c["id"] for c in part["candidates"]}
            answers[e["league_id"]] = AdviceAnswer(
                league_id=e["league_id"],
                start_priority=_keep(e["start_priority"], allowed),
                bench=_keep(e["bench"], allowed),
                reason=e["reason"],
            )
        self._log(
            "claude_ok",
            {
                "leagues": list(answers),
                "duration_s": round(time.monotonic() - started, 1),
            },
        )
        return answers

    def _call(self, packet: dict, timeout_s: int, today: date) -> list[dict]:
        used = self._store.count(COUNTER, today)
        if used >= self._cfg.daily_cap:
            raise _Fallback("cap", f"{used}/{self._cfg.daily_cap} calls today")

        cwd = self._cwd if self._cwd is not None else paths.data_dir()
        cwd.mkdir(parents=True, exist_ok=True)
        mcp_path: Path | None = None
        mcp = self.mcp_config()
        if mcp is not None:
            mcp_path = cwd / MCP_CONFIG_FILE
            mcp_path.write_text(json.dumps(mcp, indent=2))
        try:
            proc = subprocess.Popen(
                self.command(packet, mcp_path),
                cwd=cwd,
                env=child_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as e:
            raise _Fallback("exit", f"could not start {self._exe}: {e}") from e
        self._running = proc
        try:
            self._store.bump(COUNTER, today)
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _stop_group(proc)
            raise _Fallback("timeout", f"no answer in {timeout_s}s") from None
        except BaseException:
            _stop_group(proc)
            raise
        finally:
            self._running = None

        text = f"{stdout}\n{stderr}"
        if proc.returncode != 0:
            if _LIMIT_RE.search(text):
                raise _Fallback("usage_limit", _tail(text))
            raise _Fallback("exit", f"exit {proc.returncode}: {_tail(text)}")
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            raise _Fallback("unparsable", _tail(stdout)) from None
        if not isinstance(out, dict):
            raise _Fallback("unparsable", _tail(stdout))
        if out.get("is_error"):
            detail = str(out.get("result") or out.get("subtype") or "is_error")
            if _LIMIT_RE.search(detail):
                raise _Fallback("usage_limit", detail)
            raise _Fallback("exit", f"is_error: {detail}")
        return _parse_answers(_structured(out))

    def _log(self, kind: str, payload: dict) -> None:
        """Best effort: a broken store must not turn a fallback into a crash."""
        with contextlib.suppress(Exception):
            self._store.log(kind, payload, datetime.now().astimezone())


def _tail(text: str) -> str:
    return text.strip()[-_DETAIL_MAX:]


def _signal_group(proc: subprocess.Popen, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _stop_group(proc: subprocess.Popen, *, drain: bool = True) -> None:
    """SIGTERM the group (lets h2h-advisor close its Chrome), then SIGKILL.

    Bounded: a descendant that left the group can hold the pipes open, so each
    wait has a timeout and the pipes are finally closed rather than drained.
    ``drain=False`` only waits for the process and leaves the pipes alone, for a
    caller (signal handler, other thread) that does not own the ``communicate``.
    """
    _signal_group(proc, signal.SIGTERM)
    reaped = _reap(proc, drain)
    _signal_group(proc, signal.SIGKILL)  # stragglers still in the group
    if reaped or _reap(proc, drain) or not drain:
        return
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_GRACE_S)


def _reap(proc: subprocess.Popen, drain: bool = True) -> bool:
    """Drain and wait up to the grace period; False if pipes or process linger."""
    try:
        if drain:
            proc.communicate(timeout=_GRACE_S)
        else:
            proc.wait(timeout=_GRACE_S)
    except subprocess.TimeoutExpired:
        return False
    return True
