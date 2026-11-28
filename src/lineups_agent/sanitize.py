"""Sanitize saved Yahoo HTML: crumbs, emails and cookie literals.

Also usable as ``uv run python scripts/sanitize.py FILE...`` (rewrites in place). Idempotent.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_CRUMB_NAME = r'name=["\'][^"\']*crumb[^"\']*["\']'
_CRUMB_PATTERNS = [
    # <input name="crumb" value="..."> (also uh-crumb, jsapicrumb), either attribute order
    (re.compile(r"(" + _CRUMB_NAME + r"[^>]*?\bvalue=[\"'])[^\"']*"), r"\g<1>X"),
    (
        re.compile(r"(\bvalue=[\"'])[^\"']*([\"'][^>]*?" + _CRUMB_NAME + ")"),
        r"\g<1>X\g<2>",
    ),
    # crumb=... in URLs / JS (also percent- or &amp;-terminated)
    (re.compile(r"(\bcrumb=)[^&\s\"'<>;\\]+"), r"\g<1>X"),
    # "crumb":"..." / "chat_context_crumb":"..." in JSON (optionally escaped quotes)
    (re.compile(r'("\w*crumb\\?"\s*:\s*\\?")[^"\\]*'), r"\g<1>X"),
    # crumb: '...' in inline JS
    (re.compile(r"(\bcrumb\s*:\s*')[^']*"), r"\g<1>X"),
]
# Yahoo account menu: the signed-in user's display name.
_ACCOUNT_LABEL = re.compile(r"(Manage your Yahoo accounts: )[^(\"]*\(")
_ACCOUNT_NAME = re.compile(
    r'(<h2 class="_yb_\w+">)(?:<span[^>]*>[^<]*</span>)+(<div class="_yb_\w+">'
    r"user@example\.invalid</div>)"
)
_EMAIL = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}"
)
_SAFE_EMAIL = "user@example.invalid"
_COOKIE = re.compile(r"set-cookie|document\.cookie", re.IGNORECASE)


def sanitize(html: str) -> str:
    for pattern, repl in _CRUMB_PATTERNS:
        html = pattern.sub(repl, html)
    html = _EMAIL.sub(_SAFE_EMAIL, html)
    html = _ACCOUNT_LABEL.sub(r"\g<1>User (", html)
    html = _ACCOUNT_NAME.sub(r"\g<1><span>User</span>\g<2>", html)
    return _COOKIE.sub("REDACTED", html)


def main(argv: list[str]) -> int:
    for name in argv:
        path = Path(name)
        path.write_text(sanitize(path.read_text(encoding="utf-8")), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
