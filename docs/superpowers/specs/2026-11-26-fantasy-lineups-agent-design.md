# Fantasy Lineups Agent: design

Date: 2026-11-26. Status: draft for approval.

## Intent

The user plays Yahoo Fantasy NBA in several leagues across two Yahoo accounts: one account
holds the head-to-head (H2H) category leagues, the other the rotisserie (roto) leagues. The
lineups in these leagues are daily. Two things keep costing the user points:

1. **Forgetting to set the lineup.** Yahoo's "Start Active Players" button (for a day or a
   week) is sometimes not pressed, so bench players with games sit while slots stay empty or
   hold players with no game.
2. **Late scratches.** Example: Victor Wembanyama was Questionable, the user started him (too
   good to bench) and went to sleep; he was ruled out, the slot scored nothing, and a bench
   player who played could have filled it.

NBA games happen during the user's night (Europe), so the user can't fix either by hand.
The agent runs on the user's MacBook around the clock and sets lineups on their behalf. It
uses the user's Claude subscription for the judgment calls. Yahoo has no usable API, so it
drives Yahoo through a browser (scraping), as the user's existing `h2h-advisor` plugin does.

Success: no H2H slot ever scores nothing when a bench player who played could have filled it,
and no roto top-100 player sits on a day he plays, without the user doing anything.

## Goals

- Set every league's lineup every day, in both accounts, with no input from the user.
- Before each game tips off, re-check the players in that game and swap out anyone ruled out
  for a bench player whose game hasn't started yet.
- H2H: every active slot that can hold a player with a game holds one. When more players have
  games than there are slots, choose the ones who fit the league's build best (Claude decides).
- Roto: top-100 players always start when they have a game. Others start only while games
  pace allows (see Roto rules).
- Take instructions from the user in plain language ("bench X tonight", "rest Y in roto this
  week") and keep them as notes that the nightly runs follow.
- Tell the user what happened: a morning summary, plus an alert when something needs them.

## Non-goals

- Adds, drops, waiver claims, trades, FAB bids: never. IL moves only as a one-for-one swap
  (see `2026-11-29-il-swaps-design.md`). Not even as a suggestion
  flow. (`h2h-advisor` already gives add/drop advice; this agent only sets lineups.)
- Leagues on platforms other than Yahoo; sports other than NBA.
- Running anywhere other than the user's laptop (no cloud).

## Anti-goals (failure even if it "works")

- Any request to Yahoo that adds, drops, trades, claims, or changes anything other than the
  lineup. One such request is a critical failure.
- Leaving an H2H slot empty, or holding a player with no game, when a legal swap existed.
- Moving a player who is already locked (game started), or a move Yahoo rejects, repeated
  in a loop.
- Silently doing nothing: if the agent can't run (logged out, laptop asleep, Claude
  unreachable), the user must find out, not discover it from the standings.
- Burning the user's Claude subscription on decisions that need no judgment.

## Constraints and facts found

- **Leagues (H2H account)**, from `h2h-advisor` discovery (`docs/discovery.md` in
  `~/Project-Repositories/Personal/h2h-advisor`): 51006 (Head-to-Head One Win), 210011, 250013,
  57007, 59008 (Head-to-Head Categories). All 9-cat, team "Team 1", weekly deadline
  "Daily - Today" (each player locks at his own game's start; today's lineup is editable until
  then). Roster slots: `PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL` (51006, 210011, 250013) or
  `PG, SG, G, SF, PF, F, C, Util, BN×5, IL` (57007, 59008). Team ids differ per league; read
  them from `GET /nba` (home page), never hard-code.
- **Roto account leagues**: not yet discovered. The agent must discover them the same way
  (home page) and read each league's settings: scoring type, lineup deadline (it may be
  "Daily - Tomorrow", which removes same-day late swaps for that league), and the
  games-played limits per position.
- **The lineup write.** Team page `GET /nba/{league}/{team}[?date=YYYY-MM-DD]` contains
  `form#roster-edit-form`, `method=post`, `action=/nba/{league}/{team}/editroster`. Fields:
  one `<select name="<yahoo player id>">` per roster player whose `<option>`s are exactly the
  slots that player may go to (for example `PG, SG, G, Util, BN`), plus hidden `date`,
  `stat1`, `stat2`, `crumb` (CSRF token) and `jsubmit=Save Changes`. A locked player has no
  editable select. This POST is the only write the agent ever makes.
- **Status codes** on the team page: `span.ysf-player-status > span[title]` with `O`, `D`,
  `Q`, `GTD`, `INJ`, `NA`; today's game and tip time in `.ysf-player-detail .ysf-game-status`
  (for example `4:00 am vs SAC`, in the account's display time zone).
- **h2h-advisor** (the user's own project, installed as a Claude Code plugin): a read-only MCP
  server over Yahoo + Basketball Monster (BBM). Tools include `get_roster`,
  `get_projections` (BBM day/ROS), `analyze_week` (category outlook, build in use),
  `get_schedule`, `daily_brief`, and notes. Its builds come from
  `~/.config/h2h-advisor/config.toml` (`build = {strong, punt, weak}` per league, else
  inferred). Its request guard blocks every Yahoo POST, `editroster` included, by design;
  it holds an exclusive lock on its Chrome profile (`~/.local/share/h2h-advisor/chrome-profile`)
  and answers "browser busy" (with cached data) when another process holds it. It is H2H-only;
  it does not know the roto account.
- **Claude**: available headless as `claude -p` on the user's subscription. Subscription
  usage limits are shared with the user's daytime coding, so Claude can be unavailable at
  any hour. Treat every Claude call as possibly failing.
- **The laptop**: macOS. It sleeps on lid close (unless an external display is attached) and
  can sleep on battery. While it sleeps, nothing runs.
- **The user is in Europe**; most tip-offs are between 00:00 and 04:30 local time.

## Approaches considered

- **A. Claude runs everything.** A scheduler starts `claude -p` for every pass and every
  pre-game check; Claude reads, decides and writes. Rejected: if the subscription limit is
  hit or Claude is down at 2am, nothing is set, which is the failure being fixed; it also
  spends the subscription on trivial decisions.
- **B. Watcher + Claude for real choices (chosen).** A small always-on program owns the
  schedule, the Yahoo session, safety and the obvious moves; it calls Claude only at genuine
  choice points and validates Claude's answer before writing. If Claude doesn't answer, a
  deterministic fallback lineup is used, so no slot is left empty.
- **C. Rules only.** No Claude at night. Rejected: overflow days (more players with games than
  slots) would be decided by a formula instead of build-aware judgment, which the user
  explicitly wants from Claude.

The user picked B.

## Design

### Pieces

1. **Watcher daemon** (Python, a macOS LaunchAgent with KeepAlive, starts at login, restarted
   on crash). Owns the clock, both browser sessions, the lineup engine, the write guard, the
   log and notifications.
2. **Two dedicated Chrome profiles**, one per Yahoo account (`h2h`, `roto`), separate from
   the user's personal profile and from h2h-advisor's. The user logs into each once with a
   `login <account>` command that opens a plain Chrome window on that profile (same method as
   h2h-advisor). Reason: no account switching at night; both accounts can be served in the
   same window; the user's personal browser is never touched.
3. **Lineup engine**: deterministic rules plus the fallback lineup; decides when a choice
   point needs Claude.
4. **Claude adviser**: the watcher runs `claude -p` with a situation packet and a required
   JSON answer. Claude may call h2h-advisor's read-only tools (projections, week outlook,
   build) for H2H leagues and reads the agent's notes. It never gets write tools.
5. **Notes + chat interface**: a Claude Code skill/MCP in this repo so the user can talk to
   Claude ("bench Wolf tonight in League 2", "what did you do last night?", "status").
   Notes are stored in a local file the daemon reads.

### Schedule (per day, local time)

- **Day passes** at 12:00 and 20:00 (my call), and once on every wake from sleep or daemon
  start: for every league in both accounts, read today's roster and set today's lineup. Also
  pre-set the next 2 days (`?date=`) as a safety net in case the laptop is off later (my call).
  The 20:00 pass catches roster changes the user made during the day (adds/drops by hand).
- **Pre-game checks**: for each distinct tip time that involves any rostered player in any
  league, check at T-60, T-25 and T-5 minutes (my call; NBA teams file inactive lists around
  30 minutes before tip). Each check re-reads only the affected leagues.
- A morning summary is written once the last game of the night has tipped off.

### Lineup rules

Definitions: a player **can play today** if his team has a game today that hasn't started,
his status isn't `O`, `INJ` or `NA`, and no active note benches him. `Q`, `GTD`, `D` players
can play (they start, and the pre-game checks cover them).

**H2H**
- Maximise the number of active slots holding a player who can play (a bipartite matching of
  players to slots using each player's allowed slots from his `<select>`).
- If more players can play than there are slots (overflow), Claude picks which to start
  for the league's build. Fallback when Claude fails: BBM day value if h2h-advisor has it
  cached, else Yahoo current rank.
- Placement for later swaps: among equally good lineups, put players with an uncertain
  status (`Q`, `GTD`, `D`) and early tip times in slots that bench players with later games
  are allowed to take, so a late scratch can still be covered (builder decides how).
- Pre-game check: if a starter in that game is now `O`/`INJ`/inactive, or a starter has no
  game, swap in the best bench player whose game hasn't started and who's eligible for the
  freed slot (directly or via a chain of moves among unlocked players). One obvious
  candidate: rules decide. Several: Claude decides, with the fallback as above.

**Roto**
- **Top-100 players** (Yahoo current-season rank; Yahoo preseason rank for the first 3
  weeks of the season, my call) always start when they can play, handled exactly like H2H,
  including late-scratch swaps.
- **Other players** start only while the team is on pace: for the position (slot type) in
  question, games played so far ÷ games limit ≤ share of the season elapsed (plus a small
  tolerance). When ahead of pace, bench the lowest-ranked non-top-100 players until back on
  pace. Claude makes the marginal calls (who to sit when ahead of pace, who to start on a
  thin night); the pace rule is the fallback.
- Late in the season, when the remaining games limit at a slot type is lower than the games
  available, prefer the higher-ranked players (Claude call, rule fallback by rank).

**Both**
- IL / IL+ change only as a one-for-one swap: an out player Yahoo lets go to IL takes the slot
  of a player there who is no longer out, in the same save (`2026-11-29-il-swaps-design.md`).
- If Yahoo shows the roster as illegal (for example an IL player who is healthy again) and no
  swap fixes it, lineup edits may be blocked: alert the user, since only an add/drop fixes it.
- Notes override rules: `bench` (player, league or all, until), `start` (force start when he
  can play), and free-text guidance passed to Claude. A note's default expiry is the end of
  the current day for "tonight"-type instructions, otherwise 2 weeks (Claude sets `until`
  from what the user said).
- **Manual changes on Yahoo (user decided).** For each league and date, the agent stores
  the last lineup it saved. On every later pass it compares Yahoo's lineup with that one:
  - **Kept for that date:** if the user benched a player who can play, or started a player
    the agent had benched, it's treated as a deliberate choice and isn't undone.
  - **Still fixed:** empty slots, slots holding a player with no game, and late scratches
    (`O`/`INJ`/inactive) are fixed even in slots the user set by hand.
  - If no lineup was saved yet for that date, there's nothing to compare against, so the
    rules apply in full. This is rare, because the day passes pre-set each date 2 days
    ahead, so there's usually a saved lineup before the user touches that day.
  - The summary lists the manual choices it kept.
- Note stores (my call): this agent has its own notes file with lineup-specific kinds.
  h2h-advisor's notes (`keep`, `drop_first`) are about adds and drops, not lineups, so the
  two stores stay separate and neither tool depends on the other's file. The chat skill's
  description covers lineup phrasing ("sit", "bench", "start", "rest") so those
  instructions reach this agent, not h2h-advisor.

### Claude calls

- Only at choice points: overflow, several late-swap candidates, roto marginal calls, or an
  active free-text note that applies.
- The watcher sends a situation packet (league, scoring type, slots, players with eligible
  slots, status, tip times, locked flags, ranks, relevant notes; for roto the pace numbers)
  and asks for a JSON lineup plus a one-line reason per move. Claude may call h2h-advisor's
  read-only tools for H2H builds and projections.
- Timeout: 3 minutes for day passes, 90 seconds for pre-game checks (my call). On timeout,
  error, usage limit or invalid answer, use the fallback and note it in the summary.
- Usage budget (my call). H2H overflow is the normal case, not a rare one: 13–15 players
  for 10–12 active slots. So:
  - **One batched call per account per day pass** covers all of that account's leagues.
  - **Each league's decision for a date is cached** and reused by later passes unless its
    inputs change materially: a player's status changes, the roster changes, a relevant note
    is added or removed, or a player's game is postponed.
  - **Pre-set future days use the rules-only fallback.** They're a safety net, and the day
    passes on that date redo them with Claude.
  - **Pre-game swaps call Claude only when there are several candidates.**
  - That's about 2–6 calls on a normal day. A configurable daily cap (default 20) switches
    the agent to rules-only once reached.
  - Model: configurable, defaulting to Sonnet 5.5 (`claude-sonnet-5-5`) for speed and lower
    usage.

### Safety (the write guard)

- Every request from the agent's browser goes through an allow-list guard, modelled on
  h2h-advisor's `browser/guard.py`: `GET`/`HEAD` to Yahoo Fantasy pages, plus `POST` to
  exactly `/nba/{league}/{team}/editroster` for the user's own team ids. Everything else is
  aborted and logged. `GET` to add, drop, trade, waiver and claim pages is denied too.
- Before submitting: the lineup is checked against the page just read (every player in a slot
  from his own `<select>` options, slot counts match, no locked player moved, form fields
  posted unchanged apart from the selects), then submitted, then the page is re-read to
  confirm Yahoo saved it. A rejected save is retried once after a fresh read, then alerted,
  never looped.
- Cap on lineup writes per league per day (builder picks a sane number) as a runaway brake.
- **Shadow mode first** (my call): the first few nights the agent only logs and reports what
  it would have done. The user switches it to live with one command.
- Polite pacing like h2h-advisor (random 4–9 s delays, daily page caps) to avoid Yahoo
  flagging the account; stop and alert on captcha or login redirect.

### Telling the user

- **Log**: every pass, every decision and its reason, every write, in a local log.
- **Morning summary** (my call): a short local Markdown/HTML file per day plus a macOS
  notification: what was set in each league, late swaps made, Claude calls vs fallbacks, and
  anything that went wrong.
- **Alerts** (macOS notification, immediately): logged out of an account, captcha,
  guard block, roster illegal, laptop on battery or about to sleep before the first game,
  Claude failing repeatedly.
- **Chat**: in Claude Code the user can ask "what did you do last night?", "status", or give
  instructions; Claude reads the log and writes notes.

### Keeping the laptop awake

From the evening pass until the last tip of the night, the daemon holds a `caffeinate`
assertion while on AC power. The user must keep the lid open (or use clamshell with an
external display): macOS sleeps on lid close regardless. At the evening pass the agent checks
power state and alerts if it's on battery. On every wake the agent runs a catch-up pass
immediately.

## Left to the builder

- Package layout, language details (Python 3.12 + uv + Playwright driving the installed
  Google Chrome is suggested, to match h2h-advisor), tests and fixtures.
- Whether to reuse h2h-advisor's parsers by vendoring or as a dependency. The agent must not
  depend on h2h-advisor at runtime for its core loop (only Claude uses it, through its tools).
- The exact matching/optimisation algorithm and the chain-swap search.
- Where to get tip times beyond the team page (needed to plan the night's checks).
- Whether to add a second injury source (for example the official NBA injury report) when
  Yahoo's status lags.
- Notes file format and the chat interface's tool names.
- Exact thresholds (pace tolerance, write caps, page caps).
