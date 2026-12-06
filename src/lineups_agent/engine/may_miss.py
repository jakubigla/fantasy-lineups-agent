"""The ``may_miss`` event (#87): a regular who may miss his team's next games, standing across
nights. Pure: the watch pass keeps what ``update`` gives in the state DB and hands it back on
the next pass.

``update`` raises one for a regular (an entry of the who-gains map, matched by name and team)
when

- the NBA's injury report lists him ``Out`` or ``Doubtful`` for his team's next game, the
  earliest game date the report holds for his team; or
- an X post from one of the accounts the agent reads (``[adds] x_accounts`` and
  ``x_filtered_accounts``) names him (``events.link_posts``: his full name, or a surname the
  post's team makes his) and says it of him: his part of a sentence (or line) of the post
  (``_says_out``: cut at commas outside parentheses, at one inside them before a name, and
  before ``PART_WORDS``) holds one of ``INJURY_WORDS``, or a plays word negated ("not
  available", "won't really play Saturday", "doesn't play", "won't play against the Celtics",
  never "isn't playing well", "can't play the 5" or "can't play vs size"), and none of
  ``PLAYS_WORDS``.
  "Starters: A, B. C out." raises only C; "A starts with B out" only B; "A (ankle sprain)
  will play Saturday.", "A not listed on injury report" and "A fouled out" (``IDIOMS``)
  nobody.

A source raises him only if he has not played (a box score line with minutes) in a game that
tipped after it: news he has already played through raises nothing. One pass's sources count
in time order: the earliest that raises him is its first (``since``), a later one becomes its
source, and the report raising him marks him ``listed``.

A raised one stands until

- he plays in a game that tipped after its latest source;
- a report published after its latest source lists him ``Available`` or ``Probable`` for his
  team's next game, or, once a report has listed him, holds his team's next game without him
  (a team the report holds no line for has not dropped him);
- ``DAYS`` pass after its latest source with neither (each source that raises him again, the
  report on each day it still lists him out, keeps it standing); or
- he is no longer a regular of that team in the map.

One a report ended is kept, marked ``ended`` with that report's time, for ``DAYS``: a source no
later than that report (a post the night's passes still hold) does not raise it again, and a
later one raises it afresh.

Its games missed are his team's final games that tipped after it was first raised in which he
did not play, each counted once.
"""

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import pairwise

from lineups_agent.engine.events import link_posts, team_city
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

__all__ = [
    "DAYS",
    "FORM_WORDS",
    "GAP_WORDS",
    "IDIOMS",
    "INJURY_WORDS",
    "LEAD_WORDS",
    "MAYBE_WORDS",
    "NOT_NAMES",
    "PART_WORDS",
    "PLAYS_WORDS",
    "from_json",
    "still_standing",
    "to_json",
    "update",
]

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
# Words that say he plays after all: a sentence naming him with one of them raises nothing,
# whatever injury it names ("A (ankle sprain) will play").
PLAYS_WORDS = (
    "will play",
    "is playing",
    "expected to play",
    "cleared to play",
    "available",
    "probable",
    "upgraded",
)
# The report's statuses that say only he may not play: a part holding one, in any case and in
# parentheses or not, is more than a name ("B (knee) - Questionable", "B (GTD)", "B - Game Time
# Decision"), and says nothing of him.
MAYBE_WORDS = ("questionable", "gtd", "game time", "game-time")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
# Words that, first or second after a negated play, make it about how he plays ("isn't playing
# well", "can't play center", "can't play this way", "doesn't play big minutes"), not about a
# game, as any other word does ("won't play in tonight's game", "won't play for two weeks").
FORM_WORDS = (
    "well",
    "like",
    "great",
    "good",
    "hard",
    "much",
    "badly",
    "poorly",
    "defense",
    "defence",
    "offense",
    "center",
    "centre",
    "point",
    "way",
    "style",
    "minutes",
)
# Words that may stand between a negation and the play it negates ("won't really play", "will
# not be able to play", "is not expected to play"): any other word ("won't miss and will play")
# makes the negation another word's.
GAP_WORDS = (
    "be",
    "been",
    "able",
    "to",
    "expected",
    "going",
    "set",
    "slated",
    "yet",
    "even",
    "ever",
)
# Capitalised words that are no one's name ("with Achilles soreness", "ruled out Saturday").
NOT_NAMES = ("Achilles", "ACL", "MCL", *_WEEKDAYS)
# Injury words that say he is out when they open a sentence, whose capital names no one ("Ruled
# out Saturday, A …"); not "MRI" or "X-rays", which open news that he plays ("X-rays negative").
LEAD_WORDS = ("out", "doubtful", "ruled out", "sidelined")

# Words that start a part of a sentence of its own: "A starts with B out" says B is out, not A.
PART_WORDS = (
    "with",
    "while",
    "so",
    "if",
    "when",
    "after",
    "but",
    "because",
    "since",
    "until",
    "though",
    "although",
)
# Phrases where "out" says nothing of him missing a game ("fouled out in 18 minutes", "last
# time out", "busted out of his slump"): read as no word at all.
IDIOMS = (
    "fouled out",
    "foul out",
    "fouls out",
    "time out",
    "plays out",
    "busted out",
    "broke out",
    "out of his",
    "streamed out",
    "stretching it out",
)


def _words(words: Sequence[str]) -> str:
    return "|".join(re.escape(w) for w in words)


def _whole(alternatives: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w'-])(?:{alternatives})(?![\w'-])", re.IGNORECASE)


_INJURY = _whole(_words(INJURY_WORDS))
_PLAYS = _whole(_words(PLAYS_WORDS))
_IDIOM = _whole(_words(IDIOMS))
_SUBORDINATE = _words(PART_WORDS)
# Off the injury report, he plays: "(ankle) not listed on injury report for Sunday".
_CLEARED = _whole(r"(?:not\s+(?:listed\s+)?on|off|removed\s+from)\s+(?:the\s+)?injury\s+report")
_REPORT = _whole(r"injury\s+report")  # the report itself names no injury
# A word that he plays, negated, says he is out: "not available", "will not be available",
# "won't really play", "doesn't play", "has not played since", "won't suit up", "won't play in
# tonight's game", "won't play against the Celtics" (``_NEGATED``), unless what follows makes
# it about how he plays (``_FORM``).
_NEGATION = r"(?:not|never|cannot|\w+n't)"
_GAP = rf"(?:{_words(GAP_WORDS)}|(?!only)\w+ly)"  # and an adverb, never "not only"
_PLAY = rf"(?:play|playing|played|suit(?:s|ing)?\s+up|{_words(PLAYS_WORDS)})"
# What makes a negated play about form: one of ``FORM_WORDS``, first or second ("well", "very
# well", "this way", "today's style"); a position by number ("the 5", "the four"); or
# "against", "vs" or "versus" before a word in lower case ("vs size", "against bigger
# centers"), where a game has a capitalised team ("vs Boston", "against the Celtics").
_FORM = (
    rf"(?:[\w'-]+\s+)?(?:{_words(FORM_WORDS)})(?![\w'-])"
    r"|the\s+(?:[1-5]|one|two|three|four|five)(?![\w'-])"
    r"|(?:against|vs\.?|versus)\s+(?!the\s+(?-i:[A-Z]))(?-i:[a-z])"
)
# ponytail: a team in lower case reads as form ("won't play vs boston"), a capitalised player
# as a game ("can't play against Wembanyama"), and a form word second after a game word as form
# ("won't play tonight like…"); a team vocabulary after "vs" if a recorded post needs one.
_NEGATED = _whole(rf"{_NEGATION}(?:\s+{_GAP}){{0,5}}\s+{_PLAY}(?!\s+(?:{_FORM}))")
_CUT = re.compile(rf"(?<![\w'-])(?=(?:{_SUBORDINATE})(?![\w'-]))", re.IGNORECASE)
_PART_WORD_START = re.compile(rf"\s*(?:{_SUBORDINATE})(?![\w'-])", re.IGNORECASE)
_NOT_NAME = rf"(?:{_words(NOT_NAMES)})(?![\w'-])"
# A part that starts with a capitalised word, after one of those or not, is about a person or
# team it names: one the map lacks when it names no regular ("A (ankle) out, Fred Other (knee)
# probable", "A gains if Fred is out").
_CAPITAL_START = re.compile(
    rf"\s*(?:(?i:{_SUBORDINATE})\s+|(?!(?i:{_SUBORDINATE})(?![\w'-])))[A-Z]"
)
# One that opens with one of ``NOT_NAMES``, after one of those or not, or a sentence's first
# part that opens with one of ``LEAD_WORDS``, is so only when a later capitalised word names
# him: "with Achilles soreness" and "Ruled out Saturday, A (ankle) …" are A's, "Saturday vs
# Boston: Fred Other out" and "Out tonight: Fred Other, A starts" Fred's. A later part starts
# with a space, so a ``LEAD_WORDS`` word there is a capital.
_NOT_NAME_START = re.compile(rf"\s*(?:(?i:{_SUBORDINATE})\s+)?{_NOT_NAME}")
# "Out of nowhere," or "Out of the break," says nothing of him; "Out of the lineup tonight," and
# "Out of action," do.
_LEAD_WORD_START = re.compile(
    rf"(?i:{_words(LEAD_WORDS)})(?![\w'-])"
    r"(?!\s+(?i:of)(?![\w'-])(?!\s+(?i:(?:the\s+)?(?:lineup|action))(?![\w'-])))"
)
_NAME_WORD = re.compile(rf"(?<![\w'-])(?!{_NOT_NAME})[A-Z]")
_ASIDE = re.compile(r"\([^)]*\)")  # "(ankle)"
# A word in lower case, other than those of a list or a name, outside parentheses: a part
# without one, and without one of ``MAYBE_WORDS``, is a name.
_PLAIN_WORD = re.compile(r"(?<![\w'])(?!(?:and|jr)(?![\w'-]))[a-z]")
_MAYBE = re.compile(rf"(?i:{_words(MAYBE_WORDS)})")
# A comma, or a parenthesis a comma inside doesn't cut ("(knee, Achilles)") unless a name follows
# it (``_clauses``); a ")" that closes nothing opened before the comma ("B starts :)") is no
# parenthesis.
_COMMA_OR_ASIDE = re.compile(r",|\([^()]*\)")
_INNER_COMMA = re.compile(r",([^,]*)")  # a comma inside one, and what follows up to the next
# Two capitalised words, the first not one of ``NOT_NAMES``: a name ("Fred Other"), never
# "Achilles Tendon", "MRI pending" or "Grade 2".
_FULL_NAME = re.compile(rf"\s*(?!{_NOT_NAME})[A-Z][a-z][\w'.-]*\s+[A-Z][a-z]")
# A sentence ends at . ! ? ; followed by a space, or at a line break; never after "Jr." (in any
# case), "vs." or a capital initial ("P.J. Washington").
_SENTENCE = re.compile(r"(?<!\b(?i:jr))(?<!\bvs)(?<!\b[A-Z])[.!?;]\s+|\n+")


def _status(text: str) -> str:
    """``text`` with its phrases read as the words they mean: a clearance as "cleared to play",
    the report's name as "report", a negated plays word as "out", an idiom as nothing."""
    text = _CLEARED.sub(" cleared to play ", text)
    text = _REPORT.sub(" report ", text)
    text = _NEGATED.sub(" out ", text)
    return _IDIOM.sub(" ", text)


def _says(text: str) -> bool | None:
    """True when ``text`` (read by ``_status``) says he is out: an injury word and no plays
    word; False when a plays word says he plays; None when it holds neither, which says
    nothing of him."""
    if _PLAYS.search(text):
        return False
    return True if _INJURY.search(text) else None


def _named(post: SocialPost, clause: str, players: Mapping[str, str]) -> tuple[str, ...]:
    """Those of ``players`` that ``clause`` names, each as ``link_posts`` reads it with his
    team named (the post as a whole has named him already): "Fakename (ankle) out vs.
    Boston" names Alex Fakename of the Bucks, "Bo Fakename" never does."""
    return tuple(
        name
        for name, team in players.items()
        if link_posts([replace(post, text=f"{clause}\n{team_city(team)}")], {name: team})
    )


def _another(part: str) -> bool:
    """Whether ``part`` is about a person or team it names rather than the player before it."""
    if lead := _LEAD_WORD_START.match(part) or _NOT_NAME_START.match(part):
        return _NAME_WORD.search(part, lead.end()) is not None
    return _CAPITAL_START.match(part) is not None


def _aside(group: str, names: Callable[[str], bool]) -> list[str]:
    """A parenthesis ``group`` cut at each comma before text that ``names`` (it names a player of
    the post) or that opens with a full name: its first piece, in parentheses, and the rest."""
    inner = group[1:-1]
    cuts = [
        c.start()
        for c in _INNER_COMMA.finditer(inner)
        if names(c.group(1)) or _FULL_NAME.match(c.group(1))
    ]
    first, *rest = [inner[a + 1 : b] for a, b in pairwise([-1, *cuts, len(inner)])]
    return [f"({first})", *rest]


def _clauses(sentence: str, names: Callable[[str], bool]) -> list[str]:
    """``sentence`` cut at each comma outside parentheses, and at each inside them before a name
    (``_aside``), each such piece a clause after the one it was in, which keeps what follows the
    parenthesis: "A (ankle, B starts) out" is "A (ankle) out" and " B starts"; "(knee,
    Achilles)" and "(knee, Grade 2 sprain)" are not cut."""
    clauses: list[str] = []
    clause, asides, at = "", [], 0
    for m in _COMMA_OR_ASIDE.finditer(sentence):
        clause += sentence[at : m.start()]
        at = m.end()
        if m.group() == ",":
            clauses += [clause, *asides]
            clause, asides = "", []
        else:
            first, *rest = _aside(m.group(), names)
            clause += first
            asides += rest
    return [*clauses, clause + sentence[at:], *asides]


def _bare(text: str) -> bool:
    """Whether ``text`` is only a name, an item of a list ("Out: A, B")."""
    return not _MAYBE.search(text) and not _PLAIN_WORD.search(_ASIDE.sub(" ", text))


def _parts(sentence: str, names: Callable[[str], bool]) -> list[str]:
    """``sentence`` cut at each comma outside parentheses (and inside them before a name,
    ``_clauses``), and before each word that starts a part of its own."""
    return [p for clause in _clauses(sentence, names) for p in _CUT.split(clause)]


def _says_out(post: SocialPost, players: Mapping[str, str]) -> set[str]:
    """Those of ``players`` (the post names each; name to team) a sentence of the post says
    are out.

    A sentence is cut into parts at commas outside parentheses (and inside them before a name:
    "(A out, B questionable)") and before "with", "while", "so", "if", "when", "after", "but"
    and the like. Each part is the player it names
    (``_named``); one that names none is the player the last part before it named (the first
    named player's before any), or nobody's when it starts with a capitalised word, as a part
    about another player does; one that opens with one of ``NOT_NAMES``, or opens the sentence
    with one of ``LEAD_WORDS``, only when a capitalised word follows ("with Achilles soreness"
    and "Ruled out Saturday, A …" are A's). His parts say he is out when they hold an injury
    word and no plays word. When they hold neither and are only his name, an item of a list
    ("Out: A, B"), the rest of the sentence decides, less the parts "with", "while" and the
    like start that name a player; a status of ``MAYBE_WORDS``, in parentheses or not, is
    more than his name ("A (ankle) - Out, B (knee) - Questionable" says A). "Starters: A, B. C out." says C; "A (ankle) out, B (knee)
    probable" says A; "A starts with B out" and "A, with B out" say B; "A (ankle sprain) will
    play" says nobody."""
    out: set[str] = set()
    for sentence in _SENTENCE.split(post.text.replace("’", "'")):
        parts = _parts(sentence, lambda text: bool(_named(post, text, players)))
        named = [_named(post, p, players) for p in parts]
        who = next((n for n in named if n), ())
        mine: dict[str, list[str]] = {}
        for part, names in zip(parts, named, strict=True):
            who = names or (() if _another(part) else who)
            for name in who:
                mine.setdefault(name, []).append(part)
        for name, own in mine.items():
            said = _says(_status(", ".join(own)))
            if said is None and _bare(" ".join(own)):
                rest = [
                    p
                    for p, names in zip(parts, named, strict=True)
                    if not (names and _PART_WORD_START.match(p))
                ]
                said = _says(_status(", ".join(rest)))
            if said:
                out.add(name)
    return out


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


def _played_after(person_id: int, at: datetime, games: Iterable[NbaBoxScore]) -> bool:
    """Whether he played (minutes in a box score line) in a game that tipped after ``at``."""
    return any(box.game.tip > at and _plays(p, person_id) for box in games for p in box.players)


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
    news = [p for p in posts if p.source == "x" and p.author.lower() in handles]
    by_name = {normalize_name(e.player): e for e in regulars.values()}
    named = {e.player: e.team for e in regulars.values()}
    # ponytail: one part naming two regulars and an injury word raises both ("A replaces B
    # (ankle) tonight"), and an injury word his part uses of no game ("his short games came
    # in foul trouble or injury") raises him; a rule over the words between name and injury
    # if one raises the wrong player.
    for linked in link_posts(news, named):
        p = linked.post
        his = {name: named[name] for name in linked.players}
        for name in sorted(_says_out(p, his)):
            source = MissSource("post", p.posted_at, p.post_id, p.text, p.author)
            found.append((by_name[normalize_name(name)], source))
    return found


def _gone(m: MayMiss, games: Sequence[NbaBoxScore], now: datetime) -> bool:
    """He played after its latest source, or ``DAYS`` passed since it."""
    return _played_after(m.person_id, m.source.at, games) or now - m.source.at >= DAYS


def _cleared(m: MayMiss, report: InjuryReport | None) -> datetime | None:
    """When a report later than its latest source clears him, or drops him after listing
    him: that report's time; None when none does."""
    if report is None or report.published <= m.source.at:
        return None
    rows = _next_game(report).get(m.team)
    if rows is None:  # no line of his team's: the report says nothing of him
        return None
    his = [r for r in rows if normalize_name(r.player) == normalize_name(m.player)]
    # Dropped once it had listed him, or listed Available or Probable.
    dropped = any(r.status in CLEARS for r in his) if his else m.listed
    return report.published if dropped else None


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
    """The ``may_miss``es after a pass at ``now``: ``standing`` (what the last pass gave) with
    those ``report`` (None: not read) and ``posts`` raise, less those that end, each with his
    games missed counted over ``games`` (the season's box scores and tonight's), and those a
    report ended, marked ``ended`` (``still_standing`` leaves them out). By team, then name."""
    by_name = {(normalize_name(e.player), e.team): e for e in regulars}
    keys = {(e.person_id, e.team) for e in regulars}
    out = {
        (m.person_id, m.team): m
        for m in standing
        if (m.person_id, m.team) in keys and (m.ended is None or now - m.ended < DAYS)
    }
    raised = sorted(_raised(by_name, report, posts, accounts), key=lambda r: r[1].at)
    for entry, source in raised:  # one he has played since ends below: old news
        key = (entry.person_id, entry.team)
        listed = source.kind == "report"
        was = out.get(key)
        if was is not None and was.ended is not None and source.at <= was.ended:
            continue  # the report that ended it came after this
        if was is None or was.ended is not None:
            out[key] = MayMiss(
                entry.person_id, entry.player, entry.team, source.at, source, listed, ()
            )
        elif source.at >= was.source.at:
            out[key] = replace(was, source=source, listed=was.listed or listed)
    kept: list[MayMiss] = []
    for m in out.values():
        if m.ended is not None:
            kept.append(m)
        elif _gone(m, games, now):
            continue
        elif (ended := _cleared(m, report)) is not None:
            kept.append(replace(m, ended=ended))
        else:
            kept.append(replace(m, missed=_missed(m, games)))
    return tuple(sorted(kept, key=lambda m: (m.team, normalize_name(m.player))))


def still_standing(found: Iterable[MayMiss]) -> tuple[MayMiss, ...]:
    """Of what ``update`` gives, those standing: not ended by a report."""
    return tuple(m for m in found if m.ended is None)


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
        "ended": m.ended.isoformat() if m.ended else None,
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
        ended=datetime.fromisoformat(raw["ended"]) if raw.get("ended") else None,
    )
