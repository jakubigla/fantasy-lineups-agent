---
description: Project-wide instructions for fantasy-lineups-agent
applyTo: "**"
---

# fantasy-lineups-agent

A macOS daemon that sets Yahoo Fantasy NBA lineups overnight, plus a small Claude Code plugin to talk to it. On Yahoo it moves players between active slots and the bench on the user's own teams, plus one-for-one IL swaps, and, only in the roto account with adds mode `live`, adds a free agent and drops at most one player from the droppable list.

Replace this seed with durable project-wide coding agent instructions.

Every change that lands as a PR runs the `engineering-loop` skill, unless your personal instructions say `Engineering loop: off` and `docs/agents/loop.md` sets `opt_out: true` under `loop`. Its project facts are in `docs/agents/`.
