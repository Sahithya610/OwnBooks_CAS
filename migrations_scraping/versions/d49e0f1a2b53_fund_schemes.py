"""Add current scheme metadata without rewriting historical NAV rows."""

from alembic import context, op
import sqlalchemy as sa

revision = "d49e0f1a2b53"
down_revision = "c38d9e0f1a42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fund_schemes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source_name", sa.String(), nullable=False),
        sa.Column("source_identifier", sa.String(), nullable=False),
        sa.Column("scheme_name", sa.String(), nullable=False),
        sa.Column("amc_name", sa.String()),
        sa.Column("isin", sa.String()),
        sa.Column("category", sa.String()),
        sa.Column("sub_category", sa.String()),
        sa.Column("metadata_fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("source_name", "source_identifier", name="uq_fund_scheme_source"),
        schema="public",
    )
    op.create_index("ix_fund_schemes_amc_name", "fund_schemes", ["amc_name"], schema="public")


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Scheme metadata downgrade requires an online emptiness check")
    op.execute("LOCK TABLE public.fund_schemes IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM public.fund_schemes)")):
        raise RuntimeError("Refusing to discard existing scheme metadata")
    op.drop_table("fund_schemes", schema="public")
