# Roto form rank instead of Basketball Monster

## Why

Roto ordered non-top-100 players by Basketball Monster day projections, read through the
h2h-advisor plugin's MCP server. Each call started a fresh h2h-advisor process and browser and
took 18–51 s, so it hit the 120 s / 30 s timeouts on every roto pass from 2026-11-27 to 11-29,
and the agent fell back to Yahoo rank anyway. The user doesn't want the lineup agent to depend
on h2h-advisor.

## Goals

- Roto ordering and the rank floor (v0.2.0) use only the Yahoo page the agent already reads.
- A player whose role collapsed sinks; a player in form rises.

## Non-goals

- H2H: Claude keeps its h2h-advisor tools (`h2h_advisor_dir` stays).
- No extra Yahoo pages, no new host in the guard, no new login.

## Approaches

1. **Yahoo recent-form ranks (picked).** The Ranks view (`stat1=K`) already carries the
   per-game ranks for Season, Last 30, Last 14 and Last 7 days. Free, no dependency. Loses
   BBM's minutes-aware daily projection; Yahoo's O/Q statuses cover most of it.
2. Yahoo projections view (`stat1=P`): an extra page per league per date (about 39 a pass
   against the 400 daily cap), plus a new parser.
3. BBM read directly in the guarded browser: a new host in the guard (a security change), a BBM
   login and a parser to maintain.

## Design

- `parse_team_page` also reads **Last 14 Days** under `Rankings (Average Stats)` into
  `RosterRow.rank_l14` (None when the column or cell is missing).
- **Form rank** (`engine/roto.py`): outside the preseason weeks, the mean of `rank_current` and
  `rank_l14`, or whichever exists, else `rank_preseason`. In the preseason weeks it stays
  `rank_preseason` (then `rank_current`), as today.
- The rank floor compares the form rank. Non-top players are ordered by form rank (below-floor
  players still last). The top-100 rule is unchanged: season (or preseason) rank only.
- Claude's roto packet shows `rank_last14` per candidate instead of `bbm_value`.
- Removed: `bbm.py`, the `projections` plumbing in runner, daemon and CLI, the `bbm:<account>`
  alert and `bbm_unavailable` events, `tests/test_bbm.py` and `tests/fixtures/bbm/`.

## Builder's calls

- Equal weight for season and last-14 (my call: simple, and halves the noise from a hot or cold
  two weeks).
- `scripts/sanitize_fixture.py` keeps its BBM mode (harmless, unused).
