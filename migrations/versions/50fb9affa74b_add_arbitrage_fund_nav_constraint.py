"""add arbitrage fund nav constraint

Revision ID: 50fb9affa74b
Revises: 9625309a516f
Create Date: 2026-12-18 17:31:29.626577

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '50fb9affa74b'
down_revision: Union[str, Sequence[str], None] = '9625309a516f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("arbitrage_funds") as batch_op:
        batch_op.create_check_constraint(
            "check_arbitrage_fund_nav_nonnegative", "nav IS NULL OR nav >= 0"
        )


def downgrade() -> None:
    with op.batch_alter_table("arbitrage_funds") as batch_op:
        batch_op.drop_constraint("check_arbitrage_fund_nav_nonnegative", type_="check")
