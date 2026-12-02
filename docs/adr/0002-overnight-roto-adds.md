# 2. Overnight free-agent adds in the roto account

- Status: accepted
- Spec: issue #15

## Context

The agent promised one kind of change on Yahoo: moving players between active slots and the
bench on the owner's own teams, plus one-for-one IL swaps. Every other roster change was the
owner's.

In roto leagues the players who gain value overnight (a starter hurt mid-game, a new starter
named, a player back from injury, a bench player's breakout) are gone by morning. The owner is
asleep in Europe while it happens, and the agent already runs all night.

## Decision

The promise widens to one more change: **own-team free-agent adds in the roto account**, each
with at most one drop, and the drop only from the owner's droppable list.

- **Roto only.** No adds or drops in the H2H account.
- **Free agents only, added instantly.** No waiver claims and no FAB bids. A player on waivers
  who looks worth a claim goes in the summary for the owner.
- **One transaction, at most one player in and one out**, on the owner's own team.
- **A drop comes only from the droppable list**: per league, the players the owner marked
  droppable (local, from the CLI or the plugin, with an optional `until` fantasy date), plus
  the players the agent itself added, which join that league's list so a short stream can be
  replaced. Never a player off the list, a player whose game is locked, or a player Yahoo
  won't let go.
- **Caps:** at most `adds_per_league_day` (default 2) adds per league per fantasy day, and an
  optional `adds_per_night` across leagues, unset by default.
- **Its own mode,** `[adds] mode = "off" | "shadow" | "live"`, `off` by default and separate
  from the lineup mode. It changes only on the owner's word. Shadow writes nothing and the
  summary says what it would have added and dropped.
- **Claude decides, rules validate.** When Claude fails, times out or is capped, nothing is
  added. Doing nothing is the fallback, and no lineup is left unset because of this feature.
- **A guard shape tied to the validated pair.** The guard gets a new `[add_drop_post]` shape:
  roto account, own team, and the add and drop ids exactly the pair validate registered with
  the session for that one request. The add/drop confirmation page GET is allowed in its exact
  shape only. Every other add, drop, claim or trade request stays denied.
- Each save is re-read (the roster must show the add and the drop) and a rejected save is
  retried at most once. A live add/drop raises a `roster:` notification.

## What this supersedes

These parts of the old promise no longer hold once the feature ships, and change with it:

- README, *What it will never do*: "add, drop … players" becomes "add or drop players, except
  a roto free-agent add whose drop is on your droppable list". Trades, claims, FAB bids and
  settings stay never.
- `.claude/rules/safety.md`: the product promise and the guard rule ("one POST shape
  allowed") gain the add/drop shape and its tests.
- `docs/agents/loop.md` § Risk criteria and § Acceptance references, invariant 5 ("the guard
  lets out only the one own-team `editroster` POST"): the add/drop shape joins as the second
  allowed write.
- The `lineups` skill's "never adds, drops or trades" boundary.

Everything else in the old promise stands: lineup moves never bench a starter who plays, IL
changes only by a balanced swap, shadow writes nothing, and nothing works around bot detection.

## Consequences

- The write surface grows by one request shape. Each allowance and each denial of it is pinned
  in `tests/test_guard.py`, and a change to it is high risk.
- The owner controls the downside per league: an empty droppable list and a full roster mean no
  add can happen there.
- The agent reads more: each roto league's free-agent list on Yahoo, and read-only signals off
  Yahoo (NBA.com live data, X and Reddit through ScrapeCreators with a daily credit cap). None of
  them can lead to a write by itself.
- With `[adds] mode = "off"`, the default, none of this runs and the lineup passes behave as
  before.
