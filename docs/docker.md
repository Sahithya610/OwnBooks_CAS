# Docker deployment

Run these PowerShell examples at the repository root with Docker Compose v2 or later.
The default file runs CAS only. Add `compose.scraping.yaml` for the registry,
monitoring and an independent PostgreSQL 16 instance. Both APIs bind to loopback.
The NAV process requires a further opt-in.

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

## CAS only

Reuse your existing private environment file. For a fresh installation copy
`.env.compose.example` to an unused private path such as `.env.cas`. Set a unique
generated password and replace the URL placeholder with its percent-encoded
value. Do not commit the result. Shell variables override environment files.
Avoid printing expanded Compose configuration or logging credentials.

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
commands work with the normal `.env` configuration. The previous manual
`docker compose run --rm api alembic upgrade head` is redundant. The
`cas-migrate` job waits for the database, checks that the URL targets
`db:5432` and `POSTGRES_DB`, then runs the upgrade. The CAS API waits for
exit code zero. Persistent uploads, in-process scheduling and registry access
are disabled in this container. Leave `ARBITRAGE_REFERENCE_SOURCE` unset for
CSV mode. CAS readiness in that mode does not validate the database.

## Add monitoring

Copy `.env.scraping.example` to an unused private `.env.scraping` and fill both
password locations with a separate secret. Choose a database name distinct from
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
Invoke-RestMethod http://127.0.0.1:8001/scraping/monitoring
```

The one-shot `scraping-migrate` checks the database destination and uses only
the independent scraping migration history. Both migration jobs should exit 0.
On failure inspect `docker compose @stack logs cas-migrate scraping-migrate`,
correct the cause, then rerun `up`. Never stamp an unknown database to skip a failure.

Swagger is at `/docs` on each API. Monitoring `/health` checks HTTP availability.
`/scraping/health` returns 503 when scheduling is off, stale or degraded.
The registry allows writes without authentication. Keep it on trusted hosts
and do not forward it publicly. `SCRAPING_ENABLED` controls API access only.

## Optional NAV scheduling

**This can issue live requests.** Review targets, database identity, outbound
access and provider authorization before enabling it. Set
`SCRAPING_SCHEDULER_ENABLED=true` in the private scraping environment and run

```powershell
docker compose @stack --profile scheduler up -d --wait --wait-timeout 120
Invoke-RestMethod http://127.0.0.1:8001/scraping/health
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
does not provision these. The simplified examples reuse each database's bootstrap
role. Provision restricted application accounts and set `CAS_MIGRATION_DATABASE_URL`
and `SCRAPING_MIGRATION_DATABASE_URL` separately for DDL. Keep migration and runtime
URLs pointed at the same respective database. Use managed secrets in production.
