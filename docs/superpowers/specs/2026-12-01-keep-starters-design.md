# Keep the user's starters

## Why

On 2026-11-30 the roto rank floor benched Keegan Murray (healthy, with a game) in four leagues
and left the slots open. The H2H planner does the same in a quieter way: every pass rebuilds the
whole lineup by Yahoo rank, so a starter with a game loses his slot to a better-ranked bench
player. Yahoo rank knows nothing about a team's build, so those swaps can work against it.

The product was meant to fix two things only (README, "Why"): slots left empty or held by a
player who can't play, and late scratches. It isn't the agent's job to second-guess a starter who
plays.

## Rule

A starter who can play keeps an active slot, in H2H and roto. The agent may move him to another
active slot to cover someone else, never to BN. The only changes left:

1. A starter who can't play (no game, out, or benched by a user note) goes to BN, and the best
   bench player who can play takes the place.
2. An empty active slot is filled.
3. One-for-one IL swaps, unchanged.

Roto's top-100 rule, form order, rank floor and games-played pace now only decide **who fills an
open slot**. They never bench a starter. Claude orders candidates for open slots only; a Claude
bench suggestion for a starter is honoured only with a bench or guidance note naming him (the
H2H rule, now for both). User notes and kept manual changes work as before.

## The user's starters

"Starter" means the user's lineup, not the agent's own fills. Two cases make them differ:

- A fill on the same date: the agent benched R (out) and started F. If R becomes available
  again, R is the starter, not F.
- Yahoo copies a lineup forward to later dates it hasn't been set for, so F can show up active,
  and R benched, on the next date.

So the agent remembers its own changes per league and date (`fills` table: `started` ids it moved
into an active slot, `benched` ids of user starters it moved to BN). For a page on date E it takes
the latest record on or before E:

    starters = (active on the page − record.started) ∪ (record.benched on BN on the page)

and protects those who can play. After each save (or a pass with nothing to change) it records
the new lineup against those starters. A user's own change still wins through `kept_choices`. A
record never reaches a date before its own.

## Roto details

- Protected starters skip the rank floor entirely.
- Pace: a protected starter may keep his slot or take any slot type that isn't ahead of pace. Only
  if that would bench one of them is the pace lifted for protected starters.
- Below-floor fills the agent made itself still go back to BN (unchanged).

## Not changed

Guard, validate, IL swaps, the pre-game late-swap check (it already kept healthy starters), notes.

## Testing

`tests/test_h2h.py`, `tests/test_roto.py`, `tests/test_manual.py`, `tests/test_state.py`,
`tests/test_runner.py`, `tests/test_adviser.py`.
