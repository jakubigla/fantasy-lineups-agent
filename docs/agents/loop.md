# Loop facts

The `engineering-loop` skill reads this file at every step but the gate.
Replace each prompt with this project's fact; keep the headings.

## Owner

@jakubigla

## Proof on a branch

The installed daemon runs the main checkout's code (the LaunchAgent is
`uv run --directory <main checkout> lineups daemon`), never a worktree's, so a branch runs
only through commands started from its worktree:

- **A pass against Yahoo:** `uv run lineups run-once --account <h2h|roto>` from the
  worktree. It is a shadow pass whatever the mode: it reads Yahoo through the guarded Chrome
  on the owner's logged-in profile and writes nothing. It is up when it prints the table,
  one row per league and date (`account league fdate moves kept problems advice mode`),
  and exits 0. The log is `<data>/agent.log` (default
  `~/.local/share/fantasy-lineups-agent/`), and `uv run lineups status` shows that run's
  alerts. Never pass `--live-ok` and never run `lineups mode live`. The pass uses the same
  state DB, daily Claude cap (20) and 400-page budget as the daemon, so run it once per
  proof, not in a loop. `browser busy` means the daemon or a login window holds the profile:
  try again in a few minutes. `needs login` is an owner step (`uv run lineups login <account>`).
- **Engine, parser and guard changes** are proved on recorded data with their own test
  files (`uv run pytest tests/<file> -q`): parsers against the sanitized pages in
  `tests/fixtures/yahoo/`, the guard in `tests/test_guard.py`.
- **The plugin:** `uv run lineups chat-serve` (MCP on stdio), or `claude --plugin-dir .` from
  the worktree and then `/mcp`. Set `LINEUPS_AGENT_HOME` to a scratch dir first, so
  `add_note` and `set_mode` don't change the owner's notes or mode.
- **The LaunchAgent:** `uv run lineups install --dry-run` prints the plist and installs
  nothing.
- **After a change:** run `uv sync` once `pyproject.toml` or `uv.lock` changes. Once main has
  pulled the merge, the daemon runs the new code only after a restart
  (`launchctl kickstart -k gui/$(id -u)/com.fantasy-lineups-agent`), which the owner does
  or asks for. It beats from its start, so `status` shows it running, or busy with its
  first day pass, at once.

Keep this line: a demo goes on the PR through the `demo` skill's script; when it refuses, stop and report.

## Acceptance references

1. **Yahoo itself:** the team page re-read after a save, or the lineup the owner sees in the
   account's Chrome, and each player's own slot options and game status on the page just read.
2. **The owner's evidence:** a lineup, a scratch or a choice the owner reports, given as
   `League N` / `Team N`.
3. **Recorded Yahoo pages:** the sanitized fixtures in `tests/fixtures/yahoo/`, which show
   what Yahoo served, not what the parser expects.
4. **Recomputation by hand** of the rules the README states: the roto floor
   `max(top_n, 0.75 × teams × active slots)`, games-played pace, the T-60/T-25/T-5 check
   times, the fantasy date in `America/Los_Angeles`.
5. **Invariants:** a starter who plays is never benched; slot counts are unchanged; every
   player sits only in a slot his own options allow; no locked player moves; IL never gains or
   loses a player; shadow writes nothing; the guard lets out only the one own-team
   `editroster` POST and, in adds mode `live` only, the one registered roto `addplayer` POST.

## Approvals

Only people approve; the rest is the standing policy in gatekeeper.md
§ Policy, which `mise run loop:approvals` evaluates. `spec.auto` with `bug`, `follow-up` and
`sub-issue` approves the spec of a bug, a `Found while #<n>` follow-up, or a writer's sub-issue of an epic the
owner approved; any other spec waits for the owner. A PR lands on its gates
unless it is high risk: `risk:high` on the PR or its issue, the `risk` rule
matches, or the verifier's cap was reached with a blocker or major open. A
high-risk merge waits for the owner's go on that head:
`approvals.py approve merge <pr> --head <sha> --by owner`.

The seed's `risk` rule lets the verifier judge every change and keeps a few
paths the owner's whatever it says. `verifier: true` holds when the verifier's
newest pass on the head says anything but `Risk: low`, so the owner sees only
what no check can settle. The paths hold on their own: CI's workflows and
rulesets under `.github/`, `CODEOWNERS`, this file and gatekeeper.md, since each decides what
the gates require and who approves. `risk` also takes `labels` (such as
`size:XL` or `area:<name>`, one per line) and `always: true`, which holds every
merge for the owner. `cap: <n>` under `loop` changes the verifier's pass cap
from the skill's default, and a `plan` section with `labels` asks for the
owner's approval of a matching plan. Required reviews go in branch protection,
which the loop obeys. The template ships no `CODEOWNERS`: GitHub would ask its
owners to review every PR the loop opens. Keep paths to a team with a push
ruleset instead, and ask someone for a review by name when it needs one.

Three settings the seed leaves out change this. `auto: true` under `spec`, in place of
the list, approves every spec by policy, epics included, except
one the `risk` rule matches or one opened by an account without write access,
which waits for the owner; the rule then holds the spec instead of the merge,
so that merge needs no `approved:merge`, but for its `verifier` term, which the
gate still judges at the merge. A `signoff` section, read as `risk` is, has
the owner sign off a matching change in use after it lands: its spec says
`Sign-off: owner` or `Sign-off: none`, and its PR links the issue with
`Implements #<n>`, which leaves it open for the sign-off. `opt_out: true` under
`loop` lets a developer whose personal instructions say
`Engineering loop: off` keep their PRs out of the loop: a PR with no loop trail
passes `loop:approvals`, its author merges it, and no risk rule holds it.
Renovate (`mise run deps:renovate`) labels `verify` the updates an agent
reviews: the template, the agent packages and every major. Its routine group
runs on the developer's token, so its PRs are the developer's and a verifier
reviews them too. The commented `bot.renovate` entry in gatekeeper.md exempts them
instead: it names Renovate by its `renovate/` branch, and holds only when every
commit is the developer's (`deps:renovate` sets Renovate's git author to
your git identity) and every file matches its `paths`. The `risk` rule still holds a match on its own paths, so
a workflow update keeps waiting for the owner until `.github/**` narrows to
what it means to keep, such as `.github/rulesets/**`.

## Risk criteria

A change is high risk when it could weaken the promise that the only change made on Yahoo is
an own-team lineup move, plus one-for-one IL swaps and, in the roto account in adds mode
`live`, the one registered free-agent add/drop (ADR 0002):

- the guard (`browser/guard.py`, `guard_rules.toml`): a new host, a looser
  `action_patterns` entry, `[lineup_post]` or `[add_drop_post]` field, or any request that
  doesn't go through the guarded session;
- the write path (`browser/session.py`, `runner.py`, `engine/validate.py`,
  `engine/il_swaps.py`): a save that can skip validation or the re-read, retry a rejected save
  more than once, pass `writes_per_league_day`, move a locked player, change IL by a net
  player, or write in shadow mode;
- the adds write path (`adds_writer.py`, `adds_runner.py`, `adds_once.py`,
  `engine/droppable.py`, `engine/adds.py`, `engine/validate.py`'s `validate_add`, and any code
  that opens a session with `adds_mode="live"`: `daemon.py`'s session factory and `_adds_yahoo`,
  `cli.py`'s `adds-once`): an add/drop outside the roto account or adds mode `live`, one not registered with `expect_add_drop` as
  the validated pair, an add that isn't a free agent, a drop not on the league's droppable list,
  an entry the droppable list keeps or gains wrongly, a save past the adds caps, or a rejected
  save sent again more than once;
- the planners (`engine/h2h`, `engine/roto`, `engine/manual`) deciding who *sits* rather than
  who fills, or reading the user's starters differently;
- how the mode is set (`set_mode`, `set_mode(target="adds")`, `lineups mode`,
  `lineups adds-mode`, `--live-ok`);
- login handling: fetching a login host, filling credentials, or working around bot
  detection;
- a fixture or test data that skipped `scripts/sanitize_fixture.py`;
- a scheduler, power or adviser change that could leave a lineup unset overnight, such as a
  Claude call without its timeout, cap or rules fallback.

A parser change that could read a page wrongly without raising is high risk too, since a
misread page becomes a save.

## In use

One person, the owner, on their own Mac: the daemon runs unattended as a LaunchAgent through
the European night, on two Yahoo accounts (`h2h`, `roto`), and the plugin runs in their Claude
Code sessions over stdio. There are no other users and no network listener. Judge a finding by
what the overnight passes hit on real Yahoo pages, and by its cost: a lineup left unset or a
wrong save costs points the owner finds only the next morning. Hostile input counts at one
boundary: Yahoo's pages and Claude's answers are untrusted, and nothing in them may lead to a
request beyond an own-team lineup save or the registered roto add/drop. A changed Yahoo layout
is a core path: it must become an alert, never a crash or a write.

## Worktree

`git worktree add .worktrees/<branch> -b <branch> <base>` from the main checkout
(`.worktrees/` is gitignored), then `mise run setup:dev` in the new worktree (`uv sync` and the
git hooks). Never run `lineups install` from a worktree, since the plist would point the daemon
at it. Nothing needs to run before removing one.

## Ledger

The path of the file that lists known limitations, one line each.

## Verifier checklist

`.claude/agents/guard-reviewer.md`, for any change under `src/lineups_agent/browser/`,
`runner.py`, `engine/validate.py`, `guard_rules.toml`, the adds write path (`adds_writer.py`,
`adds_runner.py`, `adds_once.py`, `engine/droppable.py`, `engine/adds.py`) or how adds mode is
set (`lineups adds-mode`, `set_mode(target="adds")`, and any code that opens a session with
`adds_mode="live"`: `daemon.py`'s session factory and `_adds_yahoo`, `cli.py`'s `adds-once`):
its six checks (guard bypass, rule loosening, write safety, adds safety, login handling, data
leaks).
