"""Basketball Monster rows matched to Yahoo players by name and team (h2h-advisor's
``identity``).

Names are compared in a form equal across the two sites for the same player
(``normalize_name``: accents, apostrophes, dots, hyphens and a trailing Jr/Sr/II-IV go),
teams as canonical tricodes (``team_code``). Yahoo shortens some first names ("N.
Alexander-Walker", "Nic Claxton") where BBM spells them out: a player with no exact match
takes the one BBM row of his team whose other name tokens are his and whose first token
is a prefix of his, or his of it. Then, for a player traded since BBM's page, the one row
of his name on any team. Anything ambiguous or missing is no match, never a guess.

The players a packet shows are matched together (``match_all``, h2h-advisor's
``reconcile_keys``): a near or same-name match never takes a row another of them matches
exactly, and a row two of them would take goes to neither.
"""

import unicodedata
from collections import Counter
from collections.abc import Sequence

from lineups_agent.models import BbmRow

__all__ = ["match", "match_all", "normalize_name", "player_key", "team_code"]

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
    """The one row of ``rows`` that is Yahoo's ``name`` of ``team``, or None (``match_all``
    for one player)."""
    return match_all([(name, team)], rows)[0]


def match_all(players: Sequence[tuple[str, str]], rows: Sequence[BbmRow]) -> list[BbmRow | None]:
    """The row of ``rows`` for each of Yahoo's ``(name, team)`` ``players``, or None.

    Exact name and team first. A player with none takes the sole row of his team whose
    name differs only in a first name one is a prefix of the other's, else the sole row of
    his name on any team (traded since); never a row whose name and team are another
    player's here, and never a row two players here would take."""
    row_keys = [player_key(r.name, r.nba_team) for r in rows]
    keys = list(dict.fromkeys(player_key(name, team) for name, team in players))
    found: dict[str, int | None] = {}
    for key in keys:
        exact = [i for i, k in enumerate(row_keys) if k == key]
        if exact:
            found[key] = exact[0] if len(exact) == 1 else None
    taken = {i for i, k in enumerate(row_keys) if k in found}
    proposed = {key: _near(key, rows, taken) for key in keys if key not in found}
    claims = Counter(i for i in proposed.values() if i is not None)
    for key, i in proposed.items():
        found[key] = i if i is not None and claims[i] == 1 else None
    out: list[BbmRow | None] = []
    for name, team in players:
        i = found[player_key(name, team)]
        out.append(None if i is None else rows[i])
    return out


def _near(key: str, rows: Sequence[BbmRow], taken: set[int]) -> int | None:
    """The index of the one free row (not in ``taken``) a player of ``key`` with no exact
    match may take: his team's row with his name but a prefix-aligned first name, else
    the row of his name on any team. None when there is none, or more than one."""
    canonical, _, code = key.rpartition("|")
    tokens = canonical.split()
    free = [i for i in range(len(rows)) if i not in taken]
    # A one-token name has no near match: no row of two tokens or more has its rest, [].
    near = [
        i
        for i in free
        if team_code(rows[i].nba_team) == code
        and len(other := normalize_name(rows[i].name).split()) > 1
        and other[1:] == tokens[1:]
        and _first_names_align(tokens[0], other[0])
    ]
    if len(near) == 1:
        return near[0]
    if near:
        return None
    same_name = [i for i in free if normalize_name(rows[i].name) == canonical]
    return same_name[0] if len(same_name) == 1 else None
