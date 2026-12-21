"""initial database schema

Revision ID: e0275c35e243
Revises:
Create Date: 2026-12-18 16:15:56.912456

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e0275c35e243'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the original schema, before the later additive revisions."""
    op.create_table(
        'reports',
        sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('file_hash', sa.String(length=64), nullable=False),
        sa.Column('filename', sa.String(length=255), nullable=False),
        sa.Column('investor_ref', sa.String(length=100), nullable=False),
        sa.Column('received_at', sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_reports_file_hash', 'reports', ['file_hash'], unique=True)
    op.create_index('ix_reports_investor_ref', 'reports', ['investor_ref'], unique=False)

    op.create_table(
        'jobs',
        sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('report_id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('error_code', sa.String(length=100), nullable=True),
        sa.Column('error_message', sa.String(length=500), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')",
            name='check_job_status',
        ),
        sa.CheckConstraint('attempts >= 0', name='check_job_attempts'),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_jobs_report_id', 'jobs', ['report_id'], unique=False)

    op.create_table(
        'holdings',
        sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('report_id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('amc', sa.String(length=150), nullable=False),
        sa.Column('scheme_name', sa.String(length=255), nullable=False),
        sa.Column('isin', sa.String(length=20), nullable=True),
        sa.Column('scheme_code', sa.String(length=50), nullable=True),
        sa.Column('folio_hash', sa.String(length=64), nullable=True),
        sa.Column('closing_units', sa.Numeric(precision=20, scale=6), nullable=True),
        sa.Column('closing_nav', sa.Numeric(precision=20, scale=6), nullable=True),
        sa.Column('valuation', sa.Numeric(precision=20, scale=2), nullable=True),
        sa.Column('as_of_date', sa.Date(), nullable=True),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_holdings_report_id', 'holdings', ['report_id'], unique=False)
    op.create_index('ix_holdings_isin', 'holdings', ['isin'], unique=False)

    op.create_table(
        'transactions',
        sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('holding_id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('txn_date', sa.Date(), nullable=False),
        sa.Column('txn_type', sa.String(length=50), nullable=False),
        sa.Column('amount', sa.Numeric(precision=20, scale=2), nullable=True),
        sa.Column('units', sa.Numeric(precision=20, scale=6), nullable=True),
        sa.Column('nav', sa.Numeric(precision=20, scale=6), nullable=True),
        sa.Column('dedupe_key', sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(['holding_id'], ['holdings.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('dedupe_key'),
    )
    op.create_index('ix_transactions_holding_id', 'transactions', ['holding_id'], unique=False)

    op.create_table(
        'arbitrage_funds',
        sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('amc', sa.String(length=150), nullable=False),
        sa.Column('scheme_name', sa.String(length=255), nullable=False),
        sa.Column('isin', sa.String(length=20), nullable=True),
        sa.Column('scheme_code', sa.String(length=50), nullable=True),
        sa.Column('nav', sa.Numeric(precision=20, scale=6), nullable=True),
        sa.Column('nav_date', sa.Date(), nullable=True),
        sa.Column('source', sa.String(length=100), nullable=False),
        sa.Column('loaded_at', sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_arbitrage_funds_isin', 'arbitrage_funds', ['isin'], unique=False)

    op.create_table(
        'results',
        sa.Column('id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('job_id', sa.Uuid(as_uuid=True), nullable=False),
        sa.Column('schema_version', sa.String(length=20), nullable=False),
        sa.Column('result_json', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['job_id'], ['jobs.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('job_id'),
    )

    op.create_table(
        'config_rules',
        sa.Column('key', sa.String(length=100), nullable=False),
        sa.Column('value', sa.String(length=500), nullable=False),
        sa.PrimaryKeyConstraint('key'),
    )


def downgrade() -> None:
    """Drop the original schema in dependency order."""
    op.drop_table('config_rules')
    op.drop_table('results')
    op.drop_index('ix_arbitrage_funds_isin', table_name='arbitrage_funds')
    op.drop_table('arbitrage_funds')
    op.drop_index('ix_transactions_holding_id', table_name='transactions')
    op.drop_table('transactions')
    op.drop_index('ix_holdings_isin', table_name='holdings')
    op.drop_index('ix_holdings_report_id', table_name='holdings')
    op.drop_table('holdings')
    op.drop_index('ix_jobs_report_id', table_name='jobs')
    op.drop_table('jobs')
    op.drop_index('ix_reports_investor_ref', table_name='reports')
    op.drop_index('ix_reports_file_hash', table_name='reports')
    op.drop_table('reports')
