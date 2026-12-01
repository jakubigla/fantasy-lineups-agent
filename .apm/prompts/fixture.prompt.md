---
description: Turn live Yahoo pages into sanitized parser test fixtures
argument-hint: "<h2h|roto> [L:T ...] [fixture-dir]"
---

Make parser fixtures from: `$ARGUMENTS`

1. Confirm the pages are ones we already read through `yahoo/urls.py`. The guard must allow them, and this is not the moment to widen the guard.
2. Ask me to run `uv run lineups discover <account> [--team L:T ...] --out <dir>` myself, since it uses my logged-in profile, and to tell you the folder it wrote. `discover` only blanks crumbs and emails; the pages still hold real names.
3. Sanitize each page into `tests/fixtures/yahoo/<account>/<fixture-dir>/` with `uv run python scripts/sanitize_fixture.py yahoo SRC DST`. Use `--map` so league and team names agree with the existing fixtures (`League N`, `Team N`), and give each real league id a fake one that is not used yet, in file names and contents alike.
4. **Check the output yourself** before it goes anywhere: grep it for `@`, `crumb`, cookies, `/profile/`, and any league id, league, team or manager name from my config or the source pages. If anything personal is left, stop and tell me.
5. Delete the unsanitized source files. Add or extend a parser test in `tests/test_parsers.py` that reads the new fixture, then run just that test file.
