# Scheduled collection recovery

See [frozen schema and DDL](scraping-ddl-review.md) and the
[deployment runbook](scraping-deployment.md). The historical baseline is
independent of CAS. Do not deploy the new code before the recovery revision.

The registry, worker and lock owner share a dedicated database destination.
Only SCHEDULED jobs can be claimed, delayed, recovered or expired automatically.
Direct create_run calls produce MANUAL records. LEGACY records remain excluded
even if their original timestamp coincides with a future reconciliation.
The required origin has no default. A manual slot collision remains a conflict.

## Finalization

After validation, extend the current token in a short transaction. Renewals
never shorten the lease. The completion transaction locks the run then target,
checks the deadline and token, flushes the successful parent to satisfy immediate
foreign keys, then flushes groups of 500 rows. A final database clock check
rejects an expired write before commit. The default 300-second budget is
configurable. These checks bound the write path, but cannot bound a delayed
network acknowledgement or guarantee the physical commit instant.

A commit exception triggers a fresh locked read. Matching attempt, outcome and
transition time indicate a committed transition. An unchanged RUNNING owner
indicates rollback. Lost ownership stops writes. If the database cannot confirm
the outcome, CommitOutcomeUnknown propagates without replay. Investigate
commit_unknown and outcome_unknown events before operator intervention.

## Runtime contract

Only scheduled claims receive leases. A direct run retains its synchronous
persistence calls and single-attempt behavior. Legacy unleased RUNNING records
need manual review. The raw claim result is now RunClaim(target, token) or None
for a deactivated target or a blocked circuit.

A claim locks the run and target, samples database time after locking, assigns
a fresh UUID and sets a 120-second lease by default. Renewal defaults to every
30 seconds and is capped at half the actual lease. Heartbeat failure interrupts
collection. A final write already in progress resolves under its own row lock.
Controlled cancellation attempts a terminal interruption write. Lost processes
leave expired claims for recovery. A synchronous database thread may outlive
async cancellation. The row lock and token decide which transaction can finish.

The retry clock starts at the scheduled slot. The default 25-minute deadline
limits retry starts only. A late first attempt can still run under the scheduler's
45-minute catch-up policy. A retry increments retry_count only on claim.
Each eligible failure stores PENDING and next_retry_at. Delay is 60 seconds
times three per retry plus up to 15 seconds of jitter, capped at 600 seconds.
A longer provider cooldown takes precedence. A delay reaching the deadline or
an exhausted budget yields FAILED. Cooldowns apply to this job. Domain-wide
coordinator state remains in memory. No observation is deduplicated.

A lost commit reply triggers a fresh locked state check before recording a
failure. A committed SUCCESS or different owner rejects that write. If storage
is unavailable, leave reconciliation to lease recovery. Never replay a batch
solely because a commit acknowledgement was lost.

## Recovery and suspension

The producer scans at startup, on schedule signals and after each idle
recovery_interval (30 seconds). recovery_batch_size defaults to 100. It recovers
expired leased runs, skips abandoned first attempts and fails expired retries.
Review existing PENDING records before deployment. Housekeeping runs outside
the window too. A scan returns only eligible collection slots to the paginated
feeder. Queue reservations last through execution and are released on admission
failure. Every claim rechecks retry eligibility. Default deployment uses
ScheduleConfig(lease_seconds=120, heartbeat_seconds=30). An injected persistence
service controls its own lease duration.

Configure ScrapePersistence(circuit=CircuitPolicy(threshold=5,
initial=timedelta(hours=1), maximum=timedelta(days=1), probe_limit=1)) and pass
it as persistence to build_scheduler. Scheduled terminal site failures increment
the counter, excluding database, scheduler, interruption, missing adapter and
unknown failures. Backoff doubles per further terminal site failure up to the
cap. While suspended the target stays registered and active. Jobs are skipped.
At expiry a target lock serializes admission and a count of leased RUNNING rows
limits simultaneous probes. A scheduled success started after the latest terminal site failure clears the
counter, last failure category and suspension, retaining the last failure time.
Manual deactivation always takes precedence. Direct executions bypass this
scheduled policy. There is no cross-process request budget.

## Monitoring and future dashboard

Collect INFO JSON messages from scraping.recovery. Parse outcome, run_id,
target_id, worker_id (hashed), execution_origin, attempt_number, failure_category, retry_decision,
next_retry_at, lease_expires_at, pending_age_seconds, queue_wait_seconds and
consecutive_failures. Fields unavailable at a particular stage are null.
Do not attach URLs, credentials, exception text, request bodies or SQL.
The events are best effort. Use PostgreSQL for authoritative current state.

Aggregate job_recovered, lease_expired, retry_scheduled, stale_write,
provider_deferred and failed with retry_decision=exhausted. Count pending_expired
separately. Graph p95 scheduled-slot age and actual queue wait from dequeued.
Track repeated_failure, circuit_opened, circuit_skipped, probe_started and
circuit_reset by target. Alert on sustained recovery, expiration, creation,
dispatch or retry scan failures. Keep per-run IDs in logs rather than metric
labels. A future dashboard can query these aggregates and reconcile current
suspensions and overdue jobs against PostgreSQL. No exporter or UI is installed.

## Isolation and manual verification

Use pytest --noconftest to bypass broad schema fixtures. Run test_scraping_scheduler,
test_scraping_retry_policy, test_scraping_worker and test_scheduler offline.
The scheduler suite creates temporary SQLite files, mocks providers and simulates
cooperative cancellation. These tests cannot establish PostgreSQL lock behavior.

Only after approval and provisioning of the complete schema, run
tests/test_scraping_persistence.py separately with --noconftest on a quiet
ownbooks_scraping_test at 127.0.0.1:5432. Use the dedicated runtime role and the
PowerShell setup in [scraping deployment](scraping-deployment.md). The fixture
pins the runtime role and database and checks current_database().
Most tests roll back an outer transaction. Concurrent tests commit fresh UUIDs
for visibility, scope recovery to their own run and remove only their records.
The lost acknowledgement test injects an exception after savepoint commit.
An actual process kill, network partition and server restart require separate
deployment drills. Never point the scheduler or these tests at the CAS database.

A provider delay that exceeds the deadline is evaluated at failure time.
A previously eligible retry missed by the dispatcher is finalized as a dispatch
expiration. This does not penalize the provider. A reduced retry budget is
evaluated against the original failure category. Suspended targets are excluded
at discovery, skipped during housekeeping and checked again at claim time.
Circuit counters and terminal writes use a single transaction.
