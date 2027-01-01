#!/usr/bin/env bash
# Only the disposable PG14 container and test image share this loopback interface.
set -euo pipefail
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
password="$(openssl rand -hex 24)"
echo "::add-mask::$POSTGRES_PASSWORD"
echo "::add-mask::$password"
db=ownbooks_scraping_test
cid=$(docker run -d --network none -e POSTGRES_PASSWORD -e POSTGRES_USER=ob_admin \
  -e POSTGRES_DB="$db" postgres:14)
trap 'docker rm -fv "$cid"' EXIT
for attempt in {1..60}; do
  if docker exec "$cid" pg_isready -h 127.0.0.1 -U ob_admin -d "$db"; then break; fi
  sleep 1
done
docker exec "$cid" pg_isready -h 127.0.0.1 -U ob_admin -d "$db"
runner=(docker run --rm --no-healthcheck --network "container:$cid"
  --mount "type=bind,source=$PWD/tests,target=/app/tests,readonly"
  -e SCRAPING_DATABASE_URL -e SCRAPING_ENVIRONMENT=test)
export SCRAPING_DATABASE_URL="postgresql+psycopg://ob_admin:$POSTGRES_PASSWORD@localhost:5432/$db"
"${runner[@]}" ownbooks-ci:test alembic -c alembic_scraping.ini upgrade head
role=ownbooks_scraping_runtime_test
docker exec -i "$cid" psql -U ob_admin -d "$db" -v ON_ERROR_STOP=1 <<SQL
CREATE ROLE $role LOGIN PASSWORD '$password';
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO $role;
SQL
export SCRAPING_DATABASE_URL="postgresql+psycopg://$role:$password@127.0.0.1:5432/$db"
run_suite() {
  "${runner[@]}" -e SCRAPING_ENABLED=true -e SCRAPING_PG_RUNTIME_TESTS=1 \
    -e SCRAPING_PG_TEST_ROLE="$role" -e SCRAPING_PG_EXCLUSIVE=1 \
    -e SCRAPING_ALLOW_GLOBAL_RECOVERY_TESTS=1 -e SCRAPING_ALLOW_BACKEND_TERMINATION=1 \
    ownbooks-ci:test python -m pytest --noconftest -p no:cacheprovider -q -rs --tb=short "$@" | tee "$RUNNER_TEMP/pg.log"
  if grep -Eq 'BLOCKED|[0-9]+ skipped' "$RUNNER_TEMP/pg.log"; then exit 1; fi
}
run_suite -s tests/test_scraping_pg_runtime_preflight.py
run_suite tests/test_scraping_{monitoring_postgres,pg_ownership,pg_admission,pg_worker_concurrency,pg_failover,persistence}.py
