# Discovery: what Yahoo's pages look like for both accounts

Captured 2026-11-26 between 22:12 and 22:30 Europe/Warsaw (fantasy week 6). Both accounts
were logged in to the agent's own Chrome profiles (`h2h`, `roto`). Only GETs were made,
through `BrowserSession` with the guard on. Nothing was saved to Yahoo: Step 4, the no-op
save, is still open. 2026-11-26 is US Thanksgiving and **the NBA has no games that day**, so
none of today's pages has a game, a tip time or a locked row. The `?date=2026-11-27` pages
do have games.

Fixtures (saved by `lineups discover`, then run through `scripts/sanitize_fixture.py`: scripts,
styles and the account header removed, crumbs `X`, emails masked, league names `League N`, team
names `Team N`, managers `Manager N`; league ids replaced with fake ones):

- `tests/fixtures/yahoo/h2h/live/`: `home.html`; and for each league L, `settings_L.html`,
  `team_L.html` (no date param), `team_L_tomorrow.html` (`?date=2026-11-27`),
  `team_L_season.html` (`?stat1=S_AS_2026`, served as the Ranks view, see below) and
  `links_L.txt`.
- `tests/fixtures/yahoo/roto/live/`: the same set for the 8 roto leagues, plus
  `players_myteam_1801.html` (players page, used to check what `Current` rank means) and
  `error_report_iframe.html` (a broken load, see "Broken page loads") and
  `team_60014_predraft.html` (a league before its draft, see the same section).
  These are missing because their loads came back broken: `team_2902_tomorrow`,
  `team_20003_season`, `team_51005_season` and `team_210012_tomorrow`.

Locate columns by header text, never by index, and normalise whitespace first (`\xa0`).
Header cells can carry icons (`Current`) or emoji (`% Start 💎`), so match by prefix,
and take the first match.

## Leagues and teams

Read team ids from `GET /nba` (home) every time. They differ per league.

### H2H account (team "Team 1" in every league)

| League | Team | Name | Scoring type | Deadline | Roster positions |
|---|---|---|---|---|---|
| 51006 | 9 | League 1 | Head-to-Head - One Win | Daily - Today | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |
| 57007 | 6 | League 2 | Head-to-Head - Categories | Daily - Today | PG, SG, G, SF, PF, F, C, Util, BN×5, IL |
| 59008 | 7 | League 3 | Head-to-Head - Categories | Daily - Today | PG, SG, G, SF, PF, F, C, Util, BN×5, IL |
| 210011 | 9 | League 4 | Head-to-Head - Categories | Daily - Today | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |
| 250013 | 9 | League 5 | Head-to-Head - Categories | Daily - Today | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |

All five: 9-cat (FG%, FT%, 3PTM, PTS, REB, AST, ST, BLK, TO), "Lock Benched Players: No".
Max acquisitions per week: 5 (57007: 7). Playoffs: 51006, 57007, 59008 run weeks 19 to 21
and end Sunday, Mar 28; 210011 and 250013 run weeks 20 to 22 and end Sunday, Apr 4.

### Roto account

| League | Team | Team name | League name | Scoring type | Deadline | Max Games Played | Roster positions |
|---|---|---|---|---|---|---|---|
| 1801 | 12 | Team 1 | League 6 | Rotisserie | Daily - Today | 82 | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |
| 2902 | 5 | Team 1 | League 7 | Rotisserie | Daily - Today | 82 | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |
| 20003 | 3 | Team 1 | League 8 | Rotisserie | Daily - Today | 82 | PG, SG, SF, PF, C, Util×5, BN×3, IL |
| 50004 | 12 | **Team 1** | League 9 | Rotisserie | Daily - Today | 82 | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |
| 51005 | 9 | Team 1 | League 10 | Rotisserie | Daily - Today | 82 | PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL |
| 91010 | 1 | Team 1 | League 11 | Rotisserie | Daily - Today | 82 | PG, SG, SF, PF, C, Util×5, BN×3, **IL×2** |
| 210012 | 6 | Team 1 | League 12 | Rotisserie | Daily - Today | 82 | PG, SG, G, SF, PF, F, **C×2**, Util×2, BN×3, IL |
| 83009 | 5 | Team 1 | League 13 | Rotisserie | Daily - Today | 82 | PG, SG, SF, PF, C, Util×5, BN×3, IL |

All eight are 9-cat with the same categories as H2H, "Lock Benched Players: No",
"Start Scoring on: Tuesday, Oct 20" and "End Scoring on: Sunday, Apr 11". There are
no IL+ slots in any league on either account. The roster shapes that differ from the
standard `PG, SG, G, SF, PF, F, C, Util×3, BN×3, IL` are:

- no G or F slots, with Util×5: 20003, 83009, 91010;
- two IL slots: 91010;
- two C slots and Util×2: 210012;
- Util×1 and BN×5: H2H 57007, 59008.

**No league says "Daily - Tomorrow" or weekly.** Every league on both accounts is
"Daily - Today".

## Settings: `GET /nba/{L}/settings`

`table#settings-table`: each row is `td` (label, with a trailing colon) then `td` (value).
Labels differ between H2H and roto:

| Item | H2H label → example | Roto label → example |
|---|---|---|
| Scoring type | `Scoring Type:` → `Head-to-Head - Categories` / `Head-to-Head - One Win` | `Scoring Type:` → `Rotisserie` |
| Deadline | `Weekly Deadline:` → `Daily - Today` | `Roster Changes:` → `Daily - Today` (there is no `Weekly Deadline:` row) |
| Games limit | (no row) | `Max Games Played:` → `82` (per roster spot, see below) |
| Season start | `Start Scoring on:` → `Week 1` | `Start Scoring on:` → `Tuesday, Oct 20` |
| Season end | (no end row; `Playoffs:` → `8 teams - Week 19, 20 and 21 (ends Sunday, Mar 28)`) | `End Scoring on:` → `Sunday, Apr 11` |
| Roster slots | `Roster Positions:` → `PG, SG, G, SF, PF, F, C, Util, Util, Util, BN, BN, BN, IL` | same |

Other rows that matter: `Lock Benched Players:` → `No` everywhere, and
`IL-eligible statuses:` (some leagues add `Questionable, Doubtful`). In keeper leagues
51005 and 91010 the header row reads `Setting Value Edit`, and a nested `Team Budget` table
sits inside the `Salary Cap Draft Budget:` row, so read only 2-cell rows whose first cell
ends in `:`. Dates carry no year. The season is Oct 20, 2026 to Apr 11, 2027.

## Home: `GET /nba`

H2H layout (unchanged from h2h-advisor): `#gamehome-teams h3 > a[href="/nba/<L>"]`, then
`li[data-target="/nba/<L>/matchup?week=6&mid1=<me>&mid2=<opp>"]`. `mid1` is my team.
`#home-myleagues h1` reads `My Teams and Leagues - Week 6`.

**Roto layout is different.** It has no `h3` and no matchup. Instead there is one
`#gamehome-teams table.Table-interactive` whose header is
`Teams - Rotisserie | Rank | Points | Point Difference`. Each `tbody tr` row holds:

- my team link `a[href="/nba/<L>/<T>"]`, twice (an empty logo link, then the team name;
  the name is not always "Team 1": 50004 is "Team 1");
- then the league link `dd > a.F-reset[href="/nba/<L>"]` (the league name);
- then the cells `6 of 20` (rank), `106.5` (points) and
  `22.5 points behind league leader`.

The roto `#home-myleagues h1` is just `My Teams and Leagues`, with no week.
`discover.find_teams` handles both layouts, and
`tests/test_discover.py::test_find_teams_roto_live_home` covers the roto one.
**`yahoo.parsers.parse_league_list` does not handle roto yet:** on the roto home it raises
`ParseError: no leagues found`.

## Team page: `GET /nba/{L}/{T}[?date=YYYY-MM-DD][&stat1=..&stat2=..]`

The structure from h2h-advisor still holds: `table#statTable0.ysf-rosterswapper`,
`form#roster-edit-form` (`action=/nba/<L>/<T>/editroster`) with hidden `date`, `stat1`,
`stat2`, `crumb` and `jsubmit=Save Changes`, and one `select[name=<player id>]` per row in
`td.edit`. Roto pages look the same as H2H pages, plus the Maximum Games box.

- Date shown: `#selectlist_nav[title="Thu, Nov 26"]`, the hidden `input[name=date]`
  (`2026-11-26`) and the JS `gameData.editKey` (`"2026-11-26"`). `gameData` also gives
  `"week":6,"start":"Thu, Nov 26","end":"Sun, Nov 29"`: the editable days left this week.
  Week 6 runs Mon Nov 23 to Sun Nov 29. Week 1 was Oct 20 to 25.
- **Empty IL slots have no row.** 1801, 2902 and H2H 57007 have an IL slot in settings,
  but their pages have 13 rows and no `IL` label. `#teamnotes` says
  `You have used 0 of 1 IL positions on your roster.` So take the slot counts for
  validation from settings `Roster Positions`, not from the rows. Filled IL rows look like
  `span.pos-label[data-pos=IL]`, and their select includes `IL` plus the slots the player
  is eligible for (`SG, SF, Util, BN, IL`).
- `#teamnotes .teamnotes-content[data-unused-roster-spots="0"]`: text such as
  `You have used 2 of 2 IL positions on your roster. Waiver Budget: $100`. H2H adds
  `You have used 2 of your 5 player adds for this week.`.
- Row classes are only `First`, `Alt`, `bench` and `Last`. There is no `editable` class in
  the served HTML. The page JS queries `#team-roster tr.editable`, so scripts add that
  class, and we can't rely on it.

### Roto games played and limits (per slot type): `section#position-caps-roto`

This box is on the **team page itself**, in every view (default, `?date=`, Ranks). No
extra page is needed. `links_L.txt`'s `/nba/<L>/<T>/positioncaps?date=...` is the "?"
overlay link next to the heading (`a.yfa-overlay-trigger[data-overlay-name=max_games_legend]`).
`stat1=M` is "Matchup Ratings", which has nothing to do with games played.

```
h2 "Maximum Games"   span "Season Ends: Apr 11 (135 days)"
table: Pos | Played | Remaining | Projected | Max
       PG  | 18     | 64        | 80 (-2)   | 82        (league 1801)
       Util| 54     | 192       | 241 (-5)  | 246
```

- Rows: `#position-caps-roto tbody tr`. Cells: slot type, games played so far, remaining
  (= Max − Played), Yahoo's projection with its difference from Max in an `em`
  (`F-positive` when under, `F-negative` when over, e.g. 2902 SG `83 (+1)`, 83009 Util
  `411 (+1)`), and `td.maximum`.
- Max = `Max Games Played` (82) × the number of slots of that type: Util×3 → 246,
  Util×5 → 410, C×2 → 164 (210012). BN and IL have no row. Leagues without G/F slots
  (20003, 83009, 91010) list only PG, SG, SF, PF, C and Util.
- The legend explains: "Each spot on your roster (not each player) allows for a maximum
  number of games played. ... Once you exceed the maximum, you will no longer accumulate
  stats for the position."
- Pace inputs for the planner: season start and end come from settings (Oct 20 to Apr 11,
  174 days inclusive). Yahoo's own "days left" is in the header: `(135 days)` on Nov 26.
  Nov 26 to Apr 11 is 136 calendar days, so Yahoo counts one fewer. Its exact rule is
  unconfirmed. Example: 1801 SG played 17 of 82 (20.7%) with 37 of 174 days elapsed
  (21.3%), so it is on pace.
- The today page and the tomorrow page show the same Played numbers. Today had no games,
  so we can't yet tell whether a future-date view counts games in between.

### Rank columns

- Default view (`stat1=S&stat2=D`, "Today"): the `Rank` group has only `Pre-Season`.
  **There is no current-rank column.**
- **Ranks view `?stat1=K` (form hidden `stat1=K`, `stat2=K`):** the group row is
  `Rankings` (colspan 2), `Actual Rankings` (3), `Rankings (Average Stats)` (4).
  The second header row is
  `Pos, Edit, Players, Opp, Pre-Season, Season, Last 30 Days, Last 14 Days, Last 7 Days,
  Season, Last 30 Days, Last 14 Days, Last 7 Days, ''`.
  **No view on the team page has a `Current` header**, so `parse_team_page` currently
  sets `rank_current=None` for every row of every fixture.
- Which `Season` means "current": the players page (`players_myteam_1801.html`) has
  `Current`. For the 16 players that appear on both pages, `Current` matches the
  **second `Season`** (under `Rankings (Average Stats)`, per-game). It does not match the
  first `Season` (totals so far). Examples: Anthony Edwards `Current` 7, K-view first
  Season 259, second Season 7; Kawhi Leonard 8 / 326 / 8; Jaden McDaniels (1801) 14 / 5 /
  14. Matches are exact within the same league and off by 1 or 2 across leagues (ranks
  are computed per league).
  - Example row (1801, Nikola Jokić): `Pre-Season 3`, `Season 2` (totals),
    `Season 2` (average).
  - Recommendation: current rank = second `Season` header in the K view.
    Preseason rank = `Pre-Season`.
- **`?stat1=S_AS_2026` isn't a team-page view.** The six good roto season pages and all
  five H2H ones came back as the Ranks view (hidden `stat1=K`). It's unclear whether that
  is a fallback or a remembered view, so request `stat1=K` explicitly. The K page's date
  nav links to `/nba/<L>/<T>/team?&date=2026-11-27&stat1=K&stat2=K`, and the K page still
  holds the form, the selects and `.ysf-game-status`. So one GET of
  `?date=D&stat1=K&stat2=K` probably gives lineup, games and ranks together
  (not fetched yet).
- `Pre-Season` can differ between the team page and the players page in the same league
  (McDaniels in 1801: 40 vs 51). I think the team page follows the user's own pre-draft
  list (`/nba/<L>/<T>/prerank`), but that is unconfirmed. We are in week 6, so the
  preseason rank no longer matters this season (the spec uses it for weeks 1 to 3 only).

### Tip times and time zone

- `.ysf-player-detail .ysf-game-status`: `1:30 am vs BKN`, `3:30 am @ LAC`,
  `1:00 am @ NYK`. It is empty when the player has no game (every row on the Nov 26 pages).
  The `Opp` cell holds `@LAC` / `BKN`.
- **The times are Europe/Warsaw.** The footer `span.official-stats` says
  `All game times are shown in CET.`, and the page JS has `timezone: "Europe\/Warsaw"`.
  Both accounts are set up this way.
- Cross-check: on the Fri Nov 27 page, MIA @ NYK is `1:00 am` (7:00 pm ET), BKN @ TOR
  `1:30 am` (7:30 pm ET) and GSW @ POR `3:30 am`. h2h-advisor's `4:00 am vs SAC` is a
  standard 7:00 pm PT Sacramento home tip. All fit Warsaw = ET+6 = PT+9.
- Evening US games show `am` on the calendar day **after** the fantasy date.
  `parse_team_page` already does `am → page_date + 1`. Parsed example:
  `2026-11-28T01:30+01:00` from the Nov 27 page.

### Locked rows

**None captured.** No games were played on Nov 26, and the Nov 27 pages were taken before
any tip. Every row on every fixture has a `select` (13 to 15 of 13 to 15).
What we expect (unconfirmed): once a player's game starts, his `td.edit` has no `select`
(spec and parser rule `locked = select is None`). The page JS only adds `tr.editable` to
rows that stay editable. We need a fixture taken during a game night.

### Illegal roster warning

**Not seen on any page.** Every page has the alert container
`#Alerts.AlertsMod`, with hidden templates `#Alert-critical-block`,
`#Alert-warning-block`, `#Alert-info-block` and `#Alert-confirmation-block`
(`div.Alert.Hidden`, an empty `.Message p` inside an HTML comment). A server-side warning
would most likely appear as one of these without `Hidden`, but that is unconfirmed.
`parsers._ROSTER_ILLEGAL` (`roster is (currently )?illegal|exceeds the maximum`) matches
nothing in the fixtures. Careful: the Maximum Games legend contains
"Once you **exceed the maximum**", one letter away from that pattern. Prefer checking a
visible `#Alerts .Alert:not(.Hidden)` once real warning text is known.

Unproven: whether Yahoo blocks lineup saves while a player who is no longer out sits in IL.
`h2h/team_57007.html` (2026-11-26) has a `Q` player in IL, with the `editroster` form and no
warning, but Yahoo offers IL to some `Q` players, so that roster may simply be legal. No
recorded page has a player with no status in IL. The first IL swap held for such a player
(#58) will show it: check on Yahoo that the lineup still saves and whether a warning appears.

### Roster-save message

`p#top-rostersave-msg.rostersave-msg` holds a single space on GET. A second
`p.rostersave-msg`, without an id, sits under the table. Page JS (XHR save path) sets:
`Saving...` → `All changes saved` (class `saved`), or on error `e.title || "Roster
changes unsaved"` (class `saved-error`). A deferred save shows
`Saving in <span class='countdown'>N</span> seconds. Press Save to submit now.` We don't
know yet what a plain form POST response shows there. Step 4 will record that.

### Fantasy date of `GET /nba/{L}/{T}` with no `date`

- At 22:12 to 22:20 Warsaw on 2026-11-26 (16:12 ET, 13:12 PT), every team page with no
  date param showed **Thu, Nov 26** (`#selectlist_nav[title]`, hidden `date=2026-11-26`,
  `editKey`). Warsaw, ET and PT were all on Nov 26 then, so this capture **cannot tell ET
  from PT rollover**.
- The pages give no rollover hint. The only time-zone setting is the display zone
  (Europe/Warsaw), and the fantasy date is clearly not the Warsaw date (that would put
  1:30 am games on the "wrong" day).
- What we can infer: a fantasy day's games tip between about 7 pm and 10:30 pm ET (1:00 to
  4:30 am Warsaw) and end by about 7 am Warsaw. ET and PT dates differ only from 06:00 to
  09:00 Warsaw (CET), when no NBA game is in progress. So `fantasy_day_tz =
  "America/Los_Angeles"` and `"America/New_York"` give the same date at every moment a
  lineup decision matters, **as long as the daemon always sends `?date=` explicitly**.
  h2h-advisor uses `America/New_York`, but as its own assumption, not a verified fact.
- Keep `America/Los_Angeles` for now. How to confirm it: fetch the page with no date
  between 06:30 and 08:30 Warsaw. `Nov 27` there means ET rollover (or earlier); `Nov 26`
  means PT.

## Broken page loads (anti-adblock iframe)

4 of the 33 roto discovery loads (0 of 21 H2H; 0 of 15 later roto re-loads) came back as a ~1 KB document whose body is only
`<iframe src="https://report.error-report.com/modal?...&error=<base64 "Failed to fetch
script...">`. That is Yahoo's ad-block recovery script, which fires because the guard
blocks foreign script hosts. Fixture: `roto/live/error_report_iframe.html`.
`parse_team_page` raises `ParseError: missing table#statTable0` on it. The session or
watcher should treat that page as a transient failure and reload once.
Detect it by the missing `table#statTable0`, or by `<iframe src="https://report.error-report.com`.
Don't search for the bare string `error-report.com`: the anti-adblock script contains it
inside every good page too.

A league that hasn't drafted yet has no `table#statTable0` either, and it is not a broken
load. Its team page shows the pre-draft view in its place: `section#predraft-message`
("Your team will include the following roster positions:", "Edit Pre-Draft Player
Rankings") and a Maximum Games box with 0 played (#175). `parsers.not_drafted` reads that
section; the lineup pass and the watch passes skip the league after one load, with no reload.
Fixture: `roto/live/team_60014_predraft.html`.

## Requests the guard blocked (fine)

Same set as in h2h-advisor: `sp.yimg.com` React bundles, `jsapi.login.yahoo.com`,
`apis.mail.yahoo.com` POST, `nexus-gateway-prod.media.yahoo.com`, `pbd.yahoo.com` benji
logs, `pub-api.fantasysports.yahoo.com`, and ad hosts. The roster tables are
server-rendered and complete without them.

## Standings: `GET /nba/{L}/standings?opt_out=1`

Plain `/nba/{L}/standings` serves Live Standings, drawn by a script from `sp.yimg.com`, which
the guard blocks, so it holds no standings. `?opt_out=1` (the page's "Turn off Live Standings"
link) serves the classic server-rendered standings. The owner checked in the roto profile that
it saves no setting: plain `/standings` still served Live Standings after it (#151, #134).
`action_patterns` denies every `opt_out` and `opt_in`; `[standings_get]` in `guard_rules.toml`
lets out only this URL, byte for byte, as the top-frame document load of the `roto` account
(the profile where it was checked). `urls.standings` builds it and `lineups discover roto`
saves it as `standings_{L}.html`; discover skips it for `h2h`.

Read on 6 Dec 2026 in all nine roto leagues: `section#standings-table` holds an `h4`
"Overall Points" and its `table.Tst-table` (`Rank`, `Team`, the points of each of the nine
categories FG%, FT%, 3PTM, PTS, REB, AST, ST, BLK, TO, then `Total`, its header carrying a sort
icon, U+E004), then an `h4` "Overall Stats" and its table (`Rank`, `Team`, `GP`, each category's
total). Each team cell links `/nba/{L}/{T}`. Tied ranks repeat (`3.`, `3.`), tied points are
shared (`5.5`), and a percentage tied as shown carries `*` (`.460*`), its tiebreaker in small
"Field Goal Percentage Tiebreaker" tables further down. A league before its first games lists
the teams with `-` in every cell and no rank. Further `Table-plain` tables (the tiebreakers) and
`#statTable2` (a legend) are not read. Fixture: `roto/adds/standings_2902.html`
(`parse_standings`).

## No-op lineup save (Step 4, approved by the user)

Run 2026-11-26 22:48 Europe/Warsaw on roto league 83009, team 5, for 2026-11-27, with
the current lineup unchanged (13 player rows plus 1 IL row).

- **POST:** `https://basketball.fantasysports.yahoo.com/nba/83009/5/editroster`,
  `application/x-www-form-urlencoded`.
  - **Hidden fields, in order:** `date`, `stat1`, `stat2`, `crumb`, `jsubmit` (`Save Changes`).
  - **Player fields:** one `<yahoo player id>=<slot>` per non-IL, unlocked row. The IL
    player's field was left out, and Yahoo accepted the save without it. So the guard's
    "no IL ids in a POST" rule stays as it is.
- **Response:** a normal navigation that lands back on `/nba/83009/5/editroster`, serving
  the full team page for the same date. The form is present again, and the lineup is
  identical to the one sent. Fixture: `roto/live/team_83009_save_response.html`.
- **`#top-rostersave-msg` is empty after a plain form POST.** "All changes saved" and
  "Roster changes unsaved" are written only by the page's JS (`rosterswapmanager:saved`
  and `:saveerror`) for its own AJAX save. **That message can't confirm a save.** The
  runner checks a save by parsing the response page and comparing its lineup with the
  planned one, leaving out locked rows. Any difference counts as a failed save and raises
  an alert.
- The guard blocked only Yahoo's own tracking and telemetry POSTs (signal-service,
  geo.yahoo.com, udc, mail batch, nexus-gateway) during the run.

## Available players and the add/drop page (roto, for overnight adds)

Captured 2026-12-02 between 16:40 and 17:00 Europe/Warsaw on the `roto` profile, GETs only,
through `BrowserSession` with the guard on. Nothing was submitted. The fixtures are in
`tests/fixtures/yahoo/roto/adds/`.

### Available players: `GET /nba/{L}/players?status=A&pos=P&stat1=..&sort=..&sdir=1`

`status=A` lists free agents and waiver players together (`FA` only, `W` only, `T` taken
and others are in `select[name=status]`). The table is `#players-table table`, 25 rows a
page, with two header rows. The `stat1` view decides the columns:

| View | `stat1` | Columns after `Players`, `Opp`, `Roster Status` |
|---|---|---|
| Stats (default) | `S_AS_2026` etc. | `GP*`, Rankings `Pre-Season` / `Current`, `% Ros`, `% Ros 💎`, `Pos Rank`, stats |
| Research | `R_O` | `Rating`, `% Ros`, `% Ros 💎`, `% Start`, `% Start 💎`, `Adds`, `Drops`, `Trades`, `Total`, `Avg Pick`, `Depth Chart` |
| Ranks | `K_K` | `Pre-Season`, then `Season`, `Last 30/14/7 Days` under `Actual Rankings` and again under `Rankings (Average Stats)` |

`urls.free_agents` asks for the Research view, most rostered first
(`stat1=R_O&sort=R_PO&sdir=1`): it is the only view with the change in % rostered.
Fixtures: `players_2902.html` (that view: 14 `FA`, 11 `W`) and `players_ranks_1801.html`
(`stat1=K_K&sort=AR&sdir=1`, all `W`). Sort keys are in the header links: `R_PO` % rostered,
`BI_A` adds, `AR_AL14` last-14 average rank, `AR` current rank, `OR` pre-season rank.

- **Headers** carry a private-use icon glyph on the sorted column (`% Ros`), so match
  the header text without it. `% Ros` and `% Ros 💎` both start with `% Ros`.
- **`Roster Status`:** `FA`, or `W (Dec 3)` for a waiver player (no year).
- **`% Ros` (Research):** `41% (<span class="F-negative">-1</span>)`, `6% (+1)`, and
  `18% (–)` (an en dash) for no change. The Stats view shows `2%` with no change.
- **Player cell:** as on the team page: `a.name[data-ys-playerid]`,
  `span.D-b > span.Fz-xxs` `OKC - SF,PF`, `span.ysf-player-status` (`O`, `Q`, `NA`, ...).
  The news icon is `.ysf-player-icon-notes` with class `playernote-new` ("New Player
  Note"), `playernote-recent` ("Player Note") or `playernote-old` ("No new player Notes").
- **Links in each row:** `Add Player` is `/nba/{L}/addplayer?apid={player id}`, with no
  crumb, no team and nothing else, for `FA` and `W` players alike (its `data-yga` says
  `add` for an FA and `claim` / `waiver` for a W). `Add to Watch List` is
  `/nba/{L}/addplayerwatch?mid={T}&apid={id}&crumb=…&done=…`: a GET that changes state,
  which stays denied (`addplayer`, `crumb=`).

### Transaction Trends: `GET /nba/buzzindex?sort=BI_A&sdir=1&pos=ALL&src=combined&bimtab=A&trendtab=O`

Captured 2026-12-03 23:40 Europe/Warsaw, logged out, on a fresh temporary profile through
`BrowserSession` with the guard unchanged (a plain `GET read`); it needs no login and no
league. The page is titled "Transactions: Adds, drops, trades, rostered & started" and
reached from Research › Transaction Trends. Fixture: `trends.html` (`urls.trends`, most
added first).

- **Filters**, all in the links: `trendtab=O` Overall Trends (`D`, Diamond Player Trends, is
  Fantasy Plus), `pos=ALL|PG|SG|G|SF|PF|F|C|Util`, `bimtab=A` All Players, `date=YYYY-MM-DD`
  "Today" or "Yesterday" (no `date`: today), `sort=BI_S` (Total, the default) `BI_A` adds
  `BI_D` drops `BI_T` trades `R_PO` % rostered `R_PS` % started `NAME`.
- **Table:** `table.Tst-table`, one header row: `Player`, `% Ros`, `% Start`, `Drops`,
  `Adds`, `Trades`, `Total`, and a bar legend whose header reads `Adds Drops`. 50 rows, no
  paging. The sorted header carries an empty `span.arrow`.
- **Cells:** plain numbers (`8154`, no separators seen), `% Ros` as `20%` with no change
  (the trend rule compares with the previous read). The player cell is the free-agent
  list's: `a.name[data-ys-playerid]` (the same ids), `span.D-b > span.Fz-xxs`
  `UTA - SG,SF,PF`, `span.ysf-player-status`.
- **Links:** player cards and news on `sports.yahoo.com`, game links, and the filter links
  above. No add, drop or claim link, and no crumb.

### Add/drop page: `GET /nba/{L}/addplayer?apid={player id}`

Loaded once, for a free agent (status `O`) in a league whose roster had no open spot
(`data-unused-roster-spots="0"`), so an add without a drop was impossible. The team page
read just before and just after listed the same 13 players. The load did not redirect,
and the guard blocked only foreign hosts (ads, `sp.yimg.com`, telemetry), none of them
alarming. `[add_page_get]` in `guard_rules.toml` allows this shape only as the one URL
`BrowserSession.fetch_add_page` arms for its own top-frame load, on the `roto` account, in a
league where the session has its own team. Only this one state was loaded: a `W` player's
page (a claim) and the page for a roster with an open spot were not. Fixture:
`addplayer_2902.html`.

The page is headed "Add Free Agent" (`h2.F-page-header` inside the form; the write refuses any other heading, so a waiver claim's page is never submitted): `#statTable-add` shows the player to add, and
`table.statTable-drop` (`#statTable-drop-1`) lists every roster player with a `dpid`
checkbox and a `button.add-drop-trigger-btn` (`type=button`,
`data-check-box-value={id}`) that the page's script uses to tick it. No row was locked or
disabled at that hour (before any game), so how Yahoo marks a player it won't let go is
not seen yet: `parse_add_form` reads a row without an enabled checkbox as not droppable.

**The add form's POST shape** (values redacted where they are tokens):

- `form#add-drop-players-form`, `method=post`, `action=/nba/{L}/{T}/addplayer`: the own
  team's id is in the action, not in the GET link.
- Fields in page order: `stage` (`2`), `crumb` (the session token), `stat1` (`P`),
  `stat2` (`P`), `apid` (the player to add), then `dpid` (one checkbox per roster
  player, value = that player's id; the drop is the ticked one).
- The only submit control is inside `<noscript>`: `input[type=submit]`,
  `name=submit_drop_player`, value `Add this player and drop another player`, in
  `span#add-drop-submit-container.Hidden-submit`. `scripts/sanitize_fixture.py` strips
  `noscript`, so the fixture doesn't have it. With scripts on, the page's own script makes
  the submit.

Still open for the write path. `BrowserSession.submit_add_drop` (#20) sends the form as a plain
navigation POST (`form.submit()`, no submit control, no script) of exactly `stage`, `crumb`,
`stat1`, `stat2`, `apid` and the one `dpid`, the only shape `[add_drop_post]` lets out, and
judges the save only by the team page read afterwards. The supervised first save
(`lineups adds-once … --live-ok`) keeps every page it reads, sanitized, to settle these:

- whether the save is a form navigation POST of these fields (the only POST the guard can
  allow) or a script request, and whether `stage=2` saves or leads to a confirmation step;
- the page for an add with an open roster spot (no drop), and for a `W` player (a claim,
  never fetched: the agent never claims);
- how a locked or undroppable player shows in the drop list.

## Basketball Monster (roto adds' projections, #75)

Ported from h2h-advisor's `docs/discovery.md` § Basketball Monster, which captured the pages
logged in on 2026-11-25 and 2026-11-27; its sanitized fixtures are in `tests/fixtures/bbm/`
(`daily_2026-11-25.html`, `daily_2026-11-25_live2.html`, `daily_2026-11-27_pergame.html`,
`ros.html`, `ros_league.html`). This repo's `scripts/sanitize_fixture.py` leaves them unchanged.
Their BBM league values (`703`, `4401`-`4403`, `21101`-`21108`, `30101`) are h2h-advisor's
synthetic ones. The owner's own league is `[adds] bbm_league_id`, never in the repo.

Base `https://basketballmonster.com`, read only through the `bbm` Chrome profile
(`lineups login bbm`) and its own guard (`browser/bbm_guard.py` + `bbm_guard_rules.toml`),
which never reaches Yahoo. ASP.NET WebForms: one form, `form#form1`, `method=post`, posting
back to its own page. There is no URL per date, league or filter. A page load is a `GET`, and
every change is an approved postback (`BrowserSession.postback`).

### Pages

| Page | Constant | Fixture | Purpose |
|---|---|---|---|
| `/dailyprojections.aspx` | `bbm.urls.PROJECTIONS_PAGE["day"]` | `daily_2026-11-25.html` | one date's projections (`bbm_today`) |
| `/Projections.aspx` | `bbm.urls.PROJECTIONS_PAGE["ros"]` | `ros.html`, `ros_league.html` | rest of season, per game (`bbm_ros`) |

### Form controls and approved postbacks

| Name | Kind | Constant | Notes |
|---|---|---|---|
| `GAMEDATE` | `input type=date`, ISO `yyyy-mm-dd` | `DATE_FIELD` | daily page only; set it and post back with event target `PlayerFilterControl` |
| `PlayerFilterControl` | `select` | `FILTER_CONTROL` | row filter; `AllPlayers` (`FILTER_ALL`) is what the adds read |
| `pageTitleRowLeague` | `select` | `LEAGUE_CONTROL` | league |

The guard allows a POST only to those two pages, only as a top-frame navigation, with
`__EVENTTARGET` `PlayerFilterControl` or `pageTitleRowLeague` (never a submit button: the
`DateNextButton` / `DateBackButton` date buttons are denied by name), and only with the
form's own fields (`[bbm.post_fields]`, `[bbm.post_field_patterns]`). The session may set
only `GAMEDATE`, `PlayerFilterControl` and `pageTitleRowLeague` (`post_settable_fields`).
Everything else is posted as BBM rendered it. Custom values, display columns, messages,
favourites, dark mode and CSV export are denied by name (`deny_field_patterns`).

BBM keeps the selected league on the account: after a league postback, a plain `GET` comes
back on that league. `bbm.source.read` therefore checks the league, filter and date on every
load, and posts back only where they differ. A page that still differs afterwards is a
`BbmStateError`, never a read.

### Table (both pages)

The player table is found by its header cells `Name`, `Team` and `g`, never by class or
position. The header row repeats inside `tbody` every 16 rows, so any `tr` holding a `th` is
skipped. Columns come and go with the league (`Owner`, `$`), so every column is found by its
header. Daily stats (`pts`, `3`, `reb`, ...) are for that one day, and `g` is 1 with a game.
ROS stats (`p/g`, `3/g`, ...) are per game, and `g` is games left. `fg%`/`ft%` come with
`fga`/`fta`.

- `Name`: `a[href="playerinfo.aspx?i=<bbm id>"]`. `Team`: BBM codes, canonicalised by
  `bbm.identity.team_code` (`PHO` to `PHX`, `NOR` to `NOP`). `Pos`: concatenated (`SFPF`).
- `Inj`: `span.status-square` (`Q`, `D`, `OUT`, ...). `Rank`: a whole number. `m/g`: minutes.
- `Analysts`: zero or more `span.badge`, `<analyst>&nbsp;<tag>`, the tooltip being the note.
- Not read here: the daily page's games table, the `Own` column and the category values
  (`pV` ...). The adds use only each player's line, minutes, games, status and tags: the
  value and rank are parsed but left out of the packet, being one league's.

A Yahoo player is matched to a BBM row by normalised name and team (`bbm.identity.match`).
Yahoo's short first names (`N. Alexander-Walker`, `Nic Claxton`) match by prefix on the same
team, and a traded player matches the one row of his name. A player matched to no row, or to
several, gets no projection.
