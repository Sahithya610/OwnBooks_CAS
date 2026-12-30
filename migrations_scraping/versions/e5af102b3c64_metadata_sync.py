"""Audit metadata refreshes independently of NAV collection."""

from alembic import context, op
import sqlalchemy as sa

revision = "e5af102b3c64"
down_revision = "d49e0f1a2b53"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "metadata_syncs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source_name", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("feed_record_count", sa.Integer(), nullable=False),
        sa.Column("inserted", sa.Integer(), nullable=False),
        sa.Column("updated", sa.Integer(), nullable=False),
        sa.Column("unchanged", sa.Integer(), nullable=False),
        sa.Column("unresolved_count", sa.Integer(), nullable=False),
        sa.Column("error_summary", sa.String()),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'SUCCESS', 'PARTIAL', 'FAILED')",
            name="ck_metadata_sync_status",
        ),
        sa.CheckConstraint(
            "feed_record_count >= 0 AND inserted >= 0 AND updated >= 0 "
            "AND unchanged >= 0 AND unresolved_count >= 0",
            name="ck_metadata_sync_counts",
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR completed_at >= started_at",
            name="ck_metadata_sync_timestamps",
        ),
        sa.CheckConstraint(
            "(status = 'RUNNING' AND completed_at IS NULL) OR "
            "(status IN ('SUCCESS', 'PARTIAL', 'FAILED') AND completed_at IS NOT NULL)",
            name="ck_metadata_sync_completion",
        ),
        schema="public",
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Sync history downgrade requires an online emptiness check")
    op.execute("LOCK TABLE public.metadata_syncs IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM public.metadata_syncs)")):
        raise RuntimeError("Refusing to discard metadata sync history")
    op.drop_table("metadata_syncs", schema="public")
