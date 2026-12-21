"""make holdings and transaction keys snapshot-safe

Revision ID: 7f4c2d9a1b60
Revises: 2c812cc180a9
Create Date: 2026-12-19

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7f4c2d9a1b60"
down_revision: Union[str, Sequence[str], None] = "2c812cc180a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_UNIQUE_NAMING = {"uq": "uq_%(table_name)s_%(column_0_name)s"}


def upgrade() -> None:
    op.add_column(
        "holdings",
        sa.Column("opening_units", sa.Numeric(precision=20, scale=6), nullable=True),
    )
    with op.batch_alter_table("holdings") as batch_op:
        batch_op.create_check_constraint(
            "check_holding_opening_units_nonnegative",
            "opening_units IS NULL OR opening_units >= 0",
        )

    # Hashes remain indexed for duplicate lookup, but repeated uploads are
    # retained as distinct report snapshots.
    op.drop_index("ix_reports_file_hash", table_name="reports")
    op.create_index("ix_reports_file_hash", "reports", ["file_hash"], unique=False)

    bind = op.get_bind()
    inspector = sa.inspect(bind)
    old_unique_name = next(
        (
            constraint["name"]
            for constraint in inspector.get_unique_constraints("transactions")
            if constraint.get("column_names") == ["dedupe_key"]
        ),
        None,
    )
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(
            "transactions", naming_convention=_UNIQUE_NAMING
        ) as batch_op:
            # SQLite's original single-column UNIQUE may be unnamed. The batch
            # naming convention gives that reflected constraint a stable name.
            batch_op.drop_constraint("uq_transactions_dedupe_key", type_="unique")
            batch_op.create_unique_constraint(
                "uq_transactions_holding_dedupe", ["holding_id", "dedupe_key"]
            )
    else:
        if old_unique_name is None:
            raise RuntimeError("Could not locate the existing transaction dedupe constraint")
        with op.batch_alter_table("transactions") as batch_op:
            batch_op.drop_constraint(old_unique_name, type_="unique")
            batch_op.create_unique_constraint(
                "uq_transactions_holding_dedupe", ["holding_id", "dedupe_key"]
            )

    op.create_index(
        "ix_holdings_amc_scheme_code", "holdings", ["amc", "scheme_code"], unique=False
    )
    op.create_index(
        "ix_arbitrage_funds_amc_scheme_code",
        "arbitrage_funds",
        ["amc", "scheme_code"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    duplicate_key = bind.execute(
        sa.text(
            "SELECT dedupe_key FROM transactions "
            "GROUP BY dedupe_key HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate_key is not None:
        raise RuntimeError(
            "Cannot restore globally unique transaction keys: duplicate keys "
            "exist across holding snapshots"
        )

    op.drop_index("ix_arbitrage_funds_amc_scheme_code", table_name="arbitrage_funds")
    op.drop_index("ix_holdings_amc_scheme_code", table_name="holdings")

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(
            "transactions", naming_convention=_UNIQUE_NAMING
        ) as batch_op:
            batch_op.drop_constraint("uq_transactions_holding_dedupe", type_="unique")
            batch_op.create_unique_constraint("uq_transactions_dedupe_key", ["dedupe_key"])
    else:
        with op.batch_alter_table("transactions") as batch_op:
            batch_op.drop_constraint("uq_transactions_holding_dedupe", type_="unique")
            batch_op.create_unique_constraint("uq_transactions_dedupe_key", ["dedupe_key"])

    op.drop_index("ix_reports_file_hash", table_name="reports")
    op.create_index("ix_reports_file_hash", "reports", ["file_hash"], unique=True)

    with op.batch_alter_table("holdings") as batch_op:
        batch_op.drop_constraint(
            "check_holding_opening_units_nonnegative", type_="check"
        )
        batch_op.drop_column("opening_units")
