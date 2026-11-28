# Quiet notifications — short design

## Why
The daemon pops a macOS notification for every alert (page timeouts, injured starters with no
replacement, the nightly summary). The user finds these unnecessary, but still wants insight into
how the agent is doing — on demand, not as interruptions.

## Approaches
1. **Quiet, ask when you want (picked).** Notify only when the user must act; everything else is
   logged and readable through the nightly summary, `lineups status` and the chat plugin.
2. Option 1 plus a local status page refreshed after each pass — more work; deferred.
3. A single morning digest notification — not requested.

## Design
- `Alerts.alert` keeps logging every alert (event `alert`, de-duplicated as today), but calls the
  macOS notifier only for keys that need the user:
  - `login:<account>` — Yahoo logged out; the agent can do nothing until `lineups login`.
  - `crash` — the daemon hit an unexpected error.
  - `guard:<account>` — an alarming blocked request (something tried a non-lineup action).
  - `battery` — on battery at night, so the overnight checks cannot run (my call: added after
    approval; it needs the user to plug in, like a logout).
- The nightly summary notification (`SUMMARY_TITLE`) is no longer shown; the summary file is still
  written.
- Every other alert (`fetch:`, `parse:`, `unfilled:`, `kept_override:`, `pace:`, `ranks:`,
  `illegal:`, `error:`, `write_cap:`, `claude`, `save_failed`) stays visible in `lineups status`
  (alerts in the last 24 h), the chat plugin's `status` tool and the nightly summary's problems.
- Install the chat plugin so "how did last night go?" works from any Claude Code session.

## Non-goals
- No watchdog for a fully dead daemon: launchd KeepAlive restarts it, and `status` shows the
  heartbeat age.
- No status page or digest (approaches 2 and 3).

## Left to the builder
- Where the allow-list lives (a module constant in `notify.py` is enough; no config knob).
