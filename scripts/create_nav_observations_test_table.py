"""Run from the repository root with python -m scripts.create_nav_observations_test_table."""

import os
import sys

import psycopg
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool


DATABASE = "ownbooks_scraping_test"


class SetupError(Exception):
    """A safe diagnostic containing no credentials or raw database errors."""


def setup() -> None:
    raw = os.environ.get("SCRAPING_TEST_DATABASE_URL")
    if not raw:
        raise SetupError("Set SCRAPING_TEST_DATABASE_URL explicitly.")
    url = make_url(raw)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != "localhost"
        or url.port != 5432
        or url.database != DATABASE
        or not url.username
        or url.query
        or os.environ.get("PGSERVICE")
        or os.environ.get("PGHOSTADDR")
    ):
        raise SetupError(
            "Require postgresql+psycopg credentials for localhost:5432/ownbooks_scraping_test "
            "without URL options, PGSERVICE or PGHOSTADDR."
        )

    def guarded_connection():
        # Check the physical connection before SQLAlchemy's dialect initialization.
        conn = psycopg.connect(
            host="localhost", port=5432, dbname=DATABASE,
            user=url.username, password=url.password, autocommit=True,
            connect_timeout=5,
            options="-c search_path=public -c lock_timeout=10000 -c statement_timeout=20000",
        )
        try:
            if conn.execute("SELECT current_database();").fetchone() != (DATABASE,):
                raise SetupError("Unexpected PostgreSQL database. Refusing setup.")
            conn.autocommit = False
            return conn
        except BaseException:
            conn.close()
            raise

    from app.scraping.models import NAVObservation

    engine = create_engine(url, creator=guarded_connection, poolclass=NullPool)
    try:
        with engine.begin() as connection:
            inspector = inspect(connection)
            tables = inspector.get_table_names(schema="public")
            if "scrape_runs" not in tables:
                raise SetupError("Missing prerequisite public.scrape_runs.")
            keys = inspector.get_unique_constraints("scrape_runs", schema="public")
            if not any(key["column_names"] == ["id", "status"] for key in keys):
                raise SetupError("Missing expected UNIQUE (id, status) on public.scrape_runs.")

            table = NAVObservation.__table__
            existed = table.name in tables
            if not existed and inspector.has_table(table.name, schema="public"):
                raise SetupError("A conflicting relation exists at public.nav_observations.")
            table.create(bind=connection, checkfirst=True)
    finally:
        engine.dispose()

    outcome = "already existed, left unchanged" if existed else "created"
    print(f"Success - {DATABASE}.public.nav_observations {outcome}.")


if __name__ == "__main__":
    try:
        setup()
    except SetupError as exc:
        sys.exit(f"Setup failed - {exc}")
    except Exception as exc:
        sys.exit(f"Setup failed ({type(exc).__name__}). Check URL, access and schema compatibility.")
