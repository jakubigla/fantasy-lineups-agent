"""Basketball Monster daily projections, read through the h2h-advisor plugin.

The plugin's MCP server already logs into BBM and parses
``dailyprojections.aspx``; this module calls its ``get_projections`` tool
(``scope="day"``) and turns the rows into a per-player value lookup used to
order non-top players in roto leagues. Read-only: nothing here touches Yahoo.
"""

import asyncio
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from lineups_agent.config import ClaudeConfig
from lineups_agent.models import RosterRow
from lineups_agent.names import normalize_name

__all__ = [
    "BbmProjections",
    "BbmTimeout",
    "BbmUnavailable",
    "DayProjections",
    "ProjectionSource",
    "make_source",
    "parse_day",
]

TOOL = "get_projections"
TIMEOUT_S = 120.0  # day passes
PREGAME_TIMEOUT_S = 30.0  # each call at a pre-game check: the swap must land before tip
JOIN_GRACE_S = 10.0  # extra wait for the MCP server to shut down after a timeout
MAX_STALE = timedelta(hours=6)  # older cached projections are not used at all
_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


class BbmUnavailable(Exception):
    """BBM projections could not be read; plan by Yahoo rank instead."""


class BbmTimeout(BbmUnavailable):
    """The h2h-advisor call took too long: don't try again this pass."""


def _base(norm: str) -> str:
    """A normalized name without a generational suffix ("jr", "iii", ...)."""
    words = norm.split()
    while len(words) > 1 and words[-1] in _SUFFIXES:
        words.pop()
    return " ".join(words)


def _initial_key(norm: str) -> str | None:
    """"n alexander walker" for both "Nickeil Alexander-Walker" and "N. Alexander-Walker"."""
    words = _base(norm).split()
    if len(words) < 2:
        return None
    return " ".join([words[0][0], *words[1:]])


@dataclass(frozen=True)
class DayProjections:
    """Projected BBM value per player for one date (players with a game only)."""

    # (normalized name, team) -> value, plus looser keys for names Yahoo shortens.
    exact: Mapping[tuple[str, str], float] = field(default_factory=dict)
    by_name: Mapping[str, list[float]] = field(default_factory=dict)
    base: Mapping[tuple[str, str], float] = field(default_factory=dict)
    initial: Mapping[tuple[str, str], list[float]] = field(default_factory=dict)

    def value_for(self, row: RosterRow) -> float | None:
        norm = normalize_name(row.name)
        team = row.nba_team.upper()
        if (norm, team) in self.exact:
            return self.exact[(norm, team)]
        same_name = self.by_name.get(norm, [])
        if len(same_name) == 1:  # traded: Yahoo and BBM disagree on the team
            return same_name[0]
        if (_base(norm), team) in self.base:
            return self.base[(_base(norm), team)]
        key = _initial_key(norm)
        found = self.initial.get((key, team), []) if key else []
        return found[0] if len(found) == 1 else None


def parse_day(payload: Mapping[str, Any]) -> DayProjections:
    """``get_projections(scope="day")`` envelope -> ``DayProjections``."""
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping) or not isinstance(data.get("rows"), list):
        notices = payload.get("notices") if isinstance(payload, Mapping) else None
        raise BbmUnavailable("no projections" + (f": {'; '.join(notices)}" if notices else ""))
    exact: dict[tuple[str, str], float] = {}
    by_name: dict[str, list[float]] = {}
    base: dict[tuple[str, str], float] = {}
    initial: dict[tuple[str, str], list[float]] = {}
    for row in data["rows"]:
        try:
            proj = row["projection"]
            if not row.get("games"):
                continue  # no game that day: nothing to project
            value = float(proj["value"])
            norm = normalize_name(proj["name"])
            team = str(proj["nba_team"]).upper()
        except (KeyError, TypeError, ValueError):
            continue
        exact[(norm, team)] = value
        by_name.setdefault(norm, []).append(value)
        base[(_base(norm), team)] = value
        key = _initial_key(norm)
        if key:
            initial.setdefault((key, team), []).append(value)
    return DayProjections(exact, by_name, base, initial)


class ProjectionSource(Protocol):
    def day(self, d: date, max_age: timedelta | None = None) -> DayProjections: ...


Fetch = Callable[[date, bool], Mapping[str, Any]]


class BbmProjections:
    """Calls the h2h-advisor MCP server (one short-lived process per call)."""

    def __init__(
        self,
        uv: str,
        h2h_advisor_dir: str,
        timeout_s: float = TIMEOUT_S,
        fetch: Fetch | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._uv = uv
        self._dir = h2h_advisor_dir
        self._timeout_s = timeout_s
        self._custom = fetch
        self._clock = clock

    def day(self, d: date, max_age: timedelta | None = None) -> DayProjections:
        """Projections for ``d`` from h2h-advisor's cache (it refreshes after 3 h).

        With ``max_age`` (pre-game checks), data fetched longer ago than that is
        reloaded from BBM so late news counts, each call with a short timeout; if
        the reload fails, the cached data is used. Each reload costs one of
        h2h-advisor's BBM page loads.

        Unavailable (raises ``BbmUnavailable``): no data, a "needs login" notice,
        or data older than ``MAX_STALE`` (h2h-advisor serves its cache when BBM is
        logged out, busy or capped).
        """
        timeout = PREGAME_TIMEOUT_S if max_age is not None else self._timeout_s
        payload = self._get(d, False, timeout)
        if max_age is not None and self._age(payload) > max_age:
            try:
                return self._checked(self._get(d, True, timeout))
            except BbmUnavailable:
                pass  # keep what h2h-advisor had cached
        return self._checked(payload)

    def _checked(self, payload: Mapping[str, Any]) -> DayProjections:
        notices = [str(n) for n in payload.get("notices") or ()]
        login = [n for n in notices if "needs login" in n.lower()]
        if login:
            raise BbmUnavailable("; ".join(login)[:300])
        age = self._age(payload)
        if age > MAX_STALE:
            old = "unknown age" if age == timedelta.max else f"{age // timedelta(hours=1)} h old"
            raise BbmUnavailable(f"projections are {old}; {'; '.join(notices)}"[:300])
        return parse_day(payload)

    def _get(self, d: date, refresh: bool, timeout_s: float) -> Mapping[str, Any]:
        try:
            if self._custom is not None:
                return self._custom(d, refresh)
            return self._mcp_fetch(d, refresh, timeout_s)
        except BbmUnavailable:
            raise
        except Exception as exc:  # any failure means "plan by rank"
            raise BbmUnavailable(f"{type(exc).__name__}: {exc}"[:300]) from exc

    def _age(self, payload: Mapping[str, Any]) -> timedelta:
        """Age of the oldest BBM source in the envelope; unknown counts as old."""
        try:
            fetched = [datetime.fromisoformat(a["fetched_at"]) for a in payload["ages"]]
            return self._clock() - min(fetched)
        except (KeyError, TypeError, ValueError):
            return timedelta.max

    # -- MCP -------------------------------------------------------------------

    def _mcp_fetch(self, d: date, refresh: bool, timeout_s: float) -> Mapping[str, Any]:
        """Run the MCP call on its own thread and event loop.

        The caller's thread may already run one (Playwright's sync API does), where
        ``asyncio.run`` refuses to start. A daemon thread with a hard deadline means
        a stuck server can never hold up a pass.
        """
        args = {"scope": "day", "date": d.isoformat(), "refresh": refresh}
        box: dict[str, Any] = {}

        def work() -> None:
            try:
                box["result"] = asyncio.run(asyncio.wait_for(self._call(args), timeout_s))
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                box["error"] = exc

        thread = threading.Thread(target=work, name="bbm-projections", daemon=True)
        thread.start()
        thread.join(timeout_s + JOIN_GRACE_S)
        error = box.get("error")
        if thread.is_alive() or isinstance(error, TimeoutError):
            raise BbmTimeout(f"timed out after {timeout_s:.0f}s")
        if error is not None:
            # Anything, BaseExceptions from anyio/mcp included, means "plan by rank".
            raise BbmUnavailable(f"{type(error).__name__}: {error}"[:300]) from error
        return box["result"]

    async def _call(self, args: dict) -> Mapping[str, Any]:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=self._uv,
            args=["run", "--directory", self._dir, "h2h-advisor", "serve"],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool(TOOL, args)
        # Attribute names differ across mcp versions (camelCase / snake_case).
        is_error = getattr(result, "is_error", None) or getattr(result, "isError", False)
        structured = getattr(result, "structured_content", None)
        if structured is None:
            structured = getattr(result, "structuredContent", None)
        if is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content)
            raise BbmUnavailable(f"{TOOL} failed: {text}"[:300])
        if isinstance(structured, Mapping):
            content = structured
            # FastMCP wraps non-object returns as {"result": ...}.
            if set(content) == {"result"} and isinstance(content["result"], Mapping):
                return content["result"]
            return content
        text = "".join(getattr(c, "text", "") for c in result.content)
        return json.loads(text)


def make_source(cfg: ClaudeConfig) -> BbmProjections | None:
    """The BBM source, or None when the h2h-advisor plugin is not installed."""
    if not cfg.h2h_advisor_dir:
        return None
    return BbmProjections(cfg.uv, cfg.h2h_advisor_dir)
