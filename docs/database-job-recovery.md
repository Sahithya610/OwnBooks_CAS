# Database job lifecycle and recovery policy

The existing `Job` model is the durable job record. `JobRepository` provides
idempotent creation, atomic claiming, status/count updates, heartbeats, and
stale-job recovery. Repositories do not commit; the caller owns transaction
boundaries.

## Idempotent creation and claiming

Call `create_idempotent(report_id, idempotency_key, ...)` with the key already
produced by the job manager. The database unique constraint is authoritative
when two sessions race to create the same key. Duplicate resolution uses a
savepoint, so a uniqueness conflict does not poison the caller's outer
transaction. SQLite lock/busy errors receive a bounded retry with short
backoff; unrelated database errors are propagated.

PostgreSQL duplicate resolution assumes `READ COMMITTED`, where the winning
insert is visible to the follow-up lookup after a unique conflict. Under
`REPEATABLE READ` or `SERIALIZABLE`, a caller may need to retry the complete
transaction after a serialization or visibility failure.

Call `claim(job_id)` to attempt a transition from `PENDING`, legacy `QUEUED`,
or retryable `FAILED` to `RUNNING`, provided the job has no result already.
The conditional update increments attempts and `claim_generation` in the same
database statement. Only one claim can affect a row. Commit the claim
transaction before starting work so other workers promptly see the `RUNNING`
state. The claim result has `claimed`, `reason`, and the current job; the
generation in that job is the worker's fencing token. Claiming a retry resets
duration and processing counts so they describe the current attempt.

Failed jobs may be claimed again. Their previous error code and message remain
available while the retry is running. Completed jobs are never claimable. A
failed job with an existing result is not claimable, preventing a retry from
doing work that cannot store another result under the one-result-per-job
constraint.

## Ownership, completion, and error handling

Use `touch_heartbeat(job_id, claim_generation)` while processing. It returns
false when the status or generation no longer belongs to that worker. Use
`finish(job_id, claim_generation, ...)` for `COMPLETED`, `PARTIAL`, or `FAILED`
terminal transitions. It requires the current `RUNNING` status and generation,
calculates duration from the current attempt's `started_at`, and atomically
updates completion time and supplied processing counts.

The claim generation fences an old worker after recovery and reassignment:
its heartbeat and terminal update no longer match. A worker must check a false
heartbeat/finish result and stop writing job output. `update_status()` is for
nonterminal states; it preserves errors unless `clear_errors=True` is
explicitly requested. Retry claims do not clear earlier error diagnostics.

## Stale-running recovery

Workers should periodically call `touch_heartbeat(job_id, claim_generation)`
and promptly commit that short heartbeat transaction so recovery sees it.
A recovery pass calls
`recover_stale_running(stale_after=timedelta(...))`. It conditionally changes
only `RUNNING` rows whose heartbeat (or, for legacy rows, start time) is older
than the cutoff to `FAILED`. It records `recovery_count`,
`last_recovered_at`, `finished_at`, and a recovery error if no earlier error
exists. Heartbeat and recovery updates race conditionally on the same row; a
retry increments the generation, fencing the previous worker from later
heartbeat and terminal writes.

The timeout is supplied by the caller and is not globally configured in this
phase. Set it longer than expected work and heartbeat intervals. This
repository does not own scheduling, so the caller must run recovery and send
heartbeats. If a worker stops heartbeating while still processing, recovery
may mark it failed; the worker must stop when a later ownership check fails.

SQLite serializes writers and uses the same conditional updates. A suitable
SQLite busy timeout and committing claims before work are important. Separate
session SQLite tests do not establish PostgreSQL concurrency behaviour.

## Compatibility and migration

The schema retains `QUEUED` and `PARTIAL` for existing pipeline behavior while
also accepting `PENDING`, `RUNNING`, `COMPLETED`, and `FAILED`. Existing jobs
receive a database-generated `created_at`; new idempotency keys remain nullable
for legacy rows.

The migration is deliberately forward-only: its downgrade raises an error
because removing `created_at` and lifecycle metadata would discard persisted
information. On SQLite, the migration copies child `results` rows to a
constraint-free staging table, drops `results`, rebuilds `jobs`, then recreates
`results` with its unique job key and cascading foreign key and restores the
rows. This avoids SQLite's cascade behavior when batch-rebuilding the
referenced parent table.
