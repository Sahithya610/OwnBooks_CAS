"""Standalone website registry and read-only monitoring. No CAS or scheduler startup."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal, get_args
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.scraping import registry_session, router as registry_router
from app.api.scraping_access import monitoring_access
from app.scraping import analytics, data_quality, nav_freshness, monitoring_schemas as out, scheme_queries
from app.scraping.models import ScrapeRun, ScrapeTarget
from app.scraping.registry import MAX_PAGE_SIZE
from app.scraping.runtime_snapshot import STALE, read_snapshot
from app.scraping.settings import ScrapingConfigurationError


router = APIRouter(prefix="/scraping", tags=["Scraping monitoring"])


def read_session(session: Session = Depends(registry_session)):
    """Use the existing feature gate and scraping binding. Forbid PostgreSQL writes."""
    try:
        with session.begin(), session.no_autoflush:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            yield session
    except (HTTPException, RequestValidationError):
        raise
    except (SQLAlchemyError, ScrapingConfigurationError):
        raise HTTPException(503, "Scraping database unavailable") from None
    except Exception:
        raise HTTPException(500, "Monitoring report unavailable") from None


DB = Annotated[Session, Depends(read_session, scope="function")]


def clock() -> datetime:
    return datetime.now(timezone.utc)


Now = Annotated[datetime, Depends(clock)]


def pagination(page: int = Query(1, ge=1, le=2_147_483_647),
               page_size: int = Query(20, ge=1, le=MAX_PAGE_SIZE)) -> tuple[int, int]:
    return page, page_size


Paging = Annotated[tuple[int, int], Depends(pagination)]


@dataclass(frozen=True)
class Window:
    start: datetime | None
    end: datetime


def window(now: Now, period: Literal["24h", "7d", "30d", "all", "custom"] | None = None,
           start: datetime | None = None, end: datetime | None = None) -> Window:
    if start is not None or end is not None or period == "custom":
        if (period not in (None, "custom") or not start or not end or
                start.utcoffset() is None or end.utcoffset() is None or start >= end):
            raise HTTPException(422, "Provide an ordered pair of timezone-aware timestamps for a custom range")
        return Window(start.astimezone(timezone.utc), end.astimezone(timezone.utc))
    days = {"24h": 1, "7d": 7, "30d": 30}.get(period)
    return Window(now - timedelta(days=days) if days else None, now)


Period = Annotated[Window, Depends(window)]


def nav_filters(source_name: str | None = Query(None, min_length=1, max_length=255),
                source_identifier: str | None = Query(None, min_length=1, max_length=255),
                amc_name: str | None = Query(None, min_length=1),
                start_date: date | None = None, end_date: date | None = None) -> dict:
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, "Invalid observation date range")
    return dict(source=source_name, identifier=source_identifier, start=start_date, end=end_date,
                amc_name=amc_name)


Filters = Annotated[dict, Depends(nav_filters)]


def scheduler_state(db: Session, now: datetime):
    snapshot = read_snapshot(now)
    if snapshot.scheduler.last_slot is None:
        snapshot.scheduler.last_slot = db.scalar(select(func.max(ScrapeRun.scheduled_at)).where(
            ScrapeRun.execution_origin == "SCHEDULED", ScrapeRun.scheduled_at <= now))
    return snapshot


PAGES = {"page", "page_size"}
PERIOD = {"period", "start", "end"}
NAV = {"source_name", "source_identifier", "start_date", "end_date"}
ALLOWED = {
    "targets": PAGES | {"target_id", "is_active", "domain"},
    "runs": PAGES | PERIOD | {"run_id", "target_id", "status", "scheduled_retries", "origin"},
    "analytics": PAGES | PERIOD | {"target_id"},
    "nav": PAGES | NAV | PERIOD | {"resource", "status", "view", "amc_name", "granularity", "as_of_date"},
    "scheduler": set(),
    "workers": PAGES,
    "providers": PAGES | {"domain"},
}


def validate_keys(request: Request, allowed: set[str]) -> None:
    params = request.query_params
    if set(params) - allowed or len(params.multi_items()) != len(params):
        raise HTTPException(422, "Unsupported or repeated monitoring filter")
    if any(not value.strip() for value in params.values()):
        raise HTTPException(422, "Empty monitoring filter")


def worker_summary(db: Session, now: datetime, state: out.Scheduler) -> out.WorkerSummary:
    expired, missing = analytics.lease_alerts(db, now, state)
    return out.WorkerSummary(configured=state.configured_workers, busy=state.busy_workers,
                             idle=state.idle_workers, expired_leases=expired, missing_heartbeats=missing)


def provider_report(snapshot: out.Snapshot, paging: tuple[int, int], domain: str | None):
    rows = snapshot.providers
    page, size = paging
    if rows is not None:
        rows = [row for row in rows if not domain or row.domain == domain]
    return out.ProviderReport(
        scheduler_id=snapshot.scheduler.scheduler_id, sampled_at=snapshot.scheduler.sampled_at,
        providers=None if rows is None else analytics.page_of(rows[(page-1)*size:page*size], page, size, len(rows)),
    )


@router.get("/health", response_model=out.Health, responses={503: {"model": out.Health}})
def health(request: Request, db: DB, now: Now, response: Response):
    validate_keys(request, set())
    state = scheduler_state(db, now).scheduler
    workers = worker_summary(db, now, state)
    healthy = (
        state.state == "RUNNING" and state.owned is True and (state.backend_pid or 0) > 0
        and state.sampled_at and state.last_verified_at
        and timedelta(0) <= now - state.sampled_at <= STALE
        and timedelta(0) <= now - state.last_verified_at <= STALE
        and state.recovery_healthy and state.last_recovery_scan and state.recovery_interval
        and timedelta(0) <= now - state.last_recovery_scan <= timedelta(seconds=2 * state.recovery_interval + 20)
        and (state.active_consumers or 0) > 0 and state.active_consumers == state.configured_workers
        and not state.unexpected_consumer_exits and not workers.expired_leases and not workers.missing_heartbeats
    )
    if not healthy:
        response.status_code = 503
    return out.Health(status="healthy" if healthy else "degraded", database_available=True,
                      scheduler=state, workers=workers, expired_leases=workers.expired_leases,
                      missing_heartbeats=workers.missing_heartbeats)


@router.get("/monitoring", response_model=out.Overview)
def overview(request: Request, db: DB, now: Now, report: Period, paging: Paging,
             source_name: str | None = Query(None, min_length=1, max_length=255),
             domain: str | None = Query(None, min_length=1, max_length=255)):
    """Period applies to jobs and NAV dates. Domain filters providers, source_name filters NAV."""
    validate_keys(request, PAGES | PERIOD | {"source_name", "domain"})
    snapshot = scheduler_state(db, now)
    return out.Overview(
        as_of=now, start=report.start, end=report.end,
        targets=analytics.target_counts(db, now),
        executions=analytics.totals(db, report.start, report.end),
        reliability=analytics.reliability(db, *paging, report.start, report.end),
        workers=worker_summary(db, now, snapshot.scheduler),
        providers=provider_report(snapshot, paging, domain).providers,
        funds=nav_freshness.counts(db, now, source=source_name,
                                   start=report.start.date() if report.start else None,
                                   end=(report.end - timedelta(microseconds=1)).date() if report.start else None),
        scheduler=snapshot.scheduler, process_activity=snapshot.activity,
    )


financial = APIRouter(prefix="/scraping/monitoring", tags=["Scraping monitoring"])
TextFilter = Annotated[str | None, Query(min_length=1, max_length=512)]
SortOrder = Literal["asc", "desc"]


def unique_result(page: dict, resource: str):
    if not page["total"]:
        raise HTTPException(404, f"{resource} not found")
    if page["total"] > 1:
        raise HTTPException(409, f"Ambiguous {resource} identity. Specify source_name or exact spelling.")
    return page["items"][0]


@financial.get("/schemes", response_model=out.Page[out.Scheme])
def schemes(request: Request, db: DB, paging: Paging, source_name: TextFilter = None,
            source_identifier: TextFilter = None, search: TextFilter = None,
            isin: TextFilter = None, amc_name: TextFilter = None,
            category: TextFilter = None, sub_category: TextFilter = None,
            sort_by: Literal["scheme_name", "amc_name", "category", "source_identifier"] = "scheme_name",
            sort_order: SortOrder = "asc"):
    """Search scheme metadata. Provider and scheme code use exact equality."""
    validate_keys(request, PAGES | {"source_name", "source_identifier", "search", "isin",
                                    "amc_name", "category", "sub_category", "sort_by", "sort_order"})
    return scheme_queries.schemes(db, *paging, source_name=source_name, source_identifier=source_identifier,
                                  search=search, isin=isin, amc_name=amc_name, category=category,
                                  sub_category=sub_category, sort_by=sort_by, sort_order=sort_order)


@financial.get("/schemes/{source_identifier}", response_model=out.Scheme,
               responses={404: {"description": "Missing scheme"}, 409: {"description": "Multiple providers"}})
def scheme_detail(source_identifier: str, request: Request, db: DB, source_name: TextFilter = None):
    validate_keys(request, {"source_name"})
    if not source_identifier.strip() or len(source_identifier) > 512:
        raise HTTPException(422, "Invalid scheme identifier")
    return unique_result(scheme_queries.schemes(
        db, 1, 1, source_name=source_name, source_identifier=source_identifier
    ), "scheme")


@financial.get("/amcs", response_model=out.Page[out.AMC])
def amcs(request: Request, db: DB, paging: Paging, source_name: TextFilter = None,
         amc_name: TextFilter = None, search: TextFilter = None,
         sort_by: Literal["amc_name", "schemes", "nav_observations", "latest_observation_date"] = "amc_name",
         sort_order: SortOrder = "asc"):
    """Distribution uses the provider inventory before AMC filtering and pagination."""
    validate_keys(request, PAGES | {"source_name", "amc_name", "search", "sort_by", "sort_order"})
    return scheme_queries.amcs(db, *paging, source_name, amc_name, search, sort_by, sort_order)


@financial.get("/amcs/{amc_name}", response_model=out.AMCDetail,
               responses={404: {"description": "Missing AMC"}, 409: {"description": "Multiple providers"}})
def amc_detail(amc_name: str, request: Request, db: DB, paging: Paging,
               source_name: TextFilter = None, category_page: int = Query(1, ge=1, le=2147483647)):
    """Exact provider spelling keeps potentially distinct AMC labels separate."""
    validate_keys(request, PAGES | {"source_name", "category_page"})
    if not amc_name.strip() or len(amc_name) > 512:
        raise HTTPException(422, "Invalid AMC name")
    summary = unique_result(scheme_queries.amcs(db, 1, 1, source_name, amc_name, exact=True), "AMC")
    provider = summary["source_name"]
    return dict(**summary, associated_schemes=scheme_queries.schemes(
        db, *paging, source_name=provider, amc_name=amc_name, exact_amc=True
    ), category_distribution=scheme_queries.categories(db, provider, amc_name, category_page, paging[1]))


@financial.get("/metadata-syncs", response_model=out.Page[out.MetadataSyncReport],
               summary="List metadata synchronization attempts",
               responses={422: {"description": "Invalid monitoring filters or pagination"},
                          503: {"description": "Scraping database unavailable"}})
def metadata_syncs(request: Request, db: DB, paging: Paging, source_name: TextFilter = None,
                   status: out.SyncStatus | None = None, start_date: date | None = None,
                   end_date: date | None = None):
    """Newest first. Source and status are exact matches. Both dates include the
    entire UTC day of started_at. Duration is in seconds or null while running.
    Error summaries expose only known messages and aggregate reason counts.
    """
    validate_keys(request, PAGES | {"source_name", "status", "start_date", "end_date"})
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, "Invalid synchronization date range")
    return analytics.metadata_syncs(db, *paging, source_name, status, start_date, end_date)


@financial.get("/data-quality", response_model=out.DataQuality)
def quality(request: Request, db: DB, paging: Paging):
    """Inventory-wide counts with independently paged ISIN and AMC review groups."""
    validate_keys(request, PAGES)
    return data_quality.report(db, *paging)


@router.get("/monitoring/{resource}", response_model=out.Detail)
def detail(resource: out.Resource, request: Request, db: DB, now: Now, paging: Paging,
           report: Period, filters: Filters, target_id: UUID | None = None, run_id: UUID | None = None,
           domain: str | None = Query(None, min_length=1, max_length=255),
           is_active: bool | None = None, status: out.Status | out.Freshness | None = None,
           scheduled_retries: bool | None = None, origin: Literal["SCHEDULED", "LEGACY", "MANUAL"] | None = None,
           view: Literal["latest", "history"] | None = None,
           granularity: Literal["raw", "daily"] | None = None, as_of_date: date | None = None):
    """Select one resource. A NAV source and identifier imply history unless status or view selects latest.

    NAV periods use the UTC valuation dates touched by the reporting window.
    Explicit start_date and end_date narrow that range. A query resource, if supplied
    for NAV, must match the path.
    """
    validate_keys(request, ALLOWED[resource])
    if resource == "runs" and scheduled_retries is None:
        scheduled_retries = False
    if resource == "targets":
        if target_id is not None:
            validate_keys(request, {"target_id"})
            result = analytics.targets(db, now, 1, 1, target_id)
            if not result["items"]:
                raise HTTPException(404, "Website target not found")
            return result["items"][0]
        return out.Page[out.Target](**analytics.targets(db, now, *paging, active=is_active, domain=domain))

    if resource in {"runs", "analytics"}:
        if run_id is not None:
            validate_keys(request, {"run_id"})
            row = db.execute(select(ScrapeRun, ScrapeTarget).join(ScrapeTarget)
                             .where(ScrapeRun.id == run_id)).first()
            if not row:
                raise HTTPException(404, "Scrape run not found")
            return analytics.run_view(*row)
        if target_id and not db.scalar(select(ScrapeTarget.id).where(ScrapeTarget.id == target_id)):
            raise HTTPException(404, "Website target not found")
        if resource == "analytics":
            return out.Page[out.Reliability](**analytics.reliability(db, *paging, report.start, report.end, target_id))
        if status and status not in get_args(out.Status):
            raise HTTPException(422, "Invalid execution status")
        if scheduled_retries and (status not in (None, "PENDING") or origin not in (None, "SCHEDULED")):
            raise HTTPException(422, "Scheduled retries require pending scheduled runs")
        return out.Page[out.Run](**analytics.runs(db, *paging, report.start, report.end,
                                                  target_id, status, scheduled_retries, origin))

    if resource == "nav":
        if request.query_params.get("resource", "nav") != resource:
            raise HTTPException(422, "Resource must match the NAV path")
        if report.start is not None:
            # Match overview's [start, end) UTC window for date-only valuations.
            first = report.start.date()
            last = (report.end - timedelta(microseconds=1)).date()
            filters = dict(filters, start=max(first, filters["start"] or first),
                           end=min(last, filters["end"] or last))
        if as_of_date:
            if view == "history" or granularity or status or filters["start"] or filters["end"]:
                raise HTTPException(422, "As-of selects latest NAV without ranges, granularity or freshness")
            return out.Page[out.Fund](**nav_freshness.latest(db, now, *paging, as_of_date=as_of_date, **filters))
        if granularity and view == "latest":
            raise HTTPException(422, "Granularity requires history")
        if status and (view == "history" or granularity or status not in get_args(out.Freshness)):
            raise HTTPException(422, "Freshness status requires the latest NAV view")
        if granularity or view == "history" or (view is None and not status and filters["source"] and filters["identifier"]):
            return out.Page[out.Price](**nav_freshness.history(db, *paging, granularity=granularity or "raw", **filters))
        return out.Page[out.Fund](**nav_freshness.latest(db, now, *paging, freshness=status, **filters))

    if resource == "providers":
        result = provider_report(read_snapshot(now), paging, domain)
        result.persisted_nav = out.Page[out.PersistedNAV](**analytics.persisted_nav(db, *paging, domain))
        if result.providers is None and not result.persisted_nav.total:
            raise HTTPException(503, "Provider telemetry unavailable")
        return result
    snapshot = scheduler_state(db, now)
    if resource == "scheduler":
        return out.SchedulerReport(scheduler=snapshot.scheduler, executions=analytics.totals(db))
    return out.WorkerReport(scheduler=snapshot.scheduler, process_activity=snapshot.activity,
                            leases=analytics.workers(db, now, snapshot.scheduler, *paging))


app = FastAPI(title="Scraping operations")
app.include_router(registry_router)
app.include_router(financial, dependencies=[Depends(monitoring_access)])
app.include_router(router, dependencies=[Depends(monitoring_access)])


@app.get("/health", include_in_schema=False)
def api_health():
    """HTTP liveness independent of the optional scheduler and its telemetry."""
    return {"status": "alive"}


@app.exception_handler(StarletteHTTPException)
async def http_error(request, exc):
    if request.url.path == "/scraping/health" and exc.status_code == 503:
        return JSONResponse(status_code=503, content=out.Health(
            status="unavailable", database_available=False, scheduler=out.Scheduler(),
            expired_leases=None, missing_heartbeats=None,
        ).model_dump(mode="json"))
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)


def _registry_request(request: Request) -> bool:
    """Keep the registry's sanitized error responses on the shared application."""
    path = getattr(request.scope.get("route"), "path", "")
    return path == registry_router.prefix or path.startswith(registry_router.prefix + "/")


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    if _registry_request(request):
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})
    if any(tuple(error["loc"]) == ("path", "resource") for error in exc.errors()):
        return JSONResponse(status_code=404, content={"detail": "Monitoring resource not found"})
    return JSONResponse(status_code=422, content={"detail": "Invalid monitoring request"})


@app.exception_handler(Exception)
async def unavailable(request, exc):
    if _registry_request(request):
        return JSONResponse(status_code=500, content={"detail": "The request could not be processed"})
    return JSONResponse(status_code=500, content={"detail": "Monitoring report unavailable"})
