"""``lineups adds-once``: one roto add/drop the owner chose, run with the owner present.

The supervised first save of #20 (ADR 0002), before adds go live. The daemon never runs
it. It reads the roto account's leagues, the team page for the day the add takes effect
and the league's available players fresh, checks the pair with ``validate_add`` (the add a
healthy ``FA`` on that list, the drop on the league's droppable list, on the roster, not
locked and not in IL, the caps), and only then registers the pair with the session and
saves it through ``submit_add_drop``, which reads the add page, posts once (one retry),
and re-reads the team page. Every page read on the way is kept, sanitized, in ``out_dir``
for the record: the response settles the open questions in docs/discovery.md.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from lineups_agent import runner
from lineups_agent.browser.session import AddDropResult, AddDropUnconfirmed, PageResult
from lineups_agent.config import Config
from lineups_agent.engine.adds import Candidate
from lineups_agent.engine.droppable import Droppable
from lineups_agent.engine.validate import validate_add
from lineups_agent.models import AddAnswer, LeagueInfo
from lineups_agent.sanitize import sanitize
from lineups_agent.scheduler import fantasy_date
from lineups_agent.state import StateStore
from lineups_agent.yahoo import urls
from lineups_agent.yahoo.parsers import parse_free_agents, parse_team_page

__all__ = ["AddsOnce", "adds_counter", "effective_date", "run_adds_once"]

log = logging.getLogger(__name__)
OWNER_REASON = "supervised save the owner chose (lineups adds-once)"


class Session(Protocol):
    def fetch(self, url: str) -> PageResult: ...
    def set_own_teams(self, teams: frozenset[tuple[str, str]]) -> None: ...
    def expect_add_drop(self, league: str, add_id: str, drop_id: str | None) -> None: ...
    def submit_add_drop(
        self,
        league: str,
        team: str,
        verify_date: date | None,
        *,
        alert: Callable[[str, str, str], None],
    ) -> AddDropResult: ...


@dataclass(frozen=True)
class AddsOnce:
    """What ``run_adds_once`` did: ``problems`` (nothing sent) or the save's result.
    ``keep_problem`` says why the pages were not kept (``saved_pages`` is then empty):
    a failing keep never hides the outcome."""

    problems: list[str]
    result: AddDropResult | None = None
    saved_pages: tuple[Path, ...] = ()
    keep_problem: str | None = None

    @property
    def saved(self) -> bool:
        return self.result is not None and self.result.saved


def adds_counter(league_id: str) -> str:
    """The StateStore counter of adds made in one league, per fantasy date."""
    return f"adds:{league_id}"


def effective_date(league: LeagueInfo, fdate: date) -> date | None:
    """The fantasy date an add made on ``fdate`` shows on the roster: that day in a
    league whose roster changes take effect today, the next in one where they take
    effect tomorrow. None for a weekly league (not supported)."""
    if league.deadline == "today":
        return fdate
    if league.deadline == "tomorrow":
        return fdate + timedelta(days=1)
    return None


def run_adds_once(
    session: Session,
    league_id: str,
    add_id: str,
    drop_id: str | None,
    *,
    cfg: Config,
    store: StateStore,
    droppable: list[Droppable],
    now: datetime,
    alert: Callable[[str, str, str], None],
    out_dir: Path,
) -> AddsOnce:
    """Validate the owner's pair against pages read now, then save it once (one retry).

    ``droppable`` is the droppable list in force today. Nothing reaches the add page or
    Yahoo's form unless ``validate_add`` finds no problem. A save Yahoo kept bumps the
    league's ``adds:<league>`` counter, so the caps count it; so does one sent but not
    confirmed (``AddDropUnconfirmed``, recorded and raised again), since it may have
    been kept."""
    fdate = fantasy_date(now, cfg.fantasy_day_tz)
    leagues = runner.load_leagues(
        session, "roto", store, now.date(), now=now, skip=cfg.skip_leagues
    )
    league = next((lg for lg in leagues if lg.league_id == league_id), None)
    if league is None:
        return AddsOnce([f"league {league_id} is not one of the roto account's leagues"])
    on = effective_date(league, fdate)
    if on is None:
        return AddsOnce([f"league {league_id} changes rosters weekly: not supported"])
    tz = ZoneInfo(cfg.local_tz)
    team = session.fetch(urls.team(league_id, league.team_id, on))
    available = session.fetch(urls.free_agents(league_id))
    read = (("team", team), ("free_agents", available))  # what the pair is checked on
    page = parse_team_page(team.html, league_id, league.team_id, on, tz)
    free_agents = parse_free_agents(available.html, fdate)
    listed = next((a for a in free_agents if a.yahoo_id == add_id), None)
    answer = AddAnswer(league_id, add_id, drop_id, 1, "high", OWNER_REASON)
    problems = validate_add(
        answer,
        league,
        page,
        candidates=(Candidate(listed, (), None),) if listed is not None else (),
        free_agents=free_agents,
        droppable=droppable,
        adds_today=store.count(adds_counter(league_id), fdate),
        adds_tonight=sum(store.count(adds_counter(lg.league_id), fdate) for lg in leagues),
        # --live-ok is the owner's word for this one save, whatever [adds] mode says.
        caps=replace(cfg.adds, mode="live"),
        packet=None,  # the owner's own pair: no Claude answer, so no source to check
    )
    if listed is None:
        problems.append(f"choose a free agent shown on {urls.free_agents(league_id)}")
    if problems:
        return AddsOnce(problems, None, *_keep_or_say(read, out_dir))
    session.expect_add_drop(league_id, add_id, drop_id)

    def record(saved: bool | None, posts: int, problem: str | None) -> None:
        # Kept, perhaps kept, or read back as not kept (a slow roster may hide a kept
        # save): every add/drop that reached Yahoo counts against the caps.
        if posts:
            store.bump(adds_counter(league_id), fdate)
        store.log(
            "add_drop",
            {
                "account": "roto",
                "league": league_id,
                "add": add_id,
                "drop": drop_id,
                "fdate": fdate.isoformat(),
                "supervised": True,
                "saved": saved,
                "posts": posts,
                "problem": problem,
            },
            now,
        )

    try:
        result = session.submit_add_drop(league_id, league.team_id, on, alert=alert)
    except AddDropUnconfirmed as exc:
        # The case the record matters most: neither step may stop the other, and the
        # owner must still hear "unconfirmed".
        try:
            _keep(read + exc.pages, out_dir)
        except Exception:  # noqa: BLE001
            log.exception("could not keep the pages of an unconfirmed add/drop")
        try:
            record(None, exc.posts, str(exc))
        except Exception:  # noqa: BLE001
            log.exception("could not record an unconfirmed add/drop")
        raise
    record(result.saved, result.posts, result.problem)
    return AddsOnce([], result, *_keep_or_say(read + result.pages, out_dir))


def _keep_or_say(
    pages: tuple[tuple[str, PageResult], ...], out_dir: Path
) -> tuple[tuple[Path, ...], str | None]:
    """``_keep``, or no pages and why: the outcome and the POST count must still print."""
    try:
        return _keep(pages, out_dir), None
    except Exception as exc:  # noqa: BLE001 - e.g. --out naming a file, a full disk
        log.exception("could not keep the adds-once pages in %s", out_dir)
        return (), str(exc)


def _keep(pages: tuple[tuple[str, PageResult], ...], out_dir: Path) -> tuple[Path, ...]:
    """Every page read, sanitized (crumbs, emails, cookies), in order."""
    out_dir.mkdir(parents=True, exist_ok=True)
    kept = []
    for i, (label, page) in enumerate(pages, start=1):
        path = out_dir / f"{i:02d}_{label}.html"
        path.write_text(sanitize(page.html), encoding="utf-8")
        kept.append(path)
    return tuple(kept)
