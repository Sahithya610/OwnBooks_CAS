"""Permit reported zero prices and explicitly reject PostgreSQL numeric NaN."""

from alembic import op

revision = "c38d9e0f1a42"
down_revision = "b27c8d9e0f31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "check_nav_nonnegative", "nav_observations",
        "closing_nav >= 0 AND closing_nav <> 'NaN'::numeric", schema="public",
    )
    op.drop_constraint("check_nav_positive", "nav_observations", type_="check", schema="public")


def downgrade() -> None:
    # PostgreSQL validates ADD CHECK against all rows while holding the table
    # lock. Any zero aborts this transaction before the wider check is dropped.
    op.create_check_constraint(
        "check_nav_positive", "nav_observations", "closing_nav > 0", schema="public"
    )
    op.drop_constraint("check_nav_nonnegative", "nav_observations", type_="check", schema="public")
