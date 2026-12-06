---
applyTo: "**"
description: The Yahoo write promise and the rules that keep every save to it and keep live data out of the repo
---

# Yahoo write safety

The product promise: the only changes it ever makes on Yahoo are moving players between active
slots and the bench, on the user's own teams, plus one-for-one IL swaps (an out player into IL for
a player leaving it), and, in the roto account only while adds mode is `live`, one free-agent add
with at most one drop from the owner's droppable list (ADR 0002). Treat any change that could
weaken that promise as a security change.

- **Guard first.** The guard denies when in doubt. Do not add a host, loosen an
  `action_patterns` entry or widen one of its two exceptions (`[add_page_get]`, the armed add
  page; `[standings_get]`, exactly `/nba/{league}/standings?opt_out=1`, #134), widen
  `[lineup_post]` or `[add_drop_post]` or bypass the guard without a test in
  `tests/test_guard.py` that shows the new request is a read, an own-team lineup save or the
  registered add/drop. Login hosts are never fetched.
- **Validate before every write.** A save goes through `engine/validate.py` against the page just
  read and is re-read afterwards. Never post a lineup that skipped either step, and never retry a
  rejected save more than once.
- **Adds only as the registered pair, in `live`** (ADR 0002): roto account, own team, a free
  agent (`FA`, never a claim or FAB bid) and a drop from the league's droppable list that Yahoo's
  add page offers as droppable, checked by `validate_add` against pages just read, then
  registered with `expect_add_drop`. The guard lets out one POST of exactly that pair, only in
  adds mode `live`; any other mode is denied with a `guard:` alert. Each save is re-read (the add
  in, the drop out), a rejected one sent once more at most, and each outcome is a `roster:`
  alert. Only `lineups adds-once --live-ok` (the owner, present) or a `live` watch pass may save.
- **Never bench a starter who plays** (H2H and roto). The planners only fill slots left empty or
  held by a player who can't play; rank, the roto floor, pace and Claude decide who fills, never
  who sits. "Starter" is the user's lineup (`engine/manual.user_starters`, from the `fills`
  record of the agent's own changes). Only a user's bench note or manual bench sits one.
- **IL only as a balanced swap** (`engine/il_swaps.py`): an out player into IL / IL+ for each
  player leaving that slot, in the same save, checked by validate, the session and the guard
  (`il_swap_problem`). Never a net change to IL, and never move a locked player. Keep the tests
  that pin this.
- **Basketball Monster is read only** (#75): the `bbm` profile's guard (`browser/bbm_guard.py`)
  allows GETs on basketballmonster.com and one POST shape, the projection postback on its two
  projection pages, with approved event targets and settable fields. It never allows a Yahoo
  host, and the Yahoo profiles' guard never allows BBM. Widening it needs a test in
  `tests/test_guard.py`, as the Yahoo guard does.
- **No live data in the repo.** Every fixture goes through `scripts/sanitize_fixture.py`. No real
  league ids, team or manager names, emails, cookies or crumbs.
