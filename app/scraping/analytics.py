"""Read-only SQL projections for runs, targets and job-level reporting."""

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import get_args
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import and_, case, extract, func, select
from sqlalchemy.orm import Session

from app.scraping import monitoring_schemas as out
from app.scraping.models import MetadataSync
from app.scraping.models import NAVObservation as N, ScrapeRun as R, ScrapeTarget as T
from app.scraping.monitoring import worker_label
from app.scraping.retry_policy import Category
from app.scraping.schedule_config import DEFAULT_SCHEDULE


def page_of(items, page: int, size: int, total: int) -> dict:
    return dict(items=items, page=page, page_size=size, total=total,
                total_pages=(total + size - 1) // size)


def paginate(db: Session, query, page: int, size: int, project=dict) -> dict:
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    offset = (page - 1) * size
    rows = db.execute(query.limit(size).offset(offset)).mappings() if offset < total else ()
    return page_of([project(row) for row in rows], page, size, total)


def window_page(db: Session, query, page: int, size: int, project=dict) -> dict:
    """Avoid running expensive grouped or ranked queries twice for nonempty pages."""
    statement = query.add_columns(func.count().over().label("_matched")).limit(size).offset((page - 1) * size)
    rows = [dict(row) for row in db.execute(statement).mappings()]
    total = rows[0]["_matched"] if rows else 0
    if not rows and page > 1:
        total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    for row in rows:
        del row["_matched"]
    return page_of([project(row) for row in rows], page, size, total)


def persisted_nav(db: Session, page: int, size: int, domain: str | None) -> dict:
    """Count retained observations separately from process-local request counters."""
    query = (
        select(
            N.source_name,
            func.count(R.id.distinct()).label("successful_runs"),
            func.count(R.id.distinct()).filter(R.execution_origin == "MANUAL").label("manual_runs"),
            func.count(N.source_identifier.distinct()).label("funds"),
            func.count(N.id).label("observations"),
            func.max(N.observation_date).label("latest_observation_date"),
            func.max(N.scraped_at).label("last_scraped_at"),
        )
        .select_from(N).join(R, R.id == N.scrape_run_id)
        .where(R.status == "SUCCESS").group_by(N.source_name).order_by(N.source_name)
    )
    if domain:
        query = query.join(T, T.id == R.target_id).where(T.domain == domain)
    return paginate(db, query, page, size)


def bounds(column, start, end):
    if start is not None:
        yield column >= start
    if end is not None:
        yield column < end


def utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def sync_summary(value: str | None) -> str | None:
    """Allow only the fixed labels and bounded reason counts emitted by synchronize()."""
    if not value:
        return None
    if value in ("Interrupted", "Metadata refresh failed"):
        return value
    reason = (r"(?:invalid_metadata|conflicting_feed_rows|absent_from_latest_feed|"
              r"isin_conflict|older_snapshot|missing_fund_house)=[1-9][0-9]{0,9}")
    if len(value) <= 256 and re.fullmatch(reason + r"(?:, " + reason + r"){0,5}", value):
        return value
    return "[redacted]"


def metadata_syncs(db: Session, page: int, size: int, source_name: str | None,
                   status: out.SyncStatus | None, start_date: date | None, end_date: date | None):
    """Filter by inclusive UTC start dates, keeping the timestamp column indexable."""
    start = datetime.combine(start_date, time.min, timezone.utc) if start_date else None
    end = (datetime.combine(end_date + timedelta(days=1), time.min, timezone.utc)
           if end_date and end_date < date.max else None)
    query = select(MetadataSync.__table__).where(*bounds(MetadataSync.started_at, start, end))
    if source_name:
        query = query.where(MetadataSync.source_name == source_name)
    if status:
        query = query.where(MetadataSync.status == status)

    def project(row):
        completed = row["completed_at"]
        duration = (utc(completed) - utc(row["started_at"])).total_seconds() if completed else None
        return dict(row, duration=duration, error_summary=sync_summary(row["error_summary"]))

    return paginate(db, query.order_by(MetadataSync.started_at.desc(), MetadataSync.id.desc()),
                    page, size, project)


def category(value):
    return value if value in Category._value2member_map_ else ("UNKNOWN" if value else None)


def message(error, failure, code):
    """Stored errors may contain URLs, SQL or provider payloads. Only render trusted fields."""
    if not error:
        return None
    label = category(failure) or "Execution error"
    return f"{label} (HTTP {code})" if code and 100 <= code <= 599 else label


def public_url(value: str) -> str:
    """Drop credentials, query and fragment even for legacy registry rows."""
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None:
            return url._replace(query="", fragment="").geturl()
    except ValueError:
        pass
    return "[redacted]"


def run_view(run: R, target: T) -> out.Run:
    return out.Run(
        run_id=run.id, target_id=target.id, company_name=target.company_name,
        domain=target.domain, execution_origin=run.execution_origin, status=run.status,
        scheduled_at=run.scheduled_at, started_at=run.started_at, completed_at=run.completed_at,
        response_code=run.response_code, failure_category=category(run.failure_category),
        error_message=message(run.error_message, run.failure_category, run.response_code),
        retry_count=run.retry_count, next_retry_at=run.next_retry_at, retry_deadline_at=run.retry_deadline_at,
        last_attempt_at=run.last_attempt_at, worker_id=worker_label(run.worker_id),
        last_heartbeat_at=run.last_heartbeat_at, lease_expires_at=run.lease_expires_at,
    )


def runs(db: Session, page: int, size: int, start=None, end=None, target_id=None,
         status=None, retries=False, origin=None) -> dict:
    query = select(R, T).join(T, R.target_id == T.id).where(*bounds(R.scheduled_at, start, end))
    if target_id:
        query = query.where(R.target_id == target_id)
    if status:
        query = query.where(R.status == status)
    if origin:
        query = query.where(R.execution_origin == origin)
    if retries:
        query = query.where(R.status == "PENDING", R.next_retry_at.is_not(None))
    return paginate(db, query.order_by(R.scheduled_at.desc(), R.id.desc()), page, size,
                    lambda row: run_view(row[R], row[T]))


def targets(db: Session, now: datetime, page: int, size: int, target_id: UUID | None = None,
            active: bool | None = None, domain: str | None = None) -> dict:
    """Indexed per-target lookups stay in a single bounded SQL statement."""
    criteria = []
    if target_id:
        criteria.append(T.id == target_id)
    if active is not None:
        criteria.append(T.is_active == active)
    if domain:
        criteria.append(T.domain == domain)
    total = db.scalar(select(func.count(T.id)).where(*criteria))

    def latest(column, *conditions):
        return (select(column).where(R.target_id == T.id, *conditions)
                .order_by(R.scheduled_at.desc(), R.id.desc()).limit(1).correlate(T).scalar_subquery())

    def maximum(column, *conditions):
        return select(func.max(column)).where(R.target_id == T.id, *conditions).correlate(T).scalar_subquery()

    error = R.error_message.is_not(None)
    query = (select(T, R, latest(R.response_code, R.response_code.is_not(None)),
                    latest(R.failure_category, error), latest(R.error_message, error),
                    latest(R.response_code, error),
                    maximum(R.completed_at, R.status == "FAILED"), maximum(R.completed_at, R.status == "SUCCESS"),
                    maximum(R.started_at), maximum(R.completed_at))
             .select_from(T).outerjoin(R, R.id == latest(R.id)).where(*criteria)
             .order_by(T.created_at.desc(), T.id).limit(size).offset((page - 1) * size))
    items = []
    for t, run, code, reason, error_text, failure_code, failed, success, started, completed in db.execute(query):
        until = t.suspended_until
        circuit = "CLOSED" if not until else ("OPEN" if utc(until) > now else "PROBE_ELIGIBLE")
        items.append(out.Target(
            target_id=t.id, company_name=t.company_name, domain=t.domain,
            website_url=public_url(t.website_url), is_active=t.is_active,
            latest_scheduled_at=run.scheduled_at if run else None, latest_started_at=started,
            latest_completed_at=completed, last_checked_at=t.last_checked_at,
            last_success_at=success or t.last_success_at, last_failed_at=failed,
            latest_execution=run_view(run, t) if run else None, last_response_code=code,
            last_failure_category=category(reason or t.last_failure_category),
            last_error_message=message(error_text, reason, failure_code),
            consecutive_failures=t.consecutive_failures, circuit_status=circuit, suspended_until=until,
        ))
    return page_of(items, page, size, total)


def aggregates(db: Session):
    seconds = (func.round((func.julianday(R.completed_at) - func.julianday(R.started_at)) * 86400, 3)
               if db.get_bind().dialect.name == "sqlite"
               else extract("epoch", R.completed_at - R.started_at))
    duration = case((and_(R.status.in_(("SUCCESS", "FAILED")), R.completed_at >= R.started_at), seconds))
    return [
        func.count(R.id).label("total_runs"),
        (func.count(R.started_at) + func.coalesce(func.sum(R.retry_count), 0)).label("attempts"),
        func.coalesce(func.sum(R.retry_count), 0).label("job_retries"),
        *(func.count(case((R.status == status, 1))).label(status.lower()) for status in get_args(out.Status)),
        func.avg(duration).label("average_seconds"), func.min(duration).label("minimum_seconds"),
        func.max(duration).label("maximum_seconds"),
        func.max(case((R.status == "SUCCESS", R.completed_at))).label("last_success_at"),
        func.max(case((R.status == "FAILED", R.completed_at))).label("last_failed_at"),
    ]


def rates(row) -> dict:
    values = dict(row)
    successful = values.pop("success")
    completed = successful + values["failed"]
    return dict(values, successful=successful, completed=completed,
                success_percent=round(100 * successful / completed, 2) if completed else None,
                failure_percent=round(100 * values["failed"] / completed, 2) if completed else None)


def totals(db: Session, start=None, end=None) -> out.Totals:
    query = select(*aggregates(db)).where(*bounds(R.scheduled_at, start, end))
    return out.Totals(**rates(db.execute(query).mappings().one()))


def reliability(db: Session, page: int, size: int, start, end, target_id=None) -> dict:
    criteria = [T.id == target_id] if target_id else []
    total = db.scalar(select(func.count(T.id)).where(*criteria))
    selected = (select(T.id, T.company_name, T.consecutive_failures).where(*criteria)
                .order_by(T.company_name, T.id).limit(size).offset((page - 1) * size).subquery())
    t = selected.c
    query = (select(t.id.label("target_id"), t.company_name, t.consecutive_failures, *aggregates(db))
             .select_from(selected).outerjoin(R, and_(R.target_id == t.id, *bounds(R.scheduled_at, start, end)))
             .group_by(t.id, t.company_name, t.consecutive_failures).order_by(t.company_name, t.id))
    return page_of([rates(row) for row in db.execute(query).mappings()], page, size, total)


def target_counts(db: Session, now: datetime) -> out.TargetCounts:
    total, active, suspended = db.execute(select(
        func.count(T.id), func.count(case((T.is_active.is_(True), 1))),
        func.count(case((T.suspended_until > now, 1))),
    )).one()
    return out.TargetCounts(total=total, active=active, inactive=total-active, suspended=suspended)


def lease_query(now: datetime, scheduler: out.Scheduler):
    interval = scheduler.heartbeat_seconds or DEFAULT_SCHEDULE.heartbeat_seconds
    lease = scheduler.lease_seconds or DEFAULT_SCHEDULE.lease_seconds
    missing = R.last_heartbeat_at.is_(None) | (R.last_heartbeat_at < now - timedelta(seconds=2*interval))
    expired = R.lease_expires_at <= now
    long = R.last_attempt_at < now - timedelta(seconds=lease)
    return select(R, missing.label("missing"), expired.label("expired"), long.label("long")).where(
        R.execution_origin == "SCHEDULED", R.status == "RUNNING")


def lease_alerts(db: Session, now: datetime, scheduler: out.Scheduler):
    leases = lease_query(now, scheduler).subquery()
    return db.execute(select(func.count().filter(leases.c.expired),
                             func.count().filter(leases.c.missing))).one()


def workers(db: Session, now: datetime, scheduler: out.Scheduler, page: int, size: int):
    def project(row):
        run = row[R]
        return out.Worker(worker_id=worker_label(run.worker_id), run_id=run.id, target_id=run.target_id,
                          heartbeat_at=run.last_heartbeat_at, expires_at=run.lease_expires_at,
                          duration_seconds=(now-utc(run.last_attempt_at)).total_seconds() if run.last_attempt_at else None,
                          retry_count=run.retry_count, missing_heartbeat=row.missing,
                          expired=row.expired, long_running=row.long)
    return paginate(db, lease_query(now, scheduler).order_by(R.lease_expires_at, R.id), page, size, project)
