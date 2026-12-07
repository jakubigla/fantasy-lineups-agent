"""One pass for one account: fetch, plan, ask Claude once, validate, write, verify.

This is the only code that calls ``submit_lineup``. Per-league problems never
raise: they are logged, alerted and returned in ``LeagueOutcome.problems``; even
an unexpected error in one league is logged as ``league_error``, alerted as
``error:<league>``, and the pass goes on with the next league.
"""

import contextlib
import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Protocol, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from selectolax.lexbor import LexborHTMLParser

from lineups_agent.adviser.claude import AdviceAnswer, Adviser
from lineups_agent.adviser.packet import build_packet, packet_hash
from lineups_agent.browser.session import (
    BrowserBusy,
    FetchFailed,
    NeedsLogin,
    PageBudgetExceeded,
    PageResult,
)
from lineups_agent.config import Config
from lineups_agent.engine.eligibility import OUT_STATUSES
from lineups_agent.engine.explain import Context, detail_rows, reasons
from lineups_agent.engine.h2h import KEPT_OVERRIDE, plan_h2h
from lineups_agent.engine.il_swaps import (
    editable_ids,
    find_swaps,
    held_swaps,
    illegal_resolved,
    swapped_view,
)
from lineups_agent.engine.manual import fills_for, user_starters
from lineups_agent.engine.notes import NotesStore
from lineups_agent.engine.roto import (
    FLOOR_RELAXED,
    FLOOR_SAT,
    PACE_BEHIND,
    MissingRanks,
    plan_roto,
    season_fraction,
    slot_pace,
)
from lineups_agent.engine.validate import diff, form_fields, validate
from lineups_agent.models import (
    BENCH,
    IL_SLOTS,
    Account,
    ILSwap,
    KeptChoices,
    LeagueInfo,
    Lineup,
    Move,
    Plan,
    TeamPage,
)
from lineups_agent.scheduler import effective_date
from lineups_agent.state import ADD_DROP, ADDS_DECISION, SETTINGS_KEY, StateStore
from lineups_agent.yahoo import urls
from lineups_agent.yahoo.parsers import (
    ParseError,
    lineup_of,
    not_drafted,
    parse_games_played,
    parse_league_list,
    parse_settings,
    parse_team_page,
)

__all__ = ["LeagueOutcome", "agent_added", "load_leagues", "run_pass"]

# Settings are cached in StateStore's answer cache under this input key (plus
# the team id): one row per league and local day, no extra table.
CLAUDE_FAILS = 3  # fallbacks in a row before the "claude" alert
CLAUDE_FAILING = "Claude keeps failing; using rules-only lineups"
_EVENT_WINDOW = timedelta(days=7)
# A save Yahoo did not keep is sent once more at most (this pass or a later one).
REJECTED = "rejected"
MAX_REJECTED = 2
SWAP_REJECTED = "il_swap_rejected"  # a save with an IL swap Yahoo did not keep
# A held swap's "until <date>" / "through <date>", cached per league, date and player, so
# every pass that night writes the one summary line the first one did.
IL_HELD = "il_held"
ILLEGAL_HELD = "roster flagged illegal by Yahoo; "
# A league that hasn't drafted yet (#175): skipped, with one quiet alert a day.
NOT_DRAFTED = "not drafted yet"
NOT_DRAFTED_KEY = "not_drafted"

GamesPlayed = dict[str, tuple[int, int]]
T = TypeVar("T")


class Session(Protocol):
    def fetch(self, url: str) -> PageResult: ...
    def submit_lineup(self, page_url: str, fields: list[tuple[str, str]]) -> PageResult: ...
    def set_own_teams(self, teams: frozenset[tuple[str, str]]) -> None: ...


class AlertSink(Protocol):
    def alert(self, key: str, title: str, body: str, now: datetime) -> bool: ...


@dataclass
class LeagueOutcome:
    league_id: str
    fdate: date
    moves: list[Move]
    kept: KeptChoices
    used_claude: bool
    fallback_reason: str | None
    wrote: bool
    shadow: bool
    problems: list[str] = field(default_factory=list)
    # Every distinct tip time on the page read for this league and date, sorted;
    # the daemon plans pre-game checks from them. None: the page was not read
    # (the league failed), so earlier tips still stand; () means no games.
    tips: tuple[datetime, ...] | None = None
    # Names of the players in ``kept``, for the summary.
    names: Mapping[str, str] = field(default_factory=dict)
    # Kept manual benches the plan started anyway (nobody else could fill the slot).
    overridden: frozenset[str] = frozenset()
    # Of a save that failed (``wrote`` false), the agent's moves Yahoo holds anyway;
    # ``moves`` are then the rest of the last save sent, not on Yahoo.
    landed: list[Move] = field(default_factory=list)


def agent_added(
    store: StateStore, league: LeagueInfo, fdate: date, now: datetime
) -> frozenset[str]:
    """Yahoo ids an add kept in ``league`` that shows on its roster on fantasy date
    ``fdate``: a live adds watch pass's (``adds_decision``, its ``add`` an id and name) or
    the owner's ``lineups adds-once`` (``add_drop``, its ``add`` the id), each saved and
    seen kept on the re-read team page. Each is matched on the date it shows
    (``effective_date``): the day of the add, or the next where roster changes take effect
    tomorrow. The roto rank floor lets each fill an open slot that day (``plan_roto``'s
    ``added``, #133, #140)."""
    ids: set[str] = set()
    for e in store.events(now - _EVENT_WINDOW, [ADDS_DECISION, ADD_DROP]):
        p = e["payload"]
        if not p.get("saved") or p.get("league") != league.league_id:
            continue
        if effective_date(league, date.fromisoformat(p["fdate"])) != fdate:
            continue
        add = p["add"]
        ids.add(add["id"] if e["kind"] == ADDS_DECISION else add)
    return frozenset(ids)


def _tips(page: TeamPage) -> tuple[datetime, ...]:
    return tuple(sorted({r.game.tip for r in page.rows if r.game is not None}))


_NOTHING_KEPT = KeptChoices(benched=frozenset(), started=frozenset())


# --- leagues ---------------------------------------------------------------


def _info_json(info: LeagueInfo) -> str:
    raw = asdict(info)
    for key in ("season_start", "season_end"):
        raw[key] = raw[key].isoformat() if raw[key] else None
    return json.dumps(raw)


def _info_from_json(text: str) -> LeagueInfo:
    raw = json.loads(text)
    for key in ("season_start", "season_end"):
        raw[key] = date.fromisoformat(raw[key]) if raw[key] else None
    return LeagueInfo(**raw)


def load_leagues(
    session: Session,
    account: Account,
    store: StateStore,
    today: date,
    *,
    now: datetime,
    skip: AbstractSet[str] = frozenset(),
) -> list[LeagueInfo]:
    """The account's leagues from the home page, with settings cached per local day.

    Tells the session which ``(league, team)`` pairs are the user's own (the
    write guard's allow-list). Leagues in ``skip`` (``cfg.skip_leagues``) are left
    out. A league whose settings can't be read is logged (at the pass's ``now``)
    and left out; a failing home page raises.
    """
    entries = parse_league_list(session.fetch(urls.home()).html, account)
    session.set_own_teams(frozenset((lid, tid) for lid, tid, _ in entries))
    leagues: list[LeagueInfo] = []
    for league_id, team_id, _name in entries:
        if league_id in skip:
            continue
        key = f"{SETTINGS_KEY}:{team_id}"
        cached = store.cached_answer(league_id, today, key)
        if cached is not None:
            leagues.append(_info_from_json(cached))
            continue
        try:
            html = session.fetch(urls.settings(league_id)).html
            info = parse_settings(html, league_id, team_id, account)
        except (FetchFailed, ParseError) as exc:
            store.log(
                "settings_failed",
                {"account": account, "league": league_id, "error": str(exc)},
                now,
            )
            continue
        store.cache_answer(league_id, today, key, _info_json(info))
        leagues.append(info)
    return leagues


# --- the pass --------------------------------------------------------------


def _local_zone(now: datetime) -> tzinfo:
    """Yahoo shows tip times in the system zone (Europe/Warsaw here). ``now``'s
    zone if it is a named one, else the system zone."""
    if isinstance(now.tzinfo, ZoneInfo):
        return now.tzinfo
    target = os.path.realpath("/etc/localtime")
    if "zoneinfo/" in target:
        try:
            return ZoneInfo(target.split("zoneinfo/", 1)[1])
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return datetime.now().astimezone().tzinfo or UTC


def _roster_missing(html: str) -> bool:
    """A broken load: no roster table (Yahoo's anti-adblock page). A page with
    the table but no lineup form (every row locked) is a real page."""
    return LexborHTMLParser(html).css_first("table#statTable0") is None


def _is_active(slot: str | None) -> bool:
    return slot is not None and slot != BENCH and slot not in IL_SLOTS


def _by_claude(lineup: Lineup, rules: Lineup | None) -> frozenset[str]:
    """Players Claude's answer put in or kept out of the lineup: active in the plan and
    not in the plan without the answer, or the other way round. A move between two
    active slots is the slots' fit, not his."""
    if rules is None:
        return frozenset()
    return frozenset(
        p for p, slot in lineup.items() if _is_active(slot) != _is_active(rules.get(p))
    )


def _editable(page: TeamPage) -> list[str]:
    return editable_ids(page)


def _illegal_blocks(page: TeamPage) -> bool:
    """Yahoo calls the roster illegal and no IL swap on the page fixes it."""
    return page.roster_illegal and not illegal_resolved(page)


def _answer_json(answer: AdviceAnswer) -> str:
    return json.dumps(
        {
            "start_priority": list(answer.start_priority),
            "bench": list(answer.bench),
            "reason": answer.reason,
        }
    )


def _answer_from_json(league_id: str, text: str) -> AdviceAnswer:
    raw = json.loads(text)
    return AdviceAnswer(
        league_id=league_id,
        start_priority=tuple(raw["start_priority"]),
        bench=tuple(raw["bench"]),
        reason=raw["reason"],
    )


def _moves_json(moves: Sequence[Move]) -> list[dict]:
    return [{"id": m.yahoo_id, "name": m.name, "from": m.from_slot, "to": m.to_slot} for m in moves]


class _NotDrafted(Exception):
    """The league hasn't drafted yet: its team page shows Yahoo's pre-draft view."""


class _Skip(Exception):
    """Stop work on one league for one date; ``problem`` goes in the outcome."""

    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


@dataclass(frozen=True)
class _Target:
    """One league on one fantasy date."""

    league: LeagueInfo
    fdate: date
    url: str
    gp: GamesPlayed
    pregame: bool
    added: frozenset[str] = frozenset()  # kept adds that show on this date (``agent_added``)


@dataclass
class _Work:
    target: _Target
    page: TeamPage
    saved: Lineup | None  # None in shadow mode
    starters: frozenset[str]  # the user's lineup on the page (user_starters)
    plan: Plan
    # The plan before any IL hold, offering Claude each returning player the rules
    # would sit, so Claude may start him (``_asked``, ``_offered``).
    first: Plan
    answer: AdviceAnswer | None = None
    fallback_reason: str | None = None
    rules: Lineup | None = None  # the plan without Claude's answer, once the answer replanned it


@dataclass(frozen=True)
class _Held:
    """A swap held on one league and date, for the summary line."""

    outcome: LeagueOutcome
    il_id: str
    name: str
    plays: bool  # he has a game but would sit on BN; else he has none that date
    illegal: bool  # Yahoo flags the roster illegal


@dataclass(frozen=True)
class _Written:
    wrote: bool
    problems: list[str]
    page: TeamPage  # the page and plan submitted last
    plan: Plan
    moves: list[Move]  # what the pass reports: the moves on Yahoo, or of a failed save the rest
    landed: list[Move]  # of a failed save, the agent's moves on Yahoo anyway


def _baseline(lineup: Lineup, page: TeamPage, saved: Lineup | None, kept: KeptChoices) -> Lineup:
    """The lineup to remember as the agent's for this date.

    - Kept manual choices (``kept.benched | kept.started``) keep their saved
      slot, wherever the plan puts them, so the next pass still sees them.
    - So does a player whose Yahoo slot differs from the saved one when the
      plan leaves him there (a hand-benched player whose status flickers to O
      and back).
    - A row in IL / IL+ on Yahoo takes that slot: the user moved him there,
      and a later move back to BN is no manual bench. Unless he leaves IL in
      one of the page's swaps: then the plan's slot is the agent's.
    """
    out = dict(lineup)
    if saved is not None:
        current = lineup_of(page)
        hand = kept.benched | kept.started
        for pid, slot in saved.items():
            if pid in out and (pid in hand or out[pid] == current.get(pid) != slot):
                out[pid] = slot
    leaving = {s.il_id for s in find_swaps(page)}
    for r in page.rows:
        if r.slot in IL_SLOTS and r.yahoo_id not in leaving:
            out[r.yahoo_id] = r.slot
    return out


def _landed(before: TeamPage, sent: Lineup, now: Lineup) -> list[Move]:
    """The moves of the ``sent`` lineup that hold in ``now``, against ``before``: a row
    the save never asked to move there (the owner's own change) is not one."""
    return [m for m in diff(before, now) if sent.get(m.yahoo_id) == m.to_slot]


def _reread_rows(before: TeamPage, read: TeamPage) -> list[dict]:
    """The re-read's rows as it shows them, each with his slot on ``before``."""
    was = lineup_of(before)
    return [{**r, "before": was.get(r["id"], r["before"])} for r in detail_rows(read, {})]


def _agent_made(
    saved: Lineup | None, before: TeamPage, attempted: Lineup, after: TeamPage
) -> Lineup | None:
    """``saved`` plus the rows a (partial) save changed to the attempted slot:
    those are the agent's moves, not the user's."""
    if saved is None:
        return None
    was, now = lineup_of(before), lineup_of(after)
    out = dict(saved)
    for pid in _editable(before):
        if now.get(pid) == attempted[pid] != was[pid]:
            out[pid] = attempted[pid]
    return out


def _holds(before: TeamPage, lineup: Lineup, after: TeamPage) -> bool:
    """``after`` shows ``lineup`` on every row editable on ``before``; rows
    locked since are skipped."""
    rows = {r.yahoo_id: r for r in after.rows}
    for pid in _editable(before):
        row = rows.get(pid)
        if row is None:
            return False
        if not row.locked and row.slot != lineup[pid]:
            return False
    return True


def _rejected_key(league_id: str, page: TeamPage, lineup: Lineup) -> str:
    """Counter key for one lineup on one page: the slots of its editable rows.

    The same lineup sent again (a later pass, same page) shares the key; a new
    plan or a row that locked since makes a new one.
    """
    rows = sorted((pid, lineup[pid]) for pid in _editable(page))
    digest = hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]
    return f"{REJECTED}:{league_id}:{digest}"


def _held_alone(held: Sequence[ILSwap], moves: Sequence[Move]) -> bool:
    """``moves`` are only the rows of ``held`` swaps (and there is a move)."""
    rows = {s.out_id for s in held} | {s.il_id for s in held}
    return bool(moves) and all(m.yahoo_id in rows for m in moves)


def _offered(plans: Sequence[tuple[Plan, TeamPage]]) -> Plan:
    """The plan before any IL hold, its choice point offering too each returning
    player a later plan's swap brings to BN as a candidate: with more players back
    from IL than out, the first plan swaps in only the first in page order."""
    first = plans[0][0]
    if first.choice is None:
        return first
    offered = list(first.choice.candidates)
    for plan, page in plans[1:]:
        if plan.choice is not None:
            offered += [
                s.il_id
                for s in find_swaps(page)
                if s.il_id in plan.choice.candidates and s.il_id not in offered
            ]
    return replace(first, choice=replace(first.choice, candidates=tuple(offered)))


def _fills(page: TeamPage, plan: Plan) -> Counter[str]:
    """``plan``'s active places held by a player who plays, by slot."""
    return Counter(
        plan.lineup[r.yahoo_id]
        for r in page.rows
        if r.game is not None
        and r.status not in OUT_STATUSES
        and _is_active(plan.lineup.get(r.yahoo_id))
    )


def _no_worse(
    held: TeamPage, then: Plan, page: TeamPage, plan: Plan, bench: Collection[str]
) -> bool:
    """``then``, the plan on ``held`` (``page`` with swaps held), starts each player
    ``find_swaps`` swaps in there, as many as on ``page``, so it makes as many IL
    swaps as ``plan`` (a player who starts has left IL, and his out player taken
    his place there); fills every active place ``plan`` fills; and starts no player
    in ``bench`` (Claude's) whom ``plan`` does not."""
    swaps = find_swaps(held)
    fills, was = _fills(held, then), _fills(page, plan)
    return (
        len(swaps) >= len(find_swaps(page))
        and all(_is_active(then.lineup.get(s.il_id)) for s in swaps)
        and all(fills[slot] >= n for slot, n in was.items())
        and all(_is_active(plan.lineup.get(p)) for p in bench if _is_active(then.lineup.get(p)))
    )


def _plays(page: TeamPage, yahoo_id: str) -> bool:
    return any(r.yahoo_id == yahoo_id and r.game is not None for r in page.rows)


def _shown_date(page: TeamPage) -> str | None:
    return dict(page.form.hidden).get("date") if page.form else None


class _Pass:
    def __init__(
        self,
        session: Session,
        account: Account,
        now: datetime,
        *,
        store: StateStore,
        notes: NotesStore,
        adviser: Adviser | None,
        alerts: AlertSink,
        cfg: Config,
        pregame: bool,
        on_roster: Callable[[LeagueInfo, TeamPage], None] | None = None,
    ) -> None:
        self.session = session
        self.on_roster = on_roster
        self.account = account
        self.now = now
        self.store = store
        self.notes = notes
        self.adviser = adviser
        self.alerts = alerts
        self.cfg = cfg
        self.pregame = pregame
        self.shadow = cfg.mode != "live"
        self.tz = _local_zone(now)
        self.outcomes: list[LeagueOutcome] = []
        self.failed: set[str] = set()  # leagues skipped for the rest of the pass
        self.gp: dict[str, GamesPlayed] = {}
        self.read: dict[str, dict[date, TeamPage]] = {}  # league -> date -> first page read
        self.held: list[_Held] = []

    # -- driver ----------------------------------------------------------------

    def run(self, leagues: Sequence[LeagueInfo], fdates: Sequence[date]) -> None:
        try:
            self._run(leagues, fdates)
        finally:
            self._note_held()

    def _run(self, leagues: Sequence[LeagueInfo], fdates: Sequence[date]) -> None:
        if not fdates:
            return
        first, presets = fdates[0], fdates[1:]
        todo: list[_Work] = []
        for league in leagues:
            work = self._guarded(
                league, first, lambda lg=league: self._prepare(lg, first, self.pregame)
            )
            if work is not None:
                todo.append(work)
        self._advise_or_fall_back(todo, first)
        for work in todo:
            self._guarded(work.target.league, first, lambda w=work: self._finish(w))
        for league in leagues:
            for fdate in presets:
                if league.league_id in self.failed:
                    break
                work = self._guarded(
                    league,
                    fdate,
                    lambda lg=league, d=fdate: self._prepare(lg, d, False),
                )
                if work is not None:
                    work.fallback_reason = "preset" if work.plan.choice else "no_choice"
                    self._guarded(league, fdate, lambda w=work: self._finish(w))

    def _fetch_failed(self, league: LeagueInfo, fdate: date, exc: FetchFailed) -> str:
        """Log and alert a failed Yahoo page; the league is skipped for the pass."""
        lid = league.league_id
        self.failed.add(lid)
        self._log(
            "fetch_failed",
            {"league": lid, "fdate": fdate.isoformat(), "error": str(exc)},
        )
        self._alert(f"fetch:{lid}", "Yahoo page failed", f"{league.name}: {exc}")
        return f"fetch failed: {exc}"

    def _not_drafted(self, league: LeagueInfo, fdate: date) -> None:
        """A league that hasn't drafted yet: skipped for the pass, with no outcome (no
        summary line) and one quiet alert a local day, for ``status``."""
        lid = league.league_id
        self.failed.add(lid)
        self._log(
            "league_pass",
            {"league": lid, "fdate": fdate.isoformat(), "skipped": NOT_DRAFTED},
        )
        if self.store.bump(f"{NOT_DRAFTED_KEY}:{lid}", self.now.date()) == 1:
            self._alert(
                f"{NOT_DRAFTED_KEY}:{lid}",
                "League not drafted yet",
                f"{league.name}: {NOT_DRAFTED}; no lineup to set until the draft.",
            )

    def _guarded(self, league: LeagueInfo, fdate: date, step: Callable[[], T]) -> T | None:
        """Run one league step; per-league failures become an outcome.

        Login, page budget and a busy browser stop the whole pass.
        """
        lid = league.league_id
        where = {"league": lid, "fdate": fdate.isoformat()}
        try:
            return step()
        except (NeedsLogin, PageBudgetExceeded, BrowserBusy):
            raise
        except _NotDrafted:
            self._not_drafted(league, fdate)
            return None
        except _Skip as skip:
            problem = skip.problem
        except FetchFailed as exc:
            problem = self._fetch_failed(league, fdate, exc)
        except ParseError as exc:
            self.failed.add(lid)
            problem = f"parse error: {exc}"
            self._log("parse_error", {**where, "error": str(exc)})
            self._alert(f"parse:{lid}", "Yahoo page changed", f"{league.name}: {exc}")
        except Exception as exc:  # noqa: BLE001 - one league must not end the pass
            self.failed.add(lid)
            problem = f"error: {exc!r}"
            self._log("league_error", {**where, "error": repr(exc)})
            self._alert(f"error:{lid}", "Lineup error", f"{league.name}: {exc!r}")
        self._record(
            LeagueOutcome(
                league_id=lid,
                fdate=fdate,
                moves=[],
                kept=_NOTHING_KEPT,
                used_claude=False,
                fallback_reason=None,
                wrote=False,
                shadow=self.shadow,
                problems=[problem],
            )
        )
        return None

    # -- pages and plans ---------------------------------------------------------

    def _fetch_team(self, url: str, *, undrafted_ok: bool = False) -> str:
        """The team page. A load without the roster table (Yahoo's anti-adblock
        page) is reloaded once, then fails. With ``undrafted_ok`` (a league's first read
        for a date, never the re-read after a save), a load showing Yahoo's pre-draft
        view raises ``_NotDrafted`` at once, with no reload."""
        for _ in range(2):
            html = self.session.fetch(url).html
            if not _roster_missing(html):
                return html
            if undrafted_ok and not_drafted(html):
                raise _NotDrafted
            self._log("broken_page", {"url": url})
        raise FetchFailed(self.account, "broken team page (loaded twice)")

    def _parse(self, t: _Target, html: str) -> TeamPage:
        league = t.league
        page = parse_team_page(html, league.league_id, league.team_id, t.fdate, self.tz)
        shown = _shown_date(page)
        if shown is not None and shown != t.fdate.isoformat():
            raise ParseError(f"team {league.league_id}", f"page is for {shown}, not {t.fdate}")
        return page

    def _read(self, t: _Target) -> TeamPage:
        return self._parse(t, self._fetch_team(t.url))

    def _illegal(self, league: LeagueInfo) -> _Skip:
        self._alert(
            f"illegal:{league.league_id}",
            "Roster is illegal",
            f"{league.name}: Yahoo shows an illegal roster and no IL swap fixes it; only an add/drop does.",
        )
        return _Skip("roster is illegal on Yahoo; nothing written")

    def _prepare(self, league: LeagueInfo, fdate: date, pregame: bool) -> _Work | None:
        lid = league.league_id
        url = urls.team(lid, league.team_id, fdate)
        html = self._fetch_team(url, undrafted_ok=True)
        if league.scoring == "roto" and lid not in self.gp:
            # Maximum Games box of the first date's page; unknown pace if missing.
            try:
                self.gp[lid] = parse_games_played(html)
            except ParseError:
                self.gp[lid] = {}
        added = agent_added(self.store, league, fdate, self.now)
        t = _Target(league, fdate, url, self.gp.get(lid, {}), pregame, added)
        page = self._parse(t, html)
        self.read.setdefault(lid, {})[fdate] = page
        if self.on_roster is not None:
            try:
                self.on_roster(league, page)
            except Exception as exc:  # noqa: BLE001 - upkeep never costs a lineup
                self._log("roster_hook_failed", {"league": lid, "error": repr(exc)})
        if not _editable(page):  # e.g. today in a "Daily - Tomorrow" league
            self._log(
                "league_pass",
                {
                    "league": lid,
                    "fdate": fdate.isoformat(),
                    "skipped": "no editable rows",
                },
            )
            return None
        if _illegal_blocks(page):
            raise self._illegal(league)
        # Shadow reads the real saved lineup (so a preview keeps the user's
        # choices) but never writes that key; see ``shadow:<league>`` below.
        saved = self.store.saved_lineup(lid, fdate)
        starters = user_starters(lineup_of(page), self.store.latest_fills(lid, fdate))
        plans = self._plans(t, page, saved, None, starters)
        plan, page = plans[-1]
        return _Work(t, page, saved, starters, plan, _offered(plans))

    def _plan(
        self,
        t: _Target,
        page: TeamPage,
        saved: Lineup | None,
        answer: AdviceAnswer | None,
        starters: frozenset[str],
    ) -> tuple[Plan, TeamPage]:
        """Plan ``page``; ``kept`` comes from ``kept_choices(saved, lineup_of(page),
        playable)`` inside the planner (``saved`` is the real saved lineup, in shadow mode too).
        ``starters`` is the user's lineup the planner keeps (``user_starters``).

        Returns the plan and the page it was planned on: ``page`` with each IL
        swap whose returning player the plan would sit on BN held
        (``TeamPage.held_il``), planned again without it, so validate, the form
        and the baseline see the plan's swaps. Not on a page Yahoo flags
        illegal, where nothing saves without the swaps (``_finish``).
        """
        return self._plans(t, page, saved, answer, starters)[-1]

    def _plans(
        self,
        t: _Target,
        page: TeamPage,
        saved: Lineup | None,
        answer: AdviceAnswer | None,
        starters: frozenset[str],
    ) -> list[tuple[Plan, TeamPage]]:
        """``_plan``'s plans in turn, with their pages: the first holds nothing, each
        next one holds the swaps the one before would sit, or, once none sits, the
        swap of a returning player Claude's answer ranks below another, when that
        plan is no worse (``_preferred``); the last is ``_plan``'s."""
        page = replace(page, held_il=frozenset())
        plan = self._plan_view(t, page, saved, answer, starters)
        plans = [(plan, page)]
        while not page.roster_illegal:
            sits = frozenset(s.il_id for s in find_swaps(page) if plan.lineup.get(s.il_id) == BENCH)
            if sits:
                page = replace(page, held_il=page.held_il | sits)
                plan = self._plan_view(t, page, saved, answer, starters)
            else:
                pick = self._preferred(t, page, plan, saved, answer, starters) if answer else None
                if pick is None:
                    break
                plan, page = pick
            plans.append((plan, page))
        return plans

    def _preferred(
        self,
        t: _Target,
        page: TeamPage,
        plan: Plan,
        saved: Lineup | None,
        answer: AdviceAnswer,
        starters: frozenset[str],
    ) -> tuple[Plan, TeamPage] | None:
        """``page`` with one swap held, planned, so that ``find_swaps`` pairs instead
        a returning player Claude's ``start_priority`` ranks above the one held; else
        None. With more players back from IL than out, ``find_swaps`` pairs them in
        page order, so this is how Claude's pick among the returning players
        ``_offered`` gets a swap. The swap Claude ranks lowest is tried first, then
        each next one, held with every IL row left unswapped that Claude ranks no
        higher, so ``find_swaps`` may pair only one it ranks above. A hold is taken
        only when its plan is no worse than ``plan``, the one on ``page``
        (``_no_worse``), so the plan after every hold is no worse than the one
        before the first."""
        rank = {pid: i for i, pid in enumerate(answer.start_priority)}  # no duplicates (_keep)
        last = len(answer.start_priority)  # unranked
        swaps = find_swaps(page)
        swapped = {s.il_id for s in swaps}
        left = [r.yahoo_id for r in page.rows if r.slot in IL_SLOTS and r.yahoo_id not in swapped]
        for s in sorted(swaps, key=lambda s: -rank.get(s.il_id, last)):
            ahead = rank.get(s.il_id, last)
            below = {pid for pid in left if rank.get(pid, last) >= ahead}
            held = replace(page, held_il=page.held_il | {s.il_id} | below)
            then = self._plan_view(t, held, saved, answer, starters)
            if _no_worse(held, then, page, plan, answer.bench):
                return then, held
        return None

    def _plan_view(
        self,
        t: _Target,
        page: TeamPage,
        saved: Lineup | None,
        answer: AdviceAnswer | None,
        starters: frozenset[str],
    ) -> Plan:
        """The planners see ``self._view(t, page)``: an out player Yahoo lets go to
        IL already sits in the slot of the player leaving it, who starts on BN. If
        that roster can't be planned (no room on BN), the real page is planned.
        """
        view = self._view(t, page)
        if view is not page:
            try:
                return self._plan_page(t, view, saved, answer, starters)
            except ValueError:
                self._log(
                    "il_swap_skipped",
                    {"league": t.league.league_id, "fdate": t.fdate.isoformat()},
                )
        return self._plan_page(t, page, saved, answer, starters)

    def _view(self, t: _Target, page: TeamPage) -> TeamPage:
        """``swapped_view(page)``, or ``page`` once a swap save was rejected for
        this league and date: the rest of the lineup must not wait on IL."""
        if self.store.count(f"{SWAP_REJECTED}:{t.league.league_id}", t.fdate):
            return page
        return swapped_view(page)

    def _plan_page(
        self,
        t: _Target,
        page: TeamPage,
        saved: Lineup | None,
        answer: AdviceAnswer | None,
        starters: frozenset[str],
    ) -> Plan:
        priority = list(answer.start_priority) if answer else None
        bench = list(answer.bench) if answer else []
        league = t.league
        try:
            if league.scoring == "h2h":
                return plan_h2h(
                    page,
                    self.now,
                    self.notes,
                    t.fdate,
                    saved,
                    priority=priority,
                    claude_bench=bench,
                    pregame=t.pregame,
                    starters=starters,
                )
            return plan_roto(
                page,
                league,
                t.gp,
                self.now,
                t.fdate,
                self.notes,
                saved,
                self.cfg.roto,
                priority=priority,
                claude_bench=bench,
                pregame=t.pregame,
                starters=starters,
                added=t.added,
            )
        except MissingRanks as exc:
            self._alert(
                f"ranks:{league.league_id}",
                "Yahoo ranks missing",
                f"{league.name}: no current ranks on the page; lineup left as it is.",
            )
            raise _Skip(f"ranks missing, lineup kept: {exc}") from None

    def _pace(self, t: _Target) -> dict | None:
        league = t.league
        if (
            league.scoring != "roto"
            or not t.gp
            or league.season_start is None
            or league.season_end is None
        ):
            return None
        fraction = season_fraction(t.fdate, league.season_start, league.season_end)
        ahead = slot_pace(t.gp, fraction, self.cfg.roto.pace_tolerance)
        return {
            "fraction": round(fraction, 4),
            "slots": {s: [p, n, ahead[s]] for s, (p, n) in t.gp.items()},
        }

    # -- Claude ------------------------------------------------------------------

    @staticmethod
    def _asked(w: _Work) -> Plan:
        """The plan Claude is asked about: the one before any IL hold when it has a
        choice point, which offers each returning player the rules would sit as a
        bench candidate (``_offered``); else the plan. Claude's answer is planned
        again from the page with nothing held (``_plan``), so it decides the holds:
        a returning player it starts makes his swap, one it sits or ranks below
        another returning player (``_preferred``) keeps it held."""
        return w.first if w.first.choice is not None else w.plan

    def _advise(self, todo: Sequence[_Work], fdate: date) -> None:
        """One batched call for the first date's uncached choice points."""
        asked: list[tuple[_Work, Plan]] = []
        for w in todo:
            plan = self._asked(w)
            if plan.choice is None:
                w.fallback_reason = "no_choice"
            else:
                asked.append((w, plan))
        asking = [w for w, _ in asked]
        if not asking:
            return
        packet = build_packet(
            [
                (
                    w.target.league,
                    # The packet shows no row's slot, so the planned page serves either plan.
                    self._view(w.target, w.page),
                    plan,
                    self.notes.active(fdate, w.target.league.league_id),
                    self._pace(w.target),
                )
                for w, plan in asked
            ],
            self.now,
            added={w.target.league.league_id: w.target.added for w in asking},
        )
        uncached: list[tuple[_Work, dict, str]] = []
        for w, part in zip(asking, packet["leagues"], strict=True):
            digest = packet_hash(part)
            lid = w.target.league.league_id
            cached = self.store.cached_answer(lid, fdate, digest)
            if cached is not None:
                w.answer = _answer_from_json(lid, cached)
            else:
                uncached.append((w, part, digest))

        if uncached and self.adviser is None:
            for w, _, _ in uncached:
                w.fallback_reason = "no_adviser"
        elif uncached:
            timeout = (
                self.cfg.claude.pregame_timeout_s if self.pregame else self.cfg.claude.day_timeout_s
            )
            ask = {**packet, "leagues": [part for _, part, _ in uncached]}
            answers = self.adviser.advise(ask, timeout, self.now.date())
            if answers is None:
                reason = self._last_fallback_reason()
                for w, _, _ in uncached:
                    w.fallback_reason = reason
                self._check_claude_failing()
            else:
                for w, _, digest in uncached:
                    lid = w.target.league.league_id
                    answer = answers.get(lid)
                    if answer is None:
                        w.fallback_reason = "no_answer"
                        continue
                    w.answer = answer
                    self.store.cache_answer(lid, fdate, digest, _answer_json(answer))

        for w in asking:
            if w.answer is None:
                continue
            try:
                rules = w.plan.lineup
                w.plan, w.page = self._plan(w.target, w.page, w.saved, w.answer, w.starters)
                w.rules = rules
                w.fallback_reason = None
            except Exception as exc:  # noqa: BLE001 - keep the rules plan
                self._log(
                    "league_error",
                    {
                        "league": w.target.league.league_id,
                        "fdate": fdate.isoformat(),
                        "error": repr(exc),
                    },
                )
                w.answer = None
                w.fallback_reason = "answer_failed"

    def _advise_or_fall_back(self, todo: Sequence[_Work], fdate: date) -> None:
        """``_advise``; any error in it is a Claude fallback: every league keeps
        its rules plan and the pass goes on."""
        rules = [(w, w.plan, self._asked(w).choice) for w in todo]
        try:
            self._advise(todo, fdate)
        except Exception as exc:  # noqa: BLE001 - Claude is optional
            self._log("claude_fallback", {"reason": "exit", "detail": repr(exc)[:500]})
            for w, plan, choice in rules:
                w.plan, w.answer = plan, None
                w.fallback_reason = "exit" if choice is not None else "no_choice"
            self._check_claude_failing()

    def _recent(self, kinds: Collection[str]) -> list[dict]:
        return self.store.events(self.now - _EVENT_WINDOW, kinds=kinds)

    def _last_fallback_reason(self) -> str:
        fallbacks = self._recent(["claude_fallback"])
        if fallbacks:
            return str(fallbacks[-1]["payload"].get("reason") or "claude_failed")
        return "claude_failed"

    def _check_claude_failing(self) -> None:
        last = self._recent(["claude_ok", "claude_fallback"])[-CLAUDE_FAILS:]
        if len(last) == CLAUDE_FAILS and all(e["kind"] == "claude_fallback" for e in last):
            self._alert("claude", "Claude keeps failing", CLAUDE_FAILING)

    # -- validate, write, verify -------------------------------------------------------

    def _warn(self, t: _Target, page: TeamPage, plan: Plan) -> list[str]:
        """Alert the plan's warnings; problems for starters left out with nobody
        to replace them, players the roto rank floor sat although a slot was
        open, and slot types well behind pace (also alerted) when it did."""
        league, lid = t.league, t.league.league_id
        names = {r.yahoo_id: r.name for r in page.rows}
        ranks = {r.yahoo_id: r.rank_current or r.rank_preseason for r in page.rows}
        sat: list[str] = []
        floor = ""
        behind: list[str] = []
        for warning in plan.warnings:
            if warning.startswith(f"{FLOOR_SAT}:"):
                _, pid, floor = warning.split(":")
                sat.append(f"{names.get(pid, pid)} ({ranks.get(pid) or 'no rank'})")
            elif warning.startswith(f"{PACE_BEHIND}:"):
                _, slot, played, expected, limit = warning.split(":")
                behind.append(
                    f"{slot} behind games-played pace: {played} of {limit} played, "
                    f"{expected} expected by now"
                )
            elif warning == FLOOR_RELAXED:
                self._alert(
                    f"pace:{lid}",
                    "Roto rank floor",
                    f"{league.name} on {t.fdate}: the bench can't hold everyone below "
                    "the rank floor, so the best-ranked of them start.",
                )
            elif warning.startswith(f"{KEPT_OVERRIDE}:"):
                pid = warning.split(":", 1)[1]
                self._alert(
                    f"{KEPT_OVERRIDE}:{lid}",
                    "Manual bench overridden",
                    f"{league.name}: started {names.get(pid, pid)}, whom you benched, "
                    f"on {t.fdate}: nobody else could fill the slot.",
                )
            else:
                self._alert(
                    f"pace:{lid}",
                    "Roto pace",
                    f"{league.name}: {warning.replace('_', ' ')} on {t.fdate}.",
                )
        problems = [
            f"no replacement for {r.name}"
            for r in page.rows
            if not r.locked and r.status in OUT_STATUSES and _is_active(plan.lineup.get(r.yahoo_id))
        ]
        if problems:
            self._alert(
                f"unfilled:{lid}",
                "Lineup slot unfilled",
                f"{league.name} on {t.fdate}: {'; '.join(problems)}.",
            )
        if behind:
            self._alert(
                f"pace:{lid}",
                "Roto pace",
                f"{league.name} on {t.fdate}: {'; '.join(behind)}, and the rank floor "
                "sat a player who could have played. Add a start note to play him.",
            )
        if sat:
            problems.append(
                f"sat below the top-{floor} floor although a slot was open: "
                f"{', '.join(sat)}. Add a start note to play one"
            )
        return [*problems, *behind]

    def _finish(self, work: _Work) -> None:
        t, plan, page = work.target, work.plan, work.page
        lid, fdate = t.league.league_id, t.fdate
        problems = validate(page, plan.lineup)
        moves, wrote, landed = diff(page, plan.lineup), False, []
        held, alone = held_swaps(page), False
        if page.roster_illegal:
            # Nothing saves on an illegal page without the swaps that fix it: one
            # that gains nothing is held only when it is the plan's only change.
            sitting = [
                s for s in find_swaps(page) if s not in held and plan.lineup.get(s.il_id) == BENCH
            ]
            alone = _held_alone([*held, *sitting], moves)
            held = (*held, *sitting) if alone else ()
        if moves and not problems and not alone:
            self._detail(work, moves)
        if alone:
            moves = []  # nothing to save
        elif problems:
            self._invalid(t, problems)
        elif self.shadow:
            self.store.save_lineup(f"shadow:{lid}", fdate, plan.lineup)
            if moves:
                self._log(
                    "shadow_moves",
                    {
                        "league": lid,
                        "fdate": fdate.isoformat(),
                        "moves": _moves_json(moves),
                    },
                )
        elif not moves:
            self._save(t, _baseline(plan.lineup, page, work.saved, plan.kept))
            self._remember(t, work.starters, plan.lineup)
        else:
            written = self._write(work)
            wrote, problems = written.wrote, written.problems
            page, plan = written.page, written.plan  # submitted last
            moves, landed = written.moves, written.landed
        warnings = self._warn(t, page, plan)
        hand = plan.kept.benched | plan.kept.started
        outcome = LeagueOutcome(
            league_id=lid,
            fdate=fdate,
            moves=moves,
            kept=plan.kept,
            used_claude=work.answer is not None,
            fallback_reason=work.fallback_reason,
            wrote=wrote,
            shadow=self.shadow,
            problems=[*warnings, *problems],
            tips=_tips(work.page),
            names={r.yahoo_id: r.name for r in page.rows if r.yahoo_id in hand},
            overridden=frozenset(
                w.split(":", 1)[1] for w in plan.warnings if w.startswith(f"{KEPT_OVERRIDE}:")
            ),
            landed=landed,
        )
        self._record(outcome)
        held_ids = {s.il_id for s in held}
        self.held += [
            _Held(outcome, r.yahoo_id, r.name, r.game is not None, work.page.roster_illegal)
            for r in work.page.rows
            if r.yahoo_id in held_ids
        ]

    def _detail(
        self,
        work: _Work,
        moves: Sequence[Move],
        kind: str = "plan_detail",
        read: TeamPage | None = None,
    ) -> None:
        """Log ``kind``: the plan about to be shadowed or written (``plan_detail``, or a
        re-planned retry's ``retry_detail``) or the part of a rejected save that landed
        and was enough (``landed_detail``), the roster before and after, and why each
        move happens. With ``read`` (the re-read), each row is as it shows him (slot
        after, status, lock), with his slot on ``work.page`` before. It only reads; an
        error in it, logging included, is logged (``<kind>_failed``) if it can be and
        never stops the save."""
        t, plan, page = work.target, work.plan, work.page
        try:
            pace = self._pace(t)
            ctx = Context(
                now=self.now,
                starters=work.starters,
                notes=self.notes.active(t.fdate, t.league.league_id),
                ahead=frozenset(s for s, v in pace["slots"].items() if v[2]) if pace else (),
                by_claude=_by_claude(plan.lineup, work.rules),
            )
            texts = {str(n.id): n.text for n in ctx.notes}
            payload = {
                "league": t.league.league_id,
                "league_name": t.league.name,
                "fdate": t.fdate.isoformat(),
                "shadow": self.shadow,
                "moves": _moves_json(moves),
                "rows": (
                    detail_rows(page, plan.lineup) if read is None else _reread_rows(page, read)
                ),
                "reasons": reasons(page, plan, moves, work.answer, ctx),
                "advice": work.answer.reason if work.answer is not None else None,
                "notes_applied": [texts.get(i, i) for i in plan.notes_applied],
                "kept": {
                    "benched": sorted(plan.kept.benched),
                    "started": sorted(plan.kept.started),
                },
            }
            self._log(kind, payload)
        except Exception as exc:  # noqa: BLE001 - the why never costs a lineup
            with contextlib.suppress(Exception):
                self._log(
                    f"{kind}_failed",
                    {
                        "league": t.league.league_id,
                        "fdate": t.fdate.isoformat(),
                        "error": repr(exc),
                    },
                )

    def _note_held(self) -> None:
        """A summary line for each swap held this pass. A player with no game gets
        his next one on the later pages this pass read; the first pass to write
        that for a league, date and player caches it, and later passes (a pre-game
        check reads one date) reuse it, so the night's summary keeps one line."""
        for h in self.held:
            lid, fdate = h.outcome.league_id, h.outcome.fdate
            if h.plays:
                why = "would sit on the bench"
            else:
                key = f"{IL_HELD}:{h.il_id}"
                when = self.store.cached_answer(lid, fdate, key)
                if when is None:
                    read = self.read[lid]
                    later = sorted(d for d in read if d > fdate)
                    found = next((d for d in later if _plays(read[d], h.il_id)), None)
                    when = f"until {found}" if found else f"through {max([fdate, *later])}"
                    self.store.cache_answer(lid, fdate, key, when)
                why = f"has no game {when}"
            flag = ILLEGAL_HELD if h.illegal else ""
            h.outcome.problems.append(f"{flag}IL swap held: {h.name} {why}")
            self._log(
                "il_swap_held",
                {"league": lid, "fdate": fdate.isoformat(), "player": h.il_id, "why": why},
            )

    def _invalid(self, t: _Target, problems: Sequence[str]) -> None:
        lid = t.league.league_id
        self._log(
            "lineup_invalid",
            {"league": lid, "fdate": t.fdate.isoformat(), "problems": list(problems)},
        )
        self._alert(f"invalid:{lid}", "Lineup not saved", f"{t.league.name}: {problems[0]}")

    def _save(self, t: _Target, lineup: Lineup) -> None:
        self.store.save_lineup(t.league.league_id, t.fdate, lineup)

    def _remember(self, t: _Target, starters: frozenset[str], lineup: Lineup) -> None:
        """Record the agent's own changes in ``lineup`` (on Yahoo now) against
        the user's ``starters``, for this date and the dates after it."""
        self.store.save_fills(t.league.league_id, t.fdate, fills_for(starters, lineup))

    def _response(self, t: _Target, html: str) -> TeamPage | None:
        """The page Yahoo returned after the POST, if it is a usable team page
        for the same date."""
        if _roster_missing(html):
            return None
        try:
            return self._parse(t, html)
        except ParseError:
            return None

    def _write(self, work: _Work) -> _Written:
        """Submit and verify on the response page. If that doesn't show the
        lineup, re-read the page: a save that landed is confirmed there;
        otherwise re-plan (moves that did land count as the agent's). When what
        landed is enough, log its detail (``landed_detail``, read only) and stop;
        else log the re-plan's (``retry_detail``, read only) and submit once more.
        Every submit counts against the write cap. The pass reports, from the last
        read, what Yahoo holds of the agent's moves across both saves; of a failed
        save, also the rest of the last one sent."""
        t = work.target
        league, lid, fdate = t.league, t.league.league_id, t.fdate
        counter = f"writes:{lid}"
        cap = self.cfg.limits.writes_per_league_day
        page, plan, saved = work.page, work.plan, work.saved
        sent = (page, plan)  # the page and plan submitted last
        asked: dict[str, set[str]] = {}  # every slot a save sent asked each moved row for
        held: Lineup | None = None  # the lineup on Yahoo, as the last response or re-read shows

        def done(wrote: bool, problems: list[str]) -> _Written:
            last, last_plan = sent
            moves = diff(last, last_plan.lineup)
            if held is None:  # nothing sent
                return _Written(wrote, problems, last, last_plan, moves, [])
            # a row Yahoo holds in a slot either save asked for it is the agent's move
            on_yahoo = [m for m in diff(work.page, held) if m.to_slot in asked.get(m.yahoo_id, ())]
            if wrote:
                return _Written(wrote, problems, last, last_plan, on_yahoo, [])
            rest = [m for m in moves if held.get(m.yahoo_id) != m.to_slot]
            return _Written(wrote, problems, last, last_plan, rest, on_yahoo)

        for attempt in (1, 2):
            used = self.store.count(counter, fdate)
            if used >= cap:
                self._alert(
                    f"write_cap:{lid}",
                    "Lineup write cap reached",
                    f"{league.name}: {used} writes for {fdate}; not writing again.",
                )
                return done(False, [f"write cap reached ({used}/{cap}) for {fdate}"])
            rejected = _rejected_key(lid, page, plan.lineup)
            if self.store.count(rejected, fdate) >= MAX_REJECTED:
                self._alert(
                    f"save_failed:{lid}",
                    "Lineup save failed",
                    f"{league.name}: Yahoo rejected this lineup for {fdate} twice; "
                    "not sending it again.",
                )
                return done(False, [f"same lineup rejected twice for {fdate}; not sent again"])
            self.store.bump(counter, fdate)
            sent = (page, plan)
            for m in diff(page, plan.lineup):
                asked.setdefault(m.yahoo_id, set()).add(m.to_slot)
            failure: FetchFailed | None = None
            try:
                result = self.session.submit_lineup(t.url, form_fields(page, plan.lineup))
                response = self._response(t, result.html)
            except FetchFailed as exc:  # the POST may still have gone out
                failure, response = exc, None
            verified = response is not None and _holds(page, plan.lineup, response)
            self._log(
                "lineup_write",
                {
                    "league": lid,
                    "fdate": fdate.isoformat(),
                    "attempt": attempt,
                    "verified": verified,
                    "error": str(failure) if failure else None,
                    "moves": _moves_json(diff(page, plan.lineup)),
                },
            )
            if verified:
                self._save(t, _baseline(plan.lineup, page, saved, plan.kept))
                self._remember(t, work.starters, plan.lineup)
                held = lineup_of(response)  # a row locked before it moved is not a move
                return done(True, [])
            fresh = self._read(t)
            held = lineup_of(fresh)
            if _holds(page, plan.lineup, fresh):  # it landed after all
                self._log(
                    "lineup_write_confirmed",
                    {"league": lid, "fdate": fdate.isoformat(), "attempt": attempt},
                )
                self._save(t, _baseline(plan.lineup, page, saved, plan.kept))
                self._remember(t, work.starters, plan.lineup)
                return done(True, [])
            self.store.bump(rejected, fdate)  # sent and not kept: a rejection
            if any(m.to_slot in IL_SLOTS for m in diff(page, plan.lineup)):
                self.store.bump(f"{SWAP_REJECTED}:{lid}", fdate)
            saved = _agent_made(saved, page, plan.lineup, fresh)
            if saved is not None:
                self._save(t, saved)
            self._remember(t, work.starters, lineup_of(fresh))
            if failure is not None:
                return done(False, [self._fetch_failed(league, fdate, failure)])
            if attempt == 2:
                break
            if _illegal_blocks(fresh):
                raise self._illegal(league)
            fresh_plan, fresh = self._plan(t, fresh, saved, work.answer, work.starters)
            problems = validate(fresh, fresh_plan.lineup)
            if problems:
                self._invalid(t, problems)
                return done(False, problems)
            retry = diff(fresh, fresh_plan.lineup)
            if not retry:  # what landed is enough
                self._save(t, _baseline(fresh_plan.lineup, fresh, saved, fresh_plan.kept))
                self._remember(t, work.starters, fresh_plan.lineup)
                # read only: the moves of the save Yahoo kept, explained by the plan sent on
                # that page, and the roster as the re-read shows it; rules=None, as for the
                # retry
                landed = replace(work, page=page, plan=plan, rules=None)
                kept = _landed(page, plan.lineup, fresh_plan.lineup)
                self._detail(landed, kept, "landed_detail", read=fresh)
                return done(True, [])  # the pass reports what Yahoo kept
            # rules=None: the re-plan has no rules plan of its own page to tell Claude's
            # choices by, so no retry move is credited to Claude
            redo = replace(work, page=fresh, plan=fresh_plan, rules=None)
            self._detail(redo, retry, "retry_detail")
            page, plan = fresh, fresh_plan
        self._alert(
            f"save_failed:{lid}",
            "Lineup save failed",
            f"{league.name}: Yahoo did not keep the lineup for {fdate} after 2 tries.",
        )
        return done(False, [f"save not confirmed for {fdate} after 2 tries"])

    # -- logging -----------------------------------------------------------------

    def _record(self, outcome: LeagueOutcome) -> None:
        self.outcomes.append(outcome)
        self._log(
            "league_pass",
            {
                "league": outcome.league_id,
                "fdate": outcome.fdate.isoformat(),
                "moves": _moves_json(outcome.moves),
                "landed": _moves_json(outcome.landed),
                "wrote": outcome.wrote,
                "shadow": outcome.shadow,
                "problems": outcome.problems,
                "used_claude": outcome.used_claude,
                "fallback_reason": outcome.fallback_reason,
            },
        )

    def _log(self, kind: str, payload: dict) -> None:
        self.store.log(kind, {"account": self.account, **payload}, self.now)

    def _alert(self, key: str, title: str, body: str) -> None:
        self.alerts.alert(key, title, body, self.now)


def run_pass(
    session: Session,
    account: Account,
    leagues: list[LeagueInfo],
    fdates: list[date],
    now: datetime,
    *,
    store: StateStore,
    notes: NotesStore,
    adviser: Adviser | None,
    alerts: AlertSink,
    cfg: Config,
    pregame: bool = False,
    only_leagues: set[str] | None = None,
    on_roster: Callable[[LeagueInfo, TeamPage], None] | None = None,
) -> list[LeagueOutcome]:
    """One pass over ``leagues`` for ``fdates`` (first = today, the rest pre-set,
    rules-only). In shadow mode nothing is submitted. ``on_roster`` sees each team page
    read (the droppable list's upkeep); its failure is logged and the pass goes on.

    ``NeedsLogin`` alerts ``login:<account>`` and returns what was done so far;
    ``PageBudgetExceeded`` and ``BrowserBusy`` stop the pass too.
    """
    chosen = [
        lg
        for lg in leagues
        if lg.league_id not in cfg.skip_leagues
        and (only_leagues is None or lg.league_id in only_leagues)
    ]
    work = _Pass(
        session,
        account,
        now,
        store=store,
        notes=notes,
        adviser=adviser,
        alerts=alerts,
        cfg=cfg,
        pregame=pregame,
        on_roster=on_roster,
    )
    result = "error"
    try:
        work.run(chosen, fdates)
        result = "ok"
    except NeedsLogin as exc:
        result = "needs_login"
        work._alert(
            f"login:{account}",
            "Yahoo login needed",
            f"The {account} account needs a login: run `lineups login {account}`. ({exc.reason})",
        )
    except PageBudgetExceeded:
        result = "page_budget"
        work._alert(
            f"budget:{account}",
            "Yahoo page budget spent",
            f"The {account} account used its daily page budget; lineups wait until tomorrow.",
        )
    except BrowserBusy:
        result = "browser_busy"
        store.log("browser_busy", {"account": account}, now)
    finally:
        store.log("pass", {"account": account, "result": result}, now)
    return work.outcomes
