"""Config dataclasses and TOML loading."""

import json
import re
import shutil
import tomllib
from dataclasses import dataclass, field, fields
from datetime import time
from pathlib import Path
from typing import Any, Literal, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lineups_agent import paths

Mode = Literal["shadow", "live"]
AddsMode = Literal["off", "shadow", "live"]


H2H_ADVISOR_PLUGIN = "h2h-advisor@h2h-advisor"


def default_claude_executable() -> str:
    """Absolute path: launchd's PATH lacks ~/.local/bin."""
    return shutil.which("claude") or str(paths.home() / ".local/bin/claude")


def default_uv() -> str:
    return shutil.which("uv") or "/opt/homebrew/bin/uv"


def default_h2h_advisor_dir() -> str | None:
    """The installed h2h-advisor plugin's directory, from Claude's plugin registry."""
    registry = paths.home() / ".claude/plugins/installed_plugins.json"
    try:
        entries = json.loads(registry.read_text())["plugins"][H2H_ADVISOR_PLUGIN]
        return str(entries[0]["installPath"])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


@dataclass(frozen=True)
class ClaudeConfig:
    model: str = "claude-sonnet-5-5"
    daily_cap: int = 20
    day_timeout_s: int = 180
    pregame_timeout_s: int = 90
    executable: str = field(default_factory=default_claude_executable)
    uv: str = field(default_factory=default_uv)
    h2h_advisor_dir: str | None = field(default_factory=default_h2h_advisor_dir)


@dataclass(frozen=True)
class ScheduleConfig:
    day_passes: list[time] = field(default_factory=lambda: [time(12, 0), time(20, 0)])
    presets_days: int = 2
    pregame_offsets_min: list[int] = field(default_factory=lambda: [60, 25, 5])


@dataclass(frozen=True)
class RotoConfig:
    top_n: int = 100
    preseason_weeks: int = 3
    pace_tolerance: float = 0.03
    # Rank floor: max(top_n, ceil(floor_factor * teams * active slots)). Players
    # ranked below it never move into an active slot (a start note overrides).
    floor_factor: float = 0.75
    # A slot type this far behind games-played pace is reported when the floor
    # sits a player who could have filled it.
    behind_tolerance: float = 0.05


@dataclass(frozen=True)
class Limits:
    writes_per_league_day: int = 12
    yahoo_daily_pages: int = 400
    delay_min_s: float = 4
    delay_max_s: float = 9


@dataclass(frozen=True)
class AddsConfig:
    """Overnight roto free-agent adds (ADR 0002). Its own mode, off unless the owner says."""

    mode: AddsMode = "off"
    adds_per_league_day: int = 2
    # No cap across leagues unless set.
    adds_per_night: int | None = None
    # Social signals: X handles and subreddit names, read through ScrapeCreators.
    x_accounts: list[str] = field(default_factory=list)
    subreddits: list[str] = field(default_factory=list)
    # Path of a local file holding the ScrapeCreators key; unset means no social signal.
    scrapecreators_key_file: str | None = None
    social_daily_calls: int = 50


@dataclass(frozen=True)
class Config:
    mode: Mode = "shadow"
    fantasy_day_tz: str = "America/Los_Angeles"
    # The user's zone: day-pass times, "tonight", the summary and event times.
    local_tz: str = "Europe/Warsaw"
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    roto: RotoConfig = field(default_factory=RotoConfig)
    limits: Limits = field(default_factory=Limits)
    adds: AddsConfig = field(default_factory=AddsConfig)
    skip_leagues: set[str] = field(default_factory=set)


def _parse_time(value: str) -> time:
    try:
        return time.fromisoformat(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"invalid time {value!r}, expected HH:MM") from e


def _section(cls: type, raw: dict[str, Any], name: str) -> Any:
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"unknown keys in [{name}]: {sorted(unknown)}")
    return cls(**raw)


def _is_count(value: Any) -> bool:
    """A non-negative int; TOML's true/false are bools, which Python counts as ints."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_adds(adds: AddsConfig) -> AddsConfig:
    """Refuse values #18-#20 would misread: the caps are safety limits."""
    if adds.mode not in get_args(AddsMode):
        raise ValueError(f"[adds] mode must be 'off', 'shadow' or 'live', got {adds.mode!r}")
    caps = {
        "adds_per_league_day": adds.adds_per_league_day,
        "social_daily_calls": adds.social_daily_calls,
    }
    if adds.adds_per_night is not None:
        caps["adds_per_night"] = adds.adds_per_night
    for name, value in caps.items():
        if not _is_count(value):
            raise ValueError(f"[adds] {name} must be a whole number >= 0, got {value!r}")
    for name in ("x_accounts", "subreddits"):
        value = getattr(adds, name)
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ValueError(f"[adds] {name} must be a list of strings, got {value!r}")
    return adds


def load_config(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    if not path.exists():
        return Config()
    raw = tomllib.loads(path.read_text())

    mode = raw.get("mode", "shadow")
    if mode not in get_args(Mode):
        raise ValueError(f"mode must be 'shadow' or 'live', got {mode!r}")

    schedule_raw = dict(raw.get("schedule", {}))
    if "day_passes" in schedule_raw:
        schedule_raw["day_passes"] = [_parse_time(t) for t in schedule_raw["day_passes"]]

    local_tz = raw.get("local_tz", "Europe/Warsaw")
    try:
        ZoneInfo(local_tz)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as e:
        raise ValueError(f"unknown local_tz {local_tz!r}") from e

    adds = _check_adds(_section(AddsConfig, raw.get("adds", {}), "adds"))

    skip = {str(league_id) for league_id, opts in raw.get("league", {}).items() if opts.get("skip")}
    return Config(
        mode=mode,
        fantasy_day_tz=raw.get("fantasy_day_tz", "America/Los_Angeles"),
        local_tz=local_tz,
        claude=_section(ClaudeConfig, raw.get("claude", {}), "claude"),
        schedule=_section(ScheduleConfig, schedule_raw, "schedule"),
        roto=_section(RotoConfig, raw.get("roto", {}), "roto"),
        limits=_section(Limits, raw.get("limits", {}), "limits"),
        adds=adds,
        skip_leagues=skip,
    )


_MODE_LINE = re.compile(r"^mode\s*=.*$", re.MULTILINE)


def set_mode(mode: Mode, path: Path | None = None) -> None:
    """Rewrite only the top-level mode line, or add it before the first table."""
    if mode not in get_args(Mode):
        raise ValueError(f"mode must be 'shadow' or 'live', got {mode!r}")
    path = path or paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.exists() else ""
    line = f'mode = "{mode}"'
    first_table = re.search(r"^\[", text, re.MULTILINE)
    head = text[: first_table.start()] if first_table else text
    if _MODE_LINE.search(head):
        head = _MODE_LINE.sub(line, head, count=1)
        text = head + (text[first_table.start() :] if first_table else "")
    else:
        # Must precede any table so it stays a top-level key.
        text = line + "\n" + text
    path.write_text(text)
