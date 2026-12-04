"""Pure parsers for the Basketball Monster projection pages (h2h-advisor's, ported).

Both pages (``dailyprojections.aspx`` and ``Projections.aspx``) render one player table.
It is found by its header text (``Name``, ``Team``, ``g``), never by CSS class (BBM once gave
the games table the player table's class) and never by index; columns likewise. A missing
or ambiguous table, or a missing required column, raises ``ParseError``: nothing is
returned partially. The header row repeats inside the body every 16 rows; those are
skipped.
"""

import re
from datetime import date

from selectolax.lexbor import LexborHTMLParser, LexborNode

from lineups_agent.bbm import urls
from lineups_agent.bbm.identity import team_code
from lineups_agent.models import AnalystTag, BbmLine, BbmPage, BbmRow, BbmScope

__all__ = ["ParseError", "parse_page", "split_positions"]

PAGE = "bbm"


class ParseError(Exception):
    """A Basketball Monster page that does not read as one: its layout changed."""

    def __init__(self, page: str, what: str) -> None:
        super().__init__(f"{page}: {what}")
        self.page = page
        self.what = what


# Stat column headers per scope: line field -> accepted headers (exactly one must be
# present). The rest-of-season page shows per-game numbers. The daily page shows one
# day's numbers under day names when loaded by GET, and under the per-game names after a
# postback (a date or filter change); for a day with one game they are the same numbers.
_PER_GAME: dict[str, str] = {
    "pts": "p/g", "tpm": "3/g", "reb": "r/g", "ast": "a/g", "stl": "s/g",
    "blk": "b/g", "to": "to/g", "fga": "fga/g", "fta": "fta/g",
}  # fmt: skip
_DAY: dict[str, str] = {
    "pts": "pts", "tpm": "3", "reb": "reb", "ast": "ast", "stl": "stl",
    "blk": "blk", "to": "to", "fga": "fga", "fta": "fta",
}  # fmt: skip
_STAT_HEADERS: dict[BbmScope, dict[str, tuple[str, ...]]] = {
    "day": {field: (_DAY[field], _PER_GAME[field]) for field in _DAY},
    "ros": {field: (name,) for field, name in _PER_GAME.items()},
}
_FG_PCT = "fg%"
_FT_PCT = "ft%"
_BASE_HEADERS = ("Value", "Name", "Team", "Pos", "g")
_PLAYER_HEADERS = ("Name", "Team", "g")  # the player table's header cells

_POSITION = re.compile(r"PG|SG|SF|PF|G|F|C")
_BBM_ID = re.compile(r"[?&]i=(\d+)")
_GAMES_MISSED = re.compile(r"\s+\d+g$")


def _norm(text: str | None) -> str:
    return " ".join((text or "").replace("\xa0", " ").split())


def split_positions(text: str) -> tuple[str, ...]:
    """``SFPF`` or ``SF PF`` -> ``("SF", "PF")``; unknown text is a ParseError."""
    compact = "".join(_norm(text).split())
    found = _POSITION.findall(compact)
    if not found or "".join(found) != compact:
        raise ParseError(PAGE, f"unrecognised positions {text!r}")
    return tuple(found)


def _number(text: str, column: str) -> float | None:
    """A cell's number; None for a blank cell. ``$84``, ``+0.05``, ``.513`` work."""
    cleaned = _norm(text).replace("$", "").replace(",", "").lstrip("+")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        raise ParseError(PAGE, f"{column}: expected a number, got {text!r}") from None


def _rank(text: str) -> int | None:
    value = _number(text, "Rank")
    if value is None:
        return None
    if value != int(value) or value < 1:
        raise ParseError(PAGE, f"Rank: expected a positive whole number, got {text!r}")
    return int(value)


def _fraction(text: str, column: str) -> float:
    """A percentage shown as ``.513`` or ``51.3``, as a fraction (blank is 0)."""
    value = _number(text, column)
    if value is None:
        return 0.0
    return value / 100 if value > 1 else value


def _selected(tree: LexborHTMLParser, name: str) -> str | None:
    """Value of the selected option of ``<select name=...>`` (the first if none is)."""
    select = tree.css_first(f'select[name="{name}"]')
    if select is None:
        return None
    options = select.css("option")
    chosen = next((o for o in options if "selected" in o.attributes), None)
    if chosen is None and options:
        chosen = options[0]
    return None if chosen is None else (chosen.attributes.get("value") or "")


def _league_options(tree: LexborHTMLParser) -> dict[str, str]:
    select = tree.css_first(f'select[name="{urls.LEAGUE_CONTROL}"]')
    if select is None:
        return {}
    return {o.attributes.get("value") or "": _norm(o.text()) for o in select.css("option")}


def _game_date(tree: LexborHTMLParser) -> date:
    field = tree.css_first(f'input[name="{urls.DATE_FIELD}"]')
    if field is None:
        raise ParseError(PAGE, f"missing {urls.DATE_FIELD} input")
    raw = field.attributes.get("value") or ""
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ParseError(PAGE, f"{urls.DATE_FIELD}: expected yyyy-mm-dd, got {raw!r}") from None


def _header_titles(table: LexborNode) -> list[str] | None:
    """Normalised text of the table's first header row (None: no header row)."""
    row = next((r for r in table.css("tr") if r.css_first("th")), None)
    return None if row is None else [_norm(th.text()) for th in row.css("th")]


def _status(cell: LexborNode) -> str | None:
    square = cell.css_first("span.status-square")
    if square is None:
        return None
    label = _GAMES_MISSED.sub("", _norm(square.text(deep=False)))
    return label or None


def _tags(cell: LexborNode) -> tuple[AnalystTag, ...]:
    """Each ``span.badge`` in the Analysts cell reads ``<analyst> [<tag>]``; its tooltip
    (``title``) is the analyst's note."""
    tags: list[AnalystTag] = []
    for badge in cell.css("span.badge"):
        analyst, _, tag = _norm(badge.text()).partition(" ")
        if not analyst:
            raise ParseError(PAGE, "Analysts: a badge without an analyst's name")
        tip = badge.css_first("[title]")
        note = _norm(tip.attributes.get("title")) if tip is not None else ""
        tags.append(AnalystTag(analyst, tag or None, note or None))
    return tuple(tags)


def parse_page(html: str, scope: BbmScope) -> BbmPage:
    """Parse a daily (``day``) or rest-of-season (``ros``) projections page."""
    tree = LexborHTMLParser(html)
    tables = [
        t for t in tree.css("table") if all(h in (_header_titles(t) or []) for h in _PLAYER_HEADERS)
    ]
    if not tables:
        raise ParseError(PAGE, f"missing player table (headers {', '.join(_PLAYER_HEADERS)})")
    if len(tables) > 1:
        raise ParseError(PAGE, "several player tables")
    titles = _header_titles(tables[0]) or []
    columns: dict[str, int] = {}
    for position, title in enumerate(titles):
        columns.setdefault(title, position)

    stat_headers: dict[str, str] = {}
    missing = [h for h in _BASE_HEADERS if h not in columns]
    for field, accepted in _STAT_HEADERS[scope].items():
        present = [h for h in accepted if h in columns]
        if len(present) > 1:
            raise ParseError(PAGE, f"ambiguous columns: {', '.join(present)}")
        if present:
            stat_headers[field] = present[0]
        else:
            missing.append(accepted[0])
    missing += [h for h in (_FG_PCT, _FT_PCT) if h not in columns]
    if missing:
        raise ParseError(PAGE, f"missing columns: {', '.join(missing)}")

    filter_value = _selected(tree, urls.FILTER_CONTROL)
    if filter_value is None:
        raise ParseError(PAGE, f"missing {urls.FILTER_CONTROL} select")
    game_date = _game_date(tree) if scope == "day" else None

    rows: list[BbmRow] = []
    for tr in tables[0].css("tr"):
        if tr.css_first("th"):
            continue  # the header, repeated inside tbody
        cells = tr.css("td")
        if not cells:
            continue
        if len(cells) != len(titles):
            raise ParseError(PAGE, f"row has {len(cells)} cells, the header has {len(titles)}")
        link = cells[columns["Name"]].css_first("a")
        if link is None:
            continue
        id_match = _BBM_ID.search(link.attributes.get("href") or "")

        def text(header: str, cells: list[LexborNode] = cells) -> str:
            return cells[columns[header]].text() or ""

        stats = {f: _number(text(h), h) or 0.0 for f, h in stat_headers.items()}
        rows.append(
            BbmRow(
                name=_norm(link.text()),
                nba_team=team_code(_norm(text("Team"))),
                bbm_id=id_match.group(1) if id_match else "",
                positions=split_positions(text("Pos")),
                value=_number(text("Value"), "Value"),
                rank=_rank(text("Rank")) if "Rank" in columns else None,
                games=_number(text("g"), "g") or 0.0,
                line=BbmLine(
                    pts=stats["pts"],
                    tpm=stats["tpm"],
                    reb=stats["reb"],
                    ast=stats["ast"],
                    stl=stats["stl"],
                    blk=stats["blk"],
                    to=stats["to"],
                    fg_pct=_fraction(text(_FG_PCT), _FG_PCT),
                    fga=stats["fga"],
                    ft_pct=_fraction(text(_FT_PCT), _FT_PCT),
                    fta=stats["fta"],
                ),
                minutes=_number(text("m/g"), "m/g") if "m/g" in columns else None,
                status=_status(cells[columns["Inj"]]) if "Inj" in columns else None,
                tags=_tags(cells[columns["Analysts"]]) if "Analysts" in columns else (),
            )
        )

    return BbmPage(
        rows=tuple(rows),
        game_date=game_date,
        filter_value=filter_value,
        league_value=_selected(tree, urls.LEAGUE_CONTROL),
        league_options=_league_options(tree),
    )
