import json
import os
from datetime import time
from pathlib import Path

import pytest

from lineups_agent import paths
from lineups_agent.config import ClaudeConfig, load_config, set_adds_mode, set_mode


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
    assert c.mode == "live" and c.claude.model == "claude-opus-5-5" and c.skip_leagues == {"51006"}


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
        paths.profile_dir("roto") == tmp_path / ".local/share/fantasy-lineups-agent/profiles/roto"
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


def test_adds_section_defaults_to_off(tmp_path):
    a = load_config(tmp_path / "none.toml").adds
    assert (a.mode, a.adds_per_league_day, a.adds_per_night) == ("off", 2, None)
    assert (a.subreddits, a.scrapecreators_key_file) == (["fantasybball"], None)
    assert (a.social_daily_calls, a.claude_daily_cap, a.page_reserve) == (50, 10, 120)
    assert (a.page_reserve_margin, a.reread_minutes) == (40, 90)
    assert (a.bbm_league_id, a.bbm_daily_pages) == (None, 40)  # BBM not read unless set
    assert a.absence_games == 4
    p = tmp_path / "c.toml"
    p.write_text('mode = "live"\n')
    assert load_config(p).adds.mode == "off"  # the lineup mode does not carry over


def test_adds_section_overrides(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[adds]\nmode = "shadow"\nadds_per_league_day = 1\nadds_per_night = 3\n'
        'x_accounts = ["someinsider"]\nsubreddits = ["fantasybball"]\n'
        'scrapecreators_key_file = "/k/.env"\nsocial_daily_calls = 10\nabsence_games = 6\n'
    )
    a = load_config(p).adds
    assert (a.mode, a.adds_per_league_day, a.adds_per_night) == ("shadow", 1, 3)
    assert (a.x_accounts, a.subreddits) == (["someinsider"], ["fantasybball"])
    assert (a.scrapecreators_key_file, a.social_daily_calls) == ("/k/.env", 10)
    assert a.absence_games == 6
    p.write_text('[adds]\nmode = "live"\n')
    assert load_config(p).adds.mode == "live"


def test_adds_section_rejects_unknown_keys(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[adds]\nadds_mode = "live"\n')
    with pytest.raises(ValueError, match=r"unknown keys in \[adds\]"):
        load_config(p)


@pytest.mark.parametrize("bad", ['"on"', '"LIVE"', '""', "true"])
def test_adds_section_rejects_bad_modes(tmp_path, bad):
    p = tmp_path / "c.toml"
    p.write_text(f"[adds]\nmode = {bad}\n")
    with pytest.raises(ValueError, match=r"\[adds\] mode"):
        load_config(p)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('adds_per_league_day = "2"', "adds_per_league_day must be a whole number"),
        ("adds_per_league_day = -1", "adds_per_league_day must be a whole number"),
        ("adds_per_league_day = true", "adds_per_league_day must be a whole number"),
        ("adds_per_league_day = 1.5", "adds_per_league_day must be a whole number"),
        ("adds_per_night = -1", "adds_per_night must be a whole number"),
        ('adds_per_night = "3"', "adds_per_night must be a whole number"),
        ("adds_per_night = false", "adds_per_night must be a whole number"),
        ("social_daily_calls = -5", "social_daily_calls must be a whole number"),
        ("social_daily_calls = true", "social_daily_calls must be a whole number"),
        ("claude_daily_cap = -1", "claude_daily_cap must be a whole number"),
        ('claude_daily_cap = "5"', "claude_daily_cap must be a whole number"),
        ("page_reserve = -1", "page_reserve must be a whole number"),
        ('page_reserve = "120"', "page_reserve must be a whole number"),
        ("page_reserve_margin = -1", "page_reserve_margin must be a whole number"),
        ("reread_minutes = 1.5", "reread_minutes must be a whole number"),
        ("absence_games = -1", "absence_games must be a whole number"),
        ('absence_games = "4"', "absence_games must be a whole number"),
        ("scrapecreators_key_file = 3", "scrapecreators_key_file must be a path or left out"),
        ('scrapecreators_key_file = ""', "scrapecreators_key_file must be a path or left out"),
        ('scrapecreators_key_file = "  "', "scrapecreators_key_file must be a path or left out"),
        ('scrapecreators_key_file = ["/k"]', "scrapecreators_key_file must be a path or left out"),
        ('x_accounts = "@insider"', "x_accounts must be a list of strings"),
        ("x_accounts = [1, 2]", "x_accounts must be a list of strings"),
        ('subreddits = "fantasybball"', "subreddits must be a list of strings"),
        ('subreddits = ["ok", 3]', "subreddits must be a list of strings"),
        ("bbm_daily_pages = -1", "bbm_daily_pages must be a whole number"),
        ('bbm_daily_pages = "40"', "bbm_daily_pages must be a whole number"),
        ("bbm_league_id = 703", "bbm_league_id must be BBM's league number"),
        ('bbm_league_id = ""', "bbm_league_id must be BBM's league number"),
        ('bbm_league_id = "70a"', "bbm_league_id must be BBM's league number"),
        ('bbm_league_id = "\u0667\u0660\u0663"', "bbm_league_id must be BBM's league number"),
    ],
)
def test_adds_section_refuses_bad_caps_and_lists(tmp_path, line, message):
    p = tmp_path / "c.toml"
    p.write_text(f"[adds]\n{line}\n")
    with pytest.raises(ValueError, match=rf"\[adds\] {message}"):
        load_config(p)


def test_the_bbm_league_and_page_cap_are_the_owners_to_set(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[adds]\nbbm_league_id = "703"\nbbm_daily_pages = 12\n')
    a = load_config(p).adds
    assert (a.bbm_league_id, a.bbm_daily_pages) == ("703", 12)


def test_adds_caps_may_be_zero(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[adds]\nadds_per_league_day = 0\nadds_per_night = 0\nsocial_daily_calls = 0\n")
    a = load_config(p).adds
    assert (a.adds_per_league_day, a.adds_per_night, a.social_daily_calls) == (0, 0, 0)


def test_x_and_bluesky_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    a = load_config(tmp_path / "none.toml").adds
    assert a.x_source == "api"
    assert a.x_accounts == ["redrock_bball", "MS_NBAFantasy", "DanBesbris"]
    assert a.x_filtered_accounts == ["ShamsCharania", "UnderdogNBA"]
    assert {"out", "questionable", "returning", "starting", "will play"} <= set(a.x_filter_keywords)
    # #87: the words a news post uses of a player hurt before the report lists him.
    hurt = {"contusion", "sprain", "strain", "soreness", "tightness", "X-rays", "MRI", "exited"}
    hurt |= {"left the game", "won't return", "ruled out", "day-to-day", "sidelined"}
    assert hurt | {"minutes restriction"} <= set(a.x_filter_keywords)
    assert a.x_bearer_token_file == str(paths.data_dir() / "x-token.txt")
    assert (a.x_monthly_budget_usd, a.x_post_price_usd, a.x_user_price_usd) == (20, 0.005, 0.01)
    assert a.bluesky_accounts == []


def test_x_and_bluesky_overrides(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[adds]\nx_accounts = ["a"]\nx_filtered_accounts = ["b"]\nx_filter_keywords = ["out"]\n'
        'x_bearer_token_file = "/t.txt"\nx_monthly_budget_usd = 5\nx_post_price_usd = 0.01\n'
        'x_user_price_usd = 0\nbluesky_accounts = ["someone.bsky.social"]\n'
    )
    a = load_config(p).adds
    assert (a.x_accounts, a.x_filtered_accounts, a.x_filter_keywords) == (["a"], ["b"], ["out"])
    assert (a.x_bearer_token_file, a.x_monthly_budget_usd) == ("/t.txt", 5)
    assert (a.x_post_price_usd, a.x_user_price_usd) == (0.01, 0)
    assert a.bluesky_accounts == ["someone.bsky.social"]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('x_source = "chrome"', "x_source must be 'api'"),
        ('x_source = "API"', "x_source must be 'api'"),
        ('x_filtered_accounts = "UnderdogNBA"', "x_filtered_accounts must be a list of strings"),
        ("x_filter_keywords = [1]", "x_filter_keywords must be a list of strings"),
        ('bluesky_accounts = "a.bsky.social"', "bluesky_accounts must be a list of strings"),
        ("x_bearer_token_file = 1", "x_bearer_token_file must be a path"),
        ("x_monthly_budget_usd = -1", "x_monthly_budget_usd must be a number >= 0"),
        ('x_monthly_budget_usd = "20"', "x_monthly_budget_usd must be a number >= 0"),
        ("x_post_price_usd = true", "x_post_price_usd must be a number >= 0"),
        ("x_user_price_usd = -0.01", "x_user_price_usd must be a number >= 0"),
    ],
)
def test_x_and_bluesky_settings_refuse_bad_values(tmp_path, line, message):
    p = tmp_path / "c.toml"
    p.write_text(f"[adds]\n{line}\n")
    with pytest.raises(ValueError, match=rf"\[adds\] {message}"):
        load_config(p)


def test_an_x_account_is_read_one_way_only(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[adds]\nx_accounts = ["UnderdogNBA"]\nx_filtered_accounts = ["underdognba"]\n')
    with pytest.raises(ValueError, match=r"share \['underdognba'\]"):
        load_config(p)


def test_set_adds_mode_adds_the_table_to_a_new_or_existing_file(tmp_path):
    p = tmp_path / "sub" / "c.toml"
    set_adds_mode("shadow", p)
    assert p.read_text() == '\n[adds]\nmode = "shadow"\n'
    assert load_config(p).adds.mode == "shadow"
    q = tmp_path / "q.toml"
    q.write_text('mode = "live"')  # no final newline
    set_adds_mode("shadow", q)
    c = load_config(q)
    assert (c.mode, c.adds.mode) == ("live", "shadow")


def test_set_adds_mode_rewrites_only_the_adds_mode_line(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        'mode = "live"\n\n[adds]  # overnight adds\nadds_per_league_day = 1\nmode = "shadow"\n'
        '\n[claude]\nmodel = "m"\n'
    )
    set_adds_mode("off", p)
    c = load_config(p)
    assert (c.mode, c.adds.mode, c.adds.adds_per_league_day, c.claude.model) == (
        "live",
        "off",
        1,
        "m",
    )
    assert p.read_text().count("mode =") == 2


def test_set_adds_mode_adds_the_line_under_a_table_without_one(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[adds]\nsubreddits = []\n[roto]\ntop_n = 90\n")
    set_adds_mode("shadow", p)
    c = load_config(p)
    assert (c.adds.mode, c.adds.subreddits, c.roto.top_n) == ("shadow", [], 90)


@pytest.mark.parametrize("mode", ["on", "LIVE", ""])
def test_set_adds_mode_refuses_unknown_modes(tmp_path, mode):
    p = tmp_path / "c.toml"
    p.write_text('[adds]\nmode = "off"\n')
    with pytest.raises(ValueError, match="adds mode must be 'off', 'shadow' or 'live'"):
        set_adds_mode(mode, p)
    assert p.read_text() == '[adds]\nmode = "off"\n'


def test_set_adds_mode_sets_live_in_one_line(tmp_path):
    p = tmp_path / "c.toml"
    text = '[adds]\n# the owner\'s comment\nmode = "shadow"\nadds_per_league_day = 1\n'
    p.write_text(text)
    set_adds_mode("live", p)
    assert p.read_text() == text.replace('mode = "shadow"', 'mode = "live"')
    assert load_config(p).adds.mode == "live" and load_config(p).adds.adds_per_league_day == 1


def test_set_adds_mode_writes_nothing_it_cannot_check(tmp_path):
    p = tmp_path / "c.toml"
    # An array line that starts with "[" ends the table early: the result would not load.
    text = '[adds]\nx_accounts = [\n["a"],\n]\nmode = "off"\n'
    p.write_text(text)
    with pytest.raises(ValueError):
        set_adds_mode("shadow", p)
    assert p.read_text() == text


def test_set_adds_mode_writes_nothing_whose_mode_reads_back_wrong(tmp_path):
    p = tmp_path / "c.toml"
    # A "mode =" line inside a multi-line string: rewriting it loads, but sets no mode.
    text = '[adds]\nx_source = """\nmode = "x"\n"""\n'
    p.write_text(text)
    with pytest.raises(ValueError, match=r"could not set \[adds\] mode"):
        set_adds_mode("shadow", p)
    assert p.read_text() == text
