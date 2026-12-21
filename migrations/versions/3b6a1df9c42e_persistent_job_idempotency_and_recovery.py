"""add durable idempotency and recovery metadata to jobs

Revision ID: 3b6a1df9c42e
Revises: 7f4c2d9a1b60
Create Date: 2026-12-21

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "3b6a1df9c42e"
down_revision: Union[str, Sequence[str], None] = "7f4c2d9a1b60"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        # SQLite batch mode rebuilds the referenced jobs table. Temporarily
        # preserve/drop the child table so ON DELETE CASCADE cannot erase
        # existing results while the parent table is recreated.
        op.execute(
            sa.text(
                "CREATE TABLE _phase1_results_backup AS "
                "SELECT id, job_id, schema_version, result_json, created_at FROM results"
            )
        )
        op.drop_table("results")
        _upgrade_jobs_table()
        op.create_table(
            "results",
            sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("job_id", sa.Uuid(as_uuid=True), nullable=False),
            sa.Column("schema_version", sa.String(length=20), nullable=False),
            sa.Column("result_json", sa.JSON(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("job_id"),
        )
        op.execute(
            sa.text(
                "INSERT INTO results (id, job_id, schema_version, result_json, created_at) "
                "SELECT id, job_id, schema_version, result_json, created_at "
                "FROM _phase1_results_backup"
            )
        )
        op.drop_table("_phase1_results_backup")
    else:
        _upgrade_jobs_table()


def _upgrade_jobs_table() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_constraint("check_job_status", type_="check")
        batch_op.add_column(sa.Column("idempotency_key", sa.String(255), nullable=True))
        batch_op.add_column(
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            )
        )
        batch_op.add_column(sa.Column("duration_seconds", sa.Numeric(12, 3), nullable=True))
        batch_op.add_column(sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))
        for column in ("items_total", "items_processed", "items_failed", "recovery_count"):
            batch_op.add_column(
                sa.Column(column, sa.Integer(), server_default=sa.text("0"), nullable=False)
            )
        batch_op.add_column(sa.Column("last_recovered_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(
            sa.Column("claim_generation", sa.Integer(), server_default=sa.text("0"), nullable=False)
        )
        batch_op.create_unique_constraint("uq_jobs_idempotency_key", ["idempotency_key"])
        batch_op.create_check_constraint(
            "check_job_status",
            "status IN ('PENDING', 'QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')",
        )
        batch_op.create_check_constraint(
            "check_job_counts_nonnegative",
            "items_total >= 0 AND items_processed >= 0 AND items_failed >= 0 "
            "AND recovery_count >= 0 AND claim_generation >= 0",
        )


def downgrade() -> None:
    raise RuntimeError(
        "This is a forward-only migration: downgrading would discard created_at "
        "and persistent job lifecycle data"
    )
