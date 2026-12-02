"""Player name normalisation for matching across sources."""

import re
import unicodedata


def fold(text: str) -> str:
    """``text`` casefolded, compatibility-decomposed and without accents."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalize_name(name: str) -> str:
    spaced = fold(name).replace("-", " ")
    kept = "".join(c for c in spaced if c.isalnum() or c.isspace())
    return re.sub(r"\s+", " ", kept).strip()
