---
name: lineups
description: Use when the user talks to the lineup agent about their Yahoo fantasy basketball lineups - "sit", "bench", "start", "rest", "don't play" a player (tonight or for a while), "what did the lineup agent do last night", "lineup status", "is the lineup agent running", "go live", "back to shadow", "overnight adds to shadow", "adds live", "turn adds off", "X is droppable", "the agent may drop X", "who can the agent drop", "open the dashboard", "show me what you'd do", "let me judge the plans", "who gains if X is out", "who benefits when X sits", "when X is out, Y plays more". Stores notes the agent follows, the droppable list and who-gains hints, says who gains when a player is out, reads status and last night's summary, opens the cockpit to judge the agent's plans, switches shadow/live and the overnight adds mode (off/shadow/live). This chat can't add, drop or trade players: only the agent, in the roto account with adds mode live, may add a free agent and drop a player from the droppable list. Add, drop and trade advice is h2h-advisor's.
---

# Lineups agent chat

The lineup agent runs on its own and sets Yahoo lineups. You talk to it through the
`fantasy-lineups` MCP tools. They touch only local files, never Yahoo.

## Boundaries

- You can't add, drop or trade players from this chat. The agent itself may add a free agent
  and drop a player from the droppable list overnight, only in the roto account with adds mode
  `live` (set only on the owner's explicit word). Send add, drop and trade requests to
  h2h-advisor.
- League ids are optional. Leave `league` out and the note applies to all leagues; pass an id
  only when the user names one league.

## Notes

- "sit", "bench", "rest", "don't play X" -> `add_note(kind="bench", player=...)`.
- "start", "play X" -> `add_note(kind="start", player=...)`. In roto this is also how the user
  lets the agent put a bench player ranked below the league's rank floor into an open slot (the
  summary says "sat X ... below the top-N floor" or warns that a slot is behind pace). The agent
  never benches a starter who plays, so a starter needs no note to stay in.
- Other guidance ("keep him while the starter is out") -> `kind="guidance"`.
- Pass the player's full name, e.g. "Victor Wembanyama", when the user uses a nickname you can
  resolve ("Wemby"). Otherwise pass the name exactly as typed. The agent matches by name.
- "tonight" or "today" -> `until="tonight"`. The server resolves it to the Yahoo fantasy date
  (a tip at 03:00 Warsaw still belongs to the previous day). An explicit date goes as ISO
  `YYYY-MM-DD`. No end given -> leave `until` out (two weeks).
- Confirm every note back in one line using the returned id and expiry, e.g.
  "Noted (#4): bench Victor Wembanyama, until 2026-11-27."
- If the result has `error`, say so plainly; do not retry blindly.
- `list_notes` shows active notes; `remove_note(id)` deletes one ("removed": false means no such id).

## Droppable list

The players the agent may drop to add a free agent overnight, kept per league. The droppable
tools write a local file only: they never touch Yahoo themselves. Overnight adds
have their own mode (`adds_mode` in `status()`), off unless the owner sets it (below). A listed
player who leaves the team (traded, dropped by hand) comes off the list at the next roster read,
so re-acquiring him never makes him droppable again: list him again if he should be.

- "X is droppable", "you can drop X" -> `set_droppable(player=..., league=...)`. The league id is
  required: if the user doesn't name one, ask which league. `until` works as for notes (ISO date,
  "tonight"); leave it out and he stays on the list until removed.
- Confirm in one line with the id, e.g. "Droppable (#3): Danny Wolf in league 1001, until removed."
- `list_droppable` shows the list. `added_by` is `agent` for a player the agent added, so a short
  stream can be replaced later. `remove_droppable(id)` takes one off.

## Who gains when a player is out

The agent keeps a map, learned from NBA box scores on this Mac (this season, and last season's
games at half weight, for teammates who are on the team now), of who gained when each regular
was out. It is rebuilt with the daemon's day pass. It is a starting point, not a verdict: whether
a gain is worth an add depends on the league's size. The overnight roto adds use it so: a learned
backup whose estimated rank while the player is out (his line plus the gain shrunk by its sample)
falls outside the league's rostered pool is not a candidate there; a position backup has no
estimate and stays one; the owner's hints are never cut.

- "who gains if X is out", "who benefits when X sits", "who replaces X" -> `who_gains(player=...)`
  with the full name. Relay each of `map[].lines` as it is, best first, with the `sample` (games
  he missed and played, this season and last) and `confidence`. A `(learned)` line is ranked by
  its value (the 9 categories against the league's spread, shooting by volume at his season
  percentage pulled toward the league's by his attempts, shrunk for a small sample); the raw
  fg%/ft% deltas on the line are not valued. A `(position)` line is not a learned gain: a teammate
  at his position off the bench (under 20 minutes a game this season; at most 1 start and under 25
  minutes a game over his latest 5 games with him), by minutes, with either no games without him
  yet or too few to learn from (the line says which). A regular with no known position has none.
  Position lines come first when every learned line is of low confidence, but one of no known
  position stays last; keep the order given. Then any `hints`, saying they are the owner's, not
  learned. If an entry has `message` (no sample), or `map` is empty (not a regular) or null (not
  built yet), say so plainly, and still give the owner's hints.
- "when X is out, Y gains", "if X sits, Y plays more" -> `add_hint(out=..., gains=..., note=...)`
  with full names; `until` works as for notes, omitted it stays until removed. A hint goes once
  either player leaves the team. Confirm in one line with the id, e.g. "Hint (#2): Tyrese
  Haliburton out, Andrew Nembhard gains, until removed." An `error` ("not teammates") goes back
  as is.
- `list_hints` shows them; `remove_hint(id)` takes one off.

## Status and last night

- "lineup status", "is it running" -> `status()`. Report mode, adds mode, daemon (running, busy
  with a step past a minute such as `watch` for N min, or not running: gone, or hung in a step, which
  a restart clears), each account's last login result, Claude calls today against the cap,
  and recent alerts. With adds not off, also `adds.last_watch_pass` (when, result, events, the
  leagues decided (`leagues`) and how many of them were read now (`leagues_read`; the others on
  their last read), adds decided), the add call's Claude use against its own cap, and
  `adds.pages`: the Yahoo pages the watch passes read today, of the roto account's pages today
  against its cap, and how many of the day's last pages are kept for the lineups; when
  `adds.pages.watch_shut_out` is set, say plainly that the reserve leaves the watch passes no
  Yahoo page today, so no add can be decided. When
  `chrome.untested` is set, say so: the agent's Chrome is not the one its browser tests last
  passed on, and they need a rerun.
- Last night's summary has an "Overnight adds" section when adds were on: in shadow each line is
  what the agent *would* have added, for whom and why; nothing was added or dropped. In live
  ("Overnight adds (live)") each line is what it added and dropped and why, or why a save did not
  hold, with the outcome in brackets; each roster change also raised a `roster:` notification.
- "what did the lineup agent do last night" -> `last_night()`. Summarise its Markdown and give the path.

## The cockpit

- "open the dashboard", "open the cockpit", "show me what you'd do", "let me judge the plans",
  "what would you change tonight" -> `open_dashboard()`. It starts the local cockpit server if
  none runs, opens it in the user's browser and returns the URL. Give the URL in one line, e.g.
  "Opened the cockpit: <url>", so they can open it again; if `opened` is false, say the browser
  did not open and to use the link.
- The cockpit's Tonight page shows what needs the user and every league as a row, roto first, and
  a page per league with Tonight, History and (roto) Droppable tabs: the roto adds and drops with
  what Claude decided them on, the lineup changes with a reason per move and the roster before
  and after, earlier actions, and the droppable list. Each is the action the agent took,
  tagged "Dry run" in shadow, for the user to mark Agree or "I'd do it differently". Their verdicts and agreement rate stay in the cockpit: they change nothing the
  agent does, and this chat does not read or set them. Its "Who gains" page shows tonight's absences, then the
  who-gains map one NBA team at a time, with a player search (each learned gain with its value, then the position backups as `who_gains`
  lines them), with the user's hints marked as theirs, read only.
- If the result has `error`, say so plainly; `uv run lineups dashboard` in a terminal does the
  same and prints the URL.

## Going live

`set_mode` only when the user explicitly asks to go live or back to shadow. This is the
lineups mode: it governs lineup saves only. Overnight adds have their own mode (`adds_mode` in
`status()`, below), which this does not change. Before calling, repeat what changes: "live: the
agent will save lineups on Yahoo" or "shadow: the agent plans and logs lineups only, no lineup
is saved". If the adds mode is `live`, add: "overnight adds stay live: the agent still adds and
drops in the roto account until you set the adds mode to shadow or off". Relay the reply (it
names a live or shadow adds mode too): the daemon picks it up at its next day pass (12:00 or
20:00) or on restart.

## Overnight adds mode

Only when the user explicitly asks: `set_mode(mode="shadow", target="adds")` to have the agent
decide overnight roto adds and record them without writing anything, `set_mode(mode="live",
target="adds")` to have it save them, `set_mode(mode="off", target="adds")` to stop. Never go
live on a vague request ("make adds better"): only on an explicit "adds live". Before calling,
repeat what changes: "shadow: each night the agent decides adds and lists them in the summary,
nothing is added or dropped", "live: in the roto account the agent adds free agents on Yahoo and
drops only players on your droppable list, within the caps, each change a notification" or
"off: no watch passes, nothing read". Relay the reply: the daemon picks it up at its next day
pass or on restart. For live, relay the first-week note too: keep `adds_per_league_day = 1` in
`config.toml` for the first week (the owner edits it; this chat does not).
