"""Basketball Monster rows matched to Yahoo players by name and team (h2h-advisor's
``identity``).

Names are compared in a form equal across the two sites for the same player
(``normalize_name``: accents, apostrophes, dots, hyphens and a trailing Jr/Sr/II-IV go),
teams as canonical tricodes (``team_code``). Yahoo shortens some first names ("N.
Alexander-Walker", "Nic Claxton") where BBM spells them out: a player with no exact match
takes the one BBM row of his team whose other name tokens are his and whose first token
is a prefix of his, or his of it. Then, for a player traded since BBM's page, the one row
of his name on any team. Anything ambiguous or missing is no match, never a guess.
"""

import unicodedata
from collections.abc import Sequence

from lineups_agent.models import BbmRow

__all__ = ["match", "normalize_name", "player_key", "team_code"]

# Characters NFKD does not decompose into base letter + combining mark.
_UNDECOMPOSED = str.maketrans({"ø": "o", "đ": "d", "ł": "l", "æ": "ae", "ß": "ss"})
_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})

TEAM_ALIASES: dict[str, str] = {
    "GS": "GSW",
    "NY": "NYK",
    "SA": "SAS",
    "NO": "NOP",
    "NOR": "NOP",  # Basketball Monster
    "PHO": "PHX",  # Basketball Monster
    "UTAH": "UTA",
    "WSH": "WAS",
    "BRK": "BKN",
    "CHO": "CHA",
}


def normalize_name(name: str) -> str:
    """Canonical form of a player name, equal across sites for the same player."""
    decomposed = unicodedata.normalize("NFKD", name.lower())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    mapped = stripped.translate(_UNDECOMPOSED)
    cleaned = mapped.replace("'", "").replace("’", "").replace(".", "").replace("-", " ")
    tokens = cleaned.split()
    if len(tokens) > 1 and tokens[-1] in _SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def team_code(code: str) -> str:
    """NBA tricode for a site's team code; unknown codes pass through uppercased."""
    upper = code.strip().upper()
    return TEAM_ALIASES.get(upper, upper)


def player_key(name: str, team: str) -> str:
    return f"{normalize_name(name)}|{team_code(team)}"


def _first_names_align(a: str, b: str) -> bool:
    """One first token is a prefix of the other (an initial is a one-letter token)."""
    return a.startswith(b) or b.startswith(a)


def match(name: str, team: str, rows: Sequence[BbmRow]) -> BbmRow | None:
    """The one row of ``rows`` that is Yahoo's ``name`` of ``team``, or None.

    Exact name and team first; then the sole row of the same team whose name differs
    only in a first name one is a prefix of the other's; then the sole row of the same
    name on any team (traded since)."""
    key = player_key(name, team)
    exact = [r for r in rows if player_key(r.name, r.nba_team) == key]
    if exact:
        return exact[0] if len(exact) == 1 else None
    tokens = normalize_name(name).split()
    if len(tokens) > 1:
        code = team_code(team)
        near = [
            r
            for r in rows
            if r.nba_team == code
            and len(other := normalize_name(r.name).split()) > 1
            and other[1:] == tokens[1:]
            and _first_names_align(tokens[0], other[0])
        ]
        if len(near) == 1:
            return near[0]
        if near:
            return None
    canonical = normalize_name(name)
    same_name = [r for r in rows if normalize_name(r.name) == canonical]
    return same_name[0] if len(same_name) == 1 else None
