# Roto: order non-top players by Basketball Monster daily projections — short design

## Why
In roto leagues the agent orders every non-top-100 player by Yahoo's season rank. A player who is
playing well right now (for instance, starting because a teammate is injured) can rank far below a
struggling regular, so the agent starts the worse player. Basketball Monster's daily projections
(`https://basketballmonster.com/dailyprojections.aspx`) price in injuries, minutes and role for that
night; the user wants them to decide.

## Decided with the user
- The top 100 (Yahoo rank, as today) **always start**. BBM never benches a top-100 player.
- Among everyone else, the player BBM projects higher for that fantasy date wins the slot.

## Approaches
1. **Reuse the h2h-advisor plugin's BBM reader (picked, my call).** It already logs into BBM and
   parses `dailyprojections.aspx` (`get_projections(scope="day", date=...)`, league-independent
   per-player `value`). The agent reads it once per fantasy date it plans, as an MCP client of the
   plugin's server — the same plugin the H2H adviser already depends on. One BBM login to maintain.
2. Own BBM scraper in this agent: a second Chrome profile, BBM login and parser to maintain, and
   guard rules for a new host. More moving parts for the same data.
3. Ask Claude (with h2h-advisor tools) every time roto has a choice: spends the daily Claude cap,
   slow at pre-game checks, not deterministic.

## Design
- **Data:** before planning a roto league for fantasy date D, get BBM's day projections for D
  (cached per D for the pass; a pre-game check re-reads so late news counts). Match BBM rows to
  roster rows by normalized name + NBA team (existing name matching).
- **Ordering:** the planner gets a per-player projected value. Top-100 players keep today's
  treatment and stay first. Non-top players are ordered by BBM value (highest first); players
  without a BBM projection come after those with one, then Yahoo rank as today.
- **Pace stays as is.** The games-limit pace rule still decides which slot types non-top players
  may take; BBM only changes *who* fills the slots they may take. Claude's `roto_margin` decision
  stays, and its packet now carries each candidate's BBM value.
- **Fallback:** if BBM can't be read (not logged in, site down, plugin missing), plan with Yahoo
  rank exactly as today, and log a quiet alert `bbm:<account>` (visible in `status`, no
  notification). Lineups are never left unset because of BBM.
- Shadow/live, notes, manual-change rules and the hard limit (lineup moves only) are unchanged.

## Non-goals
- H2H planning (its overflow picks already go through Claude + h2h-advisor).
- Using BBM to bench or sit a top-100 player; using BBM to override the pace rule.

## Left to the builder
- How the MCP client is started and reused within a pass; timeouts (a slow BBM must not delay
  lineups past a pre-game check — on timeout, fall back).
