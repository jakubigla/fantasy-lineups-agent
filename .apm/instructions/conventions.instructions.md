---
applyTo: "**"
description: Code style, commit and PR conventions, and where the version lives
---

# Conventions

- Ruff-clean, typed and plain. Prefer dataclasses in `models.py` over loose dicts.
- Conventional commits (`feat(roto): …`, `fix(guard): …`, `chore(release): …`). One PR per
  change, squash-merged into `main`.
- PR bodies say **why**, **what**, and **testing**: which test files ran and which did not.
- The version lives in four places and changes together: `pyproject.toml`,
  `.claude-plugin/plugin.json`, the README badge and `uv.lock` (`uv lock`). Plugin installs only
  update when it changes. `/release` does it.
