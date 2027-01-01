"""Pipe into each disposable Compose role job. Roll back every DDL probe."""
import os
import sys

import psycopg

from app.compose_database import password

if sys.argv[1] == "cas":
    host, database, table = "db", os.environ["POSTGRES_DB"], "reports"
    roles = ["cas_migrate", "cas_runtime", "cas_monitor"]
elif sys.argv[1] == "nav":
    host, database, table = "scraping-db", os.environ["SCRAPING_EXPECTED_DATABASE"], "scrape_targets"
    roles = ["nav_migrate", "nav_runtime", "nav_registry", "nav_monitor"]
else:
    raise SystemExit("Expected cas or nav")

for role in roles:
    with psycopg.connect(host=host, user=role, password=password(role),
                         dbname=database, autocommit=True) as connection:
        superuser, create, temp = connection.execute(
            "SELECT rolsuper, has_schema_privilege('public', 'CREATE'), "
            "has_database_privilege(current_database(), 'TEMP') "
            "FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        assert not superuser and not temp
        assert create == role.endswith("_migrate")
        if create:
            continue
        probes = [
            "CREATE TABLE ci_probe (id int)",
            "CREATE TEMP TABLE ci_probe (id int)",
            f"ALTER TABLE {table} ADD COLUMN ci_probe int",
            f"DROP TABLE {table} CASCADE",
        ]
        if role.endswith("_monitor"):
            if role == "cas_monitor":
                connection.execute("SELECT version_num FROM alembic_version")
                probes.append("SELECT 1 FROM reports LIMIT 1")
            else:
                connection.execute("SELECT 1 FROM scrape_targets LIMIT 1")
            probes.extend([f"DELETE FROM {table} WHERE false", f"UPDATE {table} SET id=id WHERE false",
                           f"INSERT INTO {table} DEFAULT VALUES"])
        for statement in probes:
            try:
                with connection.transaction(force_rollback=True):
                    connection.execute(statement)
            except psycopg.errors.InsufficientPrivilege:
                continue
            raise AssertionError(f"{role} unexpectedly allowed {statement}")
        print(role, "denied", len(probes), "probes")
