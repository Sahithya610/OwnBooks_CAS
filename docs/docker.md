# Docker deployment

Run these PowerShell examples at the repository root with Docker Compose v2 or later.
The default file runs CAS only. Add `compose.scraping.yaml` for the registry,
monitoring and an independent PostgreSQL 16 instance. Both APIs bind to loopback.
The NAV process requires a further opt-in.

## Development resource limits

Keep existing private env files. New defaults apply on recreation with the
existing project name. Build with `docker compose --env-file .env.cas build api`
after updating the checkout, then use the startup commands below. Use BuildKit
for the pip cache mount. The last Dockerfile stage is production.

Each prefix supports `_CPUS`, `_MEMORY`, `_PIDS` and `_STOP_GRACE` overrides.
PG and JOB apply per container across both stacks. Set them in the CAS env
file and set MONITOR_API and NAV in the scraping env file.

| Prefix | CPUs | Memory | PIDs | Stop grace |
| --- | ---: | ---: | ---: | ---: |
| CAS_API | 2 | 512m | 128 | 60s |
| MONITOR_API | 1 | 384m | 96 | 60s |
| NAV | 1 | 512m | 128 | 90s |
| PG | 1 | 512m | 192 | 60s |
| JOB (roles and migrations) | 1 | 384m | 64 | 60s |

The CAS API mounts a private 64 MiB tmpfs at `/tmp` with noexec, nosuid,
nodev and sticky permissions. Set `CAS_TMP_SIZE` alongside the upload cap
and memory limit. Budget for multipart spooling and a second working copy
per concurrent request. Default upload limit is 10 MiB. Limit concurrency
at ingress and monitor free space, memory and CPU throttling under load.

An uncapped Docker Desktop run through startup and five sequential 8,602-byte
synthetic multipage uploads peaked at 112 MiB for CAS, 85 MiB for monitoring,
97 MiB for NAV and 82/119 MiB for PostgreSQL. Long-running services peaked
at 9 to 13 tasks each. The defaults allow several times this memory and
task use, a CPU per service and a second CPU for upload bursts. One-shot
job limits are conservative estimates checked by applying both histories.
Retest with representative concurrent workloads, recovery and shutdown
before setting production limits.

See the [local image audit](phase3-image-audit.md) for measured sizes and open advisories.

## Dependency maintenance

Use Python 3.11. Runtime and test environments install only hashed wheels.
Build the development image with `docker build --target test -t ownbooks-ci:test .`.
Test data and tests stay outside both images. For local tests in a fresh
virtual environment install the development lock and run `python -m pytest`
with isolated test settings. Never point database tests at a retained database.

Edit the direct requirements in the two `.in` files. With uv 0.12.1 regenerate
in order, review the diff and check both builds. To refresh an existing pin
add `--upgrade-package NAME` when compiling the relevant lock.

```powershell
uv pip compile requirements.in --python-version 3.11 --universal --generate-hashes --no-strip-extras --no-cache -o requirements.txt
uv pip compile requirements-dev.in --python-version 3.11 --universal --generate-hashes --no-strip-extras --no-cache -o requirements-dev.txt
python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.txt
python -m pip check
```

| Dependencies | Reason |
| --- | --- |
| FastAPI, Uvicorn standard, python-multipart | HTTP servers, multipart uploads and existing server extras |
| Pydantic, pydantic-settings | Schemas and configuration |
| SQLAlchemy, Alembic | Sessions and both migration histories |
| psycopg binary, psycopg2-binary | Compose and scraping use v3. Retain v2 for compatible legacy connection URLs |
| pdfplumber, RapidFuzz | PDF extraction and matching. Pillow stays installed through pdfplumber |
| APScheduler, HTTPX, BeautifulSoup | Scheduling, HTTP clients and HTML parsing |
| pip, setuptools, wheel | Replace inherited packaging tools with reviewed versions |
| pytest, ReportLab, pikepdf, direct Pillow requirement | Development tests and synthetic fixtures including encrypted PDFs |
| pandas | Removed after import review and regression tests. NumPy is no longer pulled in |

The development lock constrains shared packages to the runtime versions.
When updating Python, verify the official image digest, update the Dockerfile
and repeat clean builds, both test environments and image scans. GitHub Actions
scans the installed Python and OS packages in both stages. Review all findings,
including those without fixes. High and critical Trivy results fail the job.
The separate pip-audit check fails on any known Python advisory.

## Before upgrading an existing deployment

Keep the same project name, project directory, private environment, database names
and credentials. Check `docker compose ls` and `docker volume ls` and inspect the existing database mount.
The existing service names `api` and `db`, default container name `ownbooks-cas`
and volume key `postgres_data` are unchanged. A different project name selects
different volumes. PostgreSQL initialization variables do not rotate passwords or
rename an existing database. Never use `down -v` for a retained deployment.

Back up each database before upgrading. Stop existing writers and APIs during
schema changes. Compose gates new starts, but cannot stop an already running API
when an upgrade fails. Use `up` to apply configuration changes. A Docker daemon
restart alone does not run migration dependencies. If upgrading a historical
scraping database, follow [the baseline review](scraping-deployment.md) first.

## Credentials and existing volumes

Compose uses password files, not interpolated database URLs. An upgrade from Phase 1
**requires a credential migration**. Keep the existing admin login and database names.
Use the default private `.secrets` directory or export an absolute
`OWNBOOKS_SECRETS_DIR` in the shell before generation and Compose. Restrict its
ACL to the operator and Docker. Do not put the directory in the build context
under a custom name. For an existing installation put each current raw admin
password in its corresponding file before generating missing files. Do not
percent-encode it. Use UTF-8 without BOM. Run

```powershell
python scripts/generate_db_secrets.py
```

The generator creates missing files only and never prints passwords. On Linux
the private parent is mode 0700. Files are readable inside their explicitly
assigned containers. On Windows restrict inherited file ACLs. Protect Docker
daemon access and use managed secrets for production. No credentials are
embedded in the image. Do not copy private files to Git, CI logs or support tickets.

| Secret filename | Account and access |
|---|---|
| cas_admin, nav_admin | Existing POSTGRES_USER and SCRAPING_POSTGRES_USER. Bootstrap and role management only |
| cas_migrate, nav_migrate | Non-superuser table owners, each with CREATE on its own public schema |
| cas_runtime | CAS reference reads and transactional persistence |
| cas_monitor | CAS migration revision only, no investor data |
| nav_runtime | Scheduler, observation writes, run and metadata updates, target operational fields |
| nav_monitor | Read-only monitoring and registry queries |
| nav_registry | Authorized registry operations on scrape_targets only |

The role jobs run against dedicated databases only. They revoke public database
access including temporary tables, restrict public schema creation, and stop on
unexpected tables, privileged service roles or credential mismatches. Review
third-party access before upgrading. No passwords are rotated. Existing dedicated
DDL owners other than the configured administrator require a DBA-reviewed ownership
transfer to the named migration role. For Phase 1 admin-owned tables, after
backup and ownership review, set `CAS_ADOPT_EXISTING_TABLES=true` and/or
`NAV_ADOPT_EXISTING_TABLES=true` for one deployment only. Remove those settings
and rerun Compose. Only known tables owned by the configured admin are eligible.
For existing clusters independently review inherited grants, custom schemas,
extensions and role memberships. Use separate volumes and hosts for both systems.

## CAS only

For a fresh installation copy `.env.compose.example` to an unused private path
such as `.env.cas`. Remove legacy Compose URL and password entries from your
deployment environment after the new files are verified. Shell variables override
environment files. Keep the database service hostname `db` and internal port 5432.

```powershell
$cas = @('--env-file', '.env.cas', '-f', 'compose.yaml')
docker compose @cas config --quiet
docker compose @cas build api
docker compose @cas up -d --wait --wait-timeout 120
docker compose @cas ps -a
docker compose @cas exec -T api alembic current
docker compose @cas exec -T api alembic check
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/ready
```

Stop on any error. The previous `docker compose build` and `docker compose up -d`
commands work with the normal `.env` configuration. Never run migrations as the API role. Use `docker compose @cas run --rm cas-migrate` if an explicit upgrade is needed. The
`cas-migrate` job waits for the database, checks that the URL targets
`db:5432` and `POSTGRES_DB`, then runs the upgrade. The CAS API waits for
exit code zero. Persistent uploads, in-process scheduling and registry access
are disabled in this container. Leave `ARBITRAGE_REFERENCE_SOURCE` unset for
CSV mode. CAS readiness in that mode does not validate the database.

## Add monitoring

Copy `.env.scraping.example` to an unused private `.env.scraping` and generate the separate
credential files described above. Choose a database name distinct from
CAS. Use `postgresql+psycopg` and `scraping-db:5432`. Keep the same CAS file
and project. Build the shared image first as shown above.

```powershell
$stack = @('--env-file', '.env.cas', '--env-file', '.env.scraping',
           '-f', 'compose.yaml', '-f', 'compose.scraping.yaml')
docker compose @stack config --quiet
docker compose @stack up -d --wait --wait-timeout 120
docker compose @stack ps -a
docker compose @stack exec -T scraping-api alembic -c alembic_scraping.ini current
docker compose @stack exec -T scraping-api alembic -c alembic_scraping.ini check
Invoke-RestMethod http://127.0.0.1:8001/health
curl.exe -i http://127.0.0.1:8001/scraping/monitoring
```

The one-shot `scraping-migrate` checks the database destination and uses only
the independent scraping migration history. Both role jobs and both migration jobs should exit 0.
On failure inspect `docker compose @stack logs cas-migrate scraping-migrate`,
correct the cause, then rerun `up`. Never stamp an unknown database to skip a failure.

Swagger is at `/docs` on each API. Monitoring `/health` checks HTTP availability.
All scraping data and operational health endpoints require a trusted PMS
permission. The standalone build returns 401 without that integration.
An authorized monitor sees 503 for an unavailable scheduler. See
[the access contract](PMS_INTEGRATION_GUIDE.md#scraping-authorization).
Keep both services on loopback behind authenticated ingress.

## Optional NAV scheduling

**This can issue live requests.** Review targets, database identity, outbound
access and provider authorization before enabling it. Set
`SCRAPING_SCHEDULER_ENABLED=true` in the private scraping environment and run

```powershell
docker compose @stack --profile scheduler up -d --wait --wait-timeout 120
docker compose @stack --profile scheduler exec -T nav-scheduler python -m app.scraping.scheduler_health
```

Run one replica. The existing PostgreSQL advisory lock rejects competing owners.
The scheduler writes private snapshots in `/run/ownbooks/scraping` on
`scraping_monitor`. Monitoring mounts the same volume read-only. Both processes
use the same non-root UID. The health probe checks fresh ownership, recovery
and worker counts. Allow 90 seconds for shutdown.

To disable it, stop the running process **before** removing the profile or changing
settings. Set the flag back to false and recreate the service on the next opt-in.

```powershell
docker compose @stack --profile scheduler stop nav-scheduler
```

For a full shutdown preserving all volumes use
`docker compose @stack --profile scheduler down`.

## Isolation and production limits

The supplied examples are for development. Each database has a private network
and its own volume. Neither database port is published. For parallel deployments
use distinct project names, `OWNBOOKS_IMAGE`, `CAS_CONTAINER_NAME`, `CAS_PORT`
and `SCRAPING_PORT`. For automated scheduler tests use a fresh empty registry
and append `-f tests/compose.offline.yaml` to the file list before enabling the
profile. This makes the scheduler's provider network internal. Use mocked responses
for collection tests. Never run these tests against an existing deployment.

The dedicated test profile requires loopback and its pinned runtime role. Docker
service DNS requires the development profile for these disposable deployments.
Production still requires verified TLS and a trusted CA. The bundled database
does not provision these. Set `CAS_SSLMODE=verify-full` and provision trusted
roots for all database clients in production. Scraping production requires
`verify-full` automatically. Keep the development configuration on isolated
hosts. A secret rotation requires a coordinated database change, replacement
secret files and service recreation. Existing passwords are never reset by Compose.
