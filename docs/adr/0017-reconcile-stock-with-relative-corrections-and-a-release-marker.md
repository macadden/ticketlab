# 0017 · reconcile_stock corrects by difference, guarded by a release marker

- Status: accepted
- Date: 2026-12-29

## Context

The Redis counter `stock:{ticket_type_id}` (R) is a filter in front of PostgreSQL, where the units
available are `capacity - sold - held` (T). R drifts when a process dies between the two, when a Redis
answer is lost, or when a COMMIT has an unknown outcome. `reconcile_stock` repairs it every 5 minutes.

The first design read T and wrote it with `SET`. While people buy, that undoes work in flight: a release
that ends between the read and the write is erased, and its units stay hidden until the next run.

The two errors are not equal. Too many units in Redis only let a request through that PostgreSQL then
refuses. Too few refuse a sale that was possible, and nobody sees an error.

A reservation takes from R **before** its commit lowers T, and a release gives back to R **after** its
commit raises T. So work in flight makes R lower than T, never higher.

## Decision

`release_stock` writes a new random **marker**, `stock_marker:{ticket_type_id}`, in the same script that
gives the units back, even when the stock key is missing. `reconcile_stock` then does, for each ticket type
of a published event that has not started:

- (a) read the marker, creating it if it is missing, in one atomic command (`SET NX GET`);
- (b) read T in a short transaction, with no row lock, and end it;
- (c) run one script with T and the marker.

| In the script | It does |
| --- | --- |
| The counter is missing | Nothing: the next reservation loads it |
| R >= T and the marker is missing or different | Nothing: it neither subtracts nor deletes the stored reading |
| R >= T and the same marker | Subtracts R - T at once and deletes the stored reading |
| R < T | Ignores the marker. First reading: stores the gap with the Redis time in `drift:{ticket_type_id}`. A reading younger than 60 s: nothing. Older: adds the smaller of the two gaps and stores the rest as a new reading, or deletes it if nothing is left |

- Every correction is relative (`INCRBY`, `DECRBY`), so later reservations and releases are not overwritten.
- **(a) before (b), always.** In the opposite order, a release that ends in between leaves an old T with a
  new marker, and its units are hidden.
- The marker is not checked when R < T: under load it always changes, so a real shortage would never
  be repaired.
- The marker is 128 random bits made in Python (`secrets.token_hex(16)`) and passed as an argument, in
  the release and in step (a). Never `math.random()` in Lua: on Redis 7.4.12 it gives the same sequence
  again after a restart, so a marker could repeat. It has no TTL: an expired one would only make a run
  do nothing, but there is no moment when it stops being needed.
- One run at a time: `lock:reconcile`, 60 s, with a random token that only its owner deletes. The safety of
  the corrections does not depend on it.

### Why a subtraction never hides units

Let F be what the living processes will still add to R - T: reservations taken and not committed, and
releases committed and not given back. The real excess is D = R + F - T. The script subtracts
E = R(c) - T(b), where (b) and (c) are the moments of those steps. Between them T only changes by
reservations that commit, which lower it, and releases that commit, which raise it. If the marker did
not change, none of those releases has reached R yet, so all of them are in F. Then E <= D: the
script takes at most the real excess, however late it arrives.

This does not ask how R came to be high, so the rule for future code is short: **anything that raises T
or R writes a new marker.** There are two exceptions, and both are safe for the reason above, because the units
they add to R are counted in D:

- **Loading a missing key** sets R to a T it read. If it includes a release still in flight, that release adds
  its units later, so R really is too high by them.
- **The shortage correction of `reconcile_stock` itself.** If the units it adds were in flight, they arrive later
  and R really is too high by them; if they were lost, D counted them as missing.

In both, the only units that a stale subtraction can hide are those of a release committed between (b) and
(c) whose process never gave them back: the second limit below. A marker written in the exceptions too
does not remove that case (checked), so they do not write one.

## Limits accepted

1. **Partial repair of a shortage.** Without a row lock, a release between (b) and (c) makes the gap look
   smaller, so one run may add only part of it. The rest starts again as a first reading. A shortage is
   normally repaired in about 10 minutes (two runs); with one such coincidence, in about 20. Each further
   coincidence can add up to 10 more, so there is no fixed maximum. No new unit is hidden.
2. **A release lost when its process dies after the COMMIT**, when that COMMIT is stored with an unknown
   outcome, or when Redis does not answer it. Its units stay
   hidden until reconcile_stock adds them, as a shortage. If the release commits between (b) and (c), that
   run can also take away the same units after a load or an overlapping run had already restored them. It is
   never more than what was lost, and it is repaired in the same way.
3. **Loading a missing key can itself start R too low**, with or without `reconcile_stock`: it writes a T read
   before a release that then skipped the missing key. It lasts until reconcile_stock repairs it.

A work in flight seen in both readings is added as if it were missing: too many units, taken back by
the next quiet run. In the log it is a `+n` followed by a `-n`.

## Evidence (2026-12-29, throwaway PostgreSQL 16.16 and Redis 7.4.12)

- 900 rounds under load (3 starting drifts, 2 kinds of load, 8 clients on one ticket type, readings
  50 ms apart, minimum age 40 ms): 0 ended with too few units, 418 with too many (10 at most), and all 900
  were exact after three quiet runs. This load is far heavier than a sale: it compares designs, it does not
  predict rates.
- Every interleaving of two runs (overlapping or not), two releases, a reservation that loads a missing
  key, process deaths and up to two restarts, in a small model: no subtraction hides more than the releases
  lost between (b) and (c); with none lost, no subtraction hides anything.
- `tests/integration/test_recovery.py` repeats the dangerous sequences one by one.

## Alternatives considered

- **Write the absolute value** (the first design): erases releases in flight. 18 of 900 rounds ended too low.
- **A relative correction when the same drift is seen twice:** under load two readings rarely match, so a real
  shortage stays. 217 of the 300 rounds that began 5 units short were never repaired.
- **A row lock (`FOR SHARE`) during the script:** T cannot change while it is held, so no marker is needed. But it
  holds a PostgreSQL row while waiting for Redis, and if Redis stalls past the client's 2 s timeout the
  lock ends and the script can still run later with an old T.
- **A deadline checked with the Redis `TIME`:** the script refuses to run late. It depends on the clocks, and is
  safe only if the row lock is held until the deadline.
- **A release counter (`INCR`) instead of a random marker:** a restart empties Redis, and the counter can come
  back to the value that was read. With 5 units available and a release of 3, reproduced on a real Redis:
  - it reads 1; restart; the release sets it to 1 again; a reservation loads 8; the script finds 1, subtracts 3
    and leaves 5;
  - it is missing (0); the release sets it to 1; restart; a reservation loads 8; the script finds it missing,
    subtracts 3 and leaves 5.

## Consequences

- `reconcile_stock` holds no PostgreSQL lock while it talks to Redis.
- During a wave of releases the marker changes all the time, so an excess stays until it calms down: 138 of
  the 150 rounds that began 5 units over under a wave of expiries ended over. That is the harmless side.
- One more key per ticket type, without a TTL, like the counter itself.
- Code that raises T without a release (more capacity, for example) must write a marker when it changes R.
