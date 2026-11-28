"""Player name normalisation for matching across sources."""

import re
import unicodedata


def normalize_name(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name.casefold())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    spaced = stripped.replace("-", " ")
    kept = "".join(c for c in spaced if c.isalnum() or c.isspace())
    return re.sub(r"\s+", " ", kept).strip()
