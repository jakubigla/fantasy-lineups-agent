"""macOS notifications, alert de-duplication and the nightly markdown summary."""

import os
import subprocess
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from lineups_agent.state import StateStore


def _quote(text: str) -> str:
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + text.replace("\r", " ").replace("\n", " ") + '"'


def notify(title: str, body: str, runner=subprocess.run) -> None:
    """Show a macOS notification. Never raises: a failed notification must not hurt the daemon."""
    script = f"display notification {_quote(body)} with title {_quote(title)}"
    try:
        runner(["osascript", "-e", script], check=False, timeout=10, capture_output=True)
    except Exception as exc:  # noqa: BLE001
        print(f"notification failed: {exc}", file=sys.stderr)


# Alerts the user must act on, and every roster change (a roto add/drop, ADR 0002);
# everything else is logged only (status, nightly summary).
NOTIFY_PREFIXES = ("login:", "guard:", "roster:")
NOTIFY_KEYS = frozenset({"crash", "battery"})


def notifies(key: str) -> bool:
    """True when an alert with this key should pop a macOS notification."""
    return key in NOTIFY_KEYS or key.startswith(NOTIFY_PREFIXES)


class Alerts:
    def __init__(self, store: StateStore, notifier: Callable[[str, str], None] = notify) -> None:
        self._store = store
        self._notifier = notifier

    def alert(self, key: str, title: str, body: str, now: datetime) -> bool:
        """Log the alert (de-duplicated per key); notify only when the user must act.

        Returns whether the alert passed de-duplication, notified or not.
        """
        sent = self._store.alert_allowed(key, now)
        notified = sent and notifies(key)
        payload = {"key": key, "title": title, "body": body, "sent": sent, "notified": notified}
        self._store.log("alert", payload, now)
        if notified:
            self._notifier(title, body)
        return sent


def _league_section(item: dict) -> list[str]:
    lines = [f"## {item['league_name']} ({item['account']})", ""]
    if item.get("shadow"):
        lines += ["Shadow mode: nothing was saved.", ""]
    if item.get("used_claude"):
        lines.append("Claude")
    else:
        lines.append(f"Rules (fallback: {item.get('fallback_reason') or 'unknown'})")
    lines.append("")
    for heading, key in (
        ("Moves", "moves"),
        ("Late swaps", "late_swaps"),
        ("Not saved", "not_saved"),
    ):
        if item.get(key):
            lines += [f"### {heading}", ""]
            lines += [f"- {m['name']}: {m['from']} → {m['to']}" for m in item[key]]
            lines.append("")
    if item.get("kept_manual"):
        lines += ["### Manual choices kept", ""]
        lines += [f"- {name}" for name in item["kept_manual"]]
        lines.append("")
    if item.get("problems"):
        lines += ["### Problems", ""]
        lines += [f"- {p}" for p in item["problems"]]
        lines.append("")
    return lines


def write_summary(
    outcomes_by_league: list[dict],
    night: date,
    out_dir: Path,
    adds: list[str] | None = None,
    adds_mode: str = "shadow",
) -> Path:
    """The night's Markdown summary; ``adds`` are the overnight adds' lines
    (``adds_runner.summary_lines``), shown under their own heading when there are any."""
    items = outcomes_by_league
    saved = sum(1 for i in items if not i.get("shadow") and (i.get("moves") or i.get("late_swaps")))
    unsaved = sum(1 for i in items if i.get("not_saved"))
    late = sum(len(i.get("late_swaps", [])) for i in items)
    problems = sum(len(i.get("problems", [])) for i in items)
    lines = [
        f"# Lineups — {night.isoformat()}",
        "",
        (
            f"{len(items)} leagues · {saved} saved · {unsaved} not saved · "
            f"{late} late swaps · {problems} problems"
        ),
        "",
    ]
    for item in outcomes_by_league:
        lines += _league_section(item)
    if adds:
        lines += [f"## Overnight adds ({adds_mode})", ""]
        if adds_mode == "shadow":
            lines += ["Shadow mode: nothing was added or dropped.", ""]
        lines += [f"- {line}" for line in adds]
        lines.append("")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{night.isoformat()}.md"
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    tmp.replace(path)
    return path
