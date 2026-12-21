import uuid

from decimal import Decimal
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    String,
    Integer,
    Date,
    DateTime,
    Numeric,
    ForeignKey,
    CheckConstraint,
    UniqueConstraint,
    Uuid,
    JSON,
    Index,
    func,
    text,
)

from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


# ==========================================
# REPORT MODEL
# ==========================================

class Report(Base):

    __tablename__ = "reports"
    __table_args__ = (
    CheckConstraint(
        "status IN ('RECEIVED', 'PROCESSING', 'COMPLETED', 'PARTIAL', 'FAILED')",
        name="check_report_status"
    ),
)

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    file_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True
    )

    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False
    )
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)

    investor_ref: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        index=True
    )

    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="RECEIVED"
    )

    jobs: Mapped[list["Job"]] = relationship(
        back_populates="report",
        cascade="all, delete-orphan"
    )

    holdings: Mapped[list["Holding"]] = relationship(
        back_populates="report",
        cascade="all, delete-orphan"
    )


# ==========================================
# JOB MODEL
# ==========================================

class Job(Base):

    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("reports.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="QUEUED"
    )

    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0
    )

    idempotency_key: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    duration_seconds: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 3),
        nullable=True,
    )

    items_total: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    items_processed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    items_failed: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    recovery_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    last_recovered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    claim_generation: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    error_code: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True
    )

    error_message: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True
    )

    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True
    )

    report: Mapped["Report"] = relationship(
        back_populates="jobs"
    )

    result: Mapped["Result | None"] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        uselist=False
    )

    __table_args__ = (

        CheckConstraint(
            "status IN ('PENDING', 'QUEUED', 'RUNNING', 'COMPLETED', 'PARTIAL', 'FAILED')",
            name="check_job_status"
        ),

        CheckConstraint(
            "attempts >= 0",
            name="check_job_attempts"
        ),

        CheckConstraint(
            "items_total >= 0 AND items_processed >= 0 AND items_failed >= 0 "
            "AND recovery_count >= 0 AND claim_generation >= 0",
            name="check_job_counts_nonnegative",
        ),

        UniqueConstraint("idempotency_key", name="uq_jobs_idempotency_key"),

    )


# ==========================================
# HOLDING MODEL
# ==========================================

class Holding(Base):

    __tablename__ = "holdings"
    __table_args__ = (
    CheckConstraint("opening_units IS NULL OR opening_units >= 0",
                    name="check_holding_opening_units_nonnegative"),
    CheckConstraint("closing_units IS NULL OR closing_units >= 0",
                    name="check_holding_units_nonnegative"),

    CheckConstraint("closing_nav IS NULL OR closing_nav >= 0",
                    name="check_holding_nav_nonnegative"),

    CheckConstraint("valuation IS NULL OR valuation >= 0",
                    name="check_holding_valuation_nonnegative"),
    Index("ix_holdings_amc_scheme_code", "amc", "scheme_code"),
)

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("reports.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    amc: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    scheme_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False
    )

    isin: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        index=True
    )

    scheme_code: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True
    )

    folio_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True
    )

    closing_units: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6),
        nullable=True
    )

    opening_units: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6),
        nullable=True
    )

    closing_nav: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6),
        nullable=True
    )

    valuation: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 2),
        nullable=True
    )

    as_of_date: Mapped[date | None] = mapped_column(
        Date,
        nullable=True
    )

    report: Mapped["Report"] = relationship(
        back_populates="holdings"
    )

    transactions: Mapped[list["Transaction"]] = relationship(
        back_populates="holding",
        cascade="all, delete-orphan"
    )


# ==========================================
# TRANSACTION MODEL
# ==========================================

class Transaction(Base):

    __tablename__ = "transactions"
    __table_args__ = (
    UniqueConstraint("holding_id", "dedupe_key", name="uq_transactions_holding_dedupe"),
    CheckConstraint(
        "nav IS NULL OR nav >= 0",
        name="check_transaction_nav_nonnegative"
    ),
    Index(
        "ix_transactions_holding_date",
        "holding_id",
        "txn_date"
    ),
)

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    holding_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("holdings.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    txn_date: Mapped[date] = mapped_column(
        Date,
        nullable=False
    )

    txn_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False
    )

    amount: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 2),
        nullable=True
    )

    units: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6),
        nullable=True
    )

    nav: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6),
        nullable=True
    )

    dedupe_key: Mapped[str] = mapped_column(
        String(64),
        nullable=False
    )

    holding: Mapped["Holding"] = relationship(
        back_populates="transactions"
    )


# ==========================================
# ARBITRAGE FUND MODEL
# ==========================================

class ArbitrageFund(Base):

    __tablename__ = "arbitrage_funds"
    __table_args__ = (
    CheckConstraint(
        "nav IS NULL OR nav >= 0",
        name="check_arbitrage_fund_nav_nonnegative"
    ),
    Index(
    "ix_arbitrage_funds_isin_nav_date",
    "isin",
    "nav_date"
),
    Index("ix_arbitrage_funds_amc_scheme_code", "amc", "scheme_code"),
)

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    amc: Mapped[str] = mapped_column(
        String(150),
        nullable=False
    )

    scheme_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False
    )

    isin: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        index=True
    )

    scheme_code: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True
    )

    nav: Mapped[Decimal | None] = mapped_column(
        Numeric(20, 6),
        nullable=True
    )

    nav_date: Mapped[date | None] = mapped_column(
        Date,
        nullable=True
    )

    source: Mapped[str] = mapped_column(
        String(100),
        nullable=False
    )

    loaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )


# ==========================================
# RESULT MODEL
# ==========================================

class Result(Base):

    __tablename__ = "results"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        unique=True
    )

    schema_version: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="1.0"
    )

    result_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )

    job: Mapped["Job"] = relationship(
        back_populates="result"
    )


# ==========================================
# CONFIG RULE MODEL
# ==========================================

class ConfigRule(Base):

    __tablename__ = "config_rules"

    key: Mapped[str] = mapped_column(
        String(100),
        primary_key=True
    )

    value: Mapped[str] = mapped_column(
        String(500),
        nullable=False
    )
