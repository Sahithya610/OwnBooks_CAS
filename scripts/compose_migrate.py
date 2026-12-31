"""Limit automatic Compose upgrades to the corresponding bundled database."""

import os
import sys

from sqlalchemy.engine import make_url


def main(target: str) -> None:
    cas_db = os.environ["POSTGRES_DB"]
    if target == "scraping":
        from app.scraping.settings import ScrapingSettings

        url = ScrapingSettings.load().url
        if url.host != "scraping-db" or url.database == cas_db:
            raise SystemExit("Expected a separate database on scraping-db")
        config = "alembic_scraping.ini"
    elif target == "cas":
        url = make_url(os.environ["DATABASE_URL"])
        if (url.get_backend_name() != "postgresql" or url.host != "db"
                or url.database != cas_db or url.query.keys() - {"sslmode"}):
            raise SystemExit("Expected POSTGRES_DB on db")
        config = "alembic.ini"
    else:
        raise SystemExit("Expected cas or scraping")
    if url.port not in (None, 5432):
        raise SystemExit("Expected internal PostgreSQL port 5432")
    os.execlp("alembic", "alembic", "-c", config, "upgrade", "head")


if __name__ == "__main__":
    main(sys.argv[1])
