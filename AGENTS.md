# AGENTS.md

Guide for coding agents working on fantasy-lineups-agent. Users install it through `README.md`.
This file is for changing it.

## What this is

A macOS daemon that sets Yahoo Fantasy NBA lineups overnight, plus a small Claude Code plugin to
talk to it:

- **The daemon** (`lineups daemon`, installed as a LaunchAgent by `lineups install`) runs day
  passes and pre-game checks, plans each lineup with pure rules, asks `claude -p` only at choice
  points, and saves lineups through a guarded headless Chrome (Playwright) on one dedicated
  profile per Yahoo account (`h2h`, `roto`).
- **The plugin**: an MCP server (`src/lineups_agent/chat_server.py`, declared under
  `mcpServers` in `.claude-plugin/plugin.json`) and the `skills/lineups/` skill. There is no root
  `.mcp.json`: Claude Code would also load it as a project server here, where
  `${CLAUDE_PLUGIN_ROOT}` is unset, and it fails. It reads and writes only local files (notes, mode, state,
  summaries) and never touches Yahoo.

The product promise: the only change it ever makes on Yahoo is moving players between active
slots and the bench, on the user's own teams, plus one-for-one IL swaps (an out player into IL for
a player leaving it). Treat any change that could weaken that promise as
a security change.

## Commands

```sh
uv sync                                        # install deps (Python 3.12, uv)
uv run pytest tests/test_h2h.py -q             # run the test file(s) for the code you changed
uv run pytest tests/test_h2h.py -k overflow    # or narrower
uv run ruff check src tests scripts            # lint (must be clean)
uv run lineups run-once --account h2h          # one pass now; shadow unless live + --live-ok
uv run lineups chat-serve                      # chat MCP server on stdio
uv run lineups discover <account>              # save sanitized pages for parser work
```

- Run only the tests for what you changed, never the whole suite. Tests marked `browser` launch a
  real Chrome and `live` ones hit Yahoo: both are deselected by default. Run `browser` ones only
  if you changed `browser/session.py`, and never run `live` ones.
- **Never run `lineups login`.** It opens a headed Chrome for a human to type credentials. Ask
  the user to run it.
- **Never run `lineups run-once --live-ok`, `lineups mode live` or `lineups install`** on the
  user's machine unless they ask. They write to Yahoo or change the running daemon.
- No test touches a live site. Parsers are tested against saved fixtures in
  `tests/fixtures/yahoo/`.

## Map

| Path | What lives there |
|---|---|
| `cli.py` | `lineups` entry point: login, discover, chat-serve, run-once, daemon, status, mode, notes, install. |
| `daemon.py`, `scheduler.py` | The always-on loop and when to run: day passes, pre-game checks, the night summary, `caffeinate`. |
| `runner.py` | One pass for one account: fetch, plan, ask Claude once, validate, write, verify. |
| `engine/` | Pure logic: `matching` (players to slots), `h2h` and `roto` planners, `eligibility`, `manual` (kept user changes), `notes`, `validate` (last check before a save). |
| `adviser/` | The packet Claude sees and the headless `claude -p` call. Any failure returns `None` and the rules decide. |
| `yahoo/urls.py`, `yahoo/parsers.py` | Yahoo URLs; HTML in, models out, no I/O. |
| `browser/guard.py` + `guard_rules.toml` | **The write guard.** A pure decision for every outgoing request. Deny by default; one POST shape allowed. |
| `browser/session.py`, `browser/login.py` | Guarded session per account profile, 4–9 s pacing, daily page cap; the plain login window. |
| `state.py`, `notify.py`, `power.py` | SQLite state (saved lineups, Claude cache, counters, events, alert throttle); alerts and summaries; `pmset`/`caffeinate`. |
| `chat_server.py`, `skills/lineups/` | The plugin: MCP tools and the chat skill. |
| `config.py`, `paths.py` | `config.toml` loading; every path hangs off `paths.home()` (`LINEUPS_AGENT_HOME`). |
| `scripts/sanitize_fixture.py` | Strips scripts, tokens, emails and league, team and manager names from a saved page before it becomes a fixture. |

## Rules

- **Guard first.** The guard denies when in doubt. Do not add a host, loosen an
  `action_patterns` entry, widen `[lineup_post]` or bypass the guard without a test in
  `tests/test_guard.py` that shows the new request is a read or an own-team lineup save. Login
  hosts are never fetched.
- **Validate before every write.** A save goes through `engine/validate.py` against the page just
  read and is re-read afterwards. Never post a lineup that skipped either step, and never retry a
  rejected save more than once.
- **Never bench a starter who plays** (H2H and roto). The planners only fill slots left empty or
  held by a player who can't play; rank, the roto floor, pace and Claude decide who fills, never
  who sits. "Starter" is the user's lineup (`engine/manual.user_starters`, from the `fills`
  record of the agent's own changes). Only a user's bench note or manual bench sits one.
- **IL only as a balanced swap** (`engine/il_swaps.py`): an out player into IL / IL+ for each
  player leaving that slot, in the same save, checked by validate, the session and the guard
  (`il_swap_problem`). Never a net change to IL, and never move a locked player. Keep the tests
  that pin this.
- **No live data in the repo.** Every fixture goes through `scripts/sanitize_fixture.py`. No real
  league ids, team or manager names, emails, cookies or crumbs.
- **Parsers are pure.** HTML in, models out, no network. A layout change becomes an alert ("could
  not read …"), not a crash, and never a write.
- **Tests stay hermetic.** Point `LINEUPS_AGENT_HOME` at `tmp_path` in any test that reaches
  `paths`. Never read the real `~/.config/fantasy-lineups-agent` or
  `~/.local/share/fantasy-lineups-agent`.
- **Claude is optional.** Every Claude call has a rules fallback, a timeout and a daily cap. A
  failing or slow Claude must never leave a lineup unset.
- **Quiet by default.** Only alerts the user must act on (`login:`, `guard:`, `crash`,
  `battery`) raise a macOS notification. Everything else goes to `status` and the summary.

## Conventions

- Ruff-clean, typed and plain. Prefer dataclasses in `models.py` over loose dicts.
- Conventional commits (`feat(roto): …`, `fix(guard): …`, `chore(release): …`). One PR per
  change, squash-merged into `main`.
- PR bodies say **why**, **what**, and **testing**: which test files ran and which did not.
- The version lives in four places and changes together: `pyproject.toml`,
  `.claude-plugin/plugin.json`, the README badge and `uv.lock` (`uv lock`). Plugin installs only
  update when it changes. `/release` does it.
