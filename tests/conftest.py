"""Use an isolated database for the database integration tests."""

import os


# Never let database tests fall through to a developer's application database.
# A dedicated test database can be supplied explicitly when exercising PostgreSQL.
os.environ["DATABASE_URL"] = os.environ.get(
    "OWNBOOKS_TEST_DATABASE_URL", "sqlite://"
)

# Keep legacy API tests on their CSV default even when a developer's .env
# selects a database reference source. Individual integration tests opt in by
# overriding the application dependency or setting the in-memory setting.
from app.config import settings as app_settings

app_settings.ARBITRAGE_REFERENCE_SOURCE = None
app_settings.PERSISTENT_UPLOADS_ENABLED = False

from app.db import models  # noqa: F401 - register all mapped tables
from app.db.session import Base, engine


Base.metadata.create_all(bind=engine)
