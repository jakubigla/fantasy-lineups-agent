"""Who gains when a player is out, learned from this season's box scores and last season's.
Pure.

For a team and its out players, the team's final box scores split into the games they missed
and the games they played. A player missed a game when he was ``unavailable`` for it
(inactive, or held out injured, ill or for a personal reason), or, between his first and last
game for the team, absent from its box score (a final box score read days later can leave out
the inactive players). A coach's DNP is not a missed game.

Each teammate's sample on either side is the games he was available for: he played or sat
as a coach's DNP, which counts as zeros, since a backup who doesn't play while the starter is
healthy is the point. A teammate who joined after the absences has no sample without them. His gain
is the difference of his per-game lines, minutes, the 9 categories and a usage proxy, each a
weighted mean in which a game ``half_life_days`` before the team's latest one weighs half,
so trades and role changes show.

Only a regular (``regular_minutes`` per game played) is split over. Several out at once use
the games all of them missed, when there are ``min_games`` of them, else the sum of each
one's split. Without enough games the answer is "position": the caller ranks backups by
position and minutes, and the note says why.

With last season's games (``previous``), each season is split on its own, recency-weighted
within itself, and a teammate's per-season gains are combined as a mean weighted by each
season's sample (the smaller of his two sides), last season's at half weight
(``PAST_WEIGHT``). Only the team's current roster counts, as the out players and as the
teammates: a player is on a team now when his latest row this season, in any team's box score
by tip, played or not, is for that team, and he has a row of any status (inactive included)
in one of its latest ``roster_boxes`` final box scores. So a trade moves him to his new team;
a player out for weeks, whom NBA.com lists as inactive in each box score, stays on it, and so
does one a late read left out of a box score or two, who has missed each of its games since
his last row; a waived or released player, who has no row any more, has left it. Last
season adds only the games both of them were on this team for, and a season counts for a
teammate when he has ``min_games`` on each side of it. An out player is a regular when he
averages ``regular_minutes`` this season over at least ``min_games`` played. Confidence comes
from the combined sample, last season's games counting half.

``standing_map`` runs that over every regular of every team: the who-gains map. There each
gain gets a 9-cat value (``fantasy_value``: each category's per-game delta over its spread
across the league's regulars this season, ``league_spreads``; FG% and FT% by volume only,
the change in attempts at his own make rate this season against the league's, since his rate
over a few games is noise, and that season rate pulled toward the league's by his attempts as
(made + k x league) / (attempts + k), k ``fg_shrink_attempts`` or ``ft_shrink_attempts``;
turnovers negative), shrunk by its
sample ``n`` as ``n / (n + shrink_games)``, and the gains rank by that; ``listed`` keeps those
the map lists, which tonight's box-score events use too. Without spreads they rank by minutes. After the learned gains
come up to ``MAP_BACKUPS`` teammates at his position with no learned gain who play
``backup_min_minutes`` a game and less than ``regular_minutes`` this season, and over his latest
``backup_recent_games`` played alongside the regular at most ``backup_recent_starts`` starts and
under ``backup_recent_minutes`` a game, by minutes this season (``Backup``): those who joined since
his absences, or saw too few of them. A teammate who plays a regular's minutes or has moved
into the lineup lately is no backup, and a regular of no known position has none.
A player's position is the one NBA.com lists most often over his starts in either season
(``start_positions``), compared by family: G, F or C, a G-F or F-C listing in two.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from statistics import pstdev

from lineups_agent.models import (
    PAST_WEIGHT,
    Backup,
    Beneficiaries,
    Confidence,
    Gain,
    GainBasis,
    NbaBoxScore,
    NbaPlayerLine,
    WhoGains,
)

__all__ = [
    "MAP_BACKUPS",
    "MAP_TOP",
    "PAST_WEIGHT",
    "ImpactSettings",
    "Roster",
    "Spreads",
    "beneficiaries",
    "current_rosters",
    "fantasy_value",
    "league_spreads",
    "listed",
    "shrink",
    "standing_map",
    "start_positions",
    "unavailable",
]

FINAL = 3
MAP_TOP = 5  # learned teammates kept per regular in the map
MAP_BACKUPS = 2  # and teammates at his position with no learned gain, after them
_DAY_S = 86400.0
_NOISE = 1e-9  # a value this close to 0 is 0: equal weighted means rarely subtract to exactly 0
_COACH = "DNP_COACH"  # NBA.com's reason for a coach's decision, when it gives one

_PerGame = Callable[[int], float]  # a value of one teammate in the game at an index


def unavailable(line: NbaPlayerLine) -> bool:
    """He could not play: inactive, or held out with a reason that isn't the coach's
    ("DND_INJURY", "DNP_INJURY", "DND_ILLNESS", "DNP_PERSONAL", ...). A DNP with no reason,
    or the coach's, is a healthy player left on the bench."""
    if line.played:
        return False
    reason = line.not_playing_reason
    return line.status == "INACTIVE" or (reason is not None and not reason.startswith(_COACH))


@dataclass(frozen=True)
class ImpactSettings:
    regular_minutes: float = 20.0  # per game played, for an out player to be split over
    min_games: int = 3  # games on each side, for the out players and for each teammate
    half_life_days: float = 21.0
    medium_games: int = 5  # the smaller of a teammate's two samples, for "medium"
    high_games: int = 10
    # A player is on his team now only with a row (any status) in one of its latest this many
    # final box scores: a waived or released player gets none.
    roster_boxes: int = 3
    # A gain's value is shrunk by its sample n (``Gain.sample``) as n / (n + shrink_games):
    # half at that many games. Positive.
    shrink_games: float = 5.0
    # A position backup plays at least this many minutes per game played this season (and
    # under regular_minutes). Over his latest backup_recent_games played for the team with
    # the regular playing too, he started at most backup_recent_starts and averaged under
    # backup_recent_minutes: one who has moved into the lineup lately is no backup.
    backup_min_minutes: float = 8.0
    backup_recent_games: int = 5
    backup_recent_starts: int = 1
    backup_recent_minutes: float = 25.0
    # A player's own make rate this season is pulled toward the league's as if he had taken
    # this many more shots at it: (made + k x league) / (attempts + k). Positive.
    fg_shrink_attempts: float = 50.0
    ft_shrink_attempts: float = 20.0


class _Team:
    def __init__(
        self,
        games: Sequence[NbaBoxScore],
        team: str,
        half_life_days: float,
        current: Iterable[int] = (),
    ) -> None:
        """``current``: the players on the team now, whose time with it runs to its latest
        game, so a game since his last row is one he missed."""
        seen: set[str] = set()
        boxes = []
        for box in sorted(games, key=lambda b: (b.game.tip, b.game.game_id)):
            g = box.game
            if g.game_id in seen or g.status != FINAL or team not in (g.home, g.away):
                continue
            seen.add(g.game_id)
            boxes.append(box)
        self.rows = [{p.person_id: p for p in b.players if p.team == team} for b in boxes]
        self.names: dict[int, str] = {}
        self.tenure: dict[int, tuple[int, int]] = {}
        for i, rows in enumerate(self.rows):
            for pid, p in rows.items():
                self.names[pid] = p.name
                first = self.tenure.get(pid, (i, i))[0]
                self.tenure[pid] = (first, i)
        for pid in current:
            if pid in self.tenure:
                self.tenure[pid] = (self.tenure[pid][0], len(self.rows) - 1)
        self._roster = {pid: p.name for pid, p in self.rows[-1].items()} if self.rows else {}
        latest = boxes[-1].game.tip if boxes else None
        self.weights = [
            0.5 ** ((latest - b.game.tip).total_seconds() / _DAY_S / half_life_days) for b in boxes
        ]

    def __len__(self) -> int:
        return len(self.rows)

    def row(self, pid: int, i: int) -> NbaPlayerLine | None:
        return self.rows[i].get(pid)

    def played(self, pid: int, i: int) -> bool:
        row = self.row(pid, i)
        return row is not None and row.played

    def missed(self, pid: int, i: int) -> bool:
        first, last = self.tenure.get(pid, (len(self), -1))
        row = self.row(pid, i)
        if row is None:
            return first <= i <= last
        return unavailable(row)

    def available(self, pid: int, i: int) -> bool:
        row = self.row(pid, i)
        return row is not None and not unavailable(row)

    def _played_rows(self, pid: int, alongside: int | None = None) -> list[NbaPlayerLine]:
        """His rows of the games he played; with ``alongside``, only those that one played."""
        return [
            self.rows[i][pid]
            for i in range(len(self))
            if self.played(pid, i) and (alongside is None or self.played(alongside, i))
        ]

    def minutes_per_game(
        self, pid: int, latest: int = 0, alongside: int | None = None
    ) -> float | None:
        """Over his games played, or only his ``latest`` that many (all with fewer); with
        ``alongside``, only games that one played too."""
        mins = [p.minutes for p in self._played_rows(pid, alongside)]
        mins = mins[-latest:] if latest else mins
        return sum(mins) / len(mins) if mins else None

    def starts(self, pid: int, latest: int, alongside: int | None = None) -> int:
        """His starts over his latest ``latest`` games played (all with fewer); with
        ``alongside``, only games that one played too."""
        return sum(1 for p in self._played_rows(pid, alongside)[-latest:] if p.starter)

    def games_played(self, pid: int) -> int:
        return sum(1 for i in range(len(self)) if self.played(pid, i))

    def roster(self) -> dict[int, str]:
        """The players in its latest box score, inactive ones included: person id -> name."""
        return self._roster


@dataclass(frozen=True)
class _Split:
    without: list[int]  # game indexes
    with_: list[int]


def _mean(team: _Team, idx: list[int], value: _PerGame) -> float:
    total = sum(team.weights[i] for i in idx)
    return sum(team.weights[i] * value(i) for i in idx) / total


def _ratio(team: _Team, idx: list[int], num: _PerGame, den: _PerGame) -> float | None:
    d = sum(team.weights[i] * den(i) for i in idx)
    return None if d == 0 else sum(team.weights[i] * num(i) for i in idx) / d


def _diff(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else a - b


def _confidence(n: float, s: ImpactSettings) -> Confidence:
    if n >= s.high_games:
        return "high"
    return "medium" if n >= s.medium_games else "low"


def _gain(team: _Team, pid: int, split: _Split, s: ImpactSettings) -> Gain | None:
    wo = [i for i in split.without if team.available(pid, i)]
    wi = [i for i in split.with_ if team.available(pid, i)]
    if len(wo) < s.min_games or len(wi) < s.min_games:
        return None

    def stat(name: str) -> _PerGame:
        return lambda i: getattr(team.rows[i][pid], name)

    def usage(i: int) -> float:
        p = team.rows[i][pid]
        return p.fga + 0.44 * p.fta + p.turnovers

    def per_game(name: str) -> float:
        return _mean(team, wo, stat(name)) - _mean(team, wi, stat(name))

    def share(num: _PerGame, den: _PerGame) -> float | None:
        return _diff(_ratio(team, wo, num, den), _ratio(team, wi, num, den))

    return Gain(
        person_id=pid,
        name=team.names[pid],
        games_without=len(wo),
        games_with=len(wi),
        confidence=_confidence(min(len(wo), len(wi)), s),
        minutes=per_game("minutes"),
        usage=share(usage, stat("minutes")),
        points=per_game("points"),
        rebounds=per_game("rebounds"),
        assists=per_game("assists"),
        steals=per_game("steals"),
        blocks=per_game("blocks"),
        threes=per_game("threes"),
        turnovers=per_game("turnovers"),
        fg_pct=share(stat("fgm"), stat("fga")),
        ft_pct=share(stat("ftm"), stat("fta")),
        fga=per_game("fga"),
        fta=per_game("fta"),
    )


def _gains(
    team: _Team, out: set[int], split: _Split, s: ImpactSettings, roster: Iterable[int]
) -> list[Gain]:
    """Each teammate on ``roster`` (the team now) with a sample on both sides."""
    now = set(roster)
    gains = []
    for pid in team.tenure:
        if pid in out or pid not in now:
            continue
        g = _gain(team, pid, split, s)
        if g is not None:
            gains.append(g)
    return gains


# The 9 categories' counting ones, turnovers (the one that counts against) last.
_CATEGORIES = ("points", "rebounds", "assists", "steals", "blocks", "threes", "turnovers")
_ATTEMPTS = ("fga", "fta")
_SHOTS = ("fgm", "fga", "ftm", "fta")
_SUMMED = ("minutes", *_CATEGORIES, *_ATTEMPTS)
_PAIRS = (("fgm", "fga"), ("ftm", "fta"))
_OPTIONAL = ("usage", "fg_pct", "ft_pct")


def _sum(parts: list[Gain], s: ImpactSettings) -> Gain:
    n = min(min(g.games_without, g.games_with) for g in parts)
    first = parts[0]
    totals = {f: sum(getattr(g, f) for g in parts) for f in _SUMMED}
    optional = {
        f: None if any(getattr(g, f) is None for g in parts) else sum(getattr(g, f) for g in parts)
        for f in _OPTIONAL
    }
    return replace(
        first,
        games_without=min(g.games_without for g in parts),
        games_with=min(g.games_with for g in parts),
        confidence=_confidence(n, s),
        **totals,
        **optional,
    )


# --- the value of a gain ----------------------------------------------------------------------


@dataclass(frozen=True)
class Spreads:
    """Each of the 9 categories' spread across the league's regulars this season: the
    population standard deviation of their per-game values. FG% and FT% are spread as the
    shots made above the regulars' rate, (made - rate x attempts) per game, so a percentage
    counts as much as its attempts. 0 where there is no spread (fewer than two regulars).
    With them, each player's own make rates this season, pulled toward the regulars' by his
    attempts, which value his shooting."""

    points: float = 0.0
    rebounds: float = 0.0
    assists: float = 0.0
    steals: float = 0.0
    blocks: float = 0.0
    threes: float = 0.0
    turnovers: float = 0.0
    fg: float = 0.0
    ft: float = 0.0
    fg_rate: float = 0.0  # the regulars' made over attempted
    ft_rate: float = 0.0
    # Person id -> his FG and FT make rates over his games played this season, any team,
    # pulled toward fg_rate and ft_rate (``ImpactSettings.fg_shrink_attempts``): the league's
    # with no attempt.
    rates: Mapping[int, tuple[float, float]] = field(default_factory=dict)


def league_spreads(games: Sequence[NbaBoxScore], settings: ImpactSettings | None = None) -> Spreads:
    """The spreads over this season's final ``games``: each regular (``regular_minutes`` per
    game played over at least ``min_games``, whatever his team) counted once, per game played;
    and every player's own make rates, pulled toward the regulars' by his attempts. With no
    regular yet, no spread and no rate."""
    s = settings or ImpactSettings()
    totals: dict[int, Counter[str]] = {}
    seen: set[str] = set()
    for box in games:
        if box.game.status != FINAL or box.game.game_id in seen:
            continue
        seen.add(box.game.game_id)
        for p in box.players:
            if p.played:
                t = totals.setdefault(p.person_id, Counter())
                t["games"] += 1
                for f in ("minutes", *_CATEGORIES, *_SHOTS):
                    t[f] += getattr(p, f)
    regulars = [
        t
        for t in totals.values()
        if t["games"] >= s.min_games and t["minutes"] / t["games"] >= s.regular_minutes
    ]
    if not regulars:
        return Spreads()

    def rate(made: str, tried: str) -> float:
        attempts = sum(t[tried] for t in regulars)
        return sum(t[made] for t in regulars) / attempts if attempts else 0.0

    def spread(value: Callable[[Counter[str]], float]) -> float:
        return pstdev(value(t) / t["games"] for t in regulars)

    def toward(t: Counter[str], made: str, tried: str, league: float, k: float) -> float:
        return (t[made] + k * league) / (t[tried] + k)

    fg_rate, ft_rate = (rate(made, tried) for made, tried in _PAIRS)
    fg_k, ft_k = s.fg_shrink_attempts, s.ft_shrink_attempts
    rates = {
        pid: (toward(t, "fgm", "fga", fg_rate, fg_k), toward(t, "ftm", "fta", ft_rate, ft_k))
        for pid, t in totals.items()
    }
    return Spreads(
        **{c: spread(lambda t, c=c: t[c]) for c in _CATEGORIES},
        fg=spread(lambda t: t["fgm"] - fg_rate * t["fga"]),
        ft=spread(lambda t: t["ftm"] - ft_rate * t["fta"]),
        fg_rate=fg_rate,
        ft_rate=ft_rate,
        rates=rates,
    )


def fantasy_value(g: Gain, spreads: Spreads) -> float:
    """The 9-cat value of a gain: each category's per-game delta over its spread, summed,
    turnovers negative. FG% and FT% count by volume only: (his make rate this season, pulled
    toward the league's by his attempts, - the league's) x the change in attempts per game,
    so more shots from a good shooter help and from a poor one hurt, while his rate over the
    few games of the split, which is noise, counts nothing. With no attempt this season his
    rate is the league's: 0. A category with no spread counts 0."""

    def part(delta: float, spread: float) -> float:
        return delta / spread if spread > 0 else 0.0

    fg_rate, ft_rate = spreads.rates.get(g.person_id, (spreads.fg_rate, spreads.ft_rate))
    counting = sum(part(getattr(g, c), getattr(spreads, c)) for c in _CATEGORIES[:-1])
    return (
        counting
        - part(g.turnovers, spreads.turnovers)
        + part((fg_rate - spreads.fg_rate) * g.fga, spreads.fg)
        + part((ft_rate - spreads.ft_rate) * g.fta, spreads.ft)
    )


def shrink(value: float, sample: float, games: float) -> float:
    """``value`` pulled toward 0 by its ``sample``: times n / (n + ``games``)."""
    return value * sample / (sample + games)


def _ranked(gains: list[Gain], spreads: Spreads | None, s: ImpactSettings) -> tuple[Gain, ...]:
    """Best first: by the shrunk value with ``spreads``, else by minutes; then minutes,
    points and name."""
    if spreads is not None:
        valued = []
        for g in gains:
            value = fantasy_value(g, spreads)
            valued.append(replace(g, value=value, shrunk=shrink(value, g.sample(), s.shrink_games)))
        gains = valued
    return tuple(sorted(gains, key=lambda g: (-(g.shrunk or 0.0), -g.minutes, -g.points, g.name)))


def _listed(gains: Iterable[Gain], now: _Team, s: ImpactSettings) -> tuple[Gain, ...]:
    """The ``gains`` a list shows: each teammate's who has played ``min_games`` for the team
    this season (``now``), with a shrunk value above 0."""
    return tuple(
        g
        for g in gains
        if now.games_played(g.person_id) >= s.min_games and (g.shrunk or 0.0) > _NOISE
    )


def listed(
    gains: Iterable[Gain],
    games: Sequence[NbaBoxScore],
    team: str,
    settings: ImpactSettings | None = None,
) -> tuple[Gain, ...]:
    """The ``gains`` the map would list for ``team``, in their order: each teammate's who has
    played ``min_games`` for it in this season's ``games``, with a shrunk value above 0 (a
    gain ranked by minutes, with no value, has none)."""
    s = settings or ImpactSettings()
    return _listed(gains, _Team(games, team, s.half_life_days), s)


def _split(team: _Team, out: list[int]) -> _Split:
    return _Split(
        without=[i for i in range(len(team)) if all(team.missed(p, i) for p in out)],
        with_=[i for i in range(len(team)) if all(team.played(p, i) for p in out)],
    )


def _enough(split: _Split, s: ImpactSettings) -> bool:
    return len(split.without) >= s.min_games and len(split.with_) >= s.min_games


def _games(n: int) -> str:
    return f"{n} game" if n == 1 else f"{n} games"


def _sample(split: _Split) -> str:
    return f"{_games(len(split.without))} missed, {len(split.with_)} played"


def beneficiaries(
    games: Sequence[NbaBoxScore],
    team: str,
    out: Mapping[int, str],
    *,
    settings: ImpactSettings | None = None,
    previous: Sequence[NbaBoxScore] | None = None,
    spreads: Spreads | None = None,
) -> Beneficiaries:
    """Teammates of ``out`` (person id -> name) on ``team``, best first, from ``games``:
    this season's box scores (others, and games not final, are ignored), and last season's
    (``previous``; None or empty: this season alone, as before). With ``previous``, the
    current roster is read from every team's games in ``games``: pass them all for a trade
    to show. With ``spreads`` (``league_spreads``) each gain gets its value and they rank by
    it shrunk; without, by minutes.

    The first of ``out`` is the one asked about, the others those out with him. Each counts
    when he is a regular with ``min_games`` missed and played. The note names the first
    whatever he is, and the others only when they are regulars: a player out nearly all
    season is the team's baseline already, so leaving him out changes nothing."""
    s = settings or ImpactSettings()
    if previous:
        roster = current_rosters(games, s).get(team, {})
        now = _Team(games, team, s.half_life_days, roster)
        past = _Team(previous, team, s.half_life_days)
        return _two_seasons(now, past, team, roster, out, s, spreads)
    t = _Team(games, team, s.half_life_days)
    counted: list[int] = []
    skipped: list[str] = []
    for n, (pid, name) in enumerate(out.items()):
        mpg = t.minutes_per_game(pid)
        alone = _split(t, [pid])
        if mpg is None or mpg < s.regular_minutes:
            if n == 0:
                skipped.append(
                    f"{name} has not played for {team} this season"
                    if mpg is None
                    else f"{name} is not a regular ({mpg:.1f} min per game)"
                )
        elif not _enough(alone, s):
            skipped.append(f"{name}: {_sample(alone)} (needs {s.min_games} of each)")
        else:
            counted.append(pid)
    not_counted = "; ".join(skipped)
    if not counted:
        return Beneficiaries(out=tuple(out.values()), basis="position", gains=(), note=not_counted)
    names = tuple(out[p] for p in counted)
    who = " and ".join(names)
    tail = f"; not counted: {not_counted}" if skipped else ""

    def position(why: str) -> Beneficiaries:
        return Beneficiaries(out=names, basis="position", gains=(), note=why + tail)

    together = _split(t, counted)
    if _enough(together, s):
        gains = _gains(t, set(out), together, s, t.roster())
        if not gains:
            return position(f"no teammate has {s.min_games} games on each side of {who}")
        note = f"learned from {_games(len(together.without))} without {who} (vs {len(together.with_)} with)"
        ranked = _ranked(gains, spreads, s)
        return Beneficiaries(out=names, basis="learned", gains=ranked, note=note + tail)

    parts = [
        {g.person_id: g for g in _gains(t, set(out), _split(t, [p]), s, t.roster())}
        for p in counted
    ]
    summed = [_sum([part[q] for part in parts], s) for q in parts[0] if all(q in x for x in parts)]
    if not summed:
        return position(f"no teammate has {s.min_games} games on each side of each of {who}")
    note = (
        f"summed from each one's games, since {who} were out together in "
        f"{len(together.without)} and played together in {len(together.with_)}"
    )
    ranked = _ranked(summed, spreads, s)
    return Beneficiaries(out=names, basis="summed", gains=ranked, note=note + tail)


# --- two seasons -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Season:
    team: _Team
    label: str  # "this season" or "last season"; "" when this season is all there is
    weight: float  # 1, or PAST_WEIGHT


@dataclass(frozen=True)
class _Found:
    """One season's gains for the counted out players."""

    season: _Season
    basis: GainBasis  # "learned" or "summed"
    gains: dict[int, Gain]
    fragment: str  # its part of the note


def _labelled(text: str, label: str) -> str:
    return f"{text} {label}" if label else text


def _not_regular(
    t: _Team, roster: Mapping[int, str], pid: int, name: str, team: str, s: ImpactSettings
) -> str | None:
    """Why he is no regular of ``team`` now; None when he is one: on its ``roster``, with
    ``regular_minutes`` per game this season over at least ``min_games`` played."""
    mpg = t.minutes_per_game(pid)
    if mpg is None:
        return f"{name} has not played for {team} this season"
    if pid not in roster:
        return f"{name} is no longer on {team}'s roster"
    played = t.games_played(pid)
    if played < s.min_games:
        return f"{name} is not a regular ({_games(played)} played, needs {s.min_games})"
    if mpg < s.regular_minutes:
        return f"{name} is not a regular ({mpg:.1f} min per game)"
    return None


def _seasons(now: _Team, past: _Team) -> list[_Season]:
    if not len(past):
        return [_Season(now, "", 1.0)]
    return [_Season(now, "this season", 1.0), _Season(past, "last season", PAST_WEIGHT)]


def _season_gains(
    x: _Season,
    counted: list[int],
    out: set[int],
    who: str,
    roster: Iterable[int],
    s: ImpactSettings,
) -> _Found | None:
    """One season's gains for ``counted``, as ``beneficiaries`` splits this season alone."""
    t = x.team
    together = _split(t, counted)
    if _enough(together, s):
        gains = {g.person_id: g for g in _gains(t, out, together, s, roster)}
        fragment = f"{_games(len(together.without))} without {who} (vs {len(together.with_)} with)"
        basis: GainBasis = "learned"
    else:
        parts = [
            {g.person_id: g for g in _gains(t, out, _split(t, [p]), s, roster)} for p in counted
        ]
        gains = {q: _sum([p[q] for p in parts], s) for q in parts[0] if all(q in p for p in parts)}
        fragment = (
            f"each one's games, since {who} were out together in {len(together.without)} and "
            f"played together in {len(together.with_)}"
        )
        basis = "summed"
    return _Found(x, basis, gains, _labelled(fragment, x.label)) if gains else None


def _combine(parts: list[tuple[Gain, _Season]], s: ImpactSettings) -> Gain:
    """One teammate's gains of each season as one: a mean weighted by each season's sample
    (the smaller side) times its weight."""
    this = next((g for g, x in parts if x.weight == 1.0), None)
    past = next((g for g, x in parts if x.weight != 1.0), None)
    weighted = [(g, x.weight * min(g.games_without, g.games_with)) for g, x in parts]

    def mean(name: str) -> float | None:
        present = [(getattr(g, name), w) for g, w in weighted if getattr(g, name) is not None]
        if not present:
            return None
        return sum(v * w for v, w in present) / sum(w for _, w in present)

    return replace(
        parts[0][0],
        games_without=this.games_without if this else 0,
        games_with=this.games_with if this else 0,
        past_without=past.games_without if past else 0,
        past_with=past.games_with if past else 0,
        confidence=_confidence(sum(w for _, w in weighted), s),
        **{name: mean(name) for name in _SUMMED + _OPTIONAL},
    )


def _two_seasons(
    now: _Team,
    past: _Team,
    team: str,
    roster: Mapping[int, str],
    out: Mapping[int, str],
    s: ImpactSettings,
    spreads: Spreads | None,
) -> Beneficiaries:
    """``beneficiaries`` over this season (``now``) and last (``past``), for ``team``'s
    current ``roster``."""
    seasons = _seasons(now, past)
    counted: list[int] = []
    skipped: list[str] = []
    for n, (pid, name) in enumerate(out.items()):
        why = _not_regular(now, roster, pid, name, team, s)
        if why is not None:
            if n == 0:
                skipped.append(why)
            continue
        splits = [_split(x.team, [pid]) for x in seasons]
        if any(_enough(split, s) for split in splits):
            counted.append(pid)
        else:
            samples = ", ".join(
                _labelled(_sample(split), x.label) for split, x in zip(splits, seasons, strict=True)
            )
            skipped.append(f"{name}: {samples} (needs {s.min_games} of each)")
    not_counted = "; ".join(skipped)
    if not counted:
        return Beneficiaries(out=tuple(out.values()), basis="position", gains=(), note=not_counted)
    names = tuple(out[p] for p in counted)
    who = " and ".join(names)
    tail = f"; not counted: {not_counted}" if skipped else ""
    found = [f for x in seasons if (f := _season_gains(x, counted, set(out), who, roster, s))]
    if not found:
        why = f"no teammate has {s.min_games} games on each side of {who}"
        return Beneficiaries(out=names, basis="position", gains=(), note=why + tail)
    by_teammate: dict[int, list[tuple[Gain, _Season]]] = {}
    for f in found:
        for pid, g in f.gains.items():
            by_teammate.setdefault(pid, []).append((g, f.season))
    basis: GainBasis = "summed" if any(f.basis == "summed" for f in found) else "learned"
    note = f"{basis} from " + " and ".join(f.fragment for f in found)
    if any(f.season.weight != 1.0 for f in found):
        note += ", at half weight"
    gains = _ranked([_combine(parts, s) for parts in by_teammate.values()], spreads, s)
    return Beneficiaries(out=names, basis=basis, gains=gains, note=note + tail)


def _by_team(games: Sequence[NbaBoxScore]) -> dict[str, list[NbaBoxScore]]:
    teams: dict[str, list[NbaBoxScore]] = {}
    for box in games:
        for team in {box.game.home, box.game.away}:
            teams.setdefault(team, []).append(box)
    return teams


Roster = dict[int, str]  # person id -> name


def current_rosters(
    games: Sequence[NbaBoxScore], settings: ImpactSettings | None = None
) -> dict[str, Roster]:
    """Each team's players now, from this season's final ``games``: a player is on the team
    his latest row is for (by tip, in any team's box score, played or not), when he has a row
    in one of its latest ``roster_boxes`` final box scores."""
    s = settings or ImpactSettings()
    latest: dict[int, NbaPlayerLine] = {}
    # team: the players of each of its games, in order (either side's: a row as the opponent
    # in a later game would be his latest)
    boxes: dict[str, list[set[int]]] = {}
    seen: set[str] = set()
    for box in sorted(games, key=lambda b: (b.game.tip, b.game.game_id)):
        if box.game.status != FINAL or box.game.game_id in seen:
            continue
        seen.add(box.game.game_id)
        for p in box.players:
            latest[p.person_id] = p
        for team in (box.game.home, box.game.away):
            boxes.setdefault(team, []).append({p.person_id for p in box.players})
    recent = {team: set().union(*rows[-s.roster_boxes :]) for team, rows in boxes.items()}
    rosters: dict[str, Roster] = {}
    for pid, p in latest.items():
        if pid in recent.get(p.team, set()):
            rosters.setdefault(p.team, {})[pid] = p.name
    return rosters


# --- positions and the position backups -------------------------------------------------------

_FAMILIES = {"PG": "G", "SG": "G", "G": "G", "SF": "F", "PF": "F", "F": "F", "C": "C"}


def start_positions(games: Iterable[NbaBoxScore]) -> dict[int, str]:
    """Each player's position: the one NBA.com lists most often over his starts in
    ``games`` (it lists one for starters only), a tie going to his latest start's. A player
    with no start has none."""
    counts: dict[int, Counter[str]] = {}
    latest: dict[int, dict[str, int]] = {}
    seen: set[str] = set()
    for n, box in enumerate(sorted(games, key=lambda b: (b.game.tip, b.game.game_id))):
        if box.game.game_id in seen:
            continue
        seen.add(box.game.game_id)
        for p in box.players:
            if p.starter and p.position:
                counts.setdefault(p.person_id, Counter())[p.position] += 1
                latest.setdefault(p.person_id, {})[p.position] = n
    return {
        pid: max(c, key=lambda pos, pid=pid: (c[pos], latest[pid][pos]))
        for pid, c in counts.items()
    }


def _families(position: str | None) -> set[str]:
    """G, F or C; a G-F or F-C listing is in both; none for no position."""
    return {_FAMILIES[x] for x in (position or "").split("-") if x in _FAMILIES}


def _backups(
    seasons: tuple[tuple[_Team, _Split], tuple[_Team, _Split]],
    pid: int,
    roster: Mapping[int, str],
    learned: Iterable[int],
    positions: Mapping[int, str],
    s: ImpactSettings,
) -> tuple[Backup, ...]:
    """Up to ``MAP_BACKUPS`` teammates on the ``roster`` with no ``learned`` gain who have
    played ``min_games`` for the team this season, at his position, who come off its bench:
    ``backup_min_minutes`` per game this season and under ``regular_minutes``, and over his
    latest ``backup_recent_games`` played for it alongside the regular at most
    ``backup_recent_starts`` starts and under ``backup_recent_minutes`` a game (a role that
    grew shows there first; what he did in the regular's absence is the gain). Those whose
    position matches his by minutes, then those with no position by minutes. With no
    position of his own he has none: no teammate is known to be at it."""
    (now, mine), (past, theirs) = seasons
    his = _families(positions.get(pid))
    if not his:
        return ()
    skip = {pid, *learned}
    ranked = []
    for q, name in roster.items():
        minutes = now.minutes_per_game(q)
        if q in skip or minutes is None:
            continue
        if not s.backup_min_minutes <= minutes < s.regular_minutes:
            continue
        if now.games_played(q) < s.min_games:
            continue
        # Lately means the games he played alongside the regular: a start or a big night in
        # the regular's absence is the gain itself, not a role that grew.
        recent = now.minutes_per_game(q, s.backup_recent_games, alongside=pid) or 0.0
        if recent >= s.backup_recent_minutes:
            continue
        if now.starts(q, s.backup_recent_games, alongside=pid) > s.backup_recent_starts:
            continue
        their = _families(positions.get(q))
        if their and not his & their:
            continue
        backup = Backup(
            person_id=q,
            name=name,
            position=positions.get(q),
            minutes=minutes,
            games_without=sum(1 for i in mine.without if now.available(q, i)),
            past_without=sum(1 for i in theirs.without if past.available(q, i)),
        )
        ranked.append(((not their, -minutes, name), backup))
    return tuple(b for _, b in sorted(ranked, key=lambda r: r[0])[:MAP_BACKUPS])


def standing_map(
    this: Sequence[NbaBoxScore],
    last: Sequence[NbaBoxScore] = (),
    *,
    settings: ImpactSettings | None = None,
    top: int = MAP_TOP,
) -> tuple[tuple[WhoGains, ...], dict[str, Roster]]:
    """The who-gains map: for each regular of every team in ``this`` season's games, his
    ``top`` teammates by gain over this season and ``last`` (as ``beneficiaries`` with
    ``previous``), ranked by value shrunk by sample over ``this`` season's spreads, then up
    to ``MAP_BACKUPS`` teammates at his position with no learned gain; with his own sample
    and position; and each team's current roster (``current_rosters``). A teammate is listed
    only once he has played ``min_games`` for the team this season: one hurt or out of the
    rotation all season, however he gained last season, gains nothing now. A learned gain is
    listed only with a shrunk value above 0, and when every one listed is of low confidence
    the backups at his position come first (``Beneficiaries.backups_first``); one of no
    known position stays after the learned gains."""
    s = settings or ImpactSettings()
    pasts = _by_team(last)
    rosters = current_rosters(this, s)
    spreads = league_spreads(this, s)
    positions = start_positions([*this, *last])
    entries: list[WhoGains] = []
    for team, games in sorted(_by_team(this).items()):
        roster = rosters.get(team, {})
        now = _Team(games, team, s.half_life_days, roster)
        past = _Team(pasts.get(team, ()), team, s.half_life_days)
        for pid, name in roster.items():
            if _not_regular(now, roster, pid, name, team, s) is not None:
                continue
            found = _two_seasons(now, past, team, roster, {pid: name}, s, spreads)
            mine, theirs = _split(now, [pid]), _split(past, [pid])
            learned = [g.person_id for g in found.gains]
            shown = _listed(found.gains, now, s)[:top]
            backups = _backups(((now, mine), (past, theirs)), pid, roster, learned, positions, s)
            sample = sum(
                weight * min(len(split.without), len(split.with_))
                for split, weight in ((mine, 1.0), (theirs, PAST_WEIGHT))
                if _enough(split, s)
            )
            entries.append(
                WhoGains(
                    person_id=pid,
                    player=name,
                    team=team,
                    found=replace(
                        found,
                        gains=shown,
                        backups=backups,
                        backups_first=bool(shown) and all(g.confidence == "low" for g in shown),
                    ),
                    missed=len(mine.without),
                    played=len(mine.with_),
                    past_missed=len(theirs.without),
                    past_played=len(theirs.with_),
                    confidence=_confidence(sample, s),
                    position=positions.get(pid),
                )
            )
    return tuple(entries), rosters
