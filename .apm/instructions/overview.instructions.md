---
applyTo: "**"
description: What fantasy-lineups-agent is (the daemon and the plugin) and where its code lives
---

# What this is

Users install fantasy-lineups-agent through `README.md`. These instructions are for changing it.

A macOS daemon that sets Yahoo Fantasy NBA lineups overnight, plus a small Claude Code plugin to
talk to it:

- **The daemon** (`lineups daemon`, installed as a LaunchAgent by `lineups install`) runs day
  passes and pre-game checks, plans each lineup with pure rules, asks `claude -p` only at choice
  points, and saves lineups through a guarded headless Chrome (Playwright) on one dedicated
  profile per Yahoo account (`h2h`, `roto`).
- **The plugin**: an MCP server (`src/lineups_agent/chat_server.py`, declared under
  `mcpServers` in `.claude-plugin/plugin.json`) and the `skills/lineups/` skill. There is no root
  `.mcp.json`: Claude Code would also load it as a project server here, where
  `${CLAUDE_PLUGIN_ROOT}` is unset, and it fails. It reads and writes only local files (notes,
  the droppable list, the who-gains hints, mode, state, summaries, the who-gains map) and never
  touches Yahoo. Its `open_dashboard` tool starts the local cockpit (`dashboard/`).

## Map

| Path | What lives there |
|---|---|
| `cli.py`, `adds_once.py` | `lineups` entry point: login, discover, chat-serve, run-once, adds-once (the supervised roto add/drop, never run by the daemon), daemon, status, dashboard, mode, adds-mode, adds-replay, notes, droppable, install. |
| `daemon.py`, `scheduler.py` | The always-on loop and when to run: day passes, pre-game checks, adds watch passes (`next_watch`), the lineup pass of a league a live add changed, the night summary, `caffeinate`. Only a live watch pass's roto session carries adds mode `live`; every other session is `off`. |
| `adds_runner.py` | One adds watch pass for the roto account (ADR 0002): signals, events, Yahoo's Transaction Trends, FA lists, `decide_add` (with the league's category standings, `parse_standings` of the classic view, read only for an add call, once a night per league: its `Yahoo standings` health line, #134), the night's recording and `replay`. In `live` it hands each validated decision to `adds_writer.LiveWriter` (`expect_add_drop` + `submit_add_drop`, the `adds:<league>` counter, `added_by: agent`), unless a lineup check is due. |
| `runner.py` | One pass for one account: fetch, plan, ask Claude once, validate, write, verify. |
| `engine/` | Pure logic: `matching` (players to slots), `h2h` and `roto` planners, `eligibility`, `manual` (kept user changes), `notes`, `droppable` (players the roto adds may drop, ADR 0002; retired once they leave the team), `events` (NBA box scores to events, posts linked to players; a `starter_out`'s backups ranked and kept as the map's, `impact.listed`; `rostered_out`, a regular Yahoo shows out on the roto roster, with his map entry: learned gains, then position backups), `may_miss` (a regular who may miss his team's next games, raised by the injury report's Out/Doubtful for his next game or a read X account's post whose part of a sentence about him holds an injury word and no word that he plays, standing across nights in the state DB until he plays, the report clears or drops him, or 14 days pass; shown in the cockpit and summary, and an event of the add decisions), `window` (#148: the next `absence_games` games an absence with a may_miss behind it, or a starter_out the report still lists out, is judged over, cut where the report names his return; a candidate's games in it, and each slot type's games-played pace against Max Games Played), `impact` (who gains when a player is out, from this season's box scores and last season's at half weight; `standing_map`, every regular's, ranked by 9-cat value shrunk by sample, then teammates at his position with no learned gain), `hints` (the owner's "X out, Y gains", gone once either leaves the team), `adds` (candidates and droppable rows for an add; the league-size cut: a learned backup's estimated rank with the gain shrunk by sample against teams × spots outside IL, a position backup unestimated, hints never cut), `trends` (who is trending across Yahoo: `trending` events), `validate` (last check before a save, `validate_add` for an add: a window add needs a game in its window and cites its absence's source, plus a fetched page when only a post raised it). |
| `adviser/` | The packet Claude sees and the headless `claude -p` call. Any failure returns `None` and the rules decide. `adds.decide_add`: one roto league's add decision (Claude with web search, then `validate_add`). |
| `signals/` | Read-only sources for adds, each GET-only on pinned hosts (`http.get_json`, `get_bytes`): `nba_live` (scoreboard, box scores; origin after the CDN's first 403), `nba_history` (this season's and last season's box scores, backfilled; `status` shows last season's progress), `nba_injuries` (the NBA's official injury report, a PDF read with pypdf into rows, at most hourly, kept in state; its own source-health line), `posts` (the one post-source seam: `collect` gives each source's `health` line with its posts, recorded per pass for `status` and the cockpit) over `x_api` (news accounts through recent searches split under X's 512-character limit), `bluesky` and `social` (Reddit through ScrapeCreators). |
| `yahoo/urls.py`, `yahoo/parsers.py` | Yahoo URLs; HTML in, models out, no I/O. |
| `browser/guard.py` + `guard_rules.toml` | **The write guard.** A pure decision for every outgoing request. Deny by default; two POST shapes allowed: the own-team lineup save, and the roto add/drop (`[add_drop_post]`) only in adds mode `live`, only for the pair the session registered. |
| `browser/session.py`, `browser/login.py` | Guarded session per account profile, 4–9 s pacing, daily page cap, `submit_lineup` and `expect_add_drop` + `submit_add_drop`; the plain login window. |
| `browser/bbm_guard.py` + `bbm_guard_rules.toml` | The `bbm` profile's own guard (#75, ported from h2h-advisor): GET on Basketball Monster only, plus the approved projection postback on its two projection pages. It never allows a Yahoo host, and the Yahoo profiles' guard never allows BBM. |
| `bbm/` | Basketball Monster's projections for the roto adds: `urls`, `parsers` (HTML in, `BbmPage` out), `identity` (Yahoo player to BBM row by name and team), `source` (one page read as asked, postbacks only where it differs), `reader` (a watch pass's read, only for an add call, each page at most hourly, cached in state; `login:bbm` when logged out; `health`, its line in the night's source health). |
| `gains_map.py` | The who-gains map, in the history store's file: each regular's top 5 teammates by 9-cat value shrunk by sample, then up to 2 bench players at his position (under 20 minutes a game this season; at most 1 start and under 25 minutes a game over their latest 5 games with him) with no learned gain, rebuilt whole after a day pass's backfill that added finals (or while empty), read by the chat's `who_gains`. |
| `state.py`, `notify.py`, `power.py` | SQLite state (saved lineups, Claude cache, counters, events, alert throttle, the cockpit's verdicts, the standing `may_miss`es); alerts (`roster:` for each add/drop) and summaries; `pmset`/`caffeinate`. |
| `chat_server.py`, `skills/lineups/` | The plugin: MCP tools and the chat skill. |
| `dashboard/` | The cockpit (ADR 0003): `model` (events, verdicts, league settings, the droppable list and status to one view per league; the who-gains map and the owner's hints to the "Who gains" page; pure), `render` (escaped HTML), `server` (on-demand 127.0.0.1 server, token then cookie, idle exit), `launch` (reuse or start detached; `lineups dashboard`, `open_dashboard`). Local state only; the owner's verdicts in `verdicts`. |
| `config.py`, `paths.py` | `config.toml` loading (`[adds]` has its own mode, `off` by default); every path hangs off `paths.home()` (`LINEUPS_AGENT_HOME`). |
| `scripts/sanitize_fixture.py`, `fixture_sanitize.py` | Strips scripts, tokens, emails and league, team and manager names from a saved page before it becomes a fixture; the watch passes record the pages they read through it too. |
