# Quiet Notifications Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show macOS notifications only for alerts that need the user; keep every alert logged and visible in status.

**Architecture:** `Alerts.alert` keeps its de-duplication and logging, adds a `notified` flag to the logged payload, and calls the notifier only for allow-listed keys. The daemon stops notifying the nightly summary. `status` (CLI and chat) shows which alerts were notified.

**Tech Stack:** Python 3.12, pytest.

**Spec:** docs/superpowers/specs/2026-11-27-quiet-notifications-design.md

## Global Constraints

- Notify only keys `login:<account>`, `guard:<account>`, `crash`, `battery`.
- Every alert is still logged as event `alert` with `key`, `title`, `body`, `sent` (de-dup passed) — `sent` keeps its meaning.
- The nightly summary file is still written and the `summary` event still logged; only the notification goes.

## Review Focus

- A quiet alert that passes de-dup must still consume the 6 h de-dup window (so status does not show it as "throttled" next time) — pinned by the notify test.
- `lineups status` must not label quiet alerts "(not sent)" as if something failed — it labels them "(quiet)".

---

### Task 1: Quiet alerts

**Files:**
- Modify: `src/lineups_agent/notify.py` (`Alerts.alert`, new `NOTIFY_KEYS`, `notifies(key) -> bool`)
- Modify: `src/lineups_agent/daemon.py` (summary: drop `self._notifier(SUMMARY_TITLE, line)`)
- Modify: `src/lineups_agent/chat_server.py` (status alert rows gain `notified`)
- Modify: `src/lineups_agent/cli.py` (status prints "(quiet)" / "(throttled)")
- Test: `tests/test_notify.py`, `tests/test_scheduler.py`, `tests/test_chat_server.py`, `tests/test_cli.py`

- [ ] **Step 1: Tests**
  - `test_only_actionable_alerts_notify`: with a recording notifier, `fetch:1`, `unfilled:1:x`, `claude` log with `sent=True, notified=False` and do not notify; `login:h2h`, `guard:roto`, `crash`, `battery` notify with `notified=True`.
  - `test_alert_deduped_within_six_hours`: unchanged keys still pass; replace `"other"` with `"crash"`.
  - `test_summary_written_and_notified` → `test_summary_written_not_notified`: `h.notified == []`; summary event still logged. Same for the two other summary tests (`len(h.notified) == 0`).
  - chat status: rows carry `notified` (missing in old payloads → `False`).
- [ ] **Step 2: Run them, expect failures**
- [ ] **Step 3: Implement** as in the Architecture line.
- [ ] **Step 4: Run** `uv run pytest tests/test_notify.py tests/test_scheduler.py tests/test_chat_server.py tests/test_cli.py -q` and `uv run ruff check src tests` — all pass.
- [ ] **Step 5: Commit**, restart the service (`uv run lineups install`), install the chat plugin.
