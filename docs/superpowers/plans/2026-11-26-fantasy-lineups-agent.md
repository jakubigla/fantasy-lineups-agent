# Fantasy Lineups Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A daemon on the user's Mac that sets Yahoo Fantasy NBA lineups every day across an H2H account and a roto account, swaps out late scratches before tip-off, and asks Claude (headless, on the user's subscription) only at genuine choice points.

**Architecture:** One Python package, `lineups_agent`, with a pure core and thin I/O around it. Pure core: parsers, eligibility, matching, H2H and roto planners, the manual-change rule, the validator, the request guard and the scheduler. I/O: the Playwright session over a dedicated Chrome profile per account, the `claude -p` adviser, the SQLite state store, notifications, and the daemon loop. A local Claude Code plugin (an MCP server and a skill) is the chat interface for notes and status.

**Tech Stack:** Python 3.12, uv, Playwright (sync API) driving the installed Google Chrome, selectolax, `mcp` (FastMCP), SQLite (stdlib), pytest, ruff. macOS `launchd`, `caffeinate`, `pmset`, `osascript`.

**Spec:** `docs/superpowers/specs/2026-11-26-fantasy-lineups-agent-design.md`. Read it before any task.

**Reference project (read only, never modify):** `~/Project-Repositories/Personal/h2h-advisor`. It covers the same Yahoo pages, with a guard, a session, a login flow and parsers. Its `docs/discovery.md` documents the Yahoo markup. Tasks below say which files to adapt from it.

## Global Constraints

- The only state-changing request the agent may ever send: `POST https://basketball.fantasysports.yahoo.com/nba/{league}/{team}/editroster`, for the user's own `(league, team)` pairs. Every other non-GET/HEAD request is aborted. Add, drop, trade, waiver and claim pages are denied even for GET.
- Never move a player into or out of `IL` / `IL+`. Never move a locked player (one with no editable `<select>`).
- New installs start in `mode = "shadow"`: plan and log only, never submit. Going live takes one command: `lineups mode live`.
- Paths: data `~/.local/share/fantasy-lineups-agent/`, config `~/.config/fantasy-lineups-agent/config.toml`, Chrome profiles `<data>/profiles/{h2h,roto}`. Everything hangs off `paths.home()`, which honours `LINEUPS_AGENT_HOME` so tests can redirect it.
- Accounts are `"h2h"` and `"roto"`. Local time zone is `Europe/Warsaw` (read from the system; never hard-code it in logic). The Yahoo fantasy date comes from `config.fantasy_day_tz`, default `"America/Los_Angeles"`; Task 4 verifies it.
- Defaults the spec pins:
  - day passes at `12:00` and `20:00`, plus one on every wake or daemon start;
  - pre-set `2` days ahead, rules-only;
  - pre-game checks at `60`, `25` and `5` minutes before tip;
  - Claude timeouts `180` s for a day pass and `90` s for a pre-game check;
  - Claude daily cap `20` calls; model `claude-sonnet-5-5`;
  - roto `top_n = 100`, preseason rank for the first `3` weeks;
  - pacing: random `4`–`9` s delay between Yahoo pages.
- Defaults I chose (the spec leaves them to the builder): pace tolerance `0.03`, `12` lineup writes per league per fantasy date, `400` Yahoo pages per account per day, and the same alert at most once every `6` hours.
- Run only the test file you changed (`uv run pytest tests/<file>.py -v`). Never run the whole suite locally. Tests marked `browser` or `live` never run by default (`addopts = "-m 'not browser and not live'"`).
- Rules-only fallback priority is Yahoo rank (`rank_current`, then `rank_preseason`, then name). The spec allowed BBM day values from h2h-advisor's cache first; skipped because that cache has no stable schema to read. Claude still gets BBM through h2h-advisor's tools.
- The agent never calls h2h-advisor code. Only Claude uses h2h-advisor, through its MCP tools. Parsers are adapted (copied and changed) from h2h-advisor, not imported.

## Review Focus

1. **A tip after local midnight belongs to the previous Yahoo date.** On the page for 2026-11-25, `4:00 am vs SAC` is 2026-11-26 04:00 Warsaw. Getting this wrong schedules checks a day late. Pinned in Task 5 (`test_game_time_after_midnight_is_next_local_day`).
2. **A game disappears mid-day** (postponed, or the player was traded). The player now has no game and must be swapped out, not kept. Pinned in Task 6 (`test_no_game_after_postponement_cannot_play`).
3. **The session expires at night.** The agent writes nothing, raises a login alert once, and keeps scheduling. It doesn't crash or loop. Pinned in Task 13 (`test_needs_login_alerts_once_and_skips_account`).
4. **Claude answers with unknown ids, a locked player, or a bench list for a top-100 or H2H player** that has no note behind it. Those parts are ignored and the lineup still fills every slot. Pinned in Task 8 (`test_claude_bench_ignored_without_note_in_h2h`) and Task 12 (`test_answer_with_unknown_ids_is_filtered`).
5. **The same player is in two leagues.** A league-scoped note must not leak into the other league. Pinned in Task 6 (`test_league_scoped_note_does_not_leak`).

---

## File Structure

```
pyproject.toml                         package, scripts: lineups = lineups_agent.cli:main
src/lineups_agent/
  paths.py                             data/config/profile paths
  config.py                            Config dataclasses + load_config()
  models.py                            Game, RosterRow, TeamPage, FormSnapshot, LeagueInfo, Lineup, Plan, ChoicePoint, Move
  names.py                             normalize_name()
  yahoo/urls.py                        home(), settings(), team(), games_played()
  yahoo/parsers.py                     parse_league_list, parse_settings, parse_team_page, parse_games_played
  browser/guard.py                     decide() + GuardRules
  browser/guard_rules.toml
  browser/session.py                   BrowserSession, NeedsLogin, FetchFailed, PageBudgetExceeded
  browser/login.py                     login(account)
  engine/eligibility.py                can_play(), is_uncertain()
  engine/notes.py                      NotesStore, Note
  engine/matching.py                   best_assignment()
  engine/manual.py                     KeptChoices, kept_choices()
  engine/h2h.py                        plan_h2h()
  engine/roto.py                       slot_pace(), plan_roto()
  engine/validate.py                   validate(), form_fields(), diff()
  adviser/packet.py                    build_packet(), packet_hash()
  adviser/claude.py                    Adviser, AdviceAnswer
  state.py                             StateStore (sqlite)
  notify.py                            notify(), Alerts, write_summary()
  runner.py                            run_pass()
  scheduler.py                         Event, plan_events(), fantasy_date()
  power.py                             on_ac_power(), Caffeinate
  daemon.py                            Daemon.run_forever()
  cli.py                               lineups login|discover|run-once|daemon|mode|notes|status|install
  chat_server.py                       FastMCP: add_note, list_notes, remove_note, status, last_night
.claude-plugin/plugin.json, .claude-plugin/marketplace.json, .mcp.json
skills/lineups/SKILL.md
docs/discovery.md
tests/fixtures/yahoo/{h2h,roto}/...    sanitized HTML (crumb replaced with "X")
```

---

### Task 1: Scaffold, paths, config

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `.python-version` (`3.12`), `src/lineups_agent/__init__.py`, `src/lineups_agent/paths.py`, `src/lineups_agent/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `paths`: `home() -> Path`, `data_dir()`, `config_file()`, `profile_dir(account: Account)`, `state_db()`, `notes_file()`, `summaries_dir()`, `log_file()`
  - `config.load_config(path: Path | None = None) -> Config`
  - `Config` fields:
    - `mode: Literal["shadow","live"]`
    - `fantasy_day_tz: str`
    - `claude: ClaudeConfig(model, daily_cap, day_timeout_s, pregame_timeout_s)`
    - `schedule: ScheduleConfig(day_passes: list[time], presets_days: int, pregame_offsets_min: list[int])`
    - `roto: RotoConfig(top_n, preseason_weeks, pace_tolerance)`
    - `limits: Limits(writes_per_league_day, yahoo_daily_pages, delay_min_s, delay_max_s)`
    - `skip_leagues: set[str]`
  - `config.set_mode(mode, path=None) -> None` rewrites only the `mode` line, or appends it.

- [ ] **Step 1:** `git init`. Then write `pyproject.toml`: `requires-python = ">=3.12"`; deps `playwright`, `selectolax`, `mcp`; dev deps `pytest`, `ruff`; script `lineups = "lineups_agent.cli:main"`; `uv_build` backend; pytest markers `browser` and `live` with `addopts = "-m 'not browser and not live'"`. `.gitignore`: `.venv/`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`.
- [ ] **Step 2: Write the failing tests**

```python
def test_missing_file_gives_defaults(tmp_path):
    c = load_config(tmp_path / "none.toml")
    assert c.mode == "shadow"
    assert c.fantasy_day_tz == "America/Los_Angeles"
    assert c.claude.model == "claude-sonnet-5-5" and c.claude.daily_cap == 20
    assert (c.claude.day_timeout_s, c.claude.pregame_timeout_s) == (180, 90)
    assert c.schedule.day_passes == [time(12, 0), time(20, 0)]
    assert c.schedule.presets_days == 2 and c.schedule.pregame_offsets_min == [60, 25, 5]
    assert (c.roto.top_n, c.roto.preseason_weeks, c.roto.pace_tolerance) == (100, 3, 0.03)
    assert c.limits.writes_per_league_day == 12 and c.limits.yahoo_daily_pages == 400

def test_overrides_and_skip(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('mode = "live"\n[claude]\nmodel = "claude-opus-5-5"\n[league."51006"]\nskip = true\n')
    c = load_config(p)
    assert c.mode == "live" and c.claude.model == "claude-opus-5-5" and c.skip_leagues == {"51006"}

def test_bad_mode_rejected(tmp_path):
    p = tmp_path / "c.toml"; p.write_text('mode = "yolo"\n')
    with pytest.raises(ValueError, match="mode"):
        load_config(p)

def test_set_mode_roundtrip(tmp_path):
    p = tmp_path / "c.toml"; p.write_text('[claude]\nmodel = "x"\n')
    set_mode("live", p)
    assert load_config(p).mode == "live" and load_config(p).claude.model == "x"

def test_paths_follow_home_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LINEUPS_AGENT_HOME", str(tmp_path))
    assert paths.profile_dir("roto") == tmp_path / ".local/share/fantasy-lineups-agent/profiles/roto"
```

- [ ] **Step 3:** Run `uv run pytest tests/test_config.py -v`. Expected: FAIL (import error).
- [ ] **Step 4:** Implement `paths.py` and `config.py`. Times in TOML are `"HH:MM"` strings.
- [ ] **Step 5:** Run `uv run pytest tests/test_config.py -v`. Expected: PASS. Run `uv run ruff check .`. Expected: clean.
- [ ] **Step 6:** Commit: `git add -A && git commit -m "feat: scaffold package, paths and config"`.

---

### Task 2: Write guard

**Files:**
- Create: `src/lineups_agent/browser/guard.py`, `src/lineups_agent/browser/guard_rules.toml`
- Test: `tests/test_guard.py`
- Adapt from: h2h-advisor `src/h2h_advisor/browser/guard.py` (host normalisation, URL decoding loop, `RequestInfo`, `Verdict`). Drop the BBM rules entirely.

**Interfaces:**
- Produces:
  - `RequestInfo(method: str, url: str, resource_type: str, is_navigation: bool, post_data: str | None = None)`
  - `Verdict(allowed: bool, reason: str)`
  - `GuardRules.load() -> GuardRules`
  - `decide(req: RequestInfo, rules: GuardRules, own_teams: frozenset[tuple[str, str]]) -> Verdict`
  - `SLOT_VALUES = frozenset({"PG","SG","G","SF","PF","F","C","Util","BN"})`. `IL` and `IL+` are deliberately absent.

Rules, each deny-by-default:
- **Hosts:**
  - Allowed: `basketball.fantasysports.yahoo.com` and `s.yimg.com` (static assets, GET only).
  - Login hosts (`login.yahoo.com`, `api.login.yahoo.com`) are recognised for redirect detection but denied.
  - Any other host is denied.
- **Requests to the allowed hosts:**
  - **GET/HEAD:** allowed unless the decoded, lowercased path+query contains one of `/addplayer`, `/dropplayer`, `trade`, `/claim`, `/waiver`, `/editsettings`, `/message`, `/transactions`, `startactive`, `autofill`, `editroster`, `crumb=`.
  - **POST:** allowed only when all of these hold:
    - the request is a navigation;
    - the path is exactly `/nba/{L}/{T}/editroster` with `(L, T)` in `own_teams`;
    - the body is `application/x-www-form-urlencoded`;
    - every field name is in `{"date","stat1","stat2","crumb","jsubmit","ret"}` or all digits;
    - every all-digit field's value is in `SLOT_VALUES`;
    - `date` is `YYYY-MM-DD`.
  - **Any other method:** denied.

- [ ] **Step 1: Write the failing tests** (with `OWN = frozenset({("51006","9")})`):

```python
def test_get_team_page_allowed():
    assert decide(get("https://basketball.fantasysports.yahoo.com/nba/51006/9?date=2026-11-26"), R, OWN).allowed

@pytest.mark.parametrize("path", ["/nba/51006/9/dropplayer", "/nba/51006/players?addplayer=1",
    "/nba/51006/proposetrade", "/nba/51006/9/editroster", "/nba/51006/startactiveplayers", "/nba/51006/9?crumb=abc"])
def test_get_action_pages_denied(path):
    assert not decide(get("https://basketball.fantasysports.yahoo.com" + path), R, OWN).allowed

def test_lineup_post_allowed():
    body = "date=2026-11-26&stat1=S&stat2=D&crumb=X&jsubmit=Save+Changes&6057=Util&5765=BN"
    assert decide(post("/nba/51006/9/editroster", body), R, OWN).allowed

def test_lineup_post_other_team_denied():
    body = "date=2026-11-26&crumb=X&6057=Util"
    assert not decide(post("/nba/51006/3/editroster", body), R, OWN).allowed

@pytest.mark.parametrize("body", ["date=2026-11-26&crumb=X&6057=IL", "date=2026-11-26&crumb=X&6057=IL%2B",
    "date=2026-11-26&crumb=X&drop=6057", "date=tomorrow&crumb=X&6057=BN", "date=2026-11-26&crumb=X&6057=Util&add=1"])
def test_lineup_post_bad_body_denied(body):
    assert not decide(post("/nba/51006/9/editroster", body), R, OWN).allowed

def test_non_navigation_post_denied():
    assert not decide(post("/nba/51006/9/editroster", "date=2026-11-26&crumb=X", nav=False), R, OWN).allowed

def test_foreign_and_login_hosts_denied():
    assert not decide(get("https://geo.yahoo.com/p"), R, OWN).allowed
    v = decide(get("https://login.yahoo.com/"), R, OWN)
    assert not v.allowed and v.reason == "login page"

def test_encoded_action_denied():
    assert not decide(get("https://basketball.fantasysports.yahoo.com/nba/51006/9/%64ropplayer"), R, OWN).allowed
```

- [ ] **Step 2:** Run `uv run pytest tests/test_guard.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `decide` and the rules TOML (hosts, deny substrings, allowed POST field names).
- [ ] **Step 4:** Run `uv run pytest tests/test_guard.py -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: request guard allowing only the lineup POST`.

---

### Task 3: Browser session and login

**Files:**
- Create: `src/lineups_agent/browser/session.py`, `src/lineups_agent/browser/login.py`
- Test: `tests/test_session.py` (marked `browser`, run on demand only)
- Adapt from: h2h-advisor `browser/session.py` (ProfileLock; route hook through `decide`; blocking service workers, WebSockets and popups; `disable_session_restore`; redirect-chain check; login-URL detection; the `--use-mock-keychain` removal; `SET_FIELD_JS`) and `browser/ratelimit.py`, plus `cli.py::login` (plain Chrome on the profile, supervised until the user is done).

**Interfaces:**
- Consumes: `decide`, `GuardRules` (Task 2); `paths.profile_dir`; `Limits` (Task 1).
- Produces:
  - `BrowserSession(account: Account, own_teams: frozenset[tuple[str,str]], limits: Limits, on_block: Callable[[str,str,str], None] | None = None)`, used as a context manager. It holds `ProfileLock`; a second holder raises `BrowserBusy`.
  - `.fetch(url: str) -> PageResult(url, final_url, html, fetched_at)`.
  - `.submit_lineup(page_url: str, fields: list[tuple[str,str]]) -> PageResult`. It loads `page_url`, sets each `<select name=…>` through `SET_FIELD_JS` without firing events, checks the hidden fields equal those in `fields`, then submits `form#roster-edit-form` with `form.submit()`. The POST goes through the route hook, and therefore the guard.
  - `.set_own_teams(teams: frozenset[tuple[str,str]]) -> None`.
  - A captcha page (h2h-advisor's `CAPTCHA_MARKERS`) raises `NeedsLogin(account, "captcha")`. The runner wires `on_block` to `alerts.alert("guard_block", …)`.
  - Exceptions: `NeedsLogin(account, reason)`, `FetchFailed(account, status_or_reason)`, `BrowserBusy`, `PageBudgetExceeded(account)`.
  - `login(account: Account) -> int` opens a plain Chrome window on `paths.profile_dir(account)` at `https://login.yahoo.com/` and returns once the user closes it or presses Enter.
- Page budget: count pages per account per local day in the `StateStore` (`limits.yahoo_daily_pages`). Until Task 11 exists, keep an in-memory counter behind a `PageCounter` protocol `(account) -> int`, increment-and-return.

- [ ] **Step 1: Write the browser tests.** Serve a local HTML page through `page.route` stubs on the `basketball.fantasysports.yahoo.com` origin. Assert:
  - `test_denied_post_never_leaves`: a form posting to `/nba/51006/9/dropplayer` is aborted and `on_block` is called with `("POST", url, reason)`;
  - `test_submit_lineup_posts_selected_values`: the captured POST body for `submit_lineup` contains `6057=Util` and `crumb=X`;
  - `test_login_redirect_raises_needs_login`: a fetch redirected to `https://login.yahoo.com/` raises `NeedsLogin`.
- [ ] **Step 2:** Run `uv run pytest tests/test_session.py -v -m browser`. Expected: FAIL.
- [ ] **Step 3:** Implement `session.py` and `login.py` (adapt the reference; keep its comments on the redirect-hop gap).
- [ ] **Step 4:** Run `uv run pytest tests/test_session.py -v -m browser`. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: guarded browser session per account and login command`.

---

### Task 4: Live discovery with the user (supervised; needs the user present)

**Files:**
- Create: `docs/discovery.md`; fixtures under `tests/fixtures/yahoo/h2h/` and `tests/fixtures/yahoo/roto/`; `src/lineups_agent/discover.py` (a fetch-and-save helper used by `lineups discover`); `scripts/sanitize.py`, which replaces each `crumb` value with `X` and strips cookies and email addresses.
- Copy as starting fixtures: h2h-advisor `tests/fixtures/yahoo/team_51006.html`, `team_57007.html`, `home.html`, `settings_51006.html` into `tests/fixtures/yahoo/h2h/`.

**Interfaces:**
- Consumes: `BrowserSession`, `login` (Task 3).
- Produces: fixtures and `docs/discovery.md`, which Tasks 5 and 9 code against. Nothing else.

- [ ] **Step 1:** Tell the user this task needs them for about 15 minutes. Ask them to run `! uv run lineups login h2h`, then `! uv run lineups login roto`, logging into the matching Yahoo account in each window. Add a temporary `login` subcommand to `cli.py` if Task 17 hasn't added it yet.
- [ ] **Step 2:** Run `uv run lineups discover h2h` and `uv run lineups discover roto`. For each account, save:
  - `GET /nba` (home);
  - each league's `/settings`;
  - each team page for today, tomorrow and `?stat1=S_AS_2026`;
  - for roto leagues, the games-played view. Find it from the team page's links; look for the "Games Played" / "GP" nav item.

  Sanitize everything with `scripts/sanitize.py`.
- [ ] **Step 3:** Write `docs/discovery.md` with the leagues table for both accounts (league id, team id, name, scoring type, lineup deadline, roster slots). Also record, for each item below, the selector or text and one example value:
  - scoring type label;
  - deadline label;
  - games-played limits per slot, and games played so far;
  - season start and end dates;
  - current-rank column and preseason-rank column;
  - tip-time text;
  - how a locked row looks (no `<select>`);
  - how an illegal roster shows (the warning text);
  - the roster-save message (`#top-rostersave-msg`);
  - which fantasy date `GET /nba/{L}/{T}` with no `date` param shows at the moment of the check. Use it to confirm or correct `fantasy_day_tz`.
- [ ] **Step 4 (needs the user's explicit OK at that moment):**
  - Ask: *"May I save one H2H league's lineup for tomorrow unchanged? It's a no-op save that confirms the save request works."*
  - Only on a yes: call `submit_lineup` with the current assignment for tomorrow on the league the user names.
  - Record the POST body field names, the response URL and the success message in `docs/discovery.md`.
  - If the guard blocks a field Yahoo needs, stop and report it to the user; don't widen the guard without their OK.
- [ ] **Step 5:** Commit: `docs: Yahoo discovery for both accounts with sanitized fixtures`.

---

### Task 5: Models and Yahoo parsers

**Files:**
- Create: `src/lineups_agent/models.py`, `src/lineups_agent/names.py`, `src/lineups_agent/yahoo/urls.py`, `src/lineups_agent/yahoo/parsers.py`
- Test: `tests/test_parsers.py`
- Adapt from: h2h-advisor `sources/yahoo/parsers.py` (`parse_league_list`, `_parse_player`, `parse_roster`, `parse_settings`) and `identity.normalize_name`.

**Interfaces:**
- Produces (in `models.py`, all frozen dataclasses):
  - `Account = Literal["h2h","roto"]`; `ScoringKind = Literal["h2h","roto"]`; `IL_SLOTS = frozenset({"IL","IL+"})`; `BENCH = "BN"`
  - `Game(tip: datetime, opponent: str)`. `tip` is aware, in the local zone.
  - `RosterRow(yahoo_id, name, nba_team, slot, allowed_slots: tuple[str,...], status: str | None, game: Game | None, locked: bool, rank_current: int | None, rank_preseason: int | None)`
  - `FormSnapshot(action: str, hidden: tuple[tuple[str,str], ...])`
  - `TeamPage(league_id, team_id, date: date, rows: tuple[RosterRow,...], slot_counts: dict[str,int], form: FormSnapshot | None, roster_illegal: bool)`
  - `LeagueInfo(league_id, team_id, name, account: Account, scoring: ScoringKind, deadline: Literal["today","tomorrow","weekly"], slot_counts: dict[str,int], season_start: date | None, season_end: date | None, week: int | None)`
  - `Lineup = dict[str, str]` (yahoo_id → slot)
  - `Move(yahoo_id, name, from_slot, to_slot)`
- Parsers:
  - `parse_league_list(html, account) -> list[tuple[str, str, str]]`: (league_id, team_id, name)
  - `parse_settings(html, league_id, team_id, account) -> LeagueInfo`
  - `parse_team_page(html, league_id, team_id, page_date: date, local_tz: ZoneInfo) -> TeamPage`
  - `parse_games_played(html) -> dict[str, tuple[int, int]]`: slot → (played, limit)
  - `lineup_of(page: TeamPage) -> Lineup`
- `urls`: `home()`, `settings(L)`, `team(L, T, date=None)`. `team` always adds `stat1=S_AS_2026` (or the season param found in Task 4) so the current-rank column is present. Also `games_played(L, T)` from Task 4.
- Tip-time rule: the text is `H:MM am|pm …`. A local time before `12:00` falls on `page_date + 1`; otherwise it's on `page_date`. Empty status text means no game.

- [ ] **Step 1: Write the failing tests** (fixture `h2h/team_51006.html`, page date 2026-11-25, tz `Europe/Warsaw`):

```python
def test_team_page_rows():
    p = page51006()
    assert len(p.rows) == 14 and p.form is not None and not p.roster_illegal
    first = p.rows[0]
    assert (first.yahoo_id, first.slot, first.allowed_slots) == ("6057", "PG", ("PG","SG","G","Util","BN"))
    f = row(p, "6032"); assert f.status == "O" and "IL" in f.allowed_slots
    assert row(p, "5294").status == "D"
    assert row(p, "10440").game is None
    assert p.slot_counts == {"PG":1,"SG":1,"G":1,"SF":1,"PF":1,"F":1,"C":1,"Util":3,"BN":3,"IL":1}
    assert dict(p.form.hidden)["crumb"] == "X" and dict(p.form.hidden)["date"] == "2026-11-25"

def test_game_time_after_midnight_is_next_local_day():
    p = page51006()
    assert row(p, "6057").game.tip == datetime(2026, 11, 26, 4, 0, tzinfo=WARSAW)
    assert row(p, "5294").game.tip == datetime(2026, 11, 25, 23, 0, tzinfo=WARSAW)
    assert row(p, "6057").game.opponent == "SAC" and row(p, "6616").game.opponent == "@HOU"

def test_locked_row_has_no_allowed_slots():
    ...  # build from the Task 4 locked-row markup: locked is True and allowed_slots == ()

def test_league_list_and_settings():
    ...  # values from the docs/discovery.md tables: ids, team ids, scoring, deadline "today", slot_counts

def test_roto_games_played():
    ...  # values recorded in docs/discovery.md for the roto fixture
```

- [ ] **Step 2:** Run `uv run pytest tests/test_parsers.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement models, `normalize_name` (casefold, strip accents and punctuation, collapse spaces), urls and parsers. Raise `ParseError(page, what)` on missing required markup; never guess.
- [ ] **Step 4:** Run `uv run pytest tests/test_parsers.py -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: models and Yahoo parsers for both accounts`.

---

### Task 6: Eligibility and notes

**Files:**
- Create: `src/lineups_agent/engine/eligibility.py`, `src/lineups_agent/engine/notes.py`
- Test: `tests/test_eligibility.py`, `tests/test_notes.py`

**Interfaces:**
- Consumes: `RosterRow`, `normalize_name`.
- Produces:
  - `OUT_STATUSES = frozenset({"O","INJ","NA"})`; `UNCERTAIN_STATUSES = frozenset({"Q","GTD","D"})`
  - `can_play(row: RosterRow, now: datetime, benched_by_note: bool) -> bool`. True when all hold: the row has a game, `game.tip > now`, `status not in OUT_STATUSES`, `not row.locked`, and `not benched_by_note`.
  - `is_uncertain(row) -> bool`
  - `Note(id: int, kind: Literal["bench","start","guidance"], player: str | None, league: str | None, text: str, created: date, until: date)`
  - `NotesStore(path: Path)` with:
    - `.active(today: date, league: str) -> list[Note]` (global notes plus that league's);
    - `.add(kind, player, league, text, today, until: date | None = None) -> Note`. Default `until`: `today` for kind `"bench"`/`"start"` when the text mentions `tonight` or `today`, otherwise `today + 14 days`;
    - `.remove(id) -> bool`;
    - `.benched(today, league) -> set[str]` and `.forced_start(today, league) -> set[str]`, both normalized player names.
  - The file is JSON `{"notes": [...]}`. Write to a temp file, then rename.

- [ ] **Step 1: Write the failing tests:**

```python
def test_out_cannot_play_questionable_can(): ...        # O/INJ/NA False; Q/GTD/D True (game later)
def test_started_game_cannot_play(): ...                # tip <= now -> False
def test_no_game_after_postponement_cannot_play():
    r = replace(base_row, game=None); assert not can_play(r, NOW, benched_by_note=False)
def test_league_scoped_note_does_not_leak(tmp_path):
    s = NotesStore(tmp_path / "n.json"); s.add("bench", "Danny Wolf", "57007", "bench him", TODAY)
    assert s.benched(TODAY, "57007") == {"danny wolf"} and s.benched(TODAY, "51006") == set()
def test_tonight_note_expires_today(tmp_path): ...      # until == TODAY; inactive on TODAY+1
def test_default_expiry_two_weeks(tmp_path): ...        # until == TODAY + 14 days
def test_remove_and_ids_increase(tmp_path): ...
```

- [ ] **Step 2:** Run `uv run pytest tests/test_eligibility.py tests/test_notes.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement both modules.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: eligibility rules and notes store`.

---

### Task 7: Matching engine

**Files:**
- Create: `src/lineups_agent/engine/matching.py`
- Test: `tests/test_matching.py`

**Interfaces:**
- Consumes: `RosterRow`, `Lineup`, `is_uncertain`, `IL_SLOTS`, `BENCH`.
- Produces: `best_assignment(rows: Sequence[RosterRow], slot_counts: dict[str,int], playing: set[str], priority: Sequence[str], fixed: Lineup, now: datetime) -> Lineup`
  - `fixed` players (locked, IL, and kept manual starts) keep their slot and use up its capacity.
  - Players in `playing` are added to active slots in `priority` order. Any `playing` id missing from `priority` goes last, ordered by `rank_current`, then `rank_preseason`, then name.
  - A player is accepted only if a maximum matching still exists with him in it (Kuhn augmenting paths over individual slot instances). This is greedy on a transversal matroid, so it gives the maximum number of filled slots, preferring higher priority.
  - Everyone else who is unlocked and not on IL goes to `BN`. A non-playing unlocked player never stays in an active slot when a playing player could fill it.
  - Placement pass: among assignments with the same set of starters, place each uncertain or earlier-tip starter in a slot that the most unlocked bench players with later tips are eligible for. Do this with pairwise swaps between starters while the score improves. Score = Σ over uncertain starters of the number of later-tip bench players eligible for that starter's slot.

- [ ] **Step 1: Write the failing tests:**

```python
def test_fills_every_slot_when_possible(): ...          # 7 eligible players, 7 slots -> all active
def test_overflow_follows_priority():
    # slots {"Util":1,"BN":2}; A,B,C all Util-eligible and playing; priority [C, A, B]
    assert lineup == {"C": "Util", "A": "BN", "B": "BN"}
def test_maximum_count_beats_priority():
    # slots {"C":1,"PG":1}; A eligible C/PG, B eligible C only; priority [A, B] -> A PG, B C
def test_non_playing_starter_benched_for_playing_bench(): ...  # Wembanyama case: O starter -> BN, bench player in
def test_fixed_players_keep_slots(): ...                # a locked starter stays even if he has no game
def test_il_never_touched(): ...                        # IL row stays IL; no player moved into IL
def test_uncertain_early_player_goes_to_flexible_slot():
    # slots {"PG":1,"Util":1,"BN":1}; A (Q, PG/Util, tip 01:00), B (PG/Util, tip 03:00), C (Util only, tip 04:00, bench)
    assert lineup["A"] == "Util" and lineup["B"] == "PG" and lineup["C"] == "BN"
```

- [ ] **Step 2:** Run `uv run pytest tests/test_matching.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `best_assignment` as described.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: lineup matching with priority and swap-friendly placement`.

---

### Task 8: Manual-change rule and the H2H planner

**Files:**
- Create: `src/lineups_agent/engine/manual.py`, `src/lineups_agent/engine/h2h.py`
- Modify: `src/lineups_agent/models.py` (add `ChoicePoint`, `Plan`)
- Test: `tests/test_manual.py`, `tests/test_h2h.py`

**Interfaces:**
- Consumes: `best_assignment`, `can_play`, `NotesStore`, `TeamPage`, `lineup_of`.
- Produces:
  - `KeptChoices(benched: frozenset[str], started: frozenset[str])`
  - `kept_choices(saved: Lineup | None, current: Lineup, playable: set[str]) -> KeptChoices`
    - `benched` = in `saved` active, now `BN` in `current`, and in `playable`.
    - `started` = `BN` in `saved`, active in `current`, and in `playable`.
    - `saved is None` gives empty sets.
  - `ChoicePoint(kind: Literal["overflow","late_swap","roto_margin"], league_id: str, candidates: tuple[str,...], open_slots: int)`
  - `Plan(league_id: str, lineup: Lineup, choice: ChoicePoint | None, kept: KeptChoices, notes_applied: tuple[str,...])`
  - `plan_h2h(page: TeamPage, now: datetime, notes: NotesStore, today: date, saved: Lineup | None, priority: Sequence[str] | None = None, claude_bench: Sequence[str] = (), pregame: bool = False) -> Plan`
    - `playable` = rows where `can_play(row, now, benched_by_note=normalized name in notes.benched)`, minus `kept.benched`. `claude_bench` ids are removed only if a note of kind `bench` or `guidance` names that player.
    - `fixed` = locked rows, IL rows, and kept-started rows in their current slots.
    - `forced_start` note players go first in priority.
    - Choice point: overflow, meaning the maximum assignment leaves at least one playable player on `BN`. Kind is `"late_swap"` when `pregame` is true, else `"overflow"`. `candidates` are the playable unfixed ids; `open_slots` is the number of active slots they compete for.
    - With `priority=None`, the fallback order is `rank_current`, then `rank_preseason`, then name.

- [ ] **Step 1: Write the failing tests** (build `TeamPage`s with a small `make_page(...)` helper in `tests/helpers.py`):

```python
def test_manual_bench_kept(): ...            # saved A=Util, current A=BN, A playable -> kept.benched == {"A"}; plan keeps A on BN
def test_manual_start_kept_until_scratch():  # saved B=BN, current B=Util; B goes "O" -> no longer kept, B to BN
def test_manual_rule_still_fills_empty_slot(): ...   # user left Util empty -> filled from bench
def test_no_saved_lineup_rules_apply_fully(): ...
def test_overflow_choice_point():
    plan = plan_h2h(page_with_12_playing_for_10_slots, ...)
    assert plan.choice.kind == "overflow" and plan.choice.open_slots == 10 and len(plan.choice.candidates) == 12
def test_pregame_scratch_single_candidate_no_choice(): ...   # one eligible bench -> choice None, swap made
def test_claude_bench_ignored_without_note_in_h2h(): ...     # claude_bench=["A"] and no note -> A still starts
def test_bench_note_respected(): ...
def test_forced_start_note_first(): ...
```

- [ ] **Step 2:** Run `uv run pytest tests/test_manual.py tests/test_h2h.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement both modules.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: H2H planner with manual-change rule and choice points`.

---

### Task 9: Roto planner

**Files:**
- Create: `src/lineups_agent/engine/roto.py`
- Test: `tests/test_roto.py`

**Interfaces:**
- Consumes: `plan_h2h` internals (share a private `_plan(...)` in `h2h.py` taking `playable_filter`), `parse_games_played` output, `LeagueInfo`, `RotoConfig`.
- Produces:
  - `season_fraction(today: date, start: date, end: date) -> float`, clamped to [0, 1].
  - `slot_pace(gp: dict[str, tuple[int,int]], fraction: float, tolerance: float) -> dict[str, bool]`: slot → `ahead`, where ahead means `played/limit > fraction + tolerance`.
  - `is_top(row, top_n: int, use_preseason: bool) -> bool`. Uses `rank_preseason` while `use_preseason` (week ≤ `preseason_weeks`), else `rank_current`; a missing rank counts as not top.
  - `plan_roto(page, league: LeagueInfo, gp, now, today, notes, saved, cfg: RotoConfig, priority=None, claude_bench=(), pregame=False) -> Plan`
    - Top players are planned exactly like H2H.
    - Non-top players may not take a slot whose type is `ahead`. Planned as: add a per-player allowed-slot filter that removes the ahead slot types for non-top players.
    - `claude_bench` is honoured for non-top players.
    - Choice point `"roto_margin"` when some slot type is ahead and at least 2 non-top playable candidates could fill it. Otherwise the same overflow rule as H2H.

- [ ] **Step 1: Write the failing tests:**

```python
def test_top100_always_starts_even_when_ahead(): ...
def test_non_top_benched_when_slot_ahead():
    # gp {"Util": (60, 82)}, fraction 0.5, tol 0.03 -> Util ahead; non-top Util-only player -> BN
def test_on_pace_non_top_starts(): ...       # gp {"Util": (40, 82)}, fraction 0.5 -> starts
def test_preseason_rank_first_weeks(): ...   # week 2: rank_preseason 80, rank_current 150 -> top
def test_roto_margin_choice_point(): ...
def test_season_fraction_clamped(): ...      # before start 0.0, after end 1.0, midpoint 0.5
```

- [ ] **Step 2:** Run `uv run pytest tests/test_roto.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `roto.py` and the shared `_plan` refactor in `h2h.py`. `tests/test_h2h.py` must still pass; run it too.
- [ ] **Step 4:** Run `uv run pytest tests/test_roto.py tests/test_h2h.py -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: roto planner with top-100 rule and games pace`.

---

### Task 10: Validator and form fields

**Files:**
- Create: `src/lineups_agent/engine/validate.py`
- Test: `tests/test_validate.py`

**Interfaces:**
- Consumes: `TeamPage`, `Lineup`, `SLOT_VALUES`.
- Produces:
  - `validate(page: TeamPage, lineup: Lineup) -> list[str]`. Returns problems; empty means OK. It checks:
    - every row is present;
    - locked and IL rows are unchanged;
    - every changed slot is in that row's `allowed_slots` and in `SLOT_VALUES`;
    - the count per slot is ≤ `slot_counts`;
    - `page.form` is not `None`;
    - `not page.roster_illegal`.
  - `form_fields(page: TeamPage, lineup: Lineup) -> list[tuple[str,str]]`: the hidden fields as rendered, in order, then `(yahoo_id, slot)` for every editable row.
  - `diff(page: TeamPage, lineup: Lineup) -> list[Move]`

- [ ] **Step 1: Write the failing tests:**

```python
def test_valid_noop(): assert validate(page51006(), lineup_of(page51006())) == []
def test_slot_not_allowed(): ...      # 5294 -> "PG" -> problem mentions "5294"
def test_locked_moved(): ...
def test_into_il_rejected(): ...
def test_over_capacity(): ...         # two players in "C" -> problem
def test_illegal_roster_blocks(): ...
def test_form_fields_shape():
    f = form_fields(page51006(), lineup_of(page51006()))
    assert f[:5] == [("date","2026-11-25"),("stat1","S"),("stat2","D"),("crumb","X"),("jsubmit","Save Changes")]
    assert ("6057","PG") in f
def test_diff_lists_moves(): ...
```

- [ ] **Step 2:** Run `uv run pytest tests/test_validate.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the module.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: lineup validator and form builder`.

(The hidden-field order in `test_form_fields_shape` follows the fixture. If the parsed order differs, assert the set and the fixture order recorded in `docs/discovery.md`. Exclude the IL row `5660` only if Task 4 shows Yahoo omits it; otherwise post its current value unchanged.)

---

### Task 11: State store

**Files:**
- Create: `src/lineups_agent/state.py`
- Test: `tests/test_state.py`

**Interfaces:**
- Produces: `StateStore(path: Path)` (SQLite, WAL) with:
  - `save_lineup(league, fdate, lineup)` and `saved_lineup(league, fdate) -> Lineup | None`
  - `cache_answer(league, fdate, input_hash, answer_json)` and `cached_answer(league, fdate, input_hash) -> str | None`
  - `bump(counter: str, day: date) -> int` and `count(counter, day) -> int`. Counters: `claude`, `pages:h2h`, `pages:roto`, `writes:<league>:<fdate>`.
  - `log(kind: str, payload: dict, at: datetime)` and `events(since: datetime) -> list[dict]`
  - `alert_allowed(key: str, now: datetime, every: timedelta = 6h) -> bool`. It records the time when it returns True.
- [ ] **Step 1: Write the failing tests:** round-trip of saved lineup; cache hit only on the same hash; `bump` returns 1, 2, 3 per day and resets the next day; `alert_allowed` True then False within 6 h, True after 6 h; `events(since)` ordered.
- [ ] **Step 2:** Run `uv run pytest tests/test_state.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the module. Switch `BrowserSession`'s `PageCounter` to `StateStore.bump`.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: sqlite state store`.

---

### Task 12: Claude adviser

**Files:**
- Create: `src/lineups_agent/adviser/packet.py`, `src/lineups_agent/adviser/claude.py`
- Test: `tests/test_adviser.py` (uses a fake `claude` script on `PATH` in `tmp_path`)

**Interfaces:**
- Consumes: `Plan`, `ChoicePoint`, `TeamPage`, `LeagueInfo`, `Note`, `StateStore`, `ClaudeConfig`.
- Produces:
  - `build_packet(items: list[tuple[LeagueInfo, TeamPage, Plan, list[Note], dict | None]], now) -> dict`. The last tuple element is the roto pace info (`{"fraction":…, "slots": {slot: [played, limit, ahead]}}`). The packet includes, per league:
    - id, name, scoring type, build hint `"use h2h-advisor analyze_week for this league's build"` (H2H only);
    - `slot_counts`;
    - per candidate: id, name, team, allowed slots, status, tip, ranks;
    - fixed players, `open_slots`, and the active notes' text.
  - `packet_hash(league_part: dict) -> str`: sha256 of canonical JSON without timestamps.
  - `AdviceAnswer(league_id: str, start_priority: tuple[str,...], bench: tuple[str,...], reason: str)`
  - `Adviser(cfg: ClaudeConfig, store: StateStore, cwd: Path, executable: str = "claude")`, with `.advise(packet: dict, timeout_s: int, today: date) -> dict[str, AdviceAnswer] | None`. Returns `None` on cap reached, timeout, non-zero exit, unparsable output, or a usage-limit message. It records the reason in `store.log("claude_fallback", …)`.
- Command (`subprocess.run`, `cwd=paths.data_dir()`):
  ```
  claude -p <prompt> --output-format json --json-schema <ANSWER_SCHEMA> --model <cfg.model>
         --allowedTools mcp__plugin_h2h-advisor_h2h-advisor__analyze_week,mcp__plugin_h2h-advisor_h2h-advisor__get_projections,mcp__plugin_h2h-advisor_h2h-advisor__get_roster,mcp__plugin_h2h-advisor_h2h-advisor__get_league_settings,mcp__plugin_h2h-advisor_h2h-advisor__get_schedule
         --disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent
  ```
  Before writing the code, run `claude --help` and one tiny real `claude -p "reply ok" --output-format json --json-schema '{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]}'`. Confirm the flags exist and record which JSON key holds the structured result (expected `structured_output`). If a flag is missing, use the documented equivalent and note it in the commit message. Don't pass `--bare`: it skips OAuth, so it can't use the subscription.
- `ANSWER_SCHEMA`: `{"leagues": [{"league_id": str, "start_priority": [str], "bench": [str], "reason": str}]}`, with all fields required.
- Prompt: a short fixed instruction plus the packet JSON. The instruction says:
  - you only order starters and may suggest benching;
  - H2H: fill every slot, pick by build fit using h2h-advisor tools;
  - roto: honour pace and never bench top players;
  - follow the user's notes;
  - answer with the schema only.
- Answers are filtered to ids present in that league's candidates. Answers to leagues outside the packet are dropped.

- [ ] **Step 1: Write the failing tests:**

```python
def test_parses_structured_answer(fake_claude): ...        # fake prints {"structured_output": {...}} -> AdviceAnswer
def test_timeout_returns_none_and_logs(fake_claude_sleep): ...
def test_daily_cap_returns_none_without_calling(tmp_path): ...  # count("claude") == 20 -> None, fake not invoked
def test_answer_with_unknown_ids_is_filtered(fake_claude): ...  # ids not in candidates dropped
def test_usage_limit_message_returns_none(fake_claude_limit): ...
def test_packet_hash_ignores_timestamps(): ...
```

- [ ] **Step 2:** Run `uv run pytest tests/test_adviser.py -v`. Expected: FAIL.
- [ ] **Step 3:** Run the real-CLI check (Interfaces above). Then implement both modules.
- [ ] **Step 4:** Run `uv run pytest tests/test_adviser.py -v`. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: headless Claude adviser with cap, timeout and fallback`.

---

### Task 13: Runner (one pass for one account)

**Files:**
- Create: `src/lineups_agent/runner.py`
- Test: `tests/test_runner.py` (a fake session serving fixture-built pages; a fake adviser)

**Interfaces:**
- Consumes: everything in Tasks 5–12; `notify.Alerts` (from Task 14; until then accept any object with `.alert(key, title, body)`).
- Produces:
  - `LeagueOutcome(league_id, fdate, moves: list[Move], kept: KeptChoices, used_claude: bool, fallback_reason: str | None, wrote: bool, shadow: bool, problems: list[str])`
  - `run_pass(session, account: Account, leagues: list[LeagueInfo], fdates: list[date], now: datetime, *, store, notes, adviser: Adviser | None, alerts, cfg: Config, pregame: bool = False, only_leagues: set[str] | None = None) -> list[LeagueOutcome]`
- Flow per pass:
  1. Fetch each league's team page for each `fdate` (and the games-played page for roto leagues once per pass).
  2. Plan with `priority=None`. Only the first `fdate` (today) may use Claude; pre-set dates are rules-only.
  3. Choice points whose `packet_hash` has a cached answer reuse it. The rest are sent in one `adviser.advise(...)` call, with the timeout chosen by `pregame`.
  4. Re-plan the affected leagues with the answers.
  5. `validate`. On problems, log and alert; don't write.
  6. If `diff` is empty, do nothing. In shadow mode, log the moves. In live mode, check the write cap, `submit_lineup(form_fields)`, then re-fetch and compare `lineup_of` with the intended lineup on the editable rows. On a mismatch, retry once after a fresh plan; if it still mismatches, alert `save_failed:<league>`.
  7. `store.save_lineup` after every verified write. In shadow mode, save the *planned* lineup under the key `shadow:<league>`, so the manual-change rule doesn't treat Yahoo's untouched lineup as the user's choice.
- Error handling:
  - `NeedsLogin` alerts `login:<account>` once (through `alert_allowed`) and returns the outcomes gathered so far.
  - `PageBudgetExceeded` alerts and stops the pass.
  - `roster_illegal` alerts `illegal:<league>`.
  - A `ParseError` alerts `parse:<league>` and skips that league.
  - A page with no editable rows (for example today in a "Daily - Tomorrow" league) is skipped silently.
  - After 3 Claude fallbacks in a row (`claude_fallback` events with no success in between), alert `claude` with "Claude keeps failing; using rules-only lineups".

- [ ] **Step 1: Write the failing tests:**

```python
def test_shadow_mode_never_submits(): ...                 # session.submitted == [] and outcome.shadow
def test_live_writes_and_verifies(): ...                  # one submit; outcome.wrote; saved_lineup updated
def test_save_mismatch_retries_once_then_alerts(): ...    # 2 submits max; alert "save_failed:51006"
def test_needs_login_alerts_once_and_skips_account(): ... # two passes -> one alert; no exception
def test_presets_are_rules_only(): ...                    # adviser called once, only for today's choice points
def test_cached_answer_reused_without_claude_call(): ...
def test_claude_none_uses_fallback_and_fills_slots(): ...
def test_write_cap_stops_writes(): ...                    # count at 12 -> no submit, alert
def test_illegal_roster_alerts_no_write(): ...
def test_three_claude_fallbacks_alert(): ...
def test_no_editable_rows_skipped_silently(): ...
```

- [ ] **Step 2:** Run `uv run pytest tests/test_runner.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `runner.py`.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: pass runner with shadow mode, verification and caching`.

---

### Task 14: Notifications and morning summary

**Files:**
- Create: `src/lineups_agent/notify.py`
- Test: `tests/test_notify.py`

**Interfaces:**
- Produces:
  - `notify(title: str, body: str, runner=subprocess.run) -> None`. Uses `osascript -e 'display notification <body> with title <title>'`, with both strings escaped through AppleScript quoting.
  - `Alerts(store: StateStore, notifier=notify)` with `.alert(key, title, body, now)`. It notifies only when `store.alert_allowed(key, now)`, and always logs.
  - `write_summary(outcomes_by_league: list[dict], night: date, out_dir: Path) -> Path` writes `YYYY-MM-DD.md`. Per league: moves (`name: from → to`), late swaps, manual choices kept, Claude vs fallback, problems. Then a top line: `N leagues set · M late swaps · K problems`.
- [ ] **Step 1: Write the failing tests:** AppleScript quoting of `He said "out"`; an alert is deduped within 6 h; the summary file contains `"Wembanyama: Util → BN"` for a fixture move and the top-line counts.
- [ ] **Step 2:** Run `uv run pytest tests/test_notify.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the module.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: notifications, alert dedup and nightly summary`.

---

### Task 15: Scheduler, power and daemon

**Files:**
- Create: `src/lineups_agent/scheduler.py`, `src/lineups_agent/power.py`, `src/lineups_agent/daemon.py`
- Test: `tests/test_scheduler.py`, `tests/test_power.py`

**Interfaces:**
- Produces:
  - `fantasy_date(now: datetime, tz: str) -> date`
  - `Event(at: datetime, kind: Literal["day_pass","pregame","summary"], account: Account | None, leagues: frozenset[str], fdate: date)`
  - `plan_events(now: datetime, tips: dict[tuple[Account,str], list[tuple[date, datetime]]], cfg: Config) -> list[Event]`, sorted, future only. It contains:
    - day passes at each `cfg.schedule.day_passes` time;
    - for each distinct `(account, tip)`, pregame events at tip minus each offset, covering the leagues with a player at that tip (the fdate comes from the page);
    - one `summary` at the last tip + 15 min.
  - `on_ac_power(runner=subprocess.run) -> bool`, which parses `pmset -g batt` for `'AC Power'`.
  - `Caffeinate`, with `.hold()` (starts `caffeinate -i -s` if not running) and `.release()`.
  - `Daemon(cfg, store, notes, sessions_factory, adviser, alerts, clock=time.time, sleep=time.sleep)`, with `.run_forever()`:
    - On start, run an immediate day pass. Then loop every 30 s.
    - Run due events. After each day pass, rebuild `tips` from the pages just read and re-plan events.
    - Wake detection: a wall-clock jump > 120 s between ticks triggers an immediate catch-up day pass.
    - From the 20:00 pass until the summary: `Caffeinate.hold()`, and if `not on_ac_power()`, alert `battery` with "Laptop on battery: plug it in so tonight's checks run".
    - Write the summary at the `summary` event, then `notify`.
    - Accounts run one after the other, each in its own `BrowserSession`; `BrowserBusy` retries in 60 s.
    - Never crash the loop: log unexpected exceptions, alert `crash`, continue.
- [ ] **Step 1: Write the failing tests:**

```python
def test_fantasy_date_uses_pacific(): assert fantasy_date(dt(2026,11,26,1,0,WARSAW), "America/Los_Angeles") == date(2026,11,25)
def test_pregame_offsets():
    ev = plan_events(dt(2026,11,25,21,0,WARSAW), {("h2h","51006"): [(date(2026,11,25), dt(2026,11,26,4,0,WARSAW))]}, CFG)
    pre = [e.at for e in ev if e.kind == "pregame"]
    assert pre == [dt(2026,11,26,3,0,WARSAW), dt(2026,11,26,3,35,WARSAW), dt(2026,11,26,3,55,WARSAW)]
def test_same_tip_two_leagues_one_event(): ...   # leagues == {"51006","57007"}
def test_summary_after_last_tip(): ...           # last tip 04:00 -> summary 04:15
def test_day_passes_tomorrow_when_past(): ...    # now 21:00 -> next 12:00 and 20:00 tomorrow
def test_dst_safe(): ...                         # 2026-03-29 (EU change), offsets stay 60/25/5 min in real time
def test_on_ac_power_parses_pmset(): ...         # "Now drawing from 'Battery Power'" -> False
```

- [ ] **Step 2:** Run `uv run pytest tests/test_scheduler.py tests/test_power.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the three modules. `daemon.py` stays thin: it wires `run_pass`, `plan_events`, `Alerts`, `Caffeinate` and `write_summary`. Add one daemon test with a fake clock in `tests/test_scheduler.py`: `test_wake_jump_triggers_catch_up`.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: scheduler, power checks and daemon loop`.

---

### Task 16: Chat interface (Claude Code plugin)

**Files:**
- Create: `src/lineups_agent/chat_server.py`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `.mcp.json`, `skills/lineups/SKILL.md`
- Test: `tests/test_chat_server.py`
- Adapt from: h2h-advisor `.claude-plugin/*`, `.mcp.json` and `server.py` (FastMCP setup).

**Interfaces:**
- Consumes: `NotesStore`, `StateStore`, `load_config`, `paths`.
- Produces: an MCP server `fantasy-lineups`, started with `lineups chat-serve`, exposing:
  - `add_note(kind, player=None, league=None, text, until=None) -> dict`
  - `list_notes() -> dict`
  - `remove_note(id) -> dict`
  - `status() -> dict`: mode, both logins' last result, daemon heartbeat age (from `store.events`), today's Claude count vs cap, open alerts
  - `last_night() -> dict`: the latest summary's Markdown plus its path
  - `set_mode(mode) -> dict`: only when the user explicitly asks to go live or back to shadow
- `SKILL.md` description: covers lineup phrasing ("sit", "bench", "start", "rest", "don't play", "what did the lineup agent do", "lineup status", "go live"). It also says this agent never adds or drops (send those to h2h-advisor), to resolve "tonight" to `until = today`, and to confirm every note back in one line.

- [ ] **Step 1: Write the failing tests:** each tool called in-process: `add_note` then `list_notes` shows it; `remove_note` of an unknown id returns `{"removed": false}`; `status` with no events reports `"daemon": "not running"`; `last_night` with no summaries says so.
- [ ] **Step 2:** Run `uv run pytest tests/test_chat_server.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the server, plugin files and skill.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat: chat plugin for notes, status and last night`.

---

### Task 17: CLI, LaunchAgent, README, first shadow night

**Files:**
- Create: `src/lineups_agent/cli.py`, `README.md`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `main(argv=None) -> int` with these subcommands:
  - `login {h2h,roto}`
  - `discover {h2h,roto}`
  - `run-once [--account A] [--live-ok]`: one day pass now, printing the outcomes
  - `daemon`
  - `mode {shadow,live}`
  - `notes {add,list,remove}`
  - `status`
  - `chat-serve`
  - `install` / `uninstall`
- `install` writes `~/Library/LaunchAgents/com.fantasy-lineups-agent.plist` with:
  - `ProgramArguments = [<abs uv>, "run", "--directory", <repo abs path>, "lineups", "daemon"]`;
  - `RunAtLoad` and `KeepAlive` true;
  - stdout and stderr going to `<data>/daemon.log`.

  Then it runs `launchctl bootstrap gui/$(id -u) <plist>`. `uninstall` reverses both steps.
- [ ] **Step 1: Write the failing tests:** `install --dry-run` prints a plist containing `<string>daemon</string>` and the repo path; `mode live` updates config; `notes add bench "Danny Wolf" --league 57007` then `notes list` shows it.
- [ ] **Step 2:** Run `uv run pytest tests/test_cli.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the CLI. Write the README: setup (`uv sync`, `lineups login h2h`, `lineups login roto`, `claude plugin marketplace add <repo>`, `claude plugin install fantasy-lineups@fantasy-lineups`, `lineups install`), what it will never do, shadow then live, keep the lid open on AC.
- [ ] **Step 4:** Run `uv run pytest tests/test_cli.py -v`. Expected: PASS.
- [ ] **Step 5 (with the user):** `uv run lineups run-once` in shadow mode. Show the user the planned moves for each league in both accounts and fix anything that looks wrong. Then, with their OK, run `lineups install`. Tell them the first nights run in shadow mode, and that `lineups mode live` (or asking Claude to "go live") switches it on.
- [ ] **Step 6:** Commit: `feat: CLI, LaunchAgent install and README`.
