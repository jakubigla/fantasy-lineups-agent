---
applyTo: "**"
description: Project commands, which tests to run, and the commands an agent must never run
---

# Commands

```sh
uv run pytest tests/test_h2h.py -q             # run the test file(s) for the code you changed
uv run pytest tests/test_h2h.py -k overflow    # or narrower
uv run ruff check src tests scripts            # lint (must be clean)
uv run lineups run-once --account h2h          # one pass now; shadow unless live + --live-ok
uv run lineups chat-serve                      # chat MCP server on stdio
uv run lineups discover <account>              # save sanitized pages for parser work
```

- Run only the tests for what you changed, never the whole suite. Tests marked `browser` launch a
  real Chrome and `live` ones hit Yahoo: both are deselected by default. Run `browser` ones only
  if you changed `browser/session.py`, and never run `live` ones. Once they all pass on a new
  Chrome, set `TESTED_CHROME_MAJOR` in `tested_chrome.py` to its major version.
- **Never run `lineups login`.** It opens a headed Chrome for a human to type credentials. Ask
  the user to run it.
- **Never run `lineups run-once --live-ok`, `lineups mode live` or `lineups install`** on the
  user's machine unless they ask. They write to Yahoo or change the running daemon.
