"""Website monitoring history, registered on the independent scraping Base."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean, CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Integer, Numeric, String, UniqueConstraint, Uuid, func, text, true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.scraping.db import ScrapingBase


class ScrapeTarget(ScrapingBase):
    __tablename__ = "scrape_targets"
    __table_args__ = (
        CheckConstraint("consecutive_failures >= 0", name="ck_target_failure_count"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    company_name: Mapped[str] = mapped_column(String(255))
    website_url: Mapped[str] = mapped_column(String)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), index=True
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failure_category: Mapped[str | None] = mapped_column(String(50))
    suspended_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    runs: Mapped[list["ScrapeRun"]] = relationship(
        back_populates="target", passive_deletes="all"
    )


class ScrapeRun(ScrapingBase):
    __tablename__ = "scrape_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED', 'RATE_LIMITED')",
            name="check_scrape_run_status",
        ),
        CheckConstraint("retry_count >= 0", name="check_scrape_run_retry_count"),
        UniqueConstraint("target_id", "scheduled_at", name="uq_scrape_run_slot"),
        # Referenced by the success-only observation foreign key.
        UniqueConstraint("id", "status", name="uq_scrape_run_id_status"),
        CheckConstraint("""execution_origin IN ('SCHEDULED', 'MANUAL', 'LEGACY')""", name="ck_scrape_run_execution_origin"),
        CheckConstraint("""(lease_token IS NULL AND lease_expires_at IS NULL AND worker_id IS NULL
 AND last_heartbeat_at IS NULL AND (status <> 'RUNNING' OR execution_origin <> 'SCHEDULED'))
OR (execution_origin = 'SCHEDULED' AND status = 'RUNNING'
 AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL
 AND worker_id IS NOT NULL AND length(trim(worker_id)) > 0
 AND last_heartbeat_at IS NOT NULL AND last_attempt_at IS NOT NULL
 AND started_at IS NOT NULL AND completed_at IS NULL
 AND retry_deadline_at IS NOT NULL AND retry_deadline_at > scheduled_at
 AND last_heartbeat_at >= last_attempt_at AND lease_expires_at > last_heartbeat_at)""", name="ck_scrape_run_lease"),
        CheckConstraint("""(execution_origin IN ('MANUAL', 'LEGACY') AND next_retry_at IS NULL AND retry_deadline_at IS NULL)
OR (execution_origin = 'SCHEDULED' AND (
 (status = 'PENDING' AND completed_at IS NULL AND (
   (next_retry_at IS NULL AND retry_deadline_at IS NULL AND retry_count = 0
    AND started_at IS NULL AND last_attempt_at IS NULL AND failure_category IS NULL
    AND error_message IS NULL)
   OR (next_retry_at IS NOT NULL AND retry_deadline_at IS NOT NULL
       AND next_retry_at < retry_deadline_at AND retry_deadline_at > scheduled_at
       AND started_at IS NOT NULL AND last_attempt_at IS NOT NULL AND next_retry_at > last_attempt_at
       AND failure_category IS NOT NULL AND length(trim(failure_category)) > 0
       AND error_message IS NOT NULL AND length(trim(error_message)) > 0)))
 OR (status <> 'PENDING' AND next_retry_at IS NULL
     AND (retry_deadline_at IS NULL OR retry_deadline_at > scheduled_at))))""", name="ck_scrape_run_retry"),
        Index("ix_scrape_run_due", "next_retry_at", "id",
              postgresql_where=text("execution_origin = 'SCHEDULED' AND status = 'PENDING' AND next_retry_at IS NOT NULL")),
        Index("ix_scrape_run_expiry", "lease_expires_at", "id",
              postgresql_where=text("execution_origin = 'SCHEDULED' AND status = 'RUNNING' AND lease_expires_at IS NOT NULL")),
        Index("ix_scrape_run_pending_slot", "scheduled_at", "id",
              postgresql_where=text("execution_origin = 'SCHEDULED' AND status = 'PENDING'")),
    )

    execution_origin: Mapped[str] = mapped_column(String(16))
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    target_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("scrape_targets.id", ondelete="RESTRICT")
    )
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING", server_default="PENDING", index=True
    )
    response_code: Mapped[int | None] = mapped_column(Integer)
    error_message: Mapped[str | None] = mapped_column(String(2000))
    retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_category: Mapped[str | None] = mapped_column(String(50))
    worker_id: Mapped[str | None] = mapped_column(String(128))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    target: Mapped[ScrapeTarget] = relationship(back_populates="runs")
    observations: Mapped[list["FundObservation"]] = relationship(
        back_populates="run", passive_deletes="all"
    )
    nav_observations: Mapped[list["NAVObservation"]] = relationship(
        back_populates="run", passive_deletes="all"
    )


class FundObservation(ScrapingBase):
    __tablename__ = "fund_observations"
    __table_args__ = (
        CheckConstraint("closing_units >= 0", name="check_observation_closing_units"),
        # A CHECK alone cannot inspect another table. Pin the referenced
        # status to SUCCESS, including for inserts made outside the ORM.
        CheckConstraint("run_status = 'SUCCESS'", name="check_observation_success"),
        ForeignKeyConstraint(
            ["scrape_run_id", "run_status"], ["scrape_runs.id", "scrape_runs.status"],
            name="fk_observation_successful_run", ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    scrape_run_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    run_status: Mapped[str] = mapped_column(String(20), server_default="SUCCESS")
    fund_name: Mapped[str] = mapped_column(String(255), index=True)
    observation_date: Mapped[date] = mapped_column(Date, index=True)
    closing_units: Mapped[Decimal] = mapped_column(Numeric(20, 6))
    scraped_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    run: Mapped[ScrapeRun] = relationship(back_populates="observations")


class FundScheme(ScrapingBase):
    """Current provider metadata, independent of historical prices."""

    __tablename__ = "fund_schemes"
    __table_args__ = (
        UniqueConstraint("source_name", "source_identifier", name="uq_fund_scheme_source"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    source_name: Mapped[str] = mapped_column(String)
    source_identifier: Mapped[str] = mapped_column(String)
    scheme_name: Mapped[str] = mapped_column(String)
    amc_name: Mapped[str | None] = mapped_column(String, index=True)
    isin: Mapped[str | None] = mapped_column(String)
    category: Mapped[str | None] = mapped_column(String)
    sub_category: Mapped[str | None] = mapped_column(String)
    metadata_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class NAVObservation(ScrapingBase):
    """A price snapshot. Historical fund_observations continue to represent units."""

    __tablename__ = "nav_observations"
    __table_args__ = (
        # PostgreSQL orders numeric NaN above finite values. The column supplies
        # the literal's numeric type without PostgreSQL-only cast syntax in SQLite.
        CheckConstraint("closing_nav >= 0 AND closing_nav <> 'NaN'", name="check_nav_nonnegative"),
        CheckConstraint("run_status = 'SUCCESS'", name="check_nav_success"),
        ForeignKeyConstraint(
            ["scrape_run_id", "run_status"], ["scrape_runs.id", "scrape_runs.status"],
            name="fk_nav_successful_run", ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    scrape_run_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    run_status: Mapped[str] = mapped_column(String(20), server_default="SUCCESS")
    fund_name: Mapped[str] = mapped_column(String)
    observation_date: Mapped[date] = mapped_column(Date, index=True)
    closing_nav: Mapped[Decimal] = mapped_column(Numeric(24, 10))
    scraped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_name: Mapped[str] = mapped_column(String)
    source_identifier: Mapped[str] = mapped_column(String, index=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    run: Mapped[ScrapeRun] = relationship(back_populates="nav_observations")


class MetadataSync(ScrapingBase):
    """One MFNAV metadata attempt, independent of price collection runs."""

    __tablename__ = "metadata_syncs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('RUNNING', 'SUCCESS', 'PARTIAL', 'FAILED')",
            name="ck_metadata_sync_status",
        ),
        CheckConstraint(
            "feed_record_count >= 0 AND inserted >= 0 AND updated >= 0 "
            "AND unchanged >= 0 AND unresolved_count >= 0",
            name="ck_metadata_sync_counts",
        ),
        CheckConstraint(
            "completed_at IS NULL OR completed_at >= started_at",
            name="ck_metadata_sync_timestamps",
        ),
        CheckConstraint(
            "(status = 'RUNNING' AND completed_at IS NULL) OR "
            "(status IN ('SUCCESS', 'PARTIAL', 'FAILED') AND completed_at IS NOT NULL)",
            name="ck_metadata_sync_completion",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    source_name: Mapped[str] = mapped_column(String)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String)
    feed_record_count: Mapped[int] = mapped_column(default=0)
    inserted: Mapped[int] = mapped_column(default=0)
    updated: Mapped[int] = mapped_column(default=0)
    unchanged: Mapped[int] = mapped_column(default=0)
    unresolved_count: Mapped[int] = mapped_column(default=0)
    error_summary: Mapped[str | None] = mapped_column(String)
