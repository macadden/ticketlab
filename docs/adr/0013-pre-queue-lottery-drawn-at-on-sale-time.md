# 0013 · Pre-queue lottery drawn at on-sale time

- Status: accepted
- Date: 2026-12-19

## Context

The waiting room (CU-17, S-21 in `12-bot-defense.md`) must stop scripts from winning the on-sale race
(OAT-005). The previous design gave each early joiner a random score at join time and kept the whole
queue in a Redis sorted set. That has three problems. Positions existed before the sale, so a caller
who could leave and rejoin could re-roll until the position was good. The order was visible early.
And the order lived only in Redis, which runs without persistence (`--save '' --appendonly no`):
a restart after the sale opened would lose everyone's place, which breaks CLAUDE.md rule 4 (Redis
state must be reconcilable from PostgreSQL).

## Decision

Nobody has a position before the draw. Joins before `on_sale_at` are recorded in the PostgreSQL table
`queue_entries`, which is the source of truth. At `on_sale_at` the Beat task `draw_due_queues` shuffles
those entries with `secrets.SystemRandom` and writes positions 0..n-1 and `events.queue_drawn_at` in
one transaction. Joins from `on_sale_at` on rank behind every drawn entry, in arrival order. Redis
holds a sorted-set cache whose scores are derived from `queue_entries` and written only with
`ZADD GT`, so it can be rebuilt at any time (F8 in `04-flows.md`, S-30 in `11-security.md`).

The pre-queue is frozen by time, decided by the database clock: an entry belongs to the draw when
`joined_at < on_sale_at`. Joins take the event's waiting-room advisory lock in shared mode and read
`clock_timestamp()` after holding it; the draw takes it in exclusive mode, runs at READ COMMITTED and
reads `queue_entries` in a statement after the lock. The event row is locked with
`FOR NO KEY UPDATE` after the advisory lock, so the draw does not deadlock with the foreign-key check
of a join (`05-async.md`).

## Alternatives considered

- Random score at join time (the previous design) — a caller who can rejoin re-rolls their place, and
  positions are visible before the sale.
- Pure FIFO by arrival time — rewards speed, which is exactly what scripts have.
- Freeze the pre-queue with a Redis "drawn" flag checked by the join script — a join can slip in
  between the draw's read and its write; fixing that after the fact needs extra steps in the script.
- Redis-only queue (no `queue_entries`) — a Redis restart after the draw loses every place, and a
  fallback that re-adds people as they come back brings back the speed race.
- Redis AOF persistence — a smaller change, but it hides the source of truth in infrastructure,
  still keeps fairness-critical state outside PostgreSQL, and is harder to test.
- Late joiners ordered by a Redis `INCR` counter or a PostgreSQL sequence — the counter cannot be
  rebuilt from PostgreSQL, and a sequence is a second source of order; ranking by `joined_at` needs
  neither.

## Consequences

- One new table and one Beat task; the draw is a short transaction per event, and the cache is
  loaded right after it.
- A Redis restart costs one rebuild from `queue_entries` (`queue.cache_rebuilt`), and nobody's place
  changes.
- Every join takes a shared advisory lock per event; the draw holds the exclusive lock for a short
  time, during which joins wait.
- The draw depends on READ COMMITTED; raising the isolation level of these transactions would
  reintroduce the race. The "Fair draw" scenario test pins it.
- The draw is not publicly verifiable; commit-reveal of the seed is listed as a later improvement in
  `09-roadmap.md`.
- Requires Redis 6.2 or later for `ZADD GT` (pinned image `redis:7.4.12-bookworm`).
- Admission-token state lives in PostgreSQL too (`queue_entries.admission_jti`,
  `reservations.admission_jti` with a unique index), so a Redis restart can neither re-issue nor
  replay a token, and a reservation that fails for an unrelated reason does not burn the token.
