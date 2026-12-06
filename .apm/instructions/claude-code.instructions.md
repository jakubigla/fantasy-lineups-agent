---
applyTo: "**"
description: Claude Code project tooling, the edit hook, and trying the plugin from this checkout
---

# Claude Code

- Project tooling lives in `.claude/`:
  - `/release [patch|minor|major]` cuts a tagged GitHub release.
  - `/fixture <account> [L:T ...]` turns live Yahoo pages into sanitized parser fixtures.
  - The `guard-reviewer` subagent reviews a diff for anything that could make a request change
    more than an own-team lineup or the registered roto add/drop. Use it on any change under
    `browser/`, `runner.py`, `engine/validate.py`, the adds write path (`adds_writer.py`,
    `adds_runner.py`, `adds_once.py`, `engine/droppable.py`, `engine/adds.py`) or how adds mode
    is set (`lineups adds-mode`, `set_mode(target="adds")`, and any code that opens a session
    with `adds_mode="live"`: `daemon.py`'s session factory and `_adds_yahoo`, `cli.py`'s
    `adds-once`).
- A hook runs `ruff check` on each Python file you edit and reports problems back. Fix them before
  you move on.
- To try the plugin itself from this checkout, run `claude --plugin-dir .`, then `/mcp` to
  reconnect after a server change.
