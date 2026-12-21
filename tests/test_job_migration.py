"""Verify the job migration preserves child results with SQLite FKs enabled."""

import importlib.util
from datetime import datetime
from pathlib import Path
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import sqlalchemy as sa
from sqlalchemy import create_engine, event, text


def test_job_upgrade_preserves_results_with_sqlite_foreign_keys_enabled(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.sqlite'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    metadata = sa.MetaData()
    reports = sa.Table(
        "reports",
        metadata,
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
    )
    jobs = sa.Table(
        "jobs",
        metadata,
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("report_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(100)),
        sa.Column("error_message", sa.String(500)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')",
            name="check_job_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="check_job_attempts"),
        sa.ForeignKeyConstraint(["report_id"], ["reports.id"], ondelete="CASCADE"),
    )
    results = sa.Table(
        "results",
        metadata,
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("job_id", sa.Uuid(as_uuid=True), nullable=False, unique=True),
        sa.Column("schema_version", sa.String(20), nullable=False),
        sa.Column("result_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
    )

    report_id, job_id, result_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.begin() as connection:
        metadata.create_all(connection)
        connection.execute(reports.insert().values(id=report_id))
        connection.execute(jobs.insert().values(
            id=job_id, report_id=report_id, status="QUEUED", attempts=0
        ))
        connection.execute(results.insert().values(
            id=result_id,
            job_id=job_id,
            schema_version="1.0",
            result_json={"preserve": True},
            created_at=datetime(2026, 12, 21),
        ))

    migration_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "3b6a1df9c42e_persistent_job_idempotency_and_recovery.py"
    )
    spec = importlib.util.spec_from_file_location("job_migration_under_test", migration_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with engine.begin() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            module.upgrade()

    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT job_id, result_json FROM results WHERE id = :result_id"),
            {"result_id": result_id.hex},
        ).one()
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()

    assert row.job_id == job_id.hex
    assert row.result_json == '{"preserve": true}'
    assert violations == []
    engine.dispose()
