"""The ``may_miss`` event (#87): a regular who may miss his team's next games, standing across
nights. Pure: the watch pass keeps what ``update`` gives in the state DB and hands it back on
the next pass.

``update`` raises one for a regular (an entry of the who-gains map, matched by name and team)
when

- the NBA's injury report lists him ``Out`` or ``Doubtful`` for his team's next game, the
  earliest game date the report holds for his team; or
- an X post from one of the accounts the agent reads (``[adds] x_accounts`` and
  ``x_filtered_accounts``) names him (``events.link_posts``: his full name, or a surname the
  post's team makes his) and holds one of ``INJURY_WORDS``.

A source raises him only if he has not played (a box score line with minutes) in a game that
tipped after it: news he has already played through raises nothing. A source later than the
one that raised him becomes its source, and the report raising him marks him ``listed``.

A raised one stands until

- he plays in a game that tipped after its latest source;
- a report published after its latest source lists him ``Available`` or ``Probable`` for his
  team's next game, or, once a report has listed him, holds his team's next game without him
  (a team the report holds no line for has not dropped him);
- ``DAYS`` pass after its latest source with neither (each source that raises him again, the
  report on each day it still lists him out, keeps it standing); or
- he is no longer a regular of that team in the map.

Its games missed are his team's final games that tipped after it was first raised in which he
did not play, each counted once.
"""

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from lineups_agent.engine.events import link_posts
from lineups_agent.models import (
    InjuryReport,
    InjuryRow,
    MayMiss,
    MissSource,
    NbaBoxScore,
    NbaPlayerLine,
    SocialPost,
    WhoGains,
)
from lineups_agent.names import normalize_name

__all__ = ["DAYS", "INJURY_WORDS", "from_json", "to_json", "update"]

DAYS = timedelta(days=14)  # a may_miss no source has raised again in this long ends
RAISES = frozenset({"Out", "Doubtful"})  # the report's statuses that raise one
CLEARS = frozenset({"Available", "Probable"})  # and those that end one
FINAL = 3
# Words of a post that say a player is hurt or out: the X vocabulary's (``[adds]
# x_filter_keywords``) less those that say he plays ("available", "will play", "probable",
# "starts", "returns", "minutes restriction") or only may not ("questionable", as the report's
# Questionable raises none). Matched whole, in any case.
INJURY_WORDS = (
    "out",
    "doubtful",
    "injury",
    "injured",
    "contusion",
    "sprain",
    "sprained",
    "strain",
    "strained",
    "soreness",
    "tightness",
    "x-ray",
    "x-rays",
    "mri",
    "exited",
    "left the game",
    "won't return",
    "ruled out",
    "day-to-day",
    "sidelined",
)
_INJURY = re.compile(
    r"(?<![\w'-])(?:" + "|".join(re.escape(w) for w in INJURY_WORDS) + r")(?![\w'-])",
    re.IGNORECASE,
)


def _injury_words(text: str) -> bool:
    return _INJURY.search(text.replace("’", "'")) is not None


def _next_game(report: InjuryReport) -> dict[str, list[InjuryRow]]:
    """Each team's lines for its next game: the earliest game date the report holds for it."""
    first: dict[str, InjuryRow] = {}
    for row in report.rows:
        if row.team not in first or row.game_date < first[row.team].game_date:
            first[row.team] = row
    return {
        team: [r for r in report.rows if r.team == team and r.game_date == row.game_date]
        for team, row in first.items()
    }


def _plays(p: NbaPlayerLine, person_id: int) -> bool:
    return p.person_id == person_id and p.played and p.minutes > 0


def _played_after(person_id: int, team: str, at: datetime, games: Iterable[NbaBoxScore]) -> bool:
    """Whether he played (minutes in a box score line) in a game of ``team`` that tipped
    after ``at``."""
    return any(
        box.game.tip > at and _plays(p, person_id)
        for box in games
        if team in (box.game.home, box.game.away)
        for p in box.players
    )


def _missed(m: MayMiss, games: Iterable[NbaBoxScore]) -> tuple[str, ...]:
    """His team's final games since it was first raised in which he did not play, with
    those counted before."""
    found = set(m.missed)
    for box in games:
        g = box.game
        if m.team not in (g.home, g.away) or g.status != FINAL or g.tip <= m.since:
            continue
        if not any(_plays(p, m.person_id) for p in box.players):
            found.add(g.game_id)
    return tuple(sorted(found))


def _raised(
    regulars: Mapping[tuple[str, str], WhoGains],
    report: InjuryReport | None,
    posts: Sequence[SocialPost],
    accounts: Collection[str],
) -> list[tuple[WhoGains, MissSource]]:
    found: list[tuple[WhoGains, MissSource]] = []
    if report is not None:
        for team, rows in _next_game(report).items():
            for row in rows:
                entry = regulars.get((normalize_name(row.player), team))
                if entry is not None and row.status in RAISES:
                    text = f"{row.status}: {row.reason}"
                    found.append((entry, MissSource("report", report.published, report.url, text)))
    handles = {a.lower() for a in accounts}
    news = [
        p
        for p in posts
        if p.source == "x" and p.author.lower() in handles and _injury_words(p.text)
    ]
    by_name = {normalize_name(e.player): e for e in regulars.values()}
    named = {e.player: e.team for e in regulars.values()}
    # ponytail: a post that names two regulars raises both ("X starts with Y out"); a phrase
    # rule that ties the injury word to one name if it raises the wrong one in use.
    for linked in link_posts(news, named):
        p = linked.post
        for name in linked.players:
            source = MissSource("post", p.posted_at, p.post_id, p.text, p.author)
            found.append((by_name[normalize_name(name)], source))
    return found


def _ended(
    m: MayMiss, report: InjuryReport | None, games: Sequence[NbaBoxScore], now: datetime
) -> bool:
    if _played_after(m.person_id, m.team, m.source.at, games):
        return True
    if now - m.source.at >= DAYS:
        return True
    if report is None or report.published <= m.source.at:
        return False
    rows = _next_game(report).get(m.team)
    if rows is None:  # no line of his team's: the report says nothing of him
        return False
    his = [r for r in rows if normalize_name(r.player) == normalize_name(m.player)]
    if not his:
        return m.listed  # dropped once it had listed him
    return any(r.status in CLEARS for r in his)


def update(
    standing: Sequence[MayMiss],
    regulars: Sequence[WhoGains],
    *,
    report: InjuryReport | None,
    posts: Sequence[SocialPost],
    accounts: Collection[str],
    games: Sequence[NbaBoxScore],
    now: datetime,
) -> tuple[MayMiss, ...]:
    """The ``may_miss``es standing after a pass at ``now``: ``standing`` (those standing
    before it) with those ``report`` (None: not read) and ``posts`` raise, less those that
    end, each with his games missed counted over ``games`` (the season's box scores and
    tonight's). By team, then name."""
    by_name = {(normalize_name(e.player), e.team): e for e in regulars}
    keys = {(e.person_id, e.team) for e in regulars}
    out = {(m.person_id, m.team): m for m in standing if (m.person_id, m.team) in keys}
    raised = sorted(_raised(by_name, report, posts, accounts), key=lambda r: r[1].at)
    for entry, source in raised:
        if _played_after(entry.person_id, entry.team, source.at, games):
            continue  # he has played since: old news
        key = (entry.person_id, entry.team)
        listed = source.kind == "report"
        was = out.get(key)
        if was is None:
            out[key] = MayMiss(
                entry.person_id, entry.player, entry.team, source.at, source, listed, ()
            )
        elif source.at >= was.source.at:
            out[key] = replace(was, source=source, listed=was.listed or listed)
    kept = [
        replace(m, missed=_missed(m, games))
        for m in out.values()
        if not _ended(m, report, games, now)
    ]
    return tuple(sorted(kept, key=lambda m: (m.team, normalize_name(m.player))))


def _source_json(s: MissSource) -> dict:
    return {
        "kind": s.kind,
        "at": s.at.isoformat(),
        "ref": s.ref,
        "text": s.text,
        "author": s.author,
    }


def to_json(m: MayMiss) -> dict:
    return {
        "person_id": m.person_id,
        "player": m.player,
        "team": m.team,
        "since": m.since.isoformat(),
        "source": _source_json(m.source),
        "listed": m.listed,
        "missed": list(m.missed),
    }


def from_json(raw: dict) -> MayMiss:
    """One from its JSON form (``to_json``); KeyError, TypeError or ValueError for another."""
    s = raw["source"]
    if s["kind"] not in ("report", "post"):
        raise ValueError(f"no such source: {s['kind']!r}")
    return MayMiss(
        person_id=int(raw["person_id"]),
        player=str(raw["player"]),
        team=str(raw["team"]),
        since=datetime.fromisoformat(raw["since"]),
        source=MissSource(
            s["kind"],
            datetime.fromisoformat(s["at"]),
            str(s["ref"]),
            str(s["text"]),
            str(s["author"]),
        ),
        listed=bool(raw["listed"]),
        missed=tuple(str(g) for g in raw["missed"]),
    )
