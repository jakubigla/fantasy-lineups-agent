<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/banner-dark.svg">
    <img alt="fantasy-lineups: your Yahoo Fantasy NBA lineups, set overnight by Claude" src="docs/assets/readme/banner-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <img alt="version 0.5.0" src="https://img.shields.io/badge/version-0.5.0-0f766e?style=flat-square">
  <img alt="Claude Code plugin" src="https://img.shields.io/badge/Claude_Code-plugin-d97757?style=flat-square&logo=claude&logoColor=white">
  <img alt="macOS LaunchAgent" src="https://img.shields.io/badge/macOS-LaunchAgent-555555?style=flat-square&logo=apple&logoColor=white">
  <img alt="lineup moves, opt-in roto adds" src="https://img.shields.io/badge/Yahoo-lineup_moves_%2B_opt--in_roto_adds-15803d?style=flat-square">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776ab?style=flat-square&logo=python&logoColor=white">
</p>

<p align="center">
  A small daemon for your Mac that keeps your Yahoo Fantasy NBA lineups set while you sleep.<br>
  It reads your teams, starts every player who has a game, swaps out late scratches before tip-off,<br>
  and asks Claude only for the judgment calls. <b>It only ever moves players between active slots and the bench, and swaps an out player into IL for one coming back. In your roto account, and only if you turn adds on, it may also add a free agent for a player you marked droppable.</b>
</p>

<p align="center">
  <a href="#quick-start"><b>Quick start</b></a> ·
  <a href="#shadow-first">Shadow first</a> ·
  <a href="#talk-to-it">Talk to it</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#what-it-will-never-do">What it will never do</a>
</p>

## Why

NBA games tip off during a European night. Two things keep costing points:

1. **Forgetting to set the lineup.** Bench players with games sit while active slots stay empty or
   hold players with no game.
2. **Late scratches.** A questionable star is started, gets ruled out after you went to bed, and
   the slot scores nothing while a bench player who played could have filled it.

fantasy-lineups fixes both without you doing anything. It runs on your Mac around the clock, sets
every league's lineup in the afternoon and evening, and re-checks each game 60, 25 and 5 minutes
before tip-off.

## Quick start

On a Mac with Google Chrome, [uv](https://docs.astral.sh/uv/) and the `claude` CLI logged in on
your Claude subscription:

**1.** Put the repository somewhere permanent, for example `~/Code/fantasy-lineups-agent`. The
LaunchAgent runs from that folder, so do not move it afterwards.

**2.** Log in to Yahoo, once per account, in the Chrome window that opens. Quit that Chrome with
**Cmd+Q** when you are done:

```sh
uv sync
uv run lineups login h2h      # the Yahoo account with your head-to-head leagues
uv run lineups login roto     # the Yahoo account with your rotisserie leagues
```

**3.** Install the chat plugin and the daemon:

```sh
claude plugin marketplace add ~/Code/fantasy-lineups-agent
claude plugin install fantasy-lineups@fantasy-lineups
uv run lineups install
```

**4.** Check what it would do tonight: `uv run lineups run-once`. It starts in **shadow mode** and
writes nothing until you tell it to go live.

## Prerequisites

- **macOS.** The daemon is a LaunchAgent, and power handling uses `pmset` and `caffeinate`.
- **Google Chrome** in `/Applications`. The agent drives your installed Chrome, on profiles of its
  own, so there is no Playwright browser to download.
- **[uv](https://docs.astral.sh/uv/).** It installs Python 3.12 and the dependencies.
- **The `claude` CLI**, logged in on your Claude subscription. Judgment calls run `claude -p`.
- **Yahoo Fantasy NBA**: one account for head-to-head leagues (`h2h`) and one for rotisserie
  leagues (`roto`), with daily lineups.
- **Optional: [h2h-advisor](https://github.com/jakubigla/h2h-advisor).** When it is installed,
  Claude can use its read-only tools for H2H builds. Roto never needs it: players are ordered
  by Yahoo's season and last-14-days per-game ranks.

## Shadow first

The agent starts in shadow mode: it plans everything but writes nothing. See what it would do:

```sh
uv run lineups run-once            # both accounts; or --account h2h|roto
```

You get one row per league and date: the moves (`Name: FROM→TO`), choices of yours it kept,
problems, whether Claude or the rules fallback decided, and shadow/LIVE. Each night also leaves a
summary in `<data>/summaries`. When the plans look right, run `uv run lineups mode live` or ask
Claude to *"go live"*.

`run-once` writes only when the mode is live and you pass `--live-ok`. It shares the daily Claude
cap (20 calls) and the 6-hour alert de-dupe with the daemon, so a manual run uses up part of the
day's budget.

`uv run lineups status` shows the mode, daemon heartbeat, logins, the Chrome the sessions run
(and whether the browser tests passed on it) and recent alerts. The daemon reads as `running`,
`busy: <step> for N min` once a step has run over a minute (such as fetching the season's box
scores after a restart), or `not running`: gone, or hung in one step for longer than a whole
day's Yahoo pages could take (`[limits]`, at least two hours), which a restart clears.

## Judge it in the cockpit

The cockpit is a local page where you judge the agent league by league: every add, drop and
lineup change it made, and whether you'd have done it. In shadow mode it does everything but the
Yahoo step, so each action shows the same way, tagged **Dry run**; in live mode it reads **On
Yahoo**, **Yahoo rejected**, **Unconfirmed** (an add Yahoo may have kept) or **Not sent**, with
Yahoo's reason. Ask Claude to *"open the dashboard"*, or run:

```sh
uv run lineups dashboard             # opens your browser; --no-open prints the URL
```

- **Tonight (home):** a top bar with the modes, the daemon, Claude calls and Yahoo pages against
  their caps, and any failing source; what needs you (the actions left to judge, with a link to
  the first league to judge, a source down since when, a league it could not read); the night in
  four figures; then every league as a row, roto first, filtered by All, Roto, H2H or To judge:
  the night's add or why there was none, the next lineup change, and what is left to judge.
  Leagues with nothing tonight are dimmed.
- **A league's page:** tabs for Tonight, History and (roto) Droppable, with the adds used against
  the cap, the last pass and the droppable list beside them. Tonight: for roto, each add as a
  card (the player in against the player out, with their ranks, % rostered, status and news,
  Claude's reason and the sources it cited, and what it acted on folded underneath), and why
  the watch passes that added nobody did not, each reason once; then the lineup changes with a reason per move, the problems the last pass raised
  (rank floor, games-played pace) and the whole roster folded. History: earlier actions, newest
  first, each folded with its outcome. Press **Agree** or **I'd do it differently**, with an
  optional note, on any action. A lineup the agent changes after you judged it comes back as a
  new card.
- **Who gains** (in the top bar): tonight's absences first (each linked to its team's map,
  yours marked), then one NBA team at a time, picked from the team links, or a search for any
  player across the map. For each regular, most games missed first, the
  teammates who gained most when he was out, by value (their 9-cat gain shrunk by its sample,
  the unshrunk value on hover), with minutes and the 9 categories, the games without and with
  him this season and last, and the confidence; then his position backups, each with its line
  as `who_gains` gives it (first when every learned gain is of low confidence); your hints
  beside them, marked as yours. Read only; a map not built yet says so.

At the top: the mode, the daemon, both logins, Claude calls and Yahoo pages used today, and only
the alerts you must act on. The page is served from your Mac only (127.0.0.1, opened by a private
link), works offline, never touches Yahoo, and stops after two hours unused. Your verdicts are kept
in the local state DB and change nothing the agent does.

## Talk to it

The `fantasy-lineups` plugin lets you talk to the agent from any Claude Code session. Its tools
touch only local files, never Yahoo.

- *"Rest Wemby tonight."* / *"Bench Danny Wolf in my big league until Sunday."*
- *"Start him again from tomorrow."*
- *"Prefer rest on back-to-backs."* (free-text guidance Claude reads at its next decision)
- *"What did the lineup agent do last night?"*
- *"Lineup status."* / *"Is the lineup agent running?"*
- *"Go live."* / *"Back to shadow."*
- *"Open the dashboard."* / *"Show me what you'd do."*
- *"Who gains if Wendell Carter Jr. is out?"* / *"When Haliburton is out, Nembhard gains."*

| Tool | What it does |
|---|---|
| `add_note` | Store a `bench`, `start` or `guidance` note, for one league or all, until a date |
| `list_notes` | The notes that still count today |
| `remove_note` | Forget one note |
| `status` | Mode, daemon heartbeat, last login per account, Claude calls today, the sessions' Chrome against the tested one, alerts (24 h) |
| `last_night` | The latest nightly summary |
| `set_mode` | Switch between `shadow` and `live`, only when you ask; with `target="adds"`, overnight adds `off`, `shadow` or `live` |
| `open_dashboard` | Open the cockpit in your browser (starting its local server if needed) and return its URL |
| `who_gains` | Who gained when a regular was out, best first by 9-cat value shrunk by sample, from this season's box scores and last season's at half weight, then up to 2 bench teammates at his position (under 20 minutes a game this season; at most 1 start and under 25 minutes a game over their latest 5 games with him) with no learned gain (no games without him yet, or too few to learn from), with his sample, its confidence, and your hints |
| `add_hint`, `list_hints`, `remove_hint` | Your own "X out, Y gains", shown beside the learned ones until either player leaves the team |

Notes work from the terminal too:

```sh
uv run lineups notes add bench "Danny Wolf" --league 57007 --until tonight
uv run lineups notes add start "Some Player" --until 2026-12-01 --text "back from injury"
uv run lineups notes add guidance --text "prefer rest on back-to-backs"
uv run lineups notes list
uv run lineups notes remove 3
```

Notes expire after two weeks unless you give `--until`. "Tonight" means the Yahoo fantasy date, so
a 03:00 tip in Europe still belongs to the previous day.

## Why fantasy-lineups

<table>
  <tr>
    <td width="33%" valign="top"><b>🛡️ Lineup moves, opt-in adds</b><br><sub>A request guard allows Yahoo reads and two writes: the roster form for your own team, with every field checked, and, only with roto adds set to live, the one add/drop the agent just validated. Trades, claims, FAB bids and any other add or drop are blocked before they leave the browser.</sub></td>
    <td width="33%" valign="top"><b>🌙 Late-scratch swaps</b><br><sub>Checks each game 60, 25 and 5 minutes before tip-off and swaps a ruled-out starter for a bench player whose game has not started.</sub></td>
    <td width="33%" valign="top"><b>🧠 Claude only when it matters</b><br><sub>Rules fill the slots. Claude picks only when more bench players can play than there are open slots, about 2–6 calls a day, with a daily cap and a rules fallback.</sub></td>
  </tr>
  <tr>
    <td valign="top"><b>📊 H2H and roto</b><br><sub>It never benches a starter who plays: it only fills slots left empty or held by a player with no game or ruled out. H2H: every such slot that a bench player with a game can take gets one. Roto: top-100 bench players fill first; the rest go by form (season and last-14-days rank), those below a floor sized by the league (0.75 × teams × active slots, never under 100) never fill a slot (except a player an add brought in, on his first day on the roster), and the others fill while the games-played pace allows.</sub></td>
    <td valign="top"><b>✋ Respects your choices</b><br><sub>Your starters stay in. If you bench or start someone by hand, it keeps that for the day. When a starter it covered for can play again, he gets his slot back.</sub></td>
    <td valign="top"><b>👀 Shadow first</b><br><sub>Plans and reports without writing until you switch to live. Each save is re-read to confirm Yahoo kept it, and a cap on writes per league per day stops a runaway.</sub></td>
  </tr>
  <tr>
    <td valign="top"><b>🔕 Quiet</b><br><sub>A notification only when you must act: logged out, a blocked request, a crash, or on battery at night. Everything else waits in <code>status</code> and the nightly summary.</sub></td>
    <td valign="top"><b>🐢 Polite to Yahoo</b><br><sub>One page at a time, 4–9 s between loads, at most 400 page loads a day. On a login page or captcha it stops and tells you.</sub></td>
    <td valign="top"><b>🏠 Local</b><br><sub>Runs on your Mac. Cookies, state, notes and logs stay there.</sub></td>
  </tr>
</table>

## How it works

```mermaid
flowchart LR
    you["You in Claude Code<br>+ lineups skill"] <-->|"MCP (stdio)"| chat["fantasy-lineups<br>chat server"]
    chat <--> files[("notes · state · summaries")]
    daemon["Daemon<br>(LaunchAgent)"] <--> files
    daemon --> engine["Lineup engine<br>rules · matching · pace"]
    engine -->|"choice points"| claude["claude -p<br>+ h2h-advisor tools"]
    daemon --> chrome["Guarded Chrome<br>h2h and roto profiles"]
    chrome --> yahoo["Yahoo Fantasy NBA"]
```

- **Day passes** at 12:00 and 20:00 (and on every wake or start) read every league in both
  accounts, set today's lineup and pre-set the next two days as a safety net.
- **Pre-game checks** at T-60, T-25 and T-5 for each tip time re-read only the leagues with a
  player in that game.
- **The engine** matches players to slots from each player's own slot options on the page. When
  there is a real choice, it sends one batched packet per account to `claude -p` and asks for a
  JSON lineup. On a timeout, error, usage limit or bad answer, the rules fallback decides.
- **Before every save** the lineup is checked against the page just read: each player only in a
  slot his own options allow, slot counts unchanged, no locked player moved, form fields posted
  untouched apart from the selects. After the save the page is read again to confirm.
- **Power**: on game nights it holds the Mac awake with `caffeinate` and alerts you if it is on
  battery. Keep the lid open and the Mac on AC overnight.

<details>
<summary><b>Configuration</b></summary>

The config lives at `~/.config/fantasy-lineups-agent/config.toml`; data (Chrome profiles, state,
notes, summaries, logs) under `~/.local/share/fantasy-lineups-agent`. If `LINEUPS_AGENT_HOME` is
set, both move under it. Without a config file the defaults apply:

```toml
mode = "shadow"                       # or "live"
local_tz = "Europe/Warsaw"            # your zone: day-pass times, "tonight", summaries
fantasy_day_tz = "America/Los_Angeles"

[claude]
model = "claude-sonnet-5-5"
daily_cap = 20                        # then rules only until tomorrow
day_timeout_s = 180
pregame_timeout_s = 90

[schedule]
day_passes = ["12:00", "20:00"]
presets_days = 2                      # days ahead pre-set with the rules
pregame_offsets_min = [60, 25, 5]

[roto]
top_n = 100                           # always start when they can play
preseason_weeks = 3                   # use Yahoo preseason rank this long
pace_tolerance = 0.03
floor_factor = 0.75                   # rank floor = max(top_n, 0.75 x teams x active slots)
behind_tolerance = 0.05               # report a slot this far behind pace when the floor sits someone

[limits]
writes_per_league_day = 12
yahoo_daily_pages = 400

[league."12345"]
skip = true                           # leave this league alone

[adds]                                # overnight roto free-agent adds (ADR 0002)
mode = "off"                          # "shadow" decides and records, writes nothing; "live" saves
adds_per_league_day = 2               # set 1 for your first week of live
# adds_per_night = 3                  # across leagues; unset: no cap
claude_daily_cap = 10                 # the add call's own Claude cap
page_reserve = 120                    # the day's last Yahoo pages, kept for lineup checks (the floor)
page_reserve_margin = 40              # added to the lineups' pages on their second busiest day this week
reread_minutes = 90                   # a league's free-agent list is read again at this age; 0: every pass
x_source = "api"                      # X through the official X API, GET only
x_accounts = ["redrock_bball", "MS_NBAFantasy", "DanBesbris"]  # whole timelines
x_filtered_accounts = ["ShamsCharania", "UnderdogNBA"]          # only posts with a keyword
# x_filter_keywords = ["out", "contusion", ...]  # default: 28 injury words, in as many searches as X's 512-character limit needs
x_bearer_token_file = "~/.local/share/fantasy-lineups-agent/x-token.txt"
x_monthly_budget_usd = 20.0           # also set this limit in X's console
bluesky_accounts = []                 # public, no key
subreddits = ["fantasybball"]         # Reddit through ScrapeCreators
# scrapecreators_key_file = "~/.config/last30days/.env"  # unset: Reddit is not read
social_daily_calls = 50
# bbm_league_id = "12345"             # the BBM league to read under; unset: BBM is not read
bbm_daily_pages = 40                  # the bbm profile's own daily page cap
absence_games = 4                     # an absence that may last is judged over his team's next games
```

An unknown key in a table makes loading fail with an error.

**Overnight adds** have their own mode, `off` by default, changed only on your word:
`uv run lineups adds-mode shadow` (or `off` or `live`), or ask Claude for it.
While it is not `off`, the daemon runs a watch pass for the roto account with each day pass and
every 15 minutes from an hour before the night's first tip to an hour after its last final. A pass
reads NBA.com's scoreboard and box scores, the posts of the sources above, and at most once an
hour the NBA's official injury report (the latest of its quarter-hourly PDFs; a failed read too
waits the hour, unless the daemon restarted since) and Yahoo's Transaction Trends (one page:
today's adds and drops across all Yahoo leagues).
From the report and the posts it keeps who **may miss** his team's next games: a regular of the
who-gains map whom the report lists Out or Doubtful for his team's next game, or whom a post from
one of the X accounts above says is out: his part of a sentence (cut at commas outside
parentheses, at one inside them before another player's name, and before with, while, if, …)
holds an injury word (out, sprain, contusion, left the game, won't play Saturday, won't really
play, doesn't play, hasn't played since, not available, …) and no word that he plays (will play,
available, probable, not listed on the injury report, …). "fouled out", "isn't playing well",
"can't play the 5", "can't play vs size", "hasn't played up to his contract", "never played
better", "hasn't played in a back-to-back this season", "didn't play down the stretch" and the
like say nothing. A perfect negation says out before a span of games ("hasn't played since", "in
weeks", "all season", "in the last five games") with nothing after it but another span, yet,
again or now (each held to the same), since, a new team or "this postseason" right after yet or
again ("yet for the Bucks", "again after the trade", "yet this postseason"), or a rest or illness
reason; never a career's postseason ("hasn't played in the postseason since 2021"), never before a
count of something else ("in the 4th in three straight games", "30 all season") or with how he
played after it ("a single game together this season", "off the bench", "yet at the 5", "since the
trade without Smith", "since November under 30 minutes"), though a cause after since still counts
("since spraining his ankle at the end of November", "since the trade that sent him to Boston").
"fouling out" says nothing either. A month's abbreviation right after since, before a day or a
year ("since Nov. 20", "since mid-Dec. 2025"), doesn't end a sentence; any other ("in Feb. 3
nights later", "on Nov. 20", "since Feb. 2 days later") does. A past or
habitual one says out only when a game's day follows it, directly or after "again", "at all" or a
team ("didn't play Saturday",
"doesn't play this weekend", "didn't play in Saturday's loss", "against Boston tonight"), with
nothing after the day but a team, "either" or a rest or illness reason ("because of rest", "with
a sore ankle"). Anything else after it reads as how he played ("tonight in the 4th", "tonight as
well as Friday", "because of foul trouble"), so a post with a place or a streak ("tonight in
Boston", "for the second straight game") raises nobody; the injury report still does. A teammate
listed Questionable or GTD in the same line is not raised. Each stands across nights until he
plays, a later report lists him Available or Probable (or drops him after listing him), or 14 days
pass with no source naming him again; one a report ended stays ended for the night's earlier posts.
The cockpit's Who gains page and the night's summary show each with its
source, his games missed and who gains, and each is an event the add decisions weigh, as a player
out tonight is (one out tonight takes its place that night).
An absence that may last, a may_miss or a starter out tonight whom the report still lists out for
one of his team's next games, is judged over a window: his team's next `absence_games` games
(from the season schedule each day pass reads), fewer when the report lists him back sooner. For
each backup Claude sees the window's games, his own (less any the report lists him out for), his
learned gain while the player was out, and, per slot type he can fill, your games played against
Max Games Played: a slot type over pace counts his games at none. Tonight's game being over is no
reason against such an add, and it stands only on a game of his in the window and on the report
or post that says the player is out, cited as its source. The report listing him Out or
Doubtful is enough on its own; a window only a post raised also needs a page Claude fetched
that says he is out, or there is no add. That page can't be a post itself (on X, Bluesky or
Reddit, or one the agent read) or a link out of a post.
Only when a player is out, may miss games, back, newly starting or breaking out, or is trending across Yahoo
(many adds, or a jump in % rostered since the last read, at most 60% rostered) and a league has
not yet decided on him, does it read each roto league's team page and free-agent list, and ask
Claude for at most one add (and one drop from that league's droppable list: Claude chooses
which, the weakest by the roto planner's ranks preferred and listed first). A trending player
is a candidate only where he is a free agent; a league hears of him again only once his adds
have doubled. Decisions on trends alone take at most 2 of the day's add calls. Claude sees each
add the league already got tonight next to the event it was made for, so a second backup for
the same absence is a choice it makes knowingly; the caps stay as they are. It also sees the
league's category standings: your team's rank in each category and how far it is from the
teams just above and below, read from Yahoo's classic standings page once a night per league,
only when a call is made there. A standings page it can't read is a `Yahoo standings` line in
the source health, and the call goes on without them.

A league's pages are not read again every pass. Its free-agent list is read again when an event
is new or changes who gains (a game clock in its reason, or the order of who gains, is no
change), when a player starts trending since the list was read, or once the list is
`reread_minutes` old; its team page, which only a save changes overnight, at twice that age and
after each save that left. Otherwise the pass decides on the last read, which gives the same
decision a fresh read of the same pages would. An add is always decided on pages read in its own
pass: one decided on an earlier read has those pages read again and is decided again on them. A
league whose team page loads but can't be read the same way in two passes in a row (a layout
this version can't parse) is not read again that night, with one line in the summary. A team
page that loads without its roster (Yahoo's anti-adblock page) is loaded once more first, as the
lineup passes do, and a team page read fine ends the run; a league that hasn't drafted yet
(Yahoo's pre-draft view in place of the roster) is loaded once and not read again that night; Yahoo or the browser failing (a
refused connection, a 5xx, a timeout) never skips a league. A pass reads
no Yahoo page once the day's count is within the lineups' reserve of `yahoo_daily_pages`: the
pages the lineups read on the second busiest of the last 7 days that had any (the account's
pages less the watch passes'; with one such day only, that day), plus `page_reserve_margin`, and never under `page_reserve`, so one heavy day
doesn't shut the watch passes out for the week. `lineups status` shows the watch passes' pages
today against the budget and that reserve, says so when the reserve leaves them no page, and
the summary shows the night's.

In shadow, nothing is added or dropped: the night summary lists each
"would add X for Y" with its reason, evidence and confidence, and why nothing was added
elsewhere. `lineups status` shows the last watch pass, what each source gave it (`NBA report: 41
players`, `X: 3 posts`) and what X's reads cost this month against `x_monthly_budget_usd`. With
`off`, none of these sources is read.

A player on waivers is never claimed. One who stands to gain from an absence as a free agent
would is listed instead, in the summary and on the league's Tonight tab in the cockpit: "worth a
claim: X (clears Dec 5)", for you to claim on Yahoo.

Who gains when a player is out is learned from NBA box scores kept on your Mac. Each day pass
fetches this season's new finals, then last season's games, at most 400 a day pass (about four
nights for its 1230), one a second from NBA.com. `lineups status` shows how many of last
season's games it holds (`history: last season: 812/1230`).

From them it keeps a who-gains map: for each regular (20 minutes a game over at least 3 games this
season), the 5 teammates on his team now who gained most in the games he missed, against those he
played, in minutes, usage and the 9 categories. Each season is weighed by its own sample, last
season's games at half, and only games both played for the team count. They rank by fantasy value:
each category's gain over its spread across the league's regulars this season (FG% and FT% by volume
only: the change in attempts at his own make rate this season against the league's, since his rate
over a few games is noise, and that season rate pulled toward the league's as if he had taken 50
more field goals and 20 more free throws at it; turnovers against), shrunk by the sample n as
n / (n + 5), so 4 games count for less than 25. A teammate shows only once he has played 3 games for
the team this season (one hurt all season gains nothing now) and only with a value above 0. After
them come up to 2 position backups, by minutes: teammates off the bench with no learned gain who
play 8 minutes a game or more but under a regular's 20 this season, and over their latest 5 games
played with him started at most 1 and averaged under 25 minutes (what they did while he was out is
the gain), at his position (the one NBA.com lists most often over his starts) first, then those with
no start to place them. A backup has either no games without him yet, such as one who joined since,
or too few on a side to learn from; his line says which. A regular with no start of his own has no
backups. When every gain listed is of low confidence, the backups at his position come first; one
with no known position stays last. The day pass rebuilds it whole once the backfill added finals;
`who_gains` in chat reads it, with your own hints beside it.

The overnight adds read who gains the same way. A starter out in tonight's box score has his
backups computed on the spot (several out at once together) and ranked and kept as the map ranks
and keeps them: by value shrunk by sample, teammates with 3 games this season and a value above 0,
the best 3 available tonight. A regular on your own roto roster whom Yahoo shows out (`O`, `INJ`,
`NA`) raises a `rostered_out` once a night, with his map entry as it stands (the learned gains,
then the position backups, in its order) and your hints. It is the same absence as the
`starter_out` his game's box score raises later: an add made for one is named on the other, and
the switch reads no free-agent list again. Each learned backup then gets an
estimated rank while the player is out: his per-game line this season plus the gain shrunk by its
sample, n / (n + 5), as the map shrinks it, so a 4-game split can't lift him far, valued the
standard 9-cat way among this season's players with 3 games (FG% and FT% at his season make rate
pulled toward the league's, as in the map, on his attempts). A league's pool is its teams times
its roster spots outside IL; a learned backup ranked outside it is no candidate there, and the
night's record says why. A position backup has no estimate and stays a candidate, labelled so,
and your hints are never cut. Claude sees each candidate's value, sample and confidence as the
map shows them, with his estimated rank and the pool.

In `live` the pass saves each add it decided: the add is checked against the pages just read,
registered with the guard, posted once (a rejected save once more at most), and re-read on
Yahoo. Each outcome raises a `roster:` notification. A kept add puts the new player on that
league's droppable list (`added_by: agent`) and runs the league's lineup pass, so he starts if he
plays: on the fantasy day he first shows on the roster (the next day in a league whose roster
changes take effect tomorrow) the rank floor does not hold him back, so he fills an open slot
(empty, or held by a player who can't play) by form like any player above it, while the
games-played pace allows, and never in place of a starter who plays. A player you add with
`lineups adds-once` gets the same that day, from the daemon's next lineup pass of the league.
Every save that reached Yahoo counts
against `adds_per_league_day` and `adds_per_night`, as `lineups adds-once` saves do. A lineup check that falls due comes first: the save waits for
the next pass. The summary's "Overnight adds (live)" section lists what was added and dropped,
and why. For your first week of live, set `adds_per_league_day = 1` in `[adds]`.

Each pass is recorded under `<data>/nights/<fantasy date>/` for 30 days (Yahoo pages sanitized
as fixtures are). Its `requests.json` lists every request of the pass as
`[method, url, "sent" | "blocked: <reason>"]`, Yahoo's as the guarded browser handed them on or
blocked them; in live the add/drop POST shows as `sent`, and `result.json` holds what each save
did (`outcome`, `sent`, `saved`) and the events each add acted on (`event_keys`).
`uv run lineups adds-replay 2026-12-02` decides that night again with the answers Claude gave;
`--claude` asks Claude again (it counts against `claude_daily_cap`).

**Basketball Monster projections** (optional, for BBM subscribers): set `bbm_league_id` to the
number of one of your leagues on BBM (the value of its league picker) and run
`uv run lineups login bbm` once, then quit that Chrome with Cmd+Q. `bbm_league_id` turns the read
on and is the BBM league the pages are read under: BBM shows the account's last league (which
h2h-advisor also switches), so the read selects it, with the All Players filter. The numbers the
adds use don't depend on it: BBM's projected stats and minutes are the same in every league, and
BBM's value and rank, computed for that one league's settings, are left out.

A pass about to ask Claude reads BBM's daily page (the fantasy date) and its rest-of-season page,
each at most once an hour (a failed read too, unless the daemon restarted since), through its own
guarded Chrome profile that reaches Basketball Monster only, reads pages and sets only the page's
date, row filter and league. Each candidate and droppable player BBM lists then carries `bbm_today`
and `bbm_ros` (the stat line, minutes, games, status, analysts' tags), which Claude may cite as a
source; the cockpit's add card shows both for the add and the drop, with the read time. Logged out
of BBM is a `login:bbm` notification and the pass goes on without projections; `lineups status`
shows how the last pass's read went. `lineups status`, the chat and the cockpit show each source
the same way: its last read of the past week, on any night, until it is read again, so a login BBM
needed on an earlier night stays failing through the passes that made no add call, for a week after
that read; the next add call records it again, with a `login:bbm` notification. A failing source is
failing since the first pass of that failure, on whichever night it began. A source whose last read
failed before the daemon's latest start shows as not read since the restart, not as failing.

</details>

<details>
<summary><b>Logs, data and uninstall</b></summary>

- `<data>/agent.log`: the agent's own log (rotating).
- `<data>/daemon.log`: stdout and stderr of the LaunchAgent.
- `<data>/summaries/`: one Markdown summary per night.
- `<data>/nights/`: each adds watch pass's inputs, decisions and request log (30 days).

`lineups install` writes `~/Library/LaunchAgents/com.fantasy-lineups-agent.plist` and loads it;
running it again reloads it. `--dry-run` prints the plist without installing.
`uv run lineups uninstall` removes it.

</details>

<details>
<summary><b>Troubleshooting</b></summary>

| You see | What it means and what to do |
|---|---|
| **needs login** | The Yahoo session expired or Yahoo asked for a check. Run `uv run lineups login <account>`, log in, then quit Chrome with Cmd+Q. |
| **browser busy** | A login window (or another session) still holds that account's browser. Quit it; the next pass retries. |
| **ad-block / broken page** | Yahoo served a page the agent could not read, often because of an ad blocker or a changed layout. Open the account's Chrome profile, allow yahoo.com, and check the page loads. |
| **League not drafted yet** | The league's draft hasn't happened, so its team page has no roster yet. The agent loads it once a pass and skips the league until the draft; nothing to do. |
| **roster illegal** | Yahoo shows the roster as illegal (for example a healthy player still on IL), and the agent saves no lineup that leaves it so. If an out player can take his IL slot, the agent swaps them (on a day the player coming back has no game or would sit on the bench, only when the lineup needs another change too); otherwise only an add or drop fixes it: make it yourself on Yahoo. |
| **on battery** | The Mac is unplugged on a game night, so the overnight checks may not run. Plug it in. |
| The plugin's tools do not show up | Run `/mcp` in Claude Code to see the server's error. |

</details>

## What it will never do

> [!IMPORTANT]
> fantasy-lineups moves players between active slots and the bench, on your own teams. The
> one IL change it makes is a swap: an out player whom Yahoo lets go to IL takes the slot of a
> player there who is no longer out, in the same save, so IL never gains or loses a player.
> It swaps only on a date the player coming back has a game and would start (the rules start
> him, or Claude does when he is one of a choice point's candidates; with more players back
> than out, every one the rules would sit is a candidate, and Claude's picks among them take
> the swaps, unless that would leave an active place empty, lose a swap or start a player
> Claude benched): Yahoo carries a lineup forward, so a swap that gains nothing that day could
> strand the out player in IL once he is cleared. The nightly summary lists each swap it holds ("IL swap held: …").
>
> One more change is opt-in: in your **roto** account, with adds mode set to `live` (it is `off`
> by default, and only you change it), it may add a free agent and drop at most one player, and
> only a player you marked droppable for that league (or one it added itself). Each add is
> checked against the pages just read, capped per league per day, re-read on Yahoo afterwards,
> and announced with a notification. Before you turn it on, one add/drop you choose is run with
> you watching: `lineups adds-once <league> <add id> <drop id> --live-ok`. It will never:
>
> - trade or claim players, place a waiver claim or FAB bid, or change settings;
> - add or drop in your H2H account, add a player on waivers, drop a player off your droppable
>   list, or add or drop anything while adds mode is `off` or `shadow`, except the one
>   `lineups adds-once --live-ok` save you run yourself;
> - move anyone into or out of IL or IL+ except in that one-for-one swap;
> - move a player whose game has started, or retry a rejected save in a loop;
> - hide that it is automated or try to get around bot detection: on a login page or captcha it
>   stops and asks you to log in;
> - save a lineup while the lineup mode is `shadow`. The two modes are separate:
>   `lineups mode shadow` stops lineup saves only, and with adds mode `live` the overnight adds
>   go on until you set `lineups adds-mode off` or `shadow`.
>
> For add and drop advice, see [h2h-advisor](https://github.com/jakubigla/h2h-advisor). It only
> recommends; outside the opt-in roto adds above, you make the moves.

## Development

```sh
uv sync
uv run pytest tests/test_h2h.py -v    # the test files for the code you change
uv run ruff check src tests scripts
```

No test touches a live Yahoo site. Tests marked `browser` or `live` are skipped by default.

Working on it with a coding agent? Start with [`AGENTS.md`](AGENTS.md). Claude Code also loads
`CLAUDE.md` and `.claude/`: `/release`, `/fixture`, a `guard-reviewer` subagent and a ruff hook.
