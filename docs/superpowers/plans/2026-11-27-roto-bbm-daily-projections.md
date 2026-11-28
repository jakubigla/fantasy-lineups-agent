# Roto BBM Daily Projections Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In roto leagues, order non-top-100 players by Basketball Monster's projection for the fantasy date instead of Yahoo season rank.

**Architecture:** A new `bbm.py` reads BBM day projections through the h2h-advisor plugin's MCP server (`get_projections`), turning them into a per-player value lookup. The runner fetches them once per fantasy date per pass (refreshing at pre-game checks) and hands `projected: {yahoo_id: value}` to `plan_roto`, which orders non-top players by it through an `order_key` on the shared planner. Failure falls back to today's Yahoo-rank order with a quiet `bbm:<account>` alert.

**Tech Stack:** Python 3.12, `mcp` client (stdio), pytest.

**Spec:** docs/superpowers/specs/2026-11-27-roto-bbm-daily-projections-design.md

## Global Constraints

- Top-100 players (Yahoo rank, as today) always start; BBM never orders them below a non-top player.
- Non-top order: BBM value high→low; no projection (missing, or `games == 0`) after all projected; ties and the unprojected by the existing `_fallback_key` (current rank, preseason rank, name, id).
- Pace rule unchanged; BBM changes only who fills allowed slots (and which restricted player is lifted first when pace must relax).
- BBM unavailable (plugin missing, error, timeout, no data) → plan exactly as today; alert key `bbm:<account>` (quiet: not in `NOTIFY_KEYS`).
- H2H planning unchanged. Lineup moves only — no adds/drops (hard limit).
- BBM call timeout 120 s; pre-game passes call with `refresh=True`, day passes with `refresh=False`.

## Review Focus

- A BBM name that differs from Yahoo's (accents, "Jr.", initials) → falls back to name-only match when the team differs or is unique; otherwise unprojected (never crashes).
- BBM down for one date only → that date falls back; other dates still use BBM; alert once per pass.
- Pace relaxation with BBM: the best-*projected* restricted player is lifted first.
- `_bench_held` / late-swap order also follow the key, so a late scratch is replaced by the best-projected bench player.
- Claude `roto_margin` packet carries `bbm_value` for candidates (changes the packet hash — expected).

---

### Task 1: BBM projections reader (`src/lineups_agent/bbm.py`)

**Files:** Create `src/lineups_agent/bbm.py`, `tests/test_bbm.py`, `tests/fixtures/bbm/day_2026-11-27.json` (trimmed real `get_projections` payload).

**Interfaces — Produces:**
- `class BbmUnavailable(Exception)`
- `@dataclass(frozen=True) class DayProjections: def value_for(self, row: RosterRow) -> float | None`; `def parse_day(payload: dict) -> DayProjections` (raises `BbmUnavailable` when `data` is missing/None, carrying notices).
- `class ProjectionSource(Protocol): def day(self, d: date, refresh: bool) -> DayProjections`
- `class BbmProjections` (`__init__(self, uv: str, h2h_advisor_dir: str, timeout_s: float = 120, fetch=None)`): `day()` calls h2h-advisor `get_projections(scope="day", date=iso, refresh=...)` over stdio MCP (`uv run --directory <dir> h2h-advisor serve`); any exception/timeout/tool error → `BbmUnavailable`.
- `def make_source(cfg: ClaudeConfig) -> BbmProjections | None` (None when `h2h_advisor_dir` is None).

- [ ] Tests: match by normalized name + team; `games == 0` → None; same name on two teams → team decides; team mismatch with a unique name → name match; unknown → None; `parse_day({"data": None, "notices": ["bbm needs login"]})` raises with the notice; `BbmProjections(fetch=raising)` and a timeout raise `BbmUnavailable`.
- [ ] Implement; run `uv run pytest tests/test_bbm.py -q`; commit.

### Task 2: Planner ordering (`engine/h2h.py`, `engine/roto.py`)

- `_plan(..., order_key: Callable[[RosterRow], tuple] = _fallback_key)`; `_priority(..., key=_fallback_key)` and `_bench_held(..., key=_fallback_key)` use it.
- `plan_roto(..., projected: Mapping[str, float] | None = None)`; with `projected`, key = top players `(0, 0, 0.0, *_fallback_key(r))`, projected non-top `(1, 0, -value, *_fallback_key(r))`, unprojected non-top `(1, 1, 0.0, *_fallback_key(r))`; the pace-restriction loop sorts by the same key.
- [ ] Tests in `tests/test_roto.py`: `test_bbm_orders_non_top_players` (hot rank-300 player with value 0.6 beats rank-150 with -0.5 for the one open slot; without `projected` the rank-150 starts); `test_bbm_never_benches_top_player`; `test_unprojected_after_projected`; `test_pace_relax_lifts_best_projected_first`.
- [ ] Run `uv run pytest tests/test_roto.py tests/test_h2h.py -q`; commit.

### Task 3: Runner, packet, wiring

- `run_pass(..., projections: ProjectionSource | None = None)`; `_Pass` caches `DayProjections | None` per fdate; roto `_plan` passes `projected={row id: value}`; failure logs `bbm_unavailable` and alerts `bbm:<account>` ("Basketball Monster unavailable", body with reason) once per pass.
- `PacketItem` gains a 6th element `projected | None`; `_candidate` adds `"bbm_value"` when known.
- Daemon `main()` and CLI `run-once` pass `bbm.make_source(cfg.claude)`; `Daemon(..., projections=None)` forwards it to `run_pass`.
- [ ] Tests: runner — roto league gets projected order; h2h league never calls the source; pre-game calls with `refresh=True`; source raising → rank order + one `bbm:roto` alert with `notified` False; packet — `bbm_value` present for roto candidates.
- [ ] Run `uv run pytest tests/test_runner.py tests/test_adviser.py tests/test_scheduler.py tests/test_cli.py tests/test_notify.py -q` and `uv run ruff check src`; commit.
- [ ] Live check: `uv run lineups run-once --account roto` (shadow; no `--live-ok`) shows BBM-driven moves; then restart the service (`uv run lineups install`) before the 20:00 pass.
