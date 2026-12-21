"""add composite database indexes

Revision ID: 2c812cc180a9
Revises: 50fb9affa74b
Create Date: 2026-12-19 10:29:59.076157

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2c812cc180a9'
down_revision: Union[str, Sequence[str], None] = '50fb9affa74b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_arbitrage_funds_isin_nav_date",
        "arbitrage_funds",
        ["isin", "nav_date"],
        unique=False,
    )
    op.create_index(
        "ix_transactions_holding_date",
        "transactions",
        ["holding_id", "txn_date"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_transactions_holding_date",
        table_name="transactions",
    )
    op.drop_index(
        "ix_arbitrage_funds_isin_nav_date",
        table_name="arbitrage_funds",
    )