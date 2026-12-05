# 3. The cockpit is an on-demand localhost server

- Status: accepted
- Spec: issue #64

## Context

The owner runs the agent in shadow mode to decide whether to trust it with their lineups. To
judge its plans as an expert they need every plan with its reasons and the roster around it,
and a place to record "agree" or "I'd do it differently". They asked for "a server side
application, not html, something you will open for me when I ask in a Claude Code session".

Three ways to show it:

1. **A static HTML file** written after each pass and opened from disk. No listener at all, but
   a verdict needs somewhere to go: a file page can't write to the state DB, and a page that
   asks the owner to copy verdicts back is not a cockpit.
2. **A listener inside the daemon.** Always up, but the daemon is the process that holds the
   Yahoo sessions and the write guard. A socket there, open for days, puts a network surface next
   to the one thing that may write to Yahoo, and every bug in it can crash the overnight loop.
3. **An on-demand server in its own process**, started when the owner asks and gone when they
   stop using it.

## Decision

Option 3. `lineups dashboard` and the plugin's `open_dashboard` tool reuse a server that answers,
else start one detached (`python -m lineups_agent.dashboard`, its own session), and open it in
the default browser.

- **Bound to 127.0.0.1 on a free port.** A random token in the opening URL is traded for
  an HttpOnly, SameSite=Strict cookie. Every other request needs that cookie and a Host of
  `127.0.0.1:<port>` or `localhost:<port>` (no DNS rebinding), else 403. A POST from another
  origin is refused too.
- **Gone when idle:** it exits after 2 hours without a request. Its pid, port, token and start
  time sit in `<data>/dashboard.json` (mode 0600), which the launcher reads to reuse it.
- **Server-side pages**, Python's standard library only (`http.server`), every value escaped,
  one inline stylesheet and a few lines of script under a per-response CSP nonce, nothing fetched
  from the network.
- **Local state only.** It reads the state DB (events, cached league settings, counters), status,
  the droppable file, the who-gains map (in the history store's file) and the owner's hints, and
  writes one thing: the owner's verdicts (the `verdicts` table). It never imports the browser package and
  never touches Yahoo. The verdicts change nothing the agent does.

## Consequences

- The daemon keeps no listener; nothing listens on the Mac unless the owner opened the cockpit
  in the last two hours.
- The plan's reasons have to be in the DB for the cockpit to show them: the runner logs a
  `plan_detail` event per league and date whose plan has moves. Plans logged before it show their
  moves only.
- A second process reads the state DB while the daemon writes it; SQLite's WAL mode and the busy
  timeout already allow that.
