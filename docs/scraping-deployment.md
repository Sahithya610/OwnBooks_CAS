# Independent scraping deployment and operator review

## Safety boundary

Keep the existing CAS DATABASE_URL, database role, migration files and
alembic.ini unchanged. Never point the CAS bootstrap script at a scraping
database. The two CAS revisions after 2c812cc180a9 are unrelated. Their
application is not a prerequisite. Do not use the one-off NAV creation script
to adopt a historical database.

Use Python 3.11+ and the repository virtual environment. Run the commands
below from the root in separate PowerShell sessions for each credential role.
Stop at the first error or unexpected object. None of the commands is an
instruction to deploy without approval.

* Supply SCRAPING_DATABASE_URL in the process environment via a secret manager.
  Use postgresql+psycopg, explicit username, host, port and database, percent
  encoded credentials, no URL options, PGSERVICE or PGHOSTADDR. Never log the
  URL. The app does not load this secret from the CAS settings.
* SCRAPING_ENVIRONMENT defaults to test. The local runtime requires
  ownbooks_scraping_runtime_test at 127.0.0.1:5432 on ownbooks_scraping_test.
  In a fresh PowerShell session run `& .\scripts\Set-ScrapingTestEnvironment.ps1`
  and enter the password at the hidden prompt. This populates the process
  environment for the scheduler and tests. Never print or log that environment.
  Runtime test authorization remains a separate opt-in. Close the shell after use.
  Keep inspection and migration credentials in separate sessions using localhost
  port 5432 on the same database. Development and production require an independent
  SCRAPING_EXPECTED_DATABASE. Set it from a reviewed deployment allowlist.
  Production requires verify-full TLS and a trusted root certificate. Restrict
  endpoints and roles at the server/network layer as well. Database name alone
  cannot distinguish two different clusters with identically named databases.
* SCRAPING_ENABLED defaults to false. Authorized registry requests return 503 while disabled.
  Anonymous requests receive 401 even if the feature is enabled. See the
  [PMS access contract](PMS_INTEGRATION_GUIDE.md#scraping-authorization). True validates the scraping configuration at API startup.
  The standalone scheduler also requires `SCRAPING_SCHEDULER_ENABLED=true`.
  Explicit scheduler and migration commands always require scraping settings.
  Use the same server, port, name and schema for the API and scheduler.
* Separate inspection, migration and runtime credentials. Inspection requires
  SELECT, schema usage and visibility of all historical rows. Migration needs
  ownership/DDL on the dedicated public schema and its objects. Runtime needs
  only schema usage, SELECT, INSERT and UPDATE on required scraping tables,
  and advisory locks. The isolated PostgreSQL regression role additionally
  needs DELETE for cleanup of its own seeded rows. Restrict CONNECT and
  pg_hba access so none of these roles can access CAS. Restrict CREATE on public.

## 1. Offline tests

Use a fresh shell with scraping disabled. The isolation tests mock connections.
These commands bypass the shared tests/conftest.py which creates CAS tables.

```powershell
$env:SCRAPING_ENABLED = 'false'
.\.venv\Scripts\python.exe -m pytest --noconftest -q tests/test_scraping_isolation.py tests/test_scraping_models.py tests/test_scraping_registry.py tests/test_scraping_schemas.py
.\.venv\Scripts\python.exe -m pytest --noconftest -q tests/test_scraping_worker.py tests/test_scraping_scheduler.py tests/test_scraping_retry_policy.py tests/test_scraping_nav.py tests/test_scraping_rate_limiter.py tests/test_scraping_request_management.py tests/test_scheduler.py
```

Use the normal CAS regression environment with an isolated disposable test
binding for broader CAS tests. Never use a shared development database as
OWNBOOKS_TEST_DATABASE_URL.

## 2. Read-only comparison before adoption

Select the inspection role first. This report is limited to the dedicated test
profile. Use an independently restored isolated test copy for production review.

```powershell
$env:SCRAPING_ENVIRONMENT = 'test'
$env:SCRAPING_EXPECTED_DATABASE = 'ownbooks_scraping_test'
.\.venv\Scripts\python.exe -m scripts.compare_scraping_baseline
```

This uses a read-only repeatable-read connection. Review database identity,
PostgreSQL version, public inventory, version tables, row counts, statuses,
constraint/index differences and invalid observations. Exit 0 means the
catalog comparison found no differences. Exit 1 or any exception blocks adoption.
An empty destination will report missing tables. Only choose the fresh path
after confirming the destination is intentionally empty. A Phase 6 database
will also differ from this pre-recovery comparison.

Compare the schema-only backup with scraping-ddl-review.md, including owners,
roles, defaults, order, constraint validation, delete behavior, indexes, schema
search path, policies, triggers and dependencies. Catalog formatting differences
may require manual review. The comparison cannot prove ownership, source history
or equivalence of arbitrary SQL. Stop for any unexpected table, mixed CAS
schema, missing table, unrecognized revision, invalid observation or partial
recovery installation. Obtain a reviewed reconciliation plan. Do not stamp
around discrepancies.

## 3. Revision review and backup

No revision generation is needed. Two frozen sources are supplied. The following
commands inspect the graph and render PostgreSQL SQL offline. The SQL output
does not validate an actual destination and must not be piped into a database.

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini heads
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini history
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini upgrade head --sql
```

Expect root a16b7c8d9e20, recovery b27c8d9e0f31, NAV c38d9e0f1a42
scheme metadata d49e0f1a2b53 and head e5af102b3c64. Future revisions require a
separate reviewed change. Do not run autogeneration to reconstruct this baseline.

Before writes, stop scraping writers and wait for outstanding attempts. Preserve
row counts and a consistent encrypted backup, including public schema, data,
roles and grants. Verify restoration into an isolated empty database before
proceeding. Have a DBA review backfill size, available disk, table locks and
maintenance time. The guarded connection has a five-second lock timeout and a
60-second statement timeout. Stop and plan a staged migration if that is too
short. Never disable protections to force a deployment.

## 4. Authorized execution only

Use the dedicated migration role. Choose exactly one starting path.

**Fresh, empty scraping database**

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini upgrade a16b7c8d9e20
.\.venv\Scripts\python.exe -m scripts.compare_scraping_baseline
```

The comparison command applies only to the test profile. Confirm four business
tables, 36 historical columns, no differences, and a baseline version marker.

**Manually provisioned, unversioned equivalent**

Only after an exact comparison, independent backup review and explicit adoption
approval, record the historical baseline. This writes a version marker. It does
not repair a schema. The online environment repeats the comparison for adoption.

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini -x adopt=reviewed-baseline stamp a16b7c8d9e20
```

**Already at reviewed baseline**

Skip creation and adoption. Independently verify the marker and schema.

**After either approved baseline path**

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini current
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini upgrade b27c8d9e0f31
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini current
```

Require the first current to report only the baseline and the last to report
the recovery revision. Reconcile all previous counts, run statuses, IDs, NAV
precision, observation values, successful-run foreign keys and LEGACY origin.
Do not launch older writers. Existing LEGACY jobs require manual review.

**From the recovery revision**

After review and approval, use the scraping migration role. The new check
requires a table scan under an exclusive lock. Allow a maintenance window.

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini upgrade c38d9e0f1a42
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini current
```

Confirm c38d9e0f1a42 before the scheme metadata migration. Reconcile counts
and prices. Downgrading past this revision requires every NAV to be strictly
positive. If any zero exists, PostgreSQL rejects the downgrade. Retain the
observations and use a compatible application version.

**From the nonnegative NAV revision**

Review d49e0f1a2b53 before authorizing its upgrade in alembic_scraping.ini.
It adds only public.fund_schemes, its unique provider key and AMC index.
Downgrade refuses populated metadata. Confirm the new revision and the
runtime role's SELECT, INSERT and UPDATE access to that table before
collection, monitoring or enrichment. The migration grants no privileges.

**From the scheme metadata revision**

Review e5af102b3c64 with the authorized scraping migration account in an
isolated shell. Confirm the configured test database and parent revision first.
The upgrade creates only public.metadata_syncs with a UUID primary key.
Downgrade requires an empty history table and an exclusive lock.

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini upgrade d49e0f1a2b53:e5af102b3c64 --sql
```

After approval and upgrade, a test database owner can review and issue
`GRANT SELECT, INSERT, UPDATE ON TABLE public.metadata_syncs TO ownbooks_scraping_runtime_test;`
in ownbooks_scraping_test only. No DELETE, ownership change or CAS grants
are needed. Return to the restricted runtime shell for the read-only audit.
It expects six business tables. The historical baseline comparison still
expects four. Enable [scheduled refresh](mfnav-collection.md) only after review.

## 5. Dedicated PostgreSQL regression

Run against a quiet migrated test database only. Use the test role.
Independent claim and probe races commit fresh UUIDs and remove those rows.
Other cases use rollback/savepoints. An interrupted test can leave its own seed
records. Investigate their UUIDs before any authorized cleanup.

```powershell
.\.venv\Scripts\python.exe -m pytest --noconftest -v tests/test_scraping_persistence.py --tb=short
```

Review lock contention, execution plans under generic and custom planning,
large bulk transactions, server time, connection loss during commit and a
process kill after claim in a controlled rehearsal. Mock cancellation and
savepoint acknowledgement failures do not replace these drills.

## 6. Deployment after acceptance

Configure the API with SCRAPING_ENABLED=true and restart it under supervision.
Confirm registry access and CAS health independently. Enable one reviewed
provider target first. Use a dedicated direct PostgreSQL session or session
pooling for the advisory lock. Supervise exactly one scheduler process.

```powershell
.\.venv\Scripts\python.exe -m app.scraping.run_scheduler
```

The command makes live requests and writes durable runs. Observe one complete
slot, ownership releases, observation counts, source dates and repeated NAVs
before enabling further targets. Watch scraping.recovery JSON events, queue
age, failed probes, lease expiry, database timeouts and unknown commits.
Stop admission on repeated guard failures or unknown commits. Investigate
durable state before replay. Allow graceful shutdown plus finalization time
before forcing termination. Unclaimed scheduled work is recovered within
policy. Never mass-reset historical RUNNING rows.

## 7. Rollback

Stop writers, drain leases, resolve pending work, export recovery metadata and
suspensions, and verify the backup. Prefer a compatible application rollback
without destructive DDL. A separately authorized recovery downgrade to the
baseline discards the 13 new columns, four checks and three indexes. It will
refuse active or suspended state, including legacy PENDING or RUNNING rows.
Do not rewrite legacy rows merely to bypass this guard.

```powershell
.\.venv\Scripts\python.exe -m alembic -c alembic_scraping.ini -x discard=reviewed downgrade a16b7c8d9e20
```

The root cannot be downgraded. For disaster recovery, restore the approved
backup to an isolated replacement, compare history and financial records, and
switch the scraping services together only after review. Never restore into CAS.
