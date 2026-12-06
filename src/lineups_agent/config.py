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
# How X is read. "chrome" (a guarded-Chrome reader) is reserved until its story exists.
XSourceName = Literal["api"]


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
    # X through the official X API (signals/x_api.py), capped by x_monthly_budget_usd; the
    # same limit is set in X's console. Analysts' timelines are read whole (x_accounts); news
    # accounts only through recent search for posts holding one of x_filter_keywords, in as
    # many searches as X's 512-character query limit needs, each one a read billed as any.
    x_source: str = "api"
    x_accounts: list[str] = field(
        default_factory=lambda: ["redrock_bball", "MS_NBAFantasy", "DanBesbris"]
    )
    x_filtered_accounts: list[str] = field(default_factory=lambda: ["ShamsCharania", "UnderdogNBA"])
    x_filter_keywords: list[str] = field(
        default_factory=lambda: [
            *("out", "questionable", "doubtful", "probable", "injury", "injured"),
            *("return", "returns", "returning", "start", "starts", "starting"),
            *("available", "will play"),
            # What a news post says of a player hurt before the report lists him (#87).
            *("contusion", "sprain", "strain", "soreness", "tightness", "X-rays", "MRI"),
            *("exited", "left the game", "won't return", "ruled out", "day-to-day"),
            *("sidelined", "minutes restriction"),
        ]
    )
    # A local file holding the X app's Bearer token, never committed or logged.
    x_bearer_token_file: str = field(default_factory=lambda: str(paths.data_dir() / "x-token.txt"))
    x_monthly_budget_usd: float = 20.0
    # X's published pay-per-use prices: per post returned, per user looked up.
    x_post_price_usd: float = 0.005
    x_user_price_usd: float = 0.010
    # Bluesky handles, read from the public AppView with no key (signals/bluesky.py).
    bluesky_accounts: list[str] = field(default_factory=list)
    # Reddit through ScrapeCreators (signals/social.py).
    subreddits: list[str] = field(default_factory=lambda: ["fantasybball"])
    # Path of a local file holding the ScrapeCreators key; unset means no social signal.
    scrapecreators_key_file: str | None = None
    social_daily_calls: int = 50
    # The add decision's own daily cap of Claude calls, apart from [claude] daily_cap.
    claude_daily_cap: int = 10
    # Yahoo pages a day ([limits] yahoo_daily_pages) a watch pass never reads into: the last
    # ones are the lineup checks'. The floor: the reserve grows to the pages the lineups used
    # on the second busiest of the last 7 days that had any (with one such day, that day),
    # plus page_reserve_margin.
    page_reserve: int = 120
    page_reserve_margin: int = 40
    # A league's free-agent list is read again only after a new or changed event, a new
    # trending player, or once this old; its team page at twice this age. 0: every pass.
    reread_minutes: int = 90
    # Basketball Monster's projections (#75), read on the bbm profile (`lineups login bbm`).
    # Set, it turns the read on and is the BBM league the pages are read under, as BBM's
    # league switch numbers it (BBM shows the account's last league, which h2h-advisor also
    # switches). The add decision uses only BBM's projected stats, minutes, status and tags,
    # the same in every league, never this league's values or ranks. Unset: BBM is not read.
    bbm_league_id: str | None = None
    # Basketball Monster pages a day, the bbm profile's own cap (Yahoo's is [limits]).
    bbm_daily_pages: int = 40
    # An absence that may last (a may_miss, or a starter_out the injury report still lists
    # out) is judged over his team's next this many games, fewer when the report names his
    # return (#148).
    absence_games: int = 4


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
        "claude_daily_cap": adds.claude_daily_cap,
        "page_reserve": adds.page_reserve,
        "page_reserve_margin": adds.page_reserve_margin,
        "reread_minutes": adds.reread_minutes,
        "bbm_daily_pages": adds.bbm_daily_pages,
        "absence_games": adds.absence_games,
    }
    if adds.adds_per_night is not None:
        caps["adds_per_night"] = adds.adds_per_night
    for name, value in caps.items():
        if not _is_count(value):
            raise ValueError(f"[adds] {name} must be a whole number >= 0, got {value!r}")
    lists = ("x_accounts", "x_filtered_accounts", "x_filter_keywords", "bluesky_accounts")
    for name in (*lists, "subreddits"):
        value = getattr(adds, name)
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ValueError(f"[adds] {name} must be a list of strings, got {value!r}")
    both = {h.lower() for h in adds.x_accounts} & {h.lower() for h in adds.x_filtered_accounts}
    if both:
        raise ValueError(f"[adds] x_accounts and x_filtered_accounts share {sorted(both)}")
    if adds.x_source not in get_args(XSourceName):
        raise ValueError(
            f"[adds] x_source must be 'api' ('chrome' is not built), got {adds.x_source!r}"
        )
    key_file = adds.scrapecreators_key_file
    if key_file is not None and not (isinstance(key_file, str) and key_file.strip()):
        raise ValueError(
            f"[adds] scrapecreators_key_file must be a path or left out, got {key_file!r}"
        )
    league = adds.bbm_league_id
    if league is not None and not (
        isinstance(league, str) and league.isascii() and league.isdigit()
    ):
        raise ValueError(
            f"[adds] bbm_league_id must be BBM's league number as a string, got {league!r}"
        )
    if not isinstance(adds.x_bearer_token_file, str):
        raise ValueError(
            f"[adds] x_bearer_token_file must be a path, got {adds.x_bearer_token_file!r}"
        )
    for name in ("x_monthly_budget_usd", "x_post_price_usd", "x_user_price_usd"):
        value = getattr(adds, name)
        if not (isinstance(value, int | float) and not isinstance(value, bool) and value >= 0):
            raise ValueError(f"[adds] {name} must be a number >= 0, got {value!r}")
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
_TABLE = re.compile(r"^\s*\[", re.MULTILINE)
_ADDS_TABLE = re.compile(r"^\s*\[\s*adds\s*\]\s*(?:#.*)?$", re.MULTILINE)
# What ``lineups adds-mode`` and the plugin may set: every adds mode, on the owner's word.
SETTABLE_ADDS_MODES = get_args(AddsMode)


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


def set_adds_mode(mode: str, path: Path | None = None) -> None:
    """Set ``[adds] mode``: rewrite its line, add it under ``[adds]``, or add the table.

    Only ``SETTABLE_ADDS_MODES``. The new text must load with that mode, or nothing is
    written."""
    if mode not in SETTABLE_ADDS_MODES:
        raise ValueError(f"adds mode must be 'off', 'shadow' or 'live', got {mode!r}")
    path = path or paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.exists() else ""
    line = f'mode = "{mode}"'
    table = _ADDS_TABLE.search(text)
    if table is None:
        text = text + ("\n" if text and not text.endswith("\n") else "") + f"\n[adds]\n{line}\n"
    else:
        start = table.end()
        following = _TABLE.search(text, start + 1)
        end = following.start() if following else len(text)
        body = text[start:end]
        if _MODE_LINE.search(body):
            body = _MODE_LINE.sub(line, body, count=1)
        else:
            body = "\n" + line + body
        text = text[:start] + body + text[end:]
    checked = tomllib.loads(text).get("adds", {}).get("mode")
    if checked != mode:
        raise ValueError(f"could not set [adds] mode in {path}")
    path.write_text(text)
