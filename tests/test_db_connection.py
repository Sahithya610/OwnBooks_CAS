from sqlalchemy import text

from app.db.session import engine


def test_database_connection():
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1

        if engine.dialect.name == "postgresql":
            version = connection.execute(text("SELECT version()")).scalar_one()
            assert "PostgreSQL 14" in version
        elif engine.dialect.name == "sqlite":
            version = connection.execute(text("SELECT sqlite_version()")).scalar_one()
            assert isinstance(version, str) and version.strip()
        else:
            raise AssertionError(
                f"Unsupported database dialect for connection test: {engine.dialect.name}"
            )

        print("Database connection successful!")
        print("Database version:", version)
