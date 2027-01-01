"""Scraping-only metadata and lazily constructed process binding."""

from collections.abc import Iterator
from threading import Lock

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.scraping.database_guard import guarded_connection
from app.scraping.settings import ScrapingSettings


class ScrapingBase(DeclarativeBase):
    pass


class ScrapingDatabase:
    def __init__(self, config: ScrapingSettings):
        self.config = config
        self.engine = create_engine(
            "postgresql+psycopg://", creator=lambda: guarded_connection(config),
            isolation_level="READ COMMITTED", hide_parameters=True, pool_pre_ping=True,
        )
        self.sessions = sessionmaker(self.engine, autoflush=False, expire_on_commit=False)


_lock = Lock()
_database: ScrapingDatabase | None = None


def get_scraping_database() -> ScrapingDatabase:
    global _database
    with _lock:
        config = ScrapingSettings.load_runtime()
        if _database is None:
            _database = ScrapingDatabase(config)
        elif config != _database.config:
            from app.scraping.settings import ScrapingConfigurationError
            raise ScrapingConfigurationError("Restart before changing scraping database")
        return _database


def get_scraping_db(*, writer: bool = False) -> Iterator[Session]:
    if not writer:
        with get_scraping_database().sessions() as session:
            yield session
        return

    # Administrative requests are infrequent. Never put their connections
    # in the monitoring pool or keep them alive across requests.
    database = ScrapingDatabase(ScrapingSettings.load_runtime(writer=True))
    try:
        with database.sessions() as session:
            yield session
    finally:
        database.engine.dispose()


def dispose_scraping_database() -> None:
    global _database
    with _lock:
        if _database is not None:
            _database.engine.dispose()
            _database = None
