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
  available", "won't really play Saturday", "doesn't play", "hasn't played since", "didn't
  play Saturday", "won't play against the Celtics", never "isn't playing well", "can't play
  the 5", "can't play vs size", "hasn't played up to his contract", "never played better",
  "didn't play in tonight's fourth quarter" or "shouldn't play"; ``NOW_NEGATIONS``), and none
  of ``PLAYS_WORDS``.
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

from lineups_agent.engine.events import TEAM_WORDS, link_posts, team_city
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
    "AHEAD_WORDS",
    "ANY_WORDS",
    "COUNT_WORDS",
    "DAYS",
    "DAY_WORDS",
    "FORM_WORDS",
    "FORWARD_AUX",
    "GAME_PART_WORDS",
    "GAME_WORDS",
    "GAP_WORDS",
    "IDIOMS",
    "INJURY_WORDS",
    "LEAD_WORDS",
    "MAYBE_WORDS",
    "NOT_NAMES",
    "NOW_NEGATIONS",
    "OPINION_AUX",
    "OWNER_WORDS",
    "PART_WORDS",
    "PAST_AUX",
    "PAST_NEGATIONS",
    "PERFECT_AUX",
    "PERFECT_NEGATIONS",
    "PLAYS_WORDS",
    "REASON_WORDS",
    "REST_WORDS",
    "SINCE_CAUSES",
    "SINCE_FORM_LEADS",
    "SINCE_WORDS",
    "SPAN_SLOTS",
    "SPAN_WORDS",
    "STREAK_WORDS",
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
# well", "can't play center", "can't play this way", "hasn't played better"), not about a game,
# as any other word does ("won't play in tonight's game", "won't play for two weeks"); "much"
# only when no later time follows it ("won't play much longer", "much this week").
FORM_WORDS = (
    "well",
    "better",
    "worse",
    "best",
    "scared",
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
# How a negation of a play reads (``_negation``), by its kind (``_kind``):
# - one of ``NOW_NEGATIONS``, "not" after any other word, or "never" after one of
#   ``FORWARD_AUX`` or before one of ``AHEAD_WORDS``, says he will not play ("won't", "is not",
#   "will never play again"): he is out unless form follows (``_about_form``);
# - one of ``PERFECT_NEGATIONS``, or "not" after one of ``PERFECT_AUX``, says he has not played:
#   he is out before one of ``SINCE_WORDS``, a span of games (``_span``: "in weeks", "all
#   season", "in the last five games"), or nothing; anything else is form ("hasn't played up to
#   his contract", "hasn't played in a back-to-back this season");
# - one of ``PAST_NEGATIONS``, "not" after one of ``PAST_AUX``, or any other "never" reports a
#   game played or a habit ("didn't play down the stretch", "never played better"): he is out
#   only when a game's day follows it (``_game_day``: "didn't play Saturday", "doesn't play
#   this weekend", "didn't play again tonight", "against Boston tonight", "in Saturday's loss",
#   never "didn't play in the 4th tonight" or "tonight in the 4th"), or, for "doesn't" or "does
#   not", with nothing after it ("A (ankle) doesn't play.");
# - "not" after one of ``OPINION_AUX`` ("should not play") says nothing.
NOW_NEGATIONS = ("not", "never", "cannot", "won't", "can't", "isn't", "aren't")
PERFECT_NEGATIONS = ("hasn't", "haven't")
PERFECT_AUX = ("has", "have")
PAST_NEGATIONS = ("didn't", "doesn't", "wasn't", "weren't", "wouldn't", "couldn't", "hadn't")
PAST_AUX = ("did", "does", "was", "were", "would", "could", "had")
OPINION_AUX = ("should",)
FORWARD_AUX = ("will", "may", "might", "could")  # "will never play again"
AHEAD_WORDS = ("expected", "going", "set", "slated")  # "is never expected to play again"
SINCE_WORDS = ("since", "again", "yet")  # "hasn't played since"
# A span of games, after a perfect negation: a word of each of ``SPAN_SLOTS`` in turn or not, a
# count (a whole number or one of ``COUNT_WORDS``) or not, one of ``STREAK_WORDS`` or not, then
# one of ``SPAN_WORDS`` ("in the last five games", "all season", "at all this season", "in a
# couple of weeks", "in 10 straight games"); "while" and "time" only after "a" or "long" ("for a
# while", "in a long time"), never "while Smith was on the floor". After the span word only
# nothing, "in a row", "again", "yet" or "now", another span ("a game this season"), "since" with
# none of ``SINCE_FORM_LEADS`` after it, right after "yet" or "again" a new team ("for the Bucks",
# "for his new team", "after the trade", ``_new_team``) or "this postseason", or a rest reason
# (``_rest_reason``) leave it games he missed (``_span_tail``): "a single game together this
# season", "off the bench", "without Smith", "yet at the 5" and "since the trade without Smith"
# are how he played. The postseason is a span only there: "hasn't played in the postseason since
# 2021" and "a playoff game yet" are a career's facts.
SPAN_SLOTS = (
    ("in", "for", "at", "over"),
    ("all",),
    ("the", "this"),
    ("last", "past"),
    ("nearly", "almost", "over"),
    ("a", "an"),
    ("single", "long", "couple", "nba"),
    ("of",),
)
# Words that, anywhere after a span's "since", make it how he played since then ("a single game
# since the trade without Smith", "since November off the bench", "in which he shot well", "with
# more than 20 points", "under 30 minutes"), not games he missed; one of two words is those two
# in a row. Before one of its ``SINCE_CAUSES`` one is a cause of his absence instead ("since
# spraining his ankle at the end of November", "since the trade that sent him to Boston").
SINCE_FORM_LEADS = (
    "without",
    "off",
    "where",
    "that",
    "like",
    "together",
    "alongside",
    "behind",
    "outside",
    "fewer",
    "than",
    "under",
    "above",
    "below",
    "percent",
    "points",
    "minutes",
    "clutch",
    "next to",
    "at the",
    "in which",
    "as a",
    "as an",
)
SINCE_CAUSES = {
    "at the": ("end", "start", "beginning", "deadline"),
    "that": ("sent", "shipped", "brought", "landed", "moved", "kept"),
}
COUNT_WORDS = ("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "few")
STREAK_WORDS = ("straight", "consecutive")
SPAN_WORDS = (
    "game",
    "games",
    "day",
    "days",
    "week",
    "weeks",
    "month",
    "months",
    "season",
    "year",
    "series",
    "while",
    "time",
)
# A game's day, as a past negation needs ("didn't play tonight", "Saturday's loss"), with "Game
# 3"; after it, only a team, a reason (``_reason``) or "either" leave it a game he missed
# ("tonight as well as he did Friday" is how he played). One of ``GAME_PART_WORDS`` anywhere
# after the play makes it part of a game ("tonight due to rest in OT").
DAY_WORDS = ("tonight", "today", "tomorrow", "weekend", *(d.lower() for d in _WEEKDAYS))
GAME_WORDS = ("game", "loss", "win", "matchup", "contest")  # after a day's "'s"
GAME_PART_WORDS = ("quarter", "half", "halftime", "overtime", "ot", "stretch")
# A rest reason: one of ``REASON_WORDS``, no "the" in its next two words, and one of
# ``REST_WORDS`` in its next three, in its own sense (``_rest``: "because of rest", "due to
# illness", "with a sore ankle", "for personal reasons", "for load management"), never "because
# of foul trouble", "for the rest of the game", "for rest of the 4th", "with five personal
# fouls", "with a heavy load" or "with ill intent".
REASON_WORDS = ("because", "due", "with", "for", "following")
REST_WORDS = ("rest", "illness", "ill", "sick", "sore", "personal", "load")
# Rest words that are one only before one of these ("personal reasons", "load management").
_REST_BEFORE = {"personal": ("reasons", "matter"), "load": ("management",)}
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
# Phrases where "out" says nothing of him missing a game ("fouled out in 18 minutes", "in danger
# of fouling out", "last time out", "busted out of his slump"): read as no word at all.
IDIOMS = (
    "fouled out",
    "foul out",
    "fouls out",
    "fouling out",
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
# A negation of a play: the word before it (for "not"), the negation, at most five of
# ``GAP_WORDS`` or adverbs ("won't really play", never "not only"), and play, playing, played,
# suit up or one of ``PLAYS_WORDS`` ("not available"). ``_negation`` reads it.
_NEGATED = _whole(
    rf"(?:(?P<aux>[\w']+)\s+)?"
    rf"(?P<neg>{_words(NOW_NEGATIONS + PERFECT_NEGATIONS + PAST_NEGATIONS)})"
    rf"(?P<gap>(?:\s+(?:{_words(GAP_WORDS)}|(?!only)\w+ly)){{0,5}})"
    rf"\s+(?:play|playing|played|suit(?:ing)?\s+up|{_words(PLAYS_WORDS)})"
)
# The words after it count up to one of these: a punctuation mark, an ellipsis or a dash.
_STOP = re.compile(r"[,;:!?()\n…—–]|\s-+(?=\s|$)")
_QUOTES = ".\"'“”"  # stripped from each of those words
# Words that, opening what follows, keep it about games ("won't play any minutes Saturday",
# "won't play either way") unless one of ``FORM_WORDS`` other than ``_AMOUNT_WORDS`` follows
# ("can't play any better", "can't play any defense"); after against or vs, "against his former
# team".
ANY_WORDS = ("any", "either")
OWNER_WORDS = ("his", "her", "their", "either", "any")
_AMOUNT_WORDS = ("minutes", "way")
_VERSUS = ("against", "vs", "versus")
_TEAM_LEADS = (*_VERSUS, "over", "to")  # "in Sunday's loss to the Celtics"
_POSITIONS = ("1", "2", "3", "4", "5", "one", "two", "three", "four", "five")  # "the 5"
# After a future negation ("won't", "will not", "not going to"), "much" before one of these is a
# game ("won't play much longer", "much this week"); after "isn't", form ("isn't playing much
# this season").
_LATER_WORDS = ("longer", "this", "next", *DAY_WORDS)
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
# case), "vs.", a capital initial ("P.J. Washington") or a month's abbreviation after "since",
# when none of ``_UNITS``, "straight" or a team's word (``events.TEAM_WORDS``) follows what comes
# next: right after "since" (``_SINCE_MONTH``), a month with a capital ("Nov", "NOV") before a day
# (1 to 31, "st", "nd", "rd" or "th" after it or not) or a four-digit year; after "since early",
# "late", "mid" or "mid-" (``_SINCE_LEAD_MONTH``), a month before a four-digit year ("since Nov.
# 20", "since Sept. 3rd", "since mid-Dec. 2025"; "out in Nov. Next…", "traded in Feb. 3 nights
# later", "on Nov. 20", "since nov. 3 of them…", "since mid-Nov. 3 of them…", "since Feb. 2
# days…" and "since Dec. 76ers…" end one).
_MONTHS = ("jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_UNITS = (
    "day",
    "week",
    "game",
    "player",
    "minute",
    "month",
    "year",
    "point",
    "starter",
    "other",
    "rebound",
    "assist",
    "team",
)
_DAY = r"(?:[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?"
_COUNT = (
    rf"(?![\w'-])(?!\s+(?i:(?:{_words(_UNITS)})s?|straight|{_words(sorted(TEAM_WORDS))})(?![\w'-]))"
)
_SINCE_MONTH = "|".join(
    rf"(?<=\b(?i:since)\s{month})"
    for month in (
        f"(?:{_words([m.title() for m in _MONTHS])}|{_words([m.upper() for m in _MONTHS])})",
        "(?:Sept|SEPT)",
    )
)
_SINCE_LEAD_MONTH = "|".join(
    rf"(?<=\b(?i:since\s{lead}{month}))"
    for lead in (r"early\s", r"late\s", r"mid\s", "mid-")
    for month in (f"(?:{_words(_MONTHS)})", "sept")
)
_SENTENCE = re.compile(
    r"(?<!\b(?i:jr))(?<!\bvs)(?<!\b[A-Z])"
    rf"(?!(?:{_SINCE_MONTH})\.\s+(?:{_DAY}|\d{{4}}){_COUNT})"
    rf"(?!(?:{_SINCE_LEAD_MONTH})\.\s+\d{{4}}{_COUNT})"
    r"[.!?;]\s+|\n+"
)


# ponytail: a team in lower case reads as form ("won't play vs boston"), a capitalised player
# or an owner's word before a trait as a game ("can't play against Wembanyama", "against his
# size"), a form word second after a game word as form ("won't play tonight like…"), and a
# manner after "with" or "at" as a game ("isn't playing with confidence", "at his best", as on
# main); a team vocabulary after "vs" if a recorded post needs one.
def _about_form(words: Sequence[str], *, future: bool) -> bool:
    """Whether ``words``, those after a negated play, make it about how he plays: one of
    ``FORM_WORDS`` first or second ("well", "very well", "this way"), "the" before a position
    ("the 5"), or against, vs or versus before a word in lower case ("vs size", "against the
    bigger teams"), where a game has a capitalised team ("vs Boston", "against the Celtics")
    or one of ``OWNER_WORDS`` ("against his former team"). ``future``: the negation is of the
    games to come, where "much" before a later time is a game."""
    low = [w.lower() for w in words]
    if not low or low[0] in ANY_WORDS:
        return low[1:2] != [] and low[1] in FORM_WORDS and low[1] not in _AMOUNT_WORDS
    if low[0] in _VERSUS:
        team = words[2:3] if low[1:2] == ["the"] else words[1:2]
        return bool(team) and low[1] not in OWNER_WORDS and team[0][0].islower()
    if low[0] == "the" and low[1:2] and low[1] in _POSITIONS:
        return True
    for i, w in enumerate(low[:2]):
        if w in FORM_WORDS:
            later = low[i + 1 : i + 2] != [] and low[i + 1] in _LATER_WORDS
            return not (future and w == "much" and later)
    return False


def _team(low: Sequence[str], leads: Collection[str] = _TEAM_LEADS) -> int:
    """How many of ``low`` (words in lower case) open with one of ``leads`` and a team: "the"
    or not, then words of a team's names or its tricode (``events.TEAM_WORDS``: "vs Boston",
    "against the Boston Celtics", "vs 76ers", "vs BOS", "loss to the Celtics"); 0 when they don't
    ("vs size", "against his former team", "vs LeBron", "to Kerr's liking")."""
    if low[:1] == [] or low[0] not in leads:
        return 0
    i = 2 if low[1:2] == ["the"] else 1
    n = i
    while n < len(low) and low[n] in TEAM_WORDS:
        n += 1
    return n if n > i else 0


def _rest(low: Sequence[str], at: int) -> bool:
    """Whether ``low[at]``, one of ``REST_WORDS``, is one in its own sense: "personal" and
    "load" only before one of theirs (``_REST_BEFORE``), "ill" and "sick" only last ("because he
    was sick", never "with sick handles"), any other not before "of" ("rest of the 4th")."""
    word, nxt = low[at], low[at + 1 : at + 2]
    if word in _REST_BEFORE:
        return nxt != [] and nxt[0] in _REST_BEFORE[word]
    if word in ("ill", "sick"):
        return nxt == []
    return nxt != ["of"]


def _rest_reason(low: Sequence[str]) -> bool:
    """Whether ``low`` (words in lower case, at least one) open with a rest reason: one of ``REASON_WORDS``
    with no "the" in its next two words and one of ``REST_WORDS`` in its own sense (``_rest``)
    in its next three ("because of rest", "with a sore ankle")."""
    if low[0] not in REASON_WORDS or "the" in low[1:3]:
        return False
    return any(w in REST_WORDS and _rest(low, j) for j, w in enumerate(low[:4]))


def _reason(low: Sequence[str]) -> bool:
    """Whether ``low``, the words in lower case right after a game's day, leave it a game he
    missed: a team (``_team``) or not, then nothing, "either", or a rest reason
    (``_rest_reason``). Anything else makes it part of the game or how he played ("tonight in
    the 4th", "tonight because of foul trouble", "tonight in Boston")."""
    low = low[_team(low) :]
    return not low or low == ["either"] or _rest_reason(low)


# ponytail: precision first, as a post only gives a head start on the injury report. A day
# before an ellipsis reads as the end ("tonight… in the 4th", as on main). Not read as an
# absence: a place ("tonight in Boston", "in a 118-102 loss"), a reason other than
# ``REST_WORDS`` ("tonight with back spasms", "on a rest day"), a streak ("tonight for the second
# straight game"), a clause ("tonight as he rests", "and is day to day"), "after tweaking his
# ankle", "Saturday or Sunday", "the second night of a back-to-back" and "against his former
# team".
def _game_day(low: Sequence[str]) -> bool:
    """Whether ``low`` (the words after a past negated play, in lower case) open with a game's day:
    after "again" or "at all" or not, a team (``_team``) or not, "in" or "on" or not, and "the" or
    "this" or not, one of ``DAY_WORDS`` with one of ``GAME_WORDS`` or "night" or not ("tonight",
    "this weekend", "the Saturday game", "Saturday night"), one with "'s" before one of
    ``GAME_WORDS`` ("Saturday's loss"), or "Game 3"; with only a team, a reason or nothing after it
    (``_reason``: never "tonight in the 4th", "tonight aggressively" or "Saturday's loss as well as
    Friday") and none of ``GAME_PART_WORDS`` among them ("tonight due to rest in OT"). Any other
    word first is no day ("didn't play in the 4th tonight", "with energy tonight")."""
    if any(w in GAME_PART_WORDS for w in low):
        return False
    i = 1 if low[:1] == ["again"] else 2 if low[:2] == ["at", "all"] else 0
    i += _team(low[i:])
    i += low[i : i + 1] in (["in"], ["on"])
    i += low[i : i + 1] in (["the"], ["this"])
    day, after = low[i : i + 1], low[i + 1 : i + 2]
    if day == ["game"]:
        ok = after != [] and after[0].isdigit()
    elif day and day[0].endswith("'s"):
        ok = day[0].removesuffix("'s") in DAY_WORDS and after != [] and after[0] in GAME_WORDS
    else:
        ok = day != [] and day[0] in DAY_WORDS
        after = after if after != [] and after[0] in (*GAME_WORDS, "night") else []
    return ok and _reason(low[i + 1 + len(after) :])


# ponytail: a how-he-played lead anywhere after "since" refuses it unless one of its
# ``SINCE_CAUSES`` follows, so "since the game where he hurt his knee", "since the injury that
# ended his streak", "since going under the knife" and "since the trade at the time" say nothing;
# the injury report still does.
def _form_since(low: Sequence[str]) -> bool:
    """Whether ``low``, the words after a span's "since", hold one of ``SINCE_FORM_LEADS`` before
    none of its ``SINCE_CAUSES`` ("the trade without Smith", "November at the 5", never "the trade
    at the deadline"): how he played since then."""
    for i in range(len(low)):
        for lead in SINCE_FORM_LEADS:
            n = len(lead.split())
            nxt = low[i + n : i + n + 1]
            if " ".join(low[i : i + n]) == lead and not (
                nxt and nxt[0] in SINCE_CAUSES.get(lead, ())
            ):
                return True
    return False


# ponytail: only right after "yet" or "again", and only a team's names, a tricode or "his new
# team", so "hasn't played a game for the Heat" (how he played, or a former team), "yet in a
# Bucks uniform", "yet with his new team" and "again in December" say nothing.
def _new_team(low: Sequence[str]) -> int:
    """How many of ``low`` (words in lower case, at least one) open with a new team: "for" and a
    team (``_team``: "for the Bucks", "for Milwaukee") or "for his new team", or "after" or
    "following" "the trade", with "to" a team or not ("after the trade to the Bucks"); 0 when
    they don't."""
    if low[:4] == ["for", "his", "new", "team"]:
        return 4
    if low[0] in ("after", "following") and low[1:3] == ["the", "trade"]:
        return 3 + _team(low[3:], ("to",))
    return _team(low, ("for",))


def _span_tail(low: Sequence[str]) -> bool:
    """Whether ``low``, the words after a span of games (or after a perfect negated play's
    "since", "again" or "yet"), leave it games he missed: in turn, any of "in a row", "again",
    "yet", "now", another span ("a game this season", ``_span``) and, right after "yet" or
    "again", a new team ("yet for the Bucks", ``_new_team``) or "this postseason", then nothing,
    "since" with none of
    ``SINCE_FORM_LEADS`` after it ("in a game since Nov. 20", never "since the trade without
    Smith"), or a rest reason ("in two weeks with a sore knee"); never "yet at the 5", "now for
    the Bucks" or "now like he did in November". Read in a loop, so a run of any length ends."""
    i = 0
    while True:
        i += 3 if low[i : i + 3] == ["in", "a", "row"] else 0
        if i == len(low):
            return True
        if low[i] == "since":
            return not _form_since(low[i + 1 :])
        step = 1 if low[i] in ("again", "yet", "now") else _span(low, i)
        if not step and low[i - 1 : i] in (["yet"], ["again"]):
            step = 2 if low[i : i + 2] == ["this", "postseason"] else _new_team(low[i:])
        if not step:
            return _rest_reason(low[i:])
        i += step


# ponytail: a count without a span word ("in 3 straight", "in 3"), a part of the games ("in
# four of the last five games"), a count in other forms ("in 2+ weeks") and a span before a
# team or a place ("in weeks in Boston") are no span.
def _span(low: Sequence[str], at: int = 0) -> int:
    """How many words of ``low`` (words in lower case) from ``at`` make a span of games
    (``SPAN_SLOTS``): 0 when they make none ("in a Game 7", "while Smith was on the floor")."""
    i = at
    for slot in (*SPAN_SLOTS, None, STREAK_WORDS):
        word = low[i] if i < len(low) else ""
        i += word.isdigit() or word in COUNT_WORDS if slot is None else word in slot
    if i >= len(low) or low[i] not in SPAN_WORDS:
        return 0
    # "while" and "time" need "a" or "long" before them; at ``at`` the word before is none or
    # ends a span, "in a row", "again", "yet" or "now"
    if low[i] in ("while", "time") and low[i - 1 : i] not in (["a"], ["long"]):
        return 0
    return i + 1 - at


def _since(low: Sequence[str]) -> bool:
    """Whether ``low`` (the words after a perfect negated play, in lower case) say he has missed
    games: nothing, or one of ``SINCE_WORDS`` or a span of games (``_span``) first, with only
    what leaves it games he missed (``_span_tail``: never "a single game together this season",
    "all season like he did tonight", "yet at the 5" or "since the trade without Smith")."""
    return not low or ((low[0] in SINCE_WORDS or _span(low) > 0) and _span_tail(low))


def _kind(neg: str, aux: str, gap: str) -> str | None:
    """How the negation ``neg`` (after the word ``aux``, before the words ``gap``) reads: "now",
    "perfect", "past" or None (an opinion); see ``NOW_NEGATIONS``."""
    if neg == "not":
        if aux in OPINION_AUX:
            return None
        if aux in PERFECT_AUX:
            return "perfect"
        return "past" if aux in PAST_AUX else "now"
    if neg in PERFECT_NEGATIONS:
        return "perfect"
    if neg in PAST_NEGATIONS:
        return "past"
    if neg == "never" and aux not in FORWARD_AUX:
        return "now" if any(w in AHEAD_WORDS for w in gap.lower().split()) else "past"
    return "now"


def _after(m: re.Match[str]) -> list[str]:
    """The words after the negated play ``m``, up to a ``_STOP``, stripped of quotes and full
    stops, less those with no letter or digit (an emoji), hashtags, handles and links."""
    words = (w.strip(_QUOTES) for w in _STOP.split(m.string[m.end() :], 1)[0].split())
    return [w for w in words if re.search(r"\w", w) and not w.startswith(("#", "@", "http"))]


def _negation(m: re.Match[str]) -> str:
    """The negated play ``m`` (``_NEGATED``) as " out " when it says he will miss a game (see
    ``NOW_NEGATIONS``), else as it was."""
    neg, aux = m["neg"].lower(), (m["aux"] or "").lower()
    words = _after(m)
    low = [w.lower() for w in words]
    kind = _kind(neg, aux, m["gap"])
    if kind == "now":
        future = neg == "won't" or aux == "will" or "going" in m["gap"].lower().split()
        out = not _about_form(words, future=future)
    elif kind == "perfect":
        out = _since(low)
    elif kind == "past":
        habit = neg == "doesn't" or (neg == "not" and aux == "does")
        out = _game_day(low) or (habit and not low)
    else:
        return m.group()
    return f"{m.group()[: m.start('neg') - m.start()]} out " if out else m.group()


def _status(text: str) -> str:
    """``text`` with its phrases read as the words they mean: a clearance as "cleared to play",
    the report's name as "report", an idiom as nothing (a negated play is read before,
    ``_negation``)."""
    text = _CLEARED.sub(" cleared to play ", text)
    text = _REPORT.sub(" report ", text)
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
        sentence = _NEGATED.sub(_negation, sentence)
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
