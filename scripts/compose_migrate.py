"""Limit automatic Compose upgrades to the corresponding bundled database."""

import os
import sys

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from app.compose_database import database_url
from scripts.database_roles import grant_access


def main(target: str) -> None:
    cas_db = os.environ["POSTGRES_DB"]
    if target == "scraping":
        from app.scraping.settings import ScrapingSettings

        url = ScrapingSettings.load().url
        if url.host != "scraping-db" or url.database == cas_db:
            raise SystemExit("Expected a separate database on scraping-db")
        config = "alembic_scraping.ini"
    elif target == "cas":
        url = (database_url(os.environ["CAS_DB_ROLE"]) if os.getenv("CAS_DB_ROLE")
               else make_url(os.environ["DATABASE_URL"]))
        if (url.get_backend_name() != "postgresql" or url.host != "db"
                or url.database != cas_db or url.query.keys() - {"sslmode"}):
            raise SystemExit("Expected POSTGRES_DB on db")
        config = "alembic.ini"
    else:
        raise SystemExit("Expected cas or scraping")
    if url.port not in (None, 5432):
        raise SystemExit("Expected internal PostgreSQL port 5432")
    kind = "cas" if target == "cas" else "nav"
    if url.username != kind + "_migrate":
        raise SystemExit("Expected a dedicated migration account")
    command.upgrade(Config(config), "head")
    if target == "scraping":
        from app.scraping.database_guard import guarded_connection

        connection = guarded_connection(ScrapingSettings.load())
    else:
        connection = psycopg.connect(**url.translate_connect_args(username="user", database="dbname"),
                                     **url.query)
    with connection:
        grant_access(connection, kind)


if __name__ == "__main__":
    main(sys.argv[1])
