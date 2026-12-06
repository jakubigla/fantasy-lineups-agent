"""Pure event detection: NBA.com box scores in, ``Event``s out; posts linked to players.

``detect`` reads tonight's box scores against ``history``, earlier box scores of the same
teams, which give his team's previous game and, once he has played ``min_history_games`` of
them, his usual minutes and points (with fewer, he has no usual line):

- ``starter_out``: a player who started his team's previous game is out tonight, or a
  starter left early: his game is final, he neither fouled out nor was ejected, and he
  played under ``left_early_share`` of his usual minutes, or under ``left_early_minutes``
  with no usual line. Before the final, a starter with a usual line may be hurt when, in
  ``hurt_window`` (game clock played), he is off the court, neither in foul trouble
  (``hurt_foul_trouble``), fouled out nor ejected, and behind his usual minutes scaled by
  the game clock played: under ``hurt_share`` of them and ``hurt_behind_minutes`` or more
  short. Its reason says only that he may be hurt: a box score can't tell an injury from a
  long rest. Outside the window a game still on never counts: before it a resting starter
  is often as far behind at the half, and after it a starter on the bench in the 4th may
  be resting. Either way the event has the same key, so a pass that saw it in-game sees it
  again at the final, not a second one. A starter who left early or may be hurt is no
  ``starter_out`` in a blowout, a game whose teams are ``blowout_margin`` points or more
  apart: now in a game still on, and after the 3rd at the final (the box score doesn't say
  when he left; the 3rd is when the in-game rule judges). Without the score, a game is
  never a blowout. His backups stand to gain: those who gained in the games he (with any
  other regular out tonight) missed this season, by ``impact.beneficiaries`` over
  ``history``, if they are available tonight, ranked and kept as the who-gains map ranks
  and keeps them (``impact.listed``): by 9-cat value shrunk by sample over the spreads of
  ``history``'s regulars, each with ``min_games`` played for his team this season and a
  value above 0. Without such games, teammates who came off the bench tonight, whose
  position overlaps his, then those whose position is unknown, most minutes first. The
  event's ``gains`` says which it was. With last season's box scores (``previous``), the
  learned backups come from both seasons (``impact.beneficiaries``).
- ``returning``: active tonight after missing his team's previous game injured, or, for a
  starter tonight, for any reason (personal leave, a suspension).
- ``lineup_change``: a starter tonight who did not start his team's previous game.
- ``breakout``: minutes or points far above his usual line. With no usual line only a bench
  player counts, and he needs both ``breakout_minutes`` and ``breakout_points``.

Without history only the in-game kinds are seen: a starter leaving early, once his game is
final, and a bench breakout.

``rostered_out`` reads a roto team page just read instead: a regular (one with an entry in the
who-gains map, ``gains_map``) on the owner's roster whom Yahoo shows out (``OUT_STATUSES``),
his backups the map's entry as it stands: the learned gains and the position backups, in
``Beneficiaries.ordered`` order. ``with_hints`` adds the owner's hints (``engine.hints``) to both
kinds of absence.

``may_miss_events`` turns the ``may_miss``es standing (``engine.may_miss``) into events the same
way: the map's entry, then the owner's hints, with the source and his games missed in the
reason.
"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date
from zoneinfo import ZoneInfo

from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.hints import Hint
from lineups_agent.engine.impact import (
    ImpactSettings,
    beneficiaries,
    league_spreads,
    listed,
    unavailable,
)
from lineups_agent.models import (
    Beneficiaries,
    Event,
    EventKind,
    LinkedPost,
    MayMiss,
    NbaBoxScore,
    NbaGame,
    NbaPlayerLine,
    SocialPost,
    TeamPage,
    WhoGains,
)
from lineups_agent.names import normalize_name

__all__ = [
    "ABSENCES",
    "MISSES",
    "TEAM_WORDS",
    "EventThresholds",
    "detect",
    "link_posts",
    "may_miss_events",
    "miss_reason",
    "night_key",
    "rostered_out",
    "team_city",
    "with_hints",
]

ABSENCES = frozenset({"starter_out", "rostered_out"})  # a regular out tonight
# The kinds whose backups gain: tonight's absences, and a regular who may miss his team's next
# games (``engine.may_miss``).
MISSES = ABSENCES | {"may_miss"}
_EASTERN = ZoneInfo("America/New_York")  # the injury report's own time


def night_key(key: str) -> str:
    """What an event key (``Event.key``) stands for over one fantasy date: for an absence,
    the player's (``absence:<person id>``), the same whether Yahoo's status raised it
    (``rostered_out``, keyed by the date), his game's box score (``starter_out``, keyed by
    the game) or the report or a post (``may_miss``, keyed by the date it was first raised),
    so one absence is one event for the night; any other key as it is."""
    kind, _, rest = key.partition(":")
    if kind not in MISSES:
        return key
    return f"absence:{rest.partition(':')[0]}"


FINAL = 3
LIVE = 2
SCHEDULED = 1
FOUL_OUT = 6
EJECTED = 2  # technical fouls
PERIOD_MINUTES = 12
REGULATION_MINUTES = 48
_CLOCK = re.compile(r"PT(\d+)M(\d+(?:\.\d+)?)S")


@dataclass(frozen=True)
class EventThresholds:
    left_early_share: float = 0.6  # of his usual minutes
    # With no usual line. Recorded starters under 15 minutes who didn't foul out were mostly
    # out the next game; the healthy short nights ran 15.1 to 16.3.
    left_early_minutes: float = 15.0
    # In-game, against his usual minutes scaled by the game clock played (#26). Replayed
    # over the season's first 43 nights of play-by-play at the watch passes' cadence, these
    # report about 1.5 resting starters who came back, against 13 when the 1st half also
    # counted (resting starters are often as far behind at the half), and 18 of the 22
    # starters who left and stayed out. A missed one is still reported at the final; a
    # resting one reaches the add packet, so a 6th minute behind (one fewer resting
    # starter, one more who stayed out missed) is worth it. In the 4th a starter on the
    # bench may be resting or the game decided.
    hurt_share: float = 0.7
    hurt_behind_minutes: float = 6.0
    hurt_window: tuple[float, float] = (27.0, 36.0)  # minutes of game clock played
    hurt_foul_trouble: int = 3  # fouls that keep a starter on the bench in the window
    # Starters benched in a decided game (#51). On the same replay, both rules together,
    # each starter judged by whether he missed his team's next game: at 25 points (now
    # in-game, after the 3rd at the final) about 11 who played it go unreported, and 3 who
    # missed it, for 1 or 2 games (Brandon Miller, De'Aaron Fox, Steven Adams). At 20, also
    # Jalen Duren and Ivica Zubac, out 5 games or more, hurt in the 1st half of a close game
    # that got away later, for under 3 more who played; at 15, 8 who missed it against 15.
    blowout_margin: int = 25
    breakout_minutes: float = 30.0
    breakout_points: int = 25
    breakout_minutes_gain: float = 10.0  # over his usual minutes
    breakout_points_gain: float = 12.0  # over his usual points
    max_beneficiaries: int = 3
    min_history_games: int = 3  # games played before his usual line counts
    impact: ImpactSettings = field(default_factory=ImpactSettings)


@dataclass(frozen=True)
class _Usual:
    minutes: float
    points: float


_PositionOf = Callable[[NbaPlayerLine], set[str]]
_Learn = Callable[[NbaPlayerLine], Beneficiaries]

# Yahoo-style eligibility and NBA.com's starter positions, compared by these groups.
_GROUPS = {"G": {"PG", "SG"}, "F": {"SF", "PF"}}


def _expand(positions: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for p in positions:
        for part in p.upper().replace("-", ",").split(","):
            part = part.strip()
            out |= _GROUPS.get(part, {part} if part in {"PG", "SG", "SF", "PF", "C"} else set())
    return out


_out = unavailable  # the same rule the season's splits use


def _out_injured(line: NbaPlayerLine) -> bool:
    return _out(line) and (
        "INJURY" in (line.not_playing_reason or "") or line.not_playing_description is not None
    )


def _line(p: NbaPlayerLine) -> str:
    return (
        f"{p.points} pts, {p.rebounds} reb, {p.assists} ast, {p.threes} 3pm, "
        f"{p.steals} stl, {p.blocks} blk in {p.minutes:.0f} min"
    )


class _History:
    def __init__(self, history: Sequence[NbaBoxScore]) -> None:
        self._games: dict[str, list[NbaBoxScore]] = defaultdict(list)
        seen: set[str] = set()
        for box in sorted(history, key=lambda b: b.game.tip):
            if box.game.game_id in seen:
                continue
            seen.add(box.game.game_id)
            for team in (box.game.home, box.game.away):
                self._games[team].append(box)

    def before(self, team: str, game: NbaGame) -> list[NbaBoxScore]:
        return [
            b
            for b in self._games.get(team, [])
            if b.game.tip < game.tip and b.game.game_id != game.game_id
        ]

    def previous(self, team: str, game: NbaGame) -> dict[int, NbaPlayerLine] | None:
        """His team's previous game, by player; None if it isn't in the history."""
        earlier = self.before(team, game)
        if not earlier:
            return None
        return {p.person_id: p for p in earlier[-1].players if p.team == team}

    def usual(self, team: str, game: NbaGame, min_games: int) -> dict[int, _Usual]:
        played: dict[int, list[NbaPlayerLine]] = defaultdict(list)
        for box in self.before(team, game):
            for p in box.players:
                if p.team == team and p.played:
                    played[p.person_id].append(p)
        return {
            pid: _Usual(
                minutes=sum(p.minutes for p in lines) / len(lines),
                points=sum(p.points for p in lines) / len(lines),
            )
            for pid, lines in played.items()
            if len(lines) >= min_games
        }

    def position(self, person_id: int, game: NbaGame) -> str | None:
        """His position in the latest earlier game he started."""
        started = [
            (box.game.tip, p.position)
            for boxes in self._games.values()
            for box in boxes
            if box.game.tip < game.tip
            for p in box.players
            if p.person_id == person_id and p.position
        ]
        return max(started)[1] if started else None


def detect(
    games: Sequence[NbaBoxScore],
    history: Sequence[NbaBoxScore] = (),
    *,
    positions: Mapping[str, Iterable[str]],
    thresholds: EventThresholds | None = None,
    previous: Sequence[NbaBoxScore] = (),
) -> tuple[Event, ...]:
    """Events in tonight's ``games``.

    ``positions`` maps a player's name to his eligible positions: Yahoo's, at least for the
    league's free agents, who are the backups that matter. It is required because NBA.com
    gives positions for starters only. A backup with no known position ranks after every
    one whose position matches.

    ``previous``: last season's box scores. With them, who gains is learned from both
    seasons, and ``history`` should hold every team's games this season, since the current
    rosters are read from them (``impact.beneficiaries``).
    """
    t = thresholds or EventThresholds()
    past = _History(history)
    spreads = league_spreads(history, t.impact)
    known = {normalize_name(name): _expand(pos) for name, pos in (positions or {}).items()}

    events: list[Event] = []
    for box in games:
        g = box.game
        # Every team's games before this one, for the two seasons' current rosters.
        earlier = [b for b in history if b.game.tip < g.tip] if previous else []

        def position_of(p: NbaPlayerLine, g: NbaGame = g) -> set[str]:
            given = known.get(normalize_name(p.name))
            if given:
                return given
            return _expand([p.position or past.position(p.person_id, g) or ""])

        blowout = _margin(box, after=3 if g.status == FINAL else None) >= t.blowout_margin
        for team in (g.away, g.home):
            players = [p for p in box.players if p.team == team]
            prev = past.previous(team, g)
            usual = past.usual(team, g, t.min_history_games)
            season = past.before(team, g)
            out_tonight = {q.person_id: q.name for q in players if _out(q)}

            def learn(
                p: NbaPlayerLine,
                team: str = team,
                season=season,
                out_tonight=out_tonight,
                earlier=earlier,
            ) -> Beneficiaries:
                out = {p.person_id: p.name, **out_tonight}
                if previous:
                    found = beneficiaries(
                        earlier, team, out, settings=t.impact, previous=previous, spreads=spreads
                    )
                else:
                    found = beneficiaries(season, team, out, settings=t.impact, spreads=spreads)
                return replace(found, gains=listed(found.gains, season, team, t.impact))

            for p in players:
                events += _player_events(p, g, blowout, players, prev, usual, t, position_of, learn)
    return tuple(events)


def _margin(box: NbaBoxScore, *, after: int | None = None) -> int:
    """Points between the teams after the first ``after`` periods, or now; 0 without both
    teams' scores."""
    home, away = box.home_periods[:after], box.away_periods[:after]
    if not home or not away:
        return 0
    return abs(sum(home) - sum(away))


def _player_events(
    p: NbaPlayerLine,
    g: NbaGame,
    blowout: bool,
    players: list[NbaPlayerLine],
    prev: dict[int, NbaPlayerLine] | None,
    usual: dict[int, _Usual],
    t: EventThresholds,
    position_of: _PositionOf,
    learn: _Learn,
) -> list[Event]:
    events: list[Event] = []

    def event(
        kind: EventKind,
        reason: str,
        beneficiaries: Sequence[str] = (p.name,),
        gains: Beneficiaries | None = None,
    ) -> Event:
        return Event(
            kind=kind,
            player=p.name,
            person_id=p.person_id,
            team=p.team,
            game_id=g.game_id,
            reason=reason,
            beneficiaries=tuple(beneficiaries),
            gains=gains,
        )

    before = prev.get(p.person_id) if prev is not None else None
    mine = usual.get(p.person_id)

    out_reason = None
    if _out(p) and before is not None and before.starter and before.played:
        out_reason = (
            f"out tonight: {p.not_playing_description or p.not_playing_reason or 'inactive'}"
        )
    elif (
        p.starter
        and p.played
        and g.status == FINAL
        and p.fouls < FOUL_OUT
        and p.technicals < EJECTED
        and not blowout
    ):
        limit = mine.minutes * t.left_early_share if mine else t.left_early_minutes
        if p.minutes < limit:
            usual_note = f" (usually {mine.minutes:.0f})" if mine else ""
            out_reason = f"left early: {p.minutes:.0f} min{usual_note}, {g.status_text}"
    elif p.starter and p.played and g.status == LIVE and mine is not None and not blowout:
        out_reason = _hurt_in_game(p, g, mine, t)
    if out_reason is not None:
        gains = _learned(p, players, learn(p), t)
        backups = [x.name for x in gains.gains] or _backups(
            p, g, players, prev, usual, t, position_of
        )
        events.append(event("starter_out", out_reason, backups, gains))

    returning = (
        before is not None
        and (_out_injured(before) or (p.starter and _out(before)))
        and p.status == "ACTIVE"
        and (p.played or g.status == SCHEDULED)
    )
    if returning:
        was = before.not_playing_description or before.not_playing_reason
        events.append(event("returning", f"back after missing the last game ({was})"))
    elif p.starter and p.status == "ACTIVE" and prev is not None:
        if before is None:
            events.append(event("lineup_change", "starts; not on the roster last game"))
        elif not before.starter:
            events.append(event("lineup_change", "starts; came off the bench last game"))

    if p.played and g.status != SCHEDULED and _breakout(p, mine, t):
        usual_note = f" (usually {mine.minutes:.0f} min, {mine.points:.0f} pts)" if mine else ""
        events.append(event("breakout", _line(p) + usual_note))
    return events


def _clock_minutes(g: NbaGame) -> float | None:
    """Minutes of game clock played, through regulation; None with no readable clock."""
    clock = _CLOCK.fullmatch(g.clock)
    if clock is None:
        return None
    return g.period * PERIOD_MINUTES - (int(clock[1]) + float(clock[2]) / 60)


def _hurt_in_game(p: NbaPlayerLine, g: NbaGame, mine: _Usual, t: EventThresholds) -> str | None:
    """Why a starter on the bench in a game still on may be hurt, or None if he looks like
    he is resting. The box score holds no injury: only that he sits far behind his usual."""
    played = _clock_minutes(g)
    first, last = t.hurt_window
    if played is None or not first <= played <= last or p.on_court:
        return None
    if p.fouls >= t.hurt_foul_trouble or p.technicals >= EJECTED:  # or fouled out
        return None
    by_now = mine.minutes * played / REGULATION_MINUTES
    behind = by_now - p.minutes
    if p.minutes >= t.hurt_share * by_now or behind < t.hurt_behind_minutes:
        return None
    return (
        f"may be hurt: off the court with {p.minutes:.0f} min, {behind:.0f} min behind his "
        f"usual by now, {g.status_text}"
    )


def _learned(
    p: NbaPlayerLine, players: list[NbaPlayerLine], found: Beneficiaries, t: EventThresholds
) -> Beneficiaries:
    """The learned gainers (``impact.listed``) who are available tonight, best first; or
    "position", with the reason, when there are none or the split leaves him out."""
    if found.basis == "position":
        return found
    if p.name not in found.out:
        note = f"no split of his own; {found.note}"
        return replace(found, basis="position", gains=(), note=note)
    # Those out tonight, him included, were in the split's out set, so it never ranks them.
    here = {q.person_id for q in players}
    gains = tuple(x for x in found.gains if x.person_id in here)
    if not gains:
        note = f"nobody available tonight gained in value ({found.note})"
        return replace(found, basis="position", gains=(), note=note)
    return replace(found, gains=gains[: t.max_beneficiaries])


def _hinted(hints: Sequence[Hint], player: str, team: str) -> tuple[str, ...]:
    """Who the owner's ``hints`` say gains when ``player`` of ``team`` is out: a hint for him
    whose team is ``team`` or not known yet, in the hints' order (``HintStore`` keeps one
    per pair)."""
    key = normalize_name(player)
    return tuple(
        h.gains
        for h in hints
        if normalize_name(h.out) == key and (h.team is None or h.team.upper() == team.upper())
    )


def _plus(names: Sequence[str], more: Sequence[str]) -> tuple[str, ...]:
    """``names``, then each of ``more`` not among them (by ``normalize_name``)."""
    have = {normalize_name(n) for n in names}
    return (*names, *(m for m in more if normalize_name(m) not in have))


def with_hints(events: Sequence[Event], hints: Sequence[Hint]) -> tuple[Event, ...]:
    """``events`` with the owner's ``hints`` (in force tonight) for each absence: the
    teammates a hint names for the out player join his backups, after the learned ones, and
    are ``hinted``."""
    out = []
    for e in events:
        named = _hinted(hints, e.player, e.team) if e.kind in ABSENCES else ()
        if named:
            e = replace(e, beneficiaries=_plus(e.beneficiaries, named), hinted=named)
        out.append(e)
    return tuple(out)


def rostered_out(
    page: TeamPage,
    regulars: Sequence[WhoGains],
    hints: Sequence[Hint],
    fdate: date,
    tonight: Sequence[Event] = (),
) -> tuple[Event, ...]:
    """A ``rostered_out`` for each regular on the roto team ``page`` just read whom Yahoo
    shows out (``OUT_STATUSES``): a player with an entry in ``regulars`` (the who-gains map)
    by name and team. His backups are the map's entry as it stands, its learned gains and
    position backups in ``Beneficiaries.ordered`` order, then the owner's ``hints`` for him.
    Keyed by ``fdate``, so it is one event a night. A player who already raised a
    ``starter_out`` in ``tonight``'s events raises none: that one stands."""
    by_name = {(normalize_name(w.player), w.team): w for w in regulars}  # NBA.com's tricodes
    seen = {e.person_id for e in tonight if e.kind == "starter_out"}
    events: list[Event] = []
    for row in page.rows:
        if row.status not in OUT_STATUSES:
            continue
        entry = by_name.get((normalize_name(row.name), row.nba_team.upper()))
        if entry is None or entry.person_id in seen:
            continue
        named = _hinted(hints, entry.player, entry.team)
        events.append(
            Event(
                kind="rostered_out",
                player=entry.player,
                person_id=entry.person_id,
                team=entry.team,
                game_id=fdate.isoformat(),
                reason=f"out by Yahoo's status ({row.status}) on the owner's own roster",
                beneficiaries=_plus([x.name for x in entry.found.ordered()], named),
                gains=entry.found,
                hinted=named,
            )
        )
    return tuple(events)


def _games(n: int) -> str:
    return "no game missed yet" if n == 0 else f"{n} game{'s' * (n != 1)} missed"


def miss_reason(m: MayMiss) -> str:
    """A ``may_miss``'s line for the summary and the cockpit: its latest source (the
    report's time, Eastern, with his status and reason there; or the post's account, id and
    text) and his games missed."""
    s = m.source
    if s.kind == "report":
        said = f"NBA injury report of {s.at.astimezone(_EASTERN):%d %b %H:%M} ET: {s.text}"
    else:
        text = " ".join(s.text.split())
        said = f'post {s.ref} by {s.author} ({s.at.astimezone(UTC):%d %b %H:%M} UTC): "{text}"'
    return f"may miss his team's next games, {_games(len(m.missed))}; {said}"


def may_miss_events(
    standing: Sequence[MayMiss], regulars: Sequence[WhoGains], hints: Sequence[Hint]
) -> tuple[Event, ...]:
    """A ``may_miss`` for each of ``standing`` (``engine.may_miss``) whose regular has an
    entry in ``regulars`` (the who-gains map) by person and team: his backups the entry's, as
    for a ``rostered_out``, then the owner's ``hints`` for him. Keyed by the date it was first
    raised, so it is one event for as long as it stands."""
    entries = {(w.person_id, w.team): w for w in regulars}
    events: list[Event] = []
    for m in standing:
        entry = entries.get((m.person_id, m.team))
        if entry is None:
            continue
        named = _hinted(hints, m.player, m.team)
        events.append(
            Event(
                kind="may_miss",
                player=m.player,
                person_id=m.person_id,
                team=m.team,
                game_id=m.since.astimezone(UTC).date().isoformat(),
                reason=miss_reason(m),
                beneficiaries=_plus([x.name for x in entry.found.ordered()], named),
                gains=entry.found,
                hinted=named,
            )
        )
    return tuple(events)


def _breakout(p: NbaPlayerLine, mine: _Usual | None, t: EventThresholds) -> bool:
    if mine is None:
        return not p.starter and p.minutes >= t.breakout_minutes and p.points >= t.breakout_points
    more_minutes = (
        p.minutes >= t.breakout_minutes and p.minutes - mine.minutes >= t.breakout_minutes_gain
    )
    more_points = p.points >= t.breakout_points and p.points - mine.points >= t.breakout_points_gain
    return more_minutes or more_points


def _backups(
    p: NbaPlayerLine,
    g: NbaGame,
    players: list[NbaPlayerLine],
    prev: dict[int, NbaPlayerLine] | None,
    usual: dict[int, _Usual],
    t: EventThresholds,
    position_of: _PositionOf,
) -> list[str]:
    """Teammates who can take his minutes: those off the bench tonight and those starting
    tonight who didn't start last game. Same position first, then most minutes (tonight's
    once the game is on, else their usual)."""
    his = position_of(p)
    ranked = []
    for q in players:
        if q.person_id == p.person_id or _out(q):
            continue
        before = prev.get(q.person_id) if prev is not None else None
        if q.starter and (prev is None or (before is not None and before.starter)):
            continue
        theirs = position_of(q)
        if his and theirs and not his & theirs:
            continue
        if g.status == SCHEDULED:
            minutes = usual[q.person_id].minutes if q.person_id in usual else 0.0
        else:
            minutes = q.minutes
        ranked.append((not (his and theirs), -minutes, q.name))
    return [name for *_, name in sorted(ranked)[: t.max_beneficiaries]]


# ’ is an apostrophe wherever it sits, and U+2010 a hyphen (fold has already turned the
# non-breaking hyphen U+2011 into U+2010).
_PLAIN_MARKS = str.maketrans({"’": "'", "\u2010": "-"})
# ‘ ` ′ ʼ are an apostrophe only between two letters (De‘Aaron). Elsewhere they quote:
# ‘ ` ′ separate names, and a stray ʼ stays a letter no name holds (fold has turned
# ″ ‴ ⁗ into primes, and U+1FEF into `).
_INNER_APOSTROPHE = re.compile(r"(?<=[^\W\d_])[‘`′ʼ](?=[^\W\d_])")
_POSSESSIVE = re.compile(r"'s\b", re.IGNORECASE)
# A period that ends "Jr."/"Sr." or an initial ("P.J.", "T.") belongs to the name.
_NAME_DOT = re.compile(r"\b(Jr|Sr|[A-Za-z])\.", re.IGNORECASE)
# A name holds only letters, digits, spaces, tabs, apostrophes and a hyphen between two
# letters: anything else, a line break included, separates names.
_SEPARATORS = re.compile(r"(?:[^\w \t'-]|_|(?<![^\W\d_])-|-(?![^\W\d_]))+")


@dataclass(frozen=True)
class _Word:
    key: str  # as ``normalize_name`` spells it
    capital: bool  # its first letter upper-case, as written


def _plain(text: str) -> str:
    """``text`` compatibility-decomposed without accents (``fold`` keeping the case), without
    invisible format characters (zero-width space, soft hyphen), with plain apostrophes and
    hyphens."""
    decomposed = unicodedata.normalize("NFKD", text)
    visible = "".join(
        c for c in decomposed if not unicodedata.combining(c) and unicodedata.category(c) != "Cf"
    )
    return _INNER_APOSTROPHE.sub("'", visible.translate(_PLAIN_MARKS))


def _words(text: str) -> list[_Word]:
    """The words of ``text``, a hyphen splitting one in two."""
    out = []
    for raw in text.replace("-", " ").split():
        capital = next((c.isupper() for c in raw if c.isalpha()), False)
        out += [_Word(key, capital) for key in normalize_name(raw).split()]
    return out


def _phrases(text: str) -> list[list[_Word]]:
    text = _NAME_DOT.sub(r"\1", _POSSESSIVE.sub("", _plain(text)))
    return [_words(part) for part in _SEPARATORS.split(text)]


# The 30 teams by the tricode Yahoo and NBA.com both use: city, nickname and its short forms,
# as ``normalize_name`` spells them, each word that starts with a letter capitalised as
# written ("Nets", never "nets 30"). Los Angeles names both of its teams.
_TEAMS: dict[str, tuple[str, ...]] = {
    "ATL": ("atlanta", "hawks"),
    "BOS": ("boston", "celtics"),
    "BKN": ("brooklyn", "nets"),
    "CHA": ("charlotte", "hornets"),
    "CHI": ("chicago", "bulls"),
    "CLE": ("cleveland", "cavaliers", "cavs"),
    "DAL": ("dallas", "mavericks", "mavs"),
    "DEN": ("denver", "nuggets"),
    "DET": ("detroit", "pistons"),
    "GSW": ("golden state", "warriors"),
    "HOU": ("houston", "rockets"),
    "IND": ("indiana", "pacers"),
    "LAC": ("los angeles", "clippers"),
    "LAL": ("los angeles", "lakers"),
    "MEM": ("memphis", "grizzlies"),
    "MIA": ("miami", "heat"),
    "MIL": ("milwaukee", "bucks"),
    "MIN": ("minnesota", "timberwolves", "wolves"),
    "NOP": ("new orleans", "pelicans"),
    "NYK": ("new york", "knicks"),
    "OKC": ("oklahoma city", "thunder"),
    "ORL": ("orlando", "magic"),
    "PHI": ("philadelphia", "76ers", "sixers"),
    "PHX": ("phoenix", "suns"),
    "POR": ("portland", "trail blazers", "blazers"),
    "SAC": ("sacramento", "kings"),
    "SAS": ("san antonio", "spurs"),
    "TOR": ("toronto", "raptors"),
    "UTA": ("utah", "jazz"),
    "WAS": ("washington", "wizards"),
}
# Each word of a team's names, and each tricode, in lower case ("boston", "celtics", "trail",
# "76ers", "bos"): ``may_miss`` reads a team after "vs" with them.
TEAM_WORDS = frozenset(
    {w for names in _TEAMS.values() for name in names for w in name.split()}
    | {code.lower() for code in _TEAMS}
)
# Other sites' spellings of a tricode (ESPN's, Basketball Monster's), read as the one above.
_TEAM_SPELLINGS = {
    "BRK": "BKN",
    "CHO": "CHA",
    "GS": "GSW",
    "NO": "NOP",
    "NY": "NYK",
    "PHO": "PHX",
    "SA": "SAS",
    "UTAH": "UTA",
    "WSH": "WAS",
}
_TEAM_NAMES = {
    code: tuple(tuple(_Word(key, key[0].isalpha()) for key in n.split()) for n in names)
    for code, names in _TEAMS.items()
}
# Next to a surname, a team's word is no other person's name ("Utah's Sensabaugh").
_TEAM_WORDS = frozenset(word for names in _TEAMS.values() for n in names for word in n.split())
# A team's name, as its words' keys: a surname that is one ("Washington", "Boston") is
# ambiguous alone.
_TEAM_KEYS = frozenset(tuple(w.key for w in n) for names in _TEAM_NAMES.values() for n in names)
# Surnames that are also everyday English words, picked from this season's players: one
# alone starts a phrase or fills an all-caps post as a plain word ("Holiday slate", "GREEN
# LIGHT"), so it names a player only when the post names his team.
_COMMON_WORDS = frozenset(
    {
        "ball",
        "bane",
        "battle",
        "black",
        "bridges",
        "brooks",
        "brown",
        "castle",
        "coward",
        "curry",
        "dick",
        "fall",
        "fears",
        "fox",
        "garland",
        "gill",
        "grant",
        "graves",
        "green",
        "hall",
        "harden",
        "hardy",
        "holiday",
        "huff",
        "hunter",
        "lively",
        "love",
        "monk",
        "moody",
        "nickel",
        "peat",
        "porter",
        "post",
        "potter",
        "prince",
        "prosper",
        "queen",
        "reed",
        "sellers",
        "sharp",
        "small",
        "smart",
        "towns",
        "wade",
        "walker",
        "wells",
        "white",
        "wolf",
        "young",
    }
)
# A suffix after a surname is not part of it ("Jaren Jackson Jr." is "Jackson").
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def _team(tricode: str) -> str:
    code = tricode.strip().upper()
    return _TEAM_SPELLINGS.get(code, code)


def team_city(tricode: str) -> str:
    """The team's city as a post writes it ("Milwaukee", "Los Angeles"), which names it to
    ``link_posts``; "" for a tricode of no team."""
    names = _TEAMS.get(_team(tricode))
    return names[0].title() if names else ""


@dataclass(frozen=True)
class _Holder:
    """A player as his surname names him."""

    name: str
    team: str
    first: tuple[str, ...]  # his first name's words
    surname: tuple[_Word, ...]
    suffixes: tuple[str, ...]  # "jr", "iii": his own, after his surname


def _holder(name: str, team: str) -> _Holder | None:
    """His surname is every word after the first, less a suffix: "Shai Gilgeous-Alexander"
    is "Gilgeous Alexander", "Tristan da Silva" "da Silva"; None for a one-word name."""
    first, *rest = name.split()
    suffixes: list[str] = []
    while rest and normalize_name(rest[-1]) in _SUFFIXES:
        suffixes.append(normalize_name(rest.pop()))
    surname = tuple(_words(" ".join(rest)))
    if not surname:
        return None
    return _Holder(name, team, tuple(w.key for w in _words(first)), surname, tuple(suffixes))


def _full_names(name: str) -> tuple[tuple[_Word, ...], ...]:
    """His full name, and the same less its suffix ("Jaren Jackson" for Jaren Jackson Jr.),
    each matched in any case."""
    words = name.split()
    bare = list(words)
    while len(bare) > 1 and normalize_name(bare[-1]) in _SUFFIXES:
        bare.pop()
    forms = (tuple(_Word(w.key, False) for w in _words(" ".join(f))) for f in (words, bare))
    return tuple(dict.fromkeys(forms))


def _initials(holder: _Holder) -> set[str]:
    return {key[0] for key in holder.first}


def _team_surname(holder: _Holder) -> bool:
    """Whether his surname is a team's name ("Washington", "Boston")."""
    return tuple(w.key for w in holder.surname) in _TEAM_KEYS


def _common_surname(holder: _Holder) -> bool:
    """Whether his surname is an everyday word ("Holiday", "Green")."""
    return " ".join(w.key for w in holder.surname) in _COMMON_WORDS


def _another_name(word: _Word, holder: _Holder) -> bool:
    """Whether ``word``, right before his surname, is part of another person's name: it is
    capitalised and neither his first name's initial nor a team's word. (His first name
    itself makes his full name, which links him before any surname rule.)"""
    return word.capital and word.key not in _initials(holder) and word.key not in _TEAM_WORDS


def _not_his(word: _Word, holder: _Holder) -> bool:
    """Whether ``word``, right after his surname, makes it another person's name: a suffix
    that isn't his ("Williams III"), or a capitalised word that is neither his suffix nor a
    team's word ("Paul George" is not Chris Paul)."""
    if word.key in holder.suffixes:
        return False
    return word.key in _SUFFIXES or (word.capital and word.key not in _TEAM_WORDS)


def _at(target: Sequence[_Word], words: Sequence[_Word]) -> Iterator[int]:
    """Where ``target`` stands in ``words``: its words in a row, each capitalised wherever
    the target's is."""
    for i in range(len(words) - len(target) + 1):
        here = words[i : i + len(target)]
        if all(
            w.key == t.key and (w.capital or not t.capital)
            for t, w in zip(target, here, strict=True)
        ):
            yield i


def _says_surname(holder: _Holder, phrases: Sequence[Sequence[_Word]]) -> bool:
    """Whether a phrase names ``holder`` by his surname: capitalised wherever his name is,
    and neither right after nor right before another person's name. A surname that is a
    team's name ("Washington") names him only right after his first name's capital initial:
    alone it may as well be the team."""
    mine = holder.surname
    initials = _initials(holder)
    team_name = _team_surname(holder)
    for words in phrases:
        for i in _at(mine, words):
            end = i + len(mine)
            if i and _another_name(words[i - 1], holder):
                continue
            if team_name and not (i and words[i - 1].capital and words[i - 1].key in initials):
                continue
            if end < len(words) and _not_his(words[end], holder):
                continue
            return True
    return False


def _in(target: Sequence[_Word], phrases: Sequence[Sequence[_Word]]) -> bool:
    return any(next(_at(target, words), None) is not None for words in phrases)


def _teams_named(phrases: Sequence[Sequence[_Word]], listed: Sequence[Sequence[_Word]]) -> set[str]:
    """The teams the phrases name, leaving out a team's name that starts inside a ``listed``
    name there: "Washington" in "P.J. Washington", or alone as his surname, and "Orlando"
    in "Orlando Robinson" name no team. Another occurrence outside every listed name still
    names it ("Orlando Robinson scores 20 vs Orlando")."""
    named = set()
    for words in phrases:
        listed_at = {i + k for name in listed for i in _at(name, words) for k in range(len(name))}
        for code, team in _TEAM_NAMES.items():
            for name in team:
                if any(i not in listed_at for i in _at(name, words)):
                    named.add(code)
    return named


def link_posts(
    posts: Iterable[SocialPost], players: Mapping[str, str] | Iterable[str]
) -> tuple[LinkedPost, ...]:
    """Posts that name at least one of ``players``, each with the full names it holds.

    ``players`` maps each name to his NBA team's tricode, or is the names alone. A post
    names a player by his full name, with or without his suffix ("Jaren Jackson" for Jaren
    Jackson Jr.), in any case, or by his surname. When the post names a team (city or
    nickname, capitalised, anywhere in the post, and not part of a listed player's name
    there, as "Washington" is in "P.J. Washington"), a surname names only a player of a
    team it names, and only if exactly one has it; when it names no team, only a surname no
    other player has names him, and only if it is not an everyday word ("Holiday slate",
    "OUT TONIGHT: GREEN"): "Blazers: Holiday (ankle) out" names Jrue Holiday, "Holiday slate:
    9 games tonight" nobody. A name or surname matches within one phrase: never across a
    comma, full stop or other separator.

    A surname names him only as a name, never as a plain word or someone else's name: its
    first letter upper-case where his own is ("Green scored 30", never "green light");
    not right after a capitalised word that is neither his first name's initial nor a
    team's word; and not right before a suffix that isn't his or a capitalised word that is
    neither his suffix nor a team's word. "Jaylin Williams", "Williams III" and "Paul
    George" never name Jalen Williams or Chris Paul, while "Thunder: Williams out", "start
    Williams", "J. Williams", "Utah's Sensabaugh" and "Jackson Jr." (for Jaren Jackson Jr.)
    do. A capitalised word that only starts the sentence still blocks it ("Starting
    Williams", "Williams Scores 30"): a missed post costs less than one cited for the wrong
    player.

    A surname that is a team's name names him only right after his first name's initial
    ("P. Washington", or his full name). Alone it is ambiguous: it names neither him nor the
    team, and a surname held by players of both a team the post names and the team it may
    name links nobody. When the post names no team, the team it may name is its only team,
    so a surname only one player has links him only if he plays for it, an everyday word
    too ("Washington: Young (ankle) out" names Trae Young). With P.J.
    Washington listed, "Washington: Johnson is out" and "Mavericks at Washington: Johnson is
    out" link no Washington, and no Johnson unless the only one listed plays for the Wizards.

    Known limits: a team word still names its team when it starts a phrase as a plain word
    ("Heat check", "Magic number") or is the name of a player not in the list ("Washington"
    in a Mavericks lineup alert that lists no P.J. Washington). An everyday word that is a
    surname but not on the list still names the lone player who has it.
    """
    teams = players if isinstance(players, Mapping) else dict.fromkeys(players, "")
    names: dict[str, tuple[str, str]] = {}
    for name, team in teams.items():
        names.setdefault(normalize_name(name), (name, _team(team)))
    names.pop("", None)
    full = {name: _full_names(name) for name, _ in names.values()}
    by_surname: dict[tuple[str, ...], list[_Holder]] = defaultdict(list)
    for name, team in names.values():
        if holder := _holder(name, team):
            by_surname[tuple(w.key for w in holder.surname)].append(holder)
    holders = [h for same in by_surname.values() for h in same]
    # Masks a team word that is surely a name; a lone surname that is a team's name is not.
    sure = (
        [form for forms in full.values() for form in forms]
        + [h.surname for h in holders if not _team_surname(h)]
        + [(_Word(c, True), *h.surname) for h in holders if _team_surname(h) for c in _initials(h)]
    )
    listed = sure + [h.surname for h in holders if _team_surname(h)]
    linked = []
    for post in posts:
        phrases = _phrases(post.text)
        named = _teams_named(phrases, listed)
        maybe = _teams_named(phrases, sure) - named
        found = {name for name, forms in full.items() if any(_in(f, phrases) for f in forms)}
        for same in by_surname.values():
            said = [h for h in same if _says_surname(h, phrases)]
            if named:
                pick = [h for h in said if h.team in named]
                if any(h.team in maybe for h in said):
                    pick = []  # a namesake on the team the post may name
            else:
                # Alone, an everyday word as his surname may be the word, unless the team
                # the post may name is his.
                pick = [h for h in said if not _common_surname(h) or h.team in maybe]
                pick = pick if len(same) == 1 else []
                if maybe and any(h.team not in maybe for h in pick):
                    pick = []  # the post may be about the team, not about his
            if len(pick) == 1:
                found.add(pick[0].name)
        if found:
            ordered = tuple(name for name, _ in names.values() if name in found)
            linked.append(LinkedPost(post=post, players=ordered))
    return tuple(linked)
