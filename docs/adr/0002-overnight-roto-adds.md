# 2. Overnight free-agent adds in the roto account

- Status: accepted
- Spec: issue #15

## Context

The agent promised one kind of change on Yahoo: moving players between active slots and the
bench on the owner's own teams, plus one-for-one IL swaps. Every other roster change was the
owner's.

In roto leagues the players who gain value overnight (a starter hurt mid-game, a new starter
named, a player back from injury, a bench player's breakout) are gone by morning. The owner is
asleep in Europe while it happens, and the agent already runs all night.

## Decision

The promise widens to one more change: **own-team free-agent adds in the roto account**, each
with at most one drop, and the drop only from the owner's droppable list.

- **Roto only.** No adds or drops in the H2H account.
- **Free agents only, added instantly.** No waiver claims and no FAB bids. A player on waivers
  who looks worth a claim goes in the summary for the owner.
- **One transaction, at most one player in and one out**, on the owner's own team.
- **A drop comes only from the droppable list**: per league, the players the owner marked
  droppable (local, from the CLI or the plugin, with an optional `until` fantasy date), plus
  the players the agent itself added, which join that league's list so a short stream can be
  replaced. The owner can take any of them off the list. Never a player off the list, a player
  whose game is locked, or a player Yahoo won't let go.
- **Which drop** (#132): Claude chooses among the players on that league's list who can go,
  the weakest preferred. The packet lists them weakest first, by the same Yahoo season and
  last-14-days ranks the roto planner uses, and the prompt asks for the weakest, but the rules
  never require him: every listed player is one the owner marked droppable or one the agent
  added (which the owner can take off the list), and the ranks lag injuries, so a player back from injury can rank weakest and still be the one to
  keep. With an open roster spot the agent may add without a drop.
- **Caps:** at most `adds_per_league_day` (default 2) adds per league per fantasy day, and an
  optional `adds_per_night` across leagues, unset by default.
- **Its own mode,** `[adds] mode = "off" | "shadow" | "live"`, `off` by default and separate
  from the lineup mode. It changes only on the owner's word: `lineups adds-mode`, or `set_mode`
  with an explicit adds target. Nothing the agent reads or decides changes it. Shadow writes
  nothing, and the summary says "would add X, drop Y".
- **Claude decides, rules validate.** Claude gets the events, the candidates, the league's
  droppable players and the team's category picture, and answers with one add and one drop (or
  none). Rules then check every answer: the add is a current `FA` candidate in that league, the
  drop is on that league's list and not locked, the caps hold, and the account is roto. A
  failing check means no write, and the summary says why. When Claude fails, times out or is
  capped, nothing is added. Doing nothing is the fallback, and no lineup is left unset because
  of this feature.
- **An add needs a verified outside source** (#73): a post in the packet, a page the call
  itself fetched or a search in it returned, a projection in the packet, or an absence (#148):
  the ref of a window in the packet, whose source is the NBA's injury report or the post that
  says the player is out. Each is checked against the packet and the call's own tool log. The
  minutes history and Yahoo's box scores and ranks are context and never count. With none, no
  add: "no source backs it".
- **An add judged over an absence's window** (#148) needs a game of the candidate's in it and
  a verified absence source citing a window he has a game in; an absence source backs no other
  add. It stands on that source alone only when the injury report lists the player out or
  doubtful. A window only a post raised also needs a page the call fetched or a search in it
  returned that says he is out (the owner's rule of 6 Dec 2026, while the post rule's
  precision is unmeasured): "only a post says he is out, and no page the call fetched backs
  the absence it is judged over". That page must be one of its own: not a post in the packet,
  not on a post host (X, its mirrors and t.co, Bluesky, Reddit and redd.it, Threads, Instagram,
  Facebook and their subdomains, `validate.POST_HOSTS`, #166), and no link a post's or window
  source's text holds, whatever its case or port, with its scheme or without, compared without
  scheme, host case, trailing slash, query or fragment, and with the host folded as a browser
  folds it: trailing dots off, percent-decoded, NFKC, lower case, then IDNA (`validate._fold`).
  A host that, so folded, holds `%/?#@:[]`, whitespace, a control character or a backslash,
  or that IDNA can't read, is none. So is a cited URL with whitespace, a control character or
  a backslash anywhere in it, since a browser and Python may read its host apart. Such a URL
  may still back another add.
- **A guard shape tied to the validated pair.** The guard gets a new `[add_drop_post]` shape:
  roto account, own team, and the add and drop ids exactly the pair validate registered with
  the session for that one request. The add/drop confirmation page GET is allowed in its exact
  shape only. Every other add, drop, claim or trade request stays denied.
- Each save is re-read (the roster must show the add and the drop) and a rejected save is
  retried at most once. A live add/drop raises a `roster:` notification and appears in `status`
  and the night summary.

### Signals, all read-only

What the agent reads to find an add widens too, within these limits. None of them can write.

- **Yahoo:** each roto league's free-agent list (availability `FA` or `W`, status, news flag,
  change in % rostered) through the guarded session, on the hosts the guard already allows. No
  new Yahoo host.
- **NBA.com live data:** the scoreboard and box scores from `cdn.nba.com`, GET only, no
  cookies. When the CDN refuses with a 403, as it does from the owner's network, the same public
  JSON is read from NBA.com's origin storage host
  (`nba-prod-us-east-1-mediaops-stats.s3.amazonaws.com`) under the same rules.
- **Reddit through ScrapeCreators:** new posts in the configured subreddits (`subreddits`). The
  owner's key is read from a local file (`scrapecreators_key_file`) and never committed or
  logged. Calls are capped per day (`social_daily_calls`). ScrapeCreators' X endpoints run hours
  to days behind, so X is not read through it.
- **X through the official X API** (`api.x.com`, GET only, an app-only Bearer token read from
  `x_bearer_token_file`, never committed or logged): analysts' timelines whole (`x_accounts`),
  news accounts only through recent search for posts holding a status keyword
  (`x_filtered_accounts`, `x_filter_keywords`). X bills per post and user returned; the month's
  estimated spend is capped locally (`x_monthly_budget_usd`, $20) and by the same limit in X's
  console. Every post source sits behind one seam (`signals/posts.py`), so a guarded-Chrome
  reader can replace the API by config (`x_source`).
- **Bluesky** (`public.api.bsky.app`, GET only, no key): the configured accounts' own posts
  (`bluesky_accounts`).
- **Claude web search:** allowed for the add decision's call only, to confirm a role change. The
  lineup call gets no web search.
- With `[adds] mode = "off"`, none of these is fetched.

## What this supersedes

Each text below states the old promise ("only lineup moves", "one POST shape", "never adds or
drops") and is false once the feature ships. #20, which exposes the feature, changes every one of
them in the same PR. This list is its checklist: grep for the old wording again then, since a
text added later is not here.

Agent instructions under `.claude/rules/`, `.claude/agents/`, `.codex/agents/` and `AGENTS.md`
are generated: change the `.apm/` source, run `mise run agent:sync`, and commit its output
(`check:agents` refuses a hand edit to a generated file).

**What the owner reads**

- `README.md`: the `lineup moves only` badge (line 12); the "Lineup moves only" tile ("exactly
  one write … Adds, drops, trades and claims are blocked", line 141); the *roster illegal*
  troubleshooting row ("only an add or drop fixes it, and that is yours to make", line 246);
  *What it will never do*: its opening line ("only moves players between active slots and the
  bench", line 255), the "add, drop, trade or claim players" bullet (line 260), and the
  h2h-advisor paragraph ("the moves stay yours", lines 267-268). Its *Configuration* block and
  the plugin tool table gain `[adds]` and the droppable tools and CLI.
- `.claude-plugin/plugin.json` `description`: "the agent never adds, drops or trades players".
- `skills/lineups/SKILL.md`: the `description` ("It never adds, drops or trades players") and the
  Boundaries line ("This agent never adds, drops or trades players").
- `apm.yml` `description` and `.copier-answers.yml` `description`: "On Yahoo it only moves
  players …" (the project's one-line description, which seeds `CLAUDE.md` and `project.md`).
  `.copier-answers.yml` is written only by copier, so #20 does not edit it: it changes on the
  next `copier update`, which must be run with the new line,
  ``--data description="A macOS daemon that sets Yahoo Fantasy NBA lineups overnight, plus a
  small Claude Code plugin to talk to it. On Yahoo it moves players between active slots and the
  bench on the user's own teams, plus one-for-one IL swaps, and, only in the roto account with
  adds mode `live`, adds a free agent and drops at most one player from the droppable list."``
  (one line, as in `apm.yml`). Until then the answers file keeps the old line, and a
  `copier update` without that flag would render the old promise back into `CLAUDE.md` and
  `project.md`.

**What agents read**

- `CLAUDE.md` line 3 (hand-written), and `.apm/instructions/project.instructions.md` line 8 (to
  `.claude/rules/project.md` and `AGENTS.md`): "On Yahoo it only moves players …".
- `.apm/instructions/safety.instructions.md` (to `.claude/rules/safety.md` and `AGENTS.md`): the
  product promise, and *Guard first* ("a read or an own-team lineup save"). It gains a rule for
  the add/drop shape: roto only, the validated pair only, drops only from the list.
- `.apm/instructions/overview.instructions.md` (to `.claude/rules/overview.md` and `AGENTS.md`):
  the guard row's "one POST shape allowed", and the opening "plans each lineup … saves lineups".
- `.apm/instructions/design.instructions.md` (to `.claude/rules/design.md` and `AGENTS.md`):
  *Quiet by default* lists the alerts that notify (`login:`, `guard:`, `crash`, `battery`) and
  gains `roster:`.
- `.apm/instructions/claude-code.instructions.md` (to `.claude/rules/claude-code.md` and
  `AGENTS.md`): the guard-reviewer is for "a request change more than a lineup".
- `.apm/agents/guard-reviewer.agent.md` (to `.claude/agents/guard-reviewer.md` and
  `.codex/agents/guard-reviewer.toml`): its one property ("the only change it makes on Yahoo is a
  lineup save on the user's own team. It must never add, drop …") and the check that flags "a
  POST path other than `/nba/{league}/{team}/editroster`".
- `docs/agents/loop.md`: invariant 5 in § Acceptance references ("the guard lets out only the one
  own-team `editroster` POST"), § Risk criteria ("the only change made on Yahoo is an own-team
  lineup move"), and § In use ("nothing in them may lead to a request beyond an own-team lineup
  save").

**Code comments**

- `src/lineups_agent/browser/guard_rules.toml`: `[lineup_post]`'s "The only POST ever allowed",
  and the `action_patterns` that deny `addplayer` and `dropplayer`. Those stay, and the new shape
  is a narrow exception to them.
- `src/lineups_agent/browser/guard.py` module docstring: "The only state-changing request ever
  allowed is the lineup save POST".
- `src/lineups_agent/adviser/claude.py` lineup prompt ("you never add, drop or trade players")
  stays true: the lineup call still never adds. The add decision is its own call (#19).

**History, left as written**

The dated design records under `docs/superpowers/` (for example
`specs/2026-11-26-fantasy-lineups-agent-design.md`: "Adds, drops, waiver claims, trades, FAB
bids: never") describe decisions made at the time. This ADR supersedes them on this point, and
they are not rewritten.

Everything else in the old promise stands: lineup moves never bench a starter who plays, IL
changes only by a balanced swap, shadow writes nothing, and nothing works around bot detection.

## Consequences

- The write surface grows by one request shape. Each allowance and each denial of it is pinned
  in `tests/test_guard.py`, and a change to it is high risk.
- The owner controls the downside per league: an empty droppable list and a full roster mean no
  add can happen there.
- The agent reads more: each roto league's free-agent list on Yahoo, and read-only signals off
  Yahoo (NBA.com live data; Reddit through ScrapeCreators with a daily credit cap; X through the
  official API with a monthly budget; Bluesky). None of them can lead to a write by itself.
- With `[adds] mode = "off"`, the default, none of this runs and the lineup passes behave as
  before.
