import json
from pathlib import Path

SETTINGS = Path(__file__).resolve().parents[1] / ".claude" / "settings.json"


def _permissions() -> dict[str, list[str]]:
    return json.loads(SETTINGS.read_text())["permissions"]


def test_shared_settings_ask_nothing_for_git_or_gh():
    # The owner turned these prompts off (#13): the loop pushes, lands and releases on its own.
    ask = _permissions().get("ask", [])
    assert [r for r in ask if r.startswith(("Bash(git ", "Bash(gh "))] == []


def test_shared_settings_still_guard_the_product_promise():
    permissions = _permissions()
    for rule in (
        "Bash(uv run lineups run-once:*)",
        "Bash(uv run lineups mode:*)",
        "Bash(uv run lineups install:*)",
        "Bash(uv run lineups uninstall:*)",
        "Edit(src/lineups_agent/browser/guard_rules.toml)",
    ):
        assert rule in permissions["ask"]
    for rule in ("Bash(uv run lineups login:*)", "Bash(lineups login:*)"):
        assert rule in permissions["deny"]
