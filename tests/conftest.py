"""Use an isolated database for the database integration tests."""

import os


# Never let database tests fall through to a developer's application database.
# A dedicated test database can be supplied explicitly when exercising PostgreSQL.
os.environ["DATABASE_URL"] = os.environ.get(
    "OWNBOOKS_TEST_DATABASE_URL", "sqlite://"
)

from app.db import models  # noqa: F401 - register all mapped tables
from app.db.session import Base, engine


Base.metadata.create_all(bind=engine)
