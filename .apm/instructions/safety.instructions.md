---
applyTo: "**"
description: The Yahoo write promise and the rules that keep every save to it and keep live data out of the repo
---

# Yahoo write safety

The product promise: the only change it ever makes on Yahoo is moving players between active
slots and the bench, on the user's own teams, plus one-for-one IL swaps (an out player into IL for
a player leaving it). Treat any change that could weaken that promise as
a security change.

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
