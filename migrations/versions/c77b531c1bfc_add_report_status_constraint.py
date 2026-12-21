"""add report status constraint

Revision ID: c77b531c1bfc
Revises: 0195020c7491
Create Date: 2026-12-18 17:05:54.172971

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c77b531c1bfc'
down_revision: Union[str, Sequence[str], None] = '0195020c7491'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("reports") as batch_op:
        batch_op.create_check_constraint(
            "check_report_status",
            "status IN ('RECEIVED', 'PROCESSING', 'COMPLETED', 'PARTIAL', 'FAILED')",
        )


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch_op:
        batch_op.drop_constraint("check_report_status", type_="check")
