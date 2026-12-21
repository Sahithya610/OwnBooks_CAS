"""Apply the repository's Alembic migrations to the configured database."""

from pathlib import Path

from alembic import command
from alembic.config import Config


def upgrade_database():
    project_root = Path(__file__).resolve().parents[1]
    alembic_config = Config(str(project_root / "alembic.ini"))
    command.upgrade(alembic_config, "head")

if __name__ == "__main__":
    upgrade_database()
    print("Database upgraded to the Alembic head revision.")
