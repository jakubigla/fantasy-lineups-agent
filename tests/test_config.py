import json
import os
from datetime import time
from pathlib import Path

import pytest

from lineups_agent import paths
from lineups_agent.config import ClaudeConfig, load_config, set_mode


def test_missing_file_gives_defaults(tmp_path):
    c = load_config(tmp_path / "none.toml")
    assert c.mode == "shadow"
    assert c.fantasy_day_tz == "America/Los_Angeles"
    assert c.claude.model == "claude-sonnet-5-5" and c.claude.daily_cap == 20
    assert (c.claude.day_timeout_s, c.claude.pregame_timeout_s) == (180, 90)
    assert os.path.isabs(c.claude.executable) and c.claude.executable.endswith("claude")
    assert os.path.isabs(c.claude.uv) and c.claude.uv.endswith("uv")
    assert c.schedule.day_passes == [time(12, 0), time(20, 0)]
    assert c.schedule.presets_days == 2 and c.schedule.pregame_offsets_min == [
        60,
        25,
        5,
    ]
    assert (c.roto.top_n, c.roto.preseason_weeks, c.roto.pace_tolerance) == (
        100,
        3,
        0.03,
    )
    assert c.limits.writes_per_league_day == 12 and c.limits.yahoo_daily_pages == 400
    assert (c.limits.delay_min_s, c.limits.delay_max_s) == (4, 9)
    assert c.skip_leagues == set()


def test_overrides_and_skip(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        'mode = "live"\n[claude]\nmodel = "claude-opus-5-5"\n[league."51006"]\nskip = true\n'
    )
    c = load_config(p)
    assert (
        c.mode == "live"
        and c.claude.model == "claude-opus-5-5"
        and c.skip_leagues == {"51006"}
    )


def test_day_passes_parsed_from_strings(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[schedule]\nday_passes = ["06:30", "23:00"]\n')
    assert load_config(p).schedule.day_passes == [time(6, 30), time(23, 0)]


def test_bad_mode_rejected(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('mode = "yolo"\n')
    with pytest.raises(ValueError, match="mode"):
        load_config(p)


def test_set_mode_roundtrip(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[claude]\nmodel = "x"\n')
    set_mode("live", p)
    assert load_config(p).mode == "live" and load_config(p).claude.model == "x"


def test_set_mode_replaces_existing_line(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('mode = "shadow"\n[claude]\nmodel = "x"\n')
    set_mode("live", p)
    assert p.read_text() == 'mode = "live"\n[claude]\nmodel = "x"\n'
    assert load_config(p).mode == "live"


def test_paths_follow_home_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    assert (
        paths.profile_dir("roto")
        == tmp_path / ".local/share/fantasy-lineups-agent/profiles/roto"
    )


def test_claude_paths_fall_back_when_not_on_path(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    c = ClaudeConfig()
    assert c.executable == str(tmp_path / ".local/bin/claude")
    assert c.uv == "/opt/homebrew/bin/uv"
    assert c.h2h_advisor_dir is None  # no plugin registry


def test_h2h_advisor_dir_read_from_plugin_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    registry = tmp_path / ".claude/plugins/installed_plugins.json"
    registry.parent.mkdir(parents=True)
    install = "/x/h2h-advisor/0.1.0"
    registry.write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {"h2h-advisor@h2h-advisor": [{"installPath": install}]},
            }
        )
    )
    assert ClaudeConfig().h2h_advisor_dir == install
    registry.write_text("{not json")
    assert ClaudeConfig().h2h_advisor_dir is None


def test_claude_paths_overridable(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[claude]\nexecutable = "/bin/claude"\nh2h_advisor_dir = "/h"\n')
    c = load_config(p).claude
    assert (c.executable, c.h2h_advisor_dir) == ("/bin/claude", "/h")
    assert Path(c.uv).name == "uv"
