"""add transaction nav constraint

Revision ID: 9625309a516f
Revises: 32631028b938
Create Date: 2026-12-18 17:24:26.981065

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9625309a516f'
down_revision: Union[str, Sequence[str], None] = '32631028b938'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("transactions") as batch_op:
        batch_op.create_check_constraint(
            "check_transaction_nav_nonnegative", "nav IS NULL OR nav >= 0"
        )


def downgrade() -> None:
    with op.batch_alter_table("transactions") as batch_op:
        batch_op.drop_constraint("check_transaction_nav_nonnegative", type_="check")
