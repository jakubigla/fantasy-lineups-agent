"""Turn a saved, logged-in Yahoo/BBM page into a safe test fixture.

Usage:
    uv run python scripts/sanitize_fixture.py yahoo SRC.html DST.html [--name NAME ...] [--map NAME=LABEL ...]
    uv run python scripts/sanitize_fixture.py bbm SRC.html DST.html [--name NAME ...] [--map NAME=LABEL ...] [--keep-team TEAM]

The sanitizer lives in ``lineups_agent.fixture_sanitize`` (the adds watch passes record
pages through it as well); its docstring says what it removes and relabels.
"""

import sys

from lineups_agent.fixture_sanitize import main

if __name__ == "__main__":
    sys.exit(main())
