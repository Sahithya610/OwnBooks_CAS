"""add holding financial constraints

Revision ID: 32631028b938
Revises: c77b531c1bfc
Create Date: 2026-12-18 17:18:21.087196

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '32631028b938'
down_revision: Union[str, Sequence[str], None] = 'c77b531c1bfc'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("holdings") as batch_op:
        batch_op.create_check_constraint(
            "check_holding_units_nonnegative",
            "closing_units IS NULL OR closing_units >= 0",
        )
        batch_op.create_check_constraint(
            "check_holding_nav_nonnegative",
            "closing_nav IS NULL OR closing_nav >= 0",
        )
        batch_op.create_check_constraint(
            "check_holding_valuation_nonnegative",
            "valuation IS NULL OR valuation >= 0",
        )


def downgrade() -> None:
    with op.batch_alter_table("holdings") as batch_op:
        batch_op.drop_constraint("check_holding_valuation_nonnegative", type_="check")
        batch_op.drop_constraint("check_holding_nav_nonnegative", type_="check")
        batch_op.drop_constraint("check_holding_units_nonnegative", type_="check")
