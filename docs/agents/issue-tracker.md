Tracker: GitHub (engineering-loop's github.md)

## Settings

The loop's label and board facts, a block `mise run loop:approvals`,
`mise run setup:github` (the labels) and the loop's board moves read; the
engineering loop's SKILL.md § Settings has every key. It is YAML, each section
`name: text` lines; a section or key the loop doesn't know is refused, naming
it. Uncomment an optional section to use it.

- `components`: where a change lands, each an `area:` label (`area:<name>`
  or the bare name) and what it covers. Every issue carries at least one. Edit
  the list to the project's parts; `mise run setup:github` creates each label.
- `categories`: optional, categories beyond the method's four (`kind:bug`,
  `kind:enhancement`, `kind:chore`, `kind:documentation`), each `kind:<name>`
  and what it means.
- `labels`: optional, labels this project adds beyond the pack's, each in
  full and what it means.
- `renames`: optional, labels to rename in place so every issue keeps them,
  the old name then the new, such as `frontend: area:web`. The pack's own
  renames (`bug`, `enhancement`, `chore` and `documentation` to their `kind:`
  names) need no line.
- `board`: the board column each loop column shows in. Rename the right side
  to the board's own column; several loop columns may share one, and a loop
  column left out keeps its own name.

```yaml
components:
  area:engine: the pure planning in `engine/` (matching, the H2H and roto planners, eligibility, kept user changes, notes, IL swaps, validate) and its tests
  area:guard: the write guard (`browser/guard.py`, `guard_rules.toml`) and `tests/test_guard.py`
  area:browser: the guarded Chrome session per account (`browser/session.py`), pacing and page cap, and the login window
  area:yahoo: Yahoo URLs and parsers (`yahoo/`), `discover`, the fixtures in `tests/fixtures/yahoo/` and `scripts/sanitize_fixture.py`
  area:adviser: the packet Claude sees and the headless `claude -p` call (`adviser/`)
  area:daemon: the always-on loop and one pass (`daemon.py`, `scheduler.py`, `runner.py`), state, alerts, summaries and power (`state.py`, `notify.py`, `power.py`)
  area:cli: the `lineups` commands (`cli.py`), the LaunchAgent install, `config.toml` loading and paths (`config.py`, `paths.py`)
  area:plugin: the Claude Code plugin, meaning the MCP server (`chat_server.py`), `skills/lineups/` and `.claude-plugin/`
  area:tooling: mise tasks, git hooks, CI workflows and agent configuration
  area:docs: the README and the docs outside `docs/agents/`

# categories:
#   kind:ops: runbooks and alerts.

# labels:
#   customer-reported: filed from a support ticket.

# renames:
#   frontend: area:web

board:
  Intent: Intent
  Needs owner: Needs owner
  Ready: Ready
  Build: Build
  Verify: Verify
  Sign-off: Sign-off
  Done: Done
```

## Never on GitHub

Anything that identifies the owner's Yahoo leagues or accounts: real league or team ids,
league, team or manager names, Yahoo account emails, cookies, crumbs, Chrome profile contents,
or Yahoo pages that skipped `scripts/sanitize_fixture.py`. The same goes for raw lines from
`agent.log`, `daemon.log`, the state DB, notes, summaries and `config.toml`, which hold all of
these. Write `League N` / `Team N` and fake league ids, as the fixtures do, `h2h` / `roto` for
the accounts, and `<data>` for the data directory. Quote a log line only once it has been
redacted that way. NBA player names are public and may appear.
