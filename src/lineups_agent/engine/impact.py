"""Who gains when a player is out, learned from this season's box scores. Pure.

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
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from lineups_agent.models import Beneficiaries, Confidence, Gain, NbaBoxScore, NbaPlayerLine

__all__ = ["ImpactSettings", "beneficiaries", "unavailable"]

FINAL = 3
_DAY_S = 86400.0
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


class _Team:
    def __init__(self, games: Sequence[NbaBoxScore], team: str, half_life_days: float) -> None:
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

    def minutes_per_game(self, pid: int) -> float | None:
        mins = [self.rows[i][pid].minutes for i in range(len(self)) if self.played(pid, i)]
        return sum(mins) / len(mins) if mins else None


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


def _confidence(n: int, s: ImpactSettings) -> Confidence:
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
    )


def _gains(team: _Team, out: set[int], split: _Split, s: ImpactSettings) -> list[Gain]:
    """Each teammate still on the team (in its latest game) with a sample on both sides."""
    gains = []
    for pid, (_, last) in team.tenure.items():
        if pid in out or last != len(team) - 1:
            continue
        g = _gain(team, pid, split, s)
        if g is not None:
            gains.append(g)
    return gains


_SUMMED = ("minutes", "points", "rebounds", "assists", "steals", "blocks", "threes", "turnovers")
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


def _ranked(gains: list[Gain]) -> tuple[Gain, ...]:
    return tuple(sorted(gains, key=lambda g: (-g.minutes, -g.points, g.name)))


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
) -> Beneficiaries:
    """Teammates of ``out`` (person id -> name) on ``team``, best first, from ``games``:
    this season's box scores (others, and games not final, are ignored).

    The first of ``out`` is the one asked about, the others those out with him. Each counts
    when he is a regular with ``min_games`` missed and played. The note names the first
    whatever he is, and the others only when they are regulars: a player out nearly all
    season is the team's baseline already, so leaving him out changes nothing."""
    s = settings or ImpactSettings()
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
        gains = _gains(t, set(out), together, s)
        if not gains:
            return position(f"no teammate has {s.min_games} games on each side of {who}")
        note = f"learned from {_games(len(together.without))} without {who} (vs {len(together.with_)} with)"
        return Beneficiaries(out=names, basis="learned", gains=_ranked(gains), note=note + tail)

    parts = [{g.person_id: g for g in _gains(t, set(out), _split(t, [p]), s)} for p in counted]
    summed = [_sum([part[q] for part in parts], s) for q in parts[0] if all(q in x for x in parts)]
    if not summed:
        return position(f"no teammate has {s.min_games} games on each side of each of {who}")
    note = (
        f"summed from each one's games, since {who} were out together in "
        f"{len(together.without)} and played together in {len(together.with_)}"
    )
    return Beneficiaries(out=names, basis="summed", gains=_ranked(summed), note=note + tail)
