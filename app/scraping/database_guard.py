"""Guard every physical connection before SQLAlchemy or Alembic uses it."""

import psycopg

from app.scraping.settings import ScrapingConfigurationError, ScrapingSettings


def guarded_connection(config: ScrapingSettings, *, readonly: bool = False) -> psycopg.Connection:
    url = config.url
    if config != ScrapingSettings.load(writer=config.writer):
        raise ScrapingConfigurationError("Scraping destination changed. Restart the process.")
    options = "-c search_path=public -c lock_timeout=5000 -c statement_timeout=60000"
    if readonly:
        options += " -c default_transaction_read_only=on"
    conn = None
    try:
        conn = psycopg.connect(
            host=url.host, port=url.port, user=url.username, password=url.password,
            dbname=config.expected, autocommit=True, connect_timeout=5, options=options,
            sslmode="verify-full" if config.environment == "production" else "prefer",
        )
        if conn.execute("SELECT current_database()").fetchone() != (config.expected,):
            raise ScrapingConfigurationError("Unexpected scraping database")
        conn.autocommit = False
        return conn
    except BaseException as error:
        if conn is not None:
            conn.close()
        if not isinstance(error, Exception):
            raise
        raise ScrapingConfigurationError("Scraping connection or database identity check failed") from None
