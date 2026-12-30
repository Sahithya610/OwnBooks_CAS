"""Public monitoring contracts. Never serialize ORM objects or raw exceptions."""

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, field_validator, model_validator

Status = Literal["PENDING", "RUNNING", "SUCCESS", "FAILED", "SKIPPED", "RATE_LIMITED"]
Freshness = Literal["AVAILABLE", "RECENT", "DELAYED", "MISSING", "STALE", "NOT_YET_EXPECTED"]
T = TypeVar("T")


class Report(BaseModel):
    @field_validator("*", mode="after")
    @classmethod
    def utc(cls, value):
        # SQLite fixtures store UTC without offsets. PostgreSQL returns aware instants.
        if isinstance(value, datetime):
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return value


class Page(BaseModel, Generic[T]):
    items: list[T]
    page: int
    page_size: int
    total: int
    total_pages: int


SyncStatus = Literal["RUNNING", "SUCCESS", "PARTIAL", "FAILED"]


class MetadataSyncReport(Report):
    """One attempt. Duration is elapsed seconds, null while running."""

    id: UUID
    source_name: str
    status: SyncStatus
    started_at: datetime
    completed_at: datetime | None
    duration: float | None
    feed_record_count: int
    inserted: int
    updated: int
    unchanged: int
    unresolved_count: int
    error_summary: str | None


class Run(Report):
    run_id: UUID
    target_id: UUID
    company_name: str
    domain: str
    execution_origin: str
    status: Status
    scheduled_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    response_code: int | None
    failure_category: str | None
    error_message: str | None
    retry_count: int
    next_retry_at: datetime | None
    retry_deadline_at: datetime | None
    last_attempt_at: datetime | None
    worker_id: str | None
    last_heartbeat_at: datetime | None
    lease_expires_at: datetime | None


class Target(Report):
    target_id: UUID
    company_name: str
    website_url: str
    domain: str
    is_active: bool
    last_checked_at: datetime | None
    latest_scheduled_at: datetime | None
    latest_started_at: datetime | None
    latest_completed_at: datetime | None
    last_success_at: datetime | None
    last_failed_at: datetime | None
    latest_execution: Run | None
    last_response_code: int | None
    last_failure_category: str | None
    last_error_message: str | None
    consecutive_failures: int
    circuit_status: Literal["CLOSED", "OPEN", "PROBE_ELIGIBLE"]
    suspended_until: datetime | None


class Totals(Report):
    total_runs: int
    attempts: int
    successful: int
    failed: int
    skipped: int
    rate_limited: int
    pending: int
    running: int
    completed: int
    success_percent: float | None
    failure_percent: float | None
    average_seconds: float | None
    maximum_seconds: float | None
    minimum_seconds: float | None
    job_retries: int
    last_success_at: datetime | None
    last_failed_at: datetime | None


class Reliability(Totals):
    target_id: UUID
    company_name: str
    consecutive_failures: int


class AMC(Report):
    source_name: str
    amc_name: str
    schemes: int
    schemes_with_nav: int
    nav_observations: int
    latest_observation_date: date | None
    metadata_completeness_percent: Decimal
    distribution_percent: Decimal


class SchemeMetadata(Report):
    """Latest known provider labels, independent of the NAV valuation date."""
    scheme_name: str | None = None
    amc_name: str | None = None
    isin: str | None = None
    category: str | None = None
    sub_category: str | None = None
    metadata_fetched_at: datetime | None = None


class Scheme(SchemeMetadata):
    source_name: str
    source_identifier: str
    scheme_name: str
    metadata_fetched_at: datetime


class CategoryCount(Report):
    category: str | None
    schemes: int


class AMCDetail(AMC):
    associated_schemes: Page[Scheme]
    category_distribution: Page[CategoryCount]


class ISINIssue(Report):
    isin: str
    schemes: int
    distinct_amcs: int
    within_amc: bool
    across_amcs: bool
    missing_amc: int


class NamingIssue(Report):
    comparison_key: str
    spellings: int
    first_label: str
    last_label: str
    case_variation: bool
    whitespace_variation: bool


class DataQuality(Report):
    total_schemes: int
    total_amcs: int
    total_nav_observations: int
    missing: dict[str, int]
    blank: dict[str, int]
    duplicate_provider_identifiers: int
    duplicate_isins: Page[ISINIssue]
    repeated_isins_within_amc: int
    repeated_isins_across_amcs: int
    amc_variations: Page[NamingIssue]
    unlinked_nav: int
    missing_nav_identifiers: int
    negative_nav: int
    nonfinite_nav: int
    invalid_run_links: int
    repeated_valuation_groups: int
    repeated_retrievals: int
    duplicate_snapshot_rows: int
    failed_collection_runs: int
    schemes_without_nav: int
    latest_observation_date: date | None
    coverage_percent: dict[str, Decimal | None]
    indicators: list[str]


class Price(SchemeMetadata):
    id: UUID
    scrape_run_id: UUID
    source_name: str
    source_identifier: str
    fund_name: str
    observation_date: date
    closing_nav: Decimal
    scraped_at: datetime
    source_updated_at: datetime | None


class Fund(SchemeMetadata):
    current_nav: Decimal | None = None
    current_observation_date: date | None = None
    previous_nav: Decimal | None = None
    absolute_change: Decimal | None = None
    percentage_change: Decimal | None = None
    as_of_date: date | None = None
    exact_match: bool | None = None
    source_name: str
    source_identifier: str
    fund_name: str
    observation_date: date | None
    closing_nav: Decimal | None
    scraped_at: datetime | None
    source_updated_at: datetime | None
    previous_observation_date: date | None
    observation_count: int
    expected_date: date | None
    freshness: Freshness | None


class Scheduler(Report):
    state: Literal["UNAVAILABLE", "NOT_STARTED", "RUNNING", "STOPPING", "STOPPED",
                   "UNEXPECTED_TERMINATION", "OWNERSHIP_LOST", "UNRESPONSIVE"] = "UNAVAILABLE"
    scheduler_id: UUID | None = None
    sampled_at: datetime | None = None
    started_at: datetime | None = None
    owned: StrictBool | None = None
    backend_pid: StrictInt | None = None
    last_verified_at: datetime | None = None
    last_recovery_scan: datetime | None = None
    last_slot: datetime | None = None
    next_slot: datetime | None = None
    queue_size: int | None = None
    queue_capacity: int | None = None
    queue_utilization_percent: float | None = None
    active_consumers: int | None = None
    configured_workers: int | None = None
    worker_id: str | None = None
    busy_workers: int | None = None
    idle_workers: int | None = None
    unexpected_consumer_exits: int | None = None
    shutdown_reason: Literal["DEPLOYMENT_SHUTDOWN", "INTERNAL_TASK_FAILURE", "OWNERSHIP_LOST"] | None = None
    recovery_interval: float | None = None
    recovery_healthy: bool | None = None
    heartbeat_seconds: float | None = None
    lease_seconds: int | None = None

    @model_validator(mode="after")
    def normalize_ownership(self):
        if self.state in {"UNAVAILABLE", "UNRESPONSIVE", "NOT_STARTED"}:
            self.owned = None
        elif self.state not in {"RUNNING", "STOPPING"}:
            self.owned = False
        elif self.owned and (not self.backend_pid or self.backend_pid < 1
                             or not self.sampled_at or not self.last_verified_at):
            self.owned = None
        if self.owned is not True:
            self.backend_pid = None
        return self


class SchedulerReport(BaseModel):
    scheduler: Scheduler
    executions: Totals


class Worker(Report):
    worker_id: str
    run_id: UUID
    target_id: UUID
    heartbeat_at: datetime | None
    expires_at: datetime | None
    duration_seconds: float | None
    retry_count: int
    missing_heartbeat: bool
    expired: bool
    long_running: bool


class Activity(BaseModel):
    successful: int = 0
    failed: int = 0
    job_retries: int = 0
    interruptions: int = 0
    stale_writes: int = 0
    recovered: int = 0
    circuit_activations: int = 0
    recovery_errors: int = 0
    last_recovery_error_at: datetime | None = None


class WorkerReport(BaseModel):
    scheduler: Scheduler
    leases: Page[Worker]
    process_activity: Activity | None


class Provider(BaseModel):
    domain: str
    provider: str
    requests: int
    successful: int
    failed: int
    cancelled: int
    http_429: int
    http_5xx: int
    http_retries: int
    retry_after_count: int
    retry_after_seconds: float | None
    cooldown_seconds: float | None
    cooldown_active: bool
    deferrals: int
    concurrent: int
    average_seconds: float | None


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scheduler: Scheduler
    activity: Activity | None = None
    providers: list[Provider] | None = None


class PersistedNAV(Report):
    source_name: str
    successful_runs: int
    manual_runs: int
    funds: int
    observations: int
    latest_observation_date: date
    last_scraped_at: datetime


class ProviderReport(BaseModel):
    scope: Literal["scheduler_process"] = "scheduler_process"
    scheduler_id: UUID | None
    sampled_at: datetime | None
    providers: Page[Provider] | None
    persisted_nav: Page[PersistedNAV] | None = None


class WorkerSummary(BaseModel):
    configured: int | None
    busy: int | None
    idle: int | None
    expired_leases: int
    missing_heartbeats: int


class Health(BaseModel):
    # A generated placeholder combining the first enum member with PID 0
    # would contradict the health policy in the interactive documentation.
    model_config = ConfigDict(json_schema_extra={"example": {
        "status": "degraded", "database_available": True,
        "scheduler": {"state": "UNAVAILABLE", "owned": None, "backend_pid": None},
        "expired_leases": 0, "missing_heartbeats": 0,
        "workers": {"configured": None, "busy": None, "idle": None,
                    "expired_leases": 0, "missing_heartbeats": 0},
    }})
    status: Literal["healthy", "degraded", "unavailable"]
    database_available: bool
    scheduler: Scheduler
    expired_leases: int | None
    missing_heartbeats: int | None
    workers: WorkerSummary | None = None


class TargetCounts(BaseModel):
    total: int
    active: int
    inactive: int
    suspended: int


class Overview(Report):
    as_of: datetime
    start: datetime | None
    end: datetime
    targets: TargetCounts
    reliability: Page[Reliability]
    workers: WorkerSummary
    providers: Page[Provider] | None
    provider_scope: Literal["scheduler_process"] = "scheduler_process"
    executions: Totals
    funds: dict[str, int]
    scheduler: Scheduler
    process_activity: Activity | None
    circuit_activations_in_period: int | None = None


Resource = Literal["targets", "runs", "analytics", "nav", "scheduler", "workers", "providers"]
Detail = (Target | Run | Page[Target] | Page[Run] | Page[Reliability] | Page[Fund]
          | Page[Price] | SchedulerReport | WorkerReport | ProviderReport)
