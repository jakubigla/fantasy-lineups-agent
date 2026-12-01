---
applyTo: "tests/**"
description: Tests stay hermetic and never touch a live site
---

# Tests

- No test touches a live site. Parsers are tested against saved fixtures in
  `tests/fixtures/yahoo/`.
- **Tests stay hermetic.** Point `LINEUPS_AGENT_HOME` at `tmp_path` in any test that reaches
  `paths`. Never read the real `~/.config/fantasy-lineups-agent` or
  `~/.local/share/fantasy-lineups-agent`.
