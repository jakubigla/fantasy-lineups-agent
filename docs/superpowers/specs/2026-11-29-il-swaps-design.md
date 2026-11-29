# IL swaps — short design

## Why
In one H2H league, Cade Cunningham was out in Util and Grayson Allen was healthy in IL. The user
expected the agent to put Cade in IL and bring Allen back. The agent can't touch IL, so it only
logged "no replacement". A healthy player in IL also makes Yahoo mark the roster illegal, and
the agent then saves nothing in that league until someone fixes it by hand.

## Approaches
1. **One-for-one swap only (picked, the user said "your pick").** An out player takes an IL slot
   only when a healthy player leaves that same slot in the same save. The number of players in
   each IL slot type never changes.
2. Swap, plus filling an empty IL slot with an out player. This is more useful when the bench is
   full, but it changes IL counts, so the guard can no longer check a simple balance. Deferred.
3. Leave IL alone and alert louder. This doesn't do what was asked.

## The rule
A swap pairs an **out row** with an **IL row**, both on the page just read:

- **Out row:** not locked; slot is active or BN; status in `OUT_STATUSES` (O, INJ, NA); and the IL
  slot it would take (`IL` or `IL+`) is in its `allowed_slots`. The "IL" option in Yahoo's select
  for that row is the eligibility source: the agent never guesses it.
- **IL row:** not locked; slot is IL or IL+; status not in `OUT_STATUSES` (healthy, Q, GTD or D:
  anyone who might play beats someone who won't).
- The out row goes to the IL row's exact slot (IL to IL, IL+ to IL+). The IL row's player is then
  planned like any other player: active if he plays and earns it, otherwise BN.
- Pairing is deterministic: IL rows in page order, each takes the first eligible out row, with
  active-slot rows before BN rows, then by the usual fallback key (rank, name, id). Each row is in
  at most one swap.
- No pair, no IL change. IL rows with no partner, and out players with no healthy IL row, stay as
  they are.

## Design, layer by layer
- **engine/il_swaps.py (new, pure):** `find_swaps(page) -> tuple[ILSwap, ...]` (`ILSwap` in
  `models.py`: `out_id`, `il_id`, `slot`) and `swapped_view(page) -> TeamPage`. The view
  gives the out row the IL slot and the IL row `BN` (so a returning player with no game is not
  parked in an active slot; changed while planning). The planners then see the
  out player as fixed in IL and the returning player as a normal movable row. The h2h and roto
  planners are unchanged.
- **runner.py:** compute swaps from the page just read, plan on the swapped view, then validate,
  write and verify against the real page with the same swaps. `_editable` and `_holds` cover swap
  rows. `_baseline` keeps the agent's IL moves as the agent's, not as the user's.
  - **Illegal rosters:** if `roster_illegal` and the swaps move every non-out player out of IL,
    the pass goes ahead. Otherwise it skips as today. A save that leaves the roster illegal on
    the re-read raises the same `illegal:` alert.
- **engine/validate.py:** `validate(page, lineup, swaps)` recomputes `find_swaps(page)` and allows
  an IL change only for a row in one of those swaps, moving exactly as the swap says. Any other
  move into or out of IL/IL+ is still a problem. `form_fields` adds both rows of each swap.
- **browser/guard.py:** `il_players` becomes a mapping id → IL slot read from the page about to be
  saved. A body is allowed only if:
  - every IL player in the body has a value in `SLOT_VALUES` (he leaves IL; he never "stays" via
    the body);
  - every field valued `IL` or `IL+` names a player not on the page's IL;
  - for each of `IL` and `IL+`, the count moving in equals the count of that slot's players
    leaving.

  The guard can't see statuses; validate checks those. `SWAP_SLOT_VALUES = {"IL", "IL+"}` sit
  beside `SLOT_VALUES`, never inside it. The empty-slot placeholders stay active slots only.
- **browser/session.py:** `submit_lineup` keeps disabling IL controls, except for IL players named
  in `fields`. Before submitting, it runs the same balance check as the guard on `fields` against
  the IL slots just read, and raises `ValueError` if it fails (defence in depth, as today).
- **Summary:** swap moves show up as ordinary moves ("Cade Cunningham: Util → IL").

## Promise and docs
README, AGENTS.md (the "Never touch IL slots" rule), the guard comment and the 2026-11-26 spec
non-goal all change to: *IL only as a one-for-one swap of an out player for a player leaving IL;
never a net change to IL.* That's still "lineup slots on your own teams", with no add, drop,
claim or trade.

## Tests (pinned, security)
- **test_guard:**
  - a balanced IL and IL+ swap is allowed;
  - denied: IL in with no one out, IL out with no one in, an IL player valued IL, IL in for an
    IL+ leaver, two in for one out, and an IL player whose value isn't a slot;
  - the existing denials of `0_IL=IL` and of IL values outside a swap stay.
- **test_validate:**
  - a swap is accepted;
  - rejected: a swap with a Q out-row, an out row without the IL option, a locked row on either
    side, an IL leaver who is out, and a swap the page doesn't support.
  - `test_into_il_rejected` and `test_il_row_changed_rejected` stay, for moves outside a swap.
- **test_il_swaps:** pairing order, IL+ matching, no partner means no swap, the view.
- **test_runner:**
  - the Cade/Allen case writes both moves and verifies;
  - an illegal roster resolved by the swap is saved;
  - an illegal roster not resolved by it is skipped;
  - `test_il_and_locked_rows_never_posted` stays for rows outside a swap.
- **browser tests for session.py** (it changes). A guard-reviewer pass before the PR.

## Non-goals
- Filling an empty IL slot, or moving anyone to IL without a swap (approach 2).
- Adds, drops, claims and trades: still never.
- Reading IL rules from league settings: Yahoo's select is the source.

## Left to the builder
- How the returning player's position options are read: Yahoo's IL rows already list them
  (fixtures show e.g. `C, Util, BN, IL`).
- Whether `validate` takes `swaps` or recomputes them (it must at least recompute and compare).
