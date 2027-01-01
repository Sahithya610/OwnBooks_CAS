"""Offline report and HTTP contracts. Run with --noconftest and no external services."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import scraping_monitoring as api
from app.api.scraping import registry_session
from app.api.scraping_access import ScrapingAccess, trusted_scraping_access
from app.scraping.db import ScrapingBase
from app.scraping.models import FundScheme, NAVObservation, ScrapeRun, ScrapeTarget
from app.scraping.monitoring_schemas import Scheduler, Snapshot
from app.scraping.nav_freshness import PublicationPolicy

NOW = datetime(2026, 12, 29, 19, tzinfo=timezone.utc)
OVERVIEW = "/scraping/monitoring"
BASE = OVERVIEW + "/"
SECRET = "private-credential"


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.delenv("SCRAPING_MONITOR_DIR", raising=False)
    monkeypatch.delenv("SCRAPING_NAV_POLICIES", raising=False)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    ScrapingBase.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    def session():
        with sessions() as db:
            yield db

    monkeypatch.setitem(api.app.dependency_overrides, registry_session, session)
    monkeypatch.setitem(api.app.dependency_overrides, trusted_scraping_access,
                        lambda: ScrapingAccess(monitor=True))
    monkeypatch.setitem(api.app.dependency_overrides, api.clock, lambda: NOW)
    try:
        with TestClient(api.app) as http:
            yield http, sessions, engine
    finally:
        engine.dispose()


def target(db, name="A", **settings):
    t = ScrapeTarget(company_name=name, website_url=f"https://{name.lower()}.invalid/nav?key={SECRET}",
                     domain=f"{name.lower()}.invalid", **settings)
    db.add(t)
    db.flush()
    return t


def run(db, t, status, ago, seconds=None, **fields):
    slot = NOW - timedelta(hours=ago)
    row = ScrapeRun(target_id=t.id, scheduled_at=slot, status=status, execution_origin="SCHEDULED",
                    started_at=fields.pop("started_at", slot if seconds is not None else None),
                    completed_at=slot + timedelta(seconds=seconds) if seconds is not None else None,
                    **fields)
    db.add(row)
    db.flush()
    return row


def test_empty_and_unavailable(reports):
    http, _, _ = reports
    report = http.get(OVERVIEW).json()
    assert report["targets"]["total"] == report["funds"]["total"] == 0
    assert report["executions"]["success_percent"] is None
    assert report["executions"]["average_seconds"] is None
    assert report["process_activity"] is None
    assert report["providers"] is None
    assert http.get(BASE + "providers").status_code == 503
    assert http.get("/scraping/health").status_code == 503
    for path in ("runs", "analytics", "targets", "nav?view=history", "nav?view=latest", "metadata-syncs"):
        assert http.get(BASE + path).json()["items"] == []
    for path in (f"runs?run_id={uuid4()}", f"targets?target_id={uuid4()}", f"runs?target_id={uuid4()}"):
        assert http.get(BASE + path).status_code == 404


def test_rates_retry_identity_filters_and_redaction(reports):
    http, sessions, _ = reports
    with sessions.begin() as db:
        t = target(db, consecutive_failures=2, suspended_until=NOW+timedelta(hours=1))
        target(db, "B", is_active=False)
        run(db, t, "SUCCESS", 4, 10, retry_count=2)
        failed = run(db, t, "FAILED", 3, 30, failure_category="TIMEOUT",
                     error_message=SECRET, response_code=504)
        run(db, t, "SKIPPED", 2)
        run(db, t, "PENDING", 1)
        run(db, t, "SUCCESS", 48, 80)
    summary = http.get(OVERVIEW + "?period=24h").json()
    assert summary["targets"] == dict(total=2, active=1, inactive=1, suspended=1)
    metrics = summary["executions"]
    assert metrics["total_runs"] == 4 and metrics["attempts"] == 4
    assert metrics["job_retries"] == 2 and metrics["completed"] == 2
    assert metrics["success_percent"] == metrics["failure_percent"] == 50
    assert metrics["average_seconds"] == 20
    assert (metrics["minimum_seconds"], metrics["maximum_seconds"]) == (10, 30)
    first, second = http.get(BASE + "analytics?period=24h").json()["items"]
    assert summary["reliability"]["items"] == [first, second]
    assert summary["workers"]["expired_leases"] == 0
    assert http.get(BASE + f"analytics?target_id={t.id}").json()["total"] == 1
    assert all(first[k] == v for k, v in metrics.items())
    assert second["total_runs"] == 0 and second["success_percent"] is None
    assert http.get(BASE + "analytics?period=7d").json()["items"][0]["total_runs"] == 5
    result = http.get(BASE + f"targets?target_id={t.id}")
    assert SECRET not in result.text
    row = result.json()
    assert row["latest_execution"]["status"] == "PENDING"
    assert row["last_response_code"] == 504 and row["circuit_status"] == "OPEN"
    assert row["last_failure_category"] == "TIMEOUT" and row["last_failed_at"]
    assert http.get(BASE + "targets?is_active=false").json()["total"] == 1
    assert http.get(BASE + f"runs?target_id={t.id}&status=FAILED").json()["total"] == 1
    response = http.get(BASE + f"runs?run_id={failed.id}")
    assert response.json()["error_message"] == "TIMEOUT (HTTP 504)"
    assert SECRET not in response.text
    assert http.get(BASE + "runs?status=PENDING").json()["total"] == 1


def test_retry_and_worker_alerts(reports):
    http, sessions, _ = reports
    with sessions.begin() as db:
        t = target(db)
        slot = NOW - timedelta(minutes=10)
        db.add(ScrapeRun(target_id=t.id, scheduled_at=slot, started_at=slot,
                         execution_origin="SCHEDULED", status="PENDING",
                         last_attempt_at=slot, next_retry_at=NOW+timedelta(minutes=1),
                         retry_deadline_at=NOW+timedelta(minutes=5), failure_category="NETWORK",
                         error_message=SECRET))
        active = run(db, t, "RUNNING", 1, lease_token=uuid4(), worker_id=SECRET,
                     last_attempt_at=slot, started_at=slot,
                     last_heartbeat_at=NOW-timedelta(minutes=3),
                     lease_expires_at=NOW-timedelta(seconds=5),
                     retry_deadline_at=NOW+timedelta(minutes=2))
    unfiltered = http.get(BASE + "runs").json()
    assert unfiltered["total"] == 2
    assert http.get(BASE + "runs?scheduled_retries=false").json() == unfiltered
    assert http.get(BASE + "runs?scheduled_retries=true").json()["total"] == 1
    response = http.get(BASE + "workers")
    assert SECRET not in response.text and str(active.lease_token) not in response.text
    lease, = response.json()["leases"]["items"]
    assert lease["missing_heartbeat"] and lease["expired"] and lease["long_running"]
    assert http.get("/scraping/health").json()["expired_leases"] == 1


@pytest.mark.parametrize("path", [
    "runs?page=0", "runs?page_size=101", "runs?status=INVALID", "analytics?period=custom",
    "analytics?start=2026-12-10T00:00:00Z&end=2026-12-09T00:00:00Z",
    "analytics?start=2026-12-01T00:00:00&end=2026-12-02T00:00:00",
    "nav?start_date=2026-12-30&end_date=2026-12-20", "runs?run_id=not-a-uuid",
    "runs?status=MISSING", "nav?status=FAILED", "nav?view=history&status=STALE",
    "nav?view=unknown", "nav?period=invalid", "nav?freshness=RECENT", "targets?status=SUCCESS",
    "nav?resource=runs", "nav?resource=nav&resource=nav", "nav?view=latest&view=latest",
    "nav?view=latest&scheduled_retries=false", "nav?view=latest&scheduled_retries=true",
    "nav?view=latest&origin=SCHEDULED", "nav?view=latest&page=1&page=1",
    "nav?view=latest&page_size=10&page_size=10",
    "nav?period=7d&period=7d", "nav?period=custom", "nav?source_identifier=a&source_identifier=b",
    "nav?period=7d&as_of_date=2026-12-28", "runs?resource=runs", "nav?unknown=value",
    "runs?scheduled_retries=true&status=FAILED", "runs?scheduled_retries=true&origin=MANUAL",
    "runs?run_id=00000000-0000-0000-0000-000000000000&page=2",
    "targets?target_id=00000000-0000-0000-0000-000000000000&domain=example.org",
    "scheduler?page=1", "workers?source_name=Foo", "providers?is_active=true",
    "analytics?domain=foo.invalid", "runs?page=1&page=2", "targets?unknown=true",
])
def test_invalid_filters(reports, path):
    assert reports[0].get(BASE + path).status_code == 422


def test_query_count_stable_pages_and_read_only(reports):
    http, sessions, engine = reports
    with sessions.begin() as db:
        for i in range(25):
            run(db, target(db, f"site{i}"), "SUCCESS", 1, 5)
    sql = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, statement, *args: sql.append(statement))
    for path in ("targets", "runs", "analytics"):
        sql.clear()
        first = http.get(BASE + path + "?page_size=20").json()
        assert len(sql) == 2 and all(s.lstrip().upper().startswith("SELECT") for s in sql)
        assert first["total_pages"] == 2
        second = http.get(BASE + path + "?page=2").json()
        assert len(second["items"]) == 5
        assert not {x["target_id"] for x in first["items"]} & {x["target_id"] for x in second["items"]}
        assert http.get(BASE + path + "?page=3").json()["items"] == []
        assert http.post(BASE + path).status_code == 405
    custom = {"start": (NOW-timedelta(hours=1)).isoformat(), "end": NOW.isoformat()}
    assert http.get(BASE + "analytics", params=custom).json()["items"][0]["successful"] == 1


def test_database_exception_redacted(reports, monkeypatch):
    http, _, _ = reports

    def broken(*args):
        raise SQLAlchemyError(SECRET)

    monkeypatch.setattr(api.analytics, "totals", broken)
    response = http.get(OVERVIEW)
    assert response.status_code == 503 and SECRET not in response.text
    monkeypatch.setattr(api.analytics, "metadata_syncs", broken)
    response = http.get(BASE + "metadata-syncs")
    assert response.status_code == 503 and response.json() == {"detail": "Scraping database unavailable"}


@pytest.mark.parametrize("query", [
    "page=0", "page_size=101", "status=PENDING", "source_name=%20", "status=FAILED&status=SUCCESS",
    "start_date=2026-02-30", "start_date=2026-12-30&end_date=2026-12-29", "sort_by=id",
])
def test_metadata_sync_filter_validation(reports, query):
    assert reports[0].get(BASE + "metadata-syncs?" + query).status_code == 422


def test_metadata_sync_summary_allowlist():
    safe = "absent_from_latest_feed=2, isin_conflict=1"
    for value in (None, "Interrupted", "Metadata refresh failed", safe):
        assert api.analytics.sync_summary(value) == value
    for value in (SECRET, safe + "\n" + SECRET, "isin_conflict=1, password=" + SECRET):
        assert api.analytics.sync_summary(value) == "[redacted]"


def calendar(**changes):
    return dict(dict(timezone="UTC", publication="18:00", holidays=["2026-12-25"],
                     valid_from="2026-01-01", valid_through="2026-12-31", grace_minutes=30,
                     stale_days=3), **changes)


def test_calendar_skips_weekend_holiday_and_respects_publication():
    policy = PublicationPolicy(**calendar())
    monday = datetime(2026, 12, 28, 17, tzinfo=timezone.utc)
    assert policy.calendar(monday)[1:3] == (date(2026, 12, 24), True)
    assert policy.calendar(monday+timedelta(hours=1))[1] == monday.date()
    assert policy.calendar(monday-timedelta(days=1))[1] == date(2026, 12, 24)
    assert policy.calendar(monday+timedelta(days=5)) is None


@pytest.mark.parametrize("query,size", [
    ("view=latest&page=1&page_size=5", 5),
    ("resource=nav&view=latest&page=1&page_size=5", 5),
    ("view=latest&page=1&page_size=10", 10),
])
def test_nav_latest_axis_scheme_filter(reports, query, size):
    http, sessions, _ = reports
    # Fixture-only codes. The same AMC has two schemes and a second provider reuses a code.
    with sessions.begin() as db:
        success = run(db, target(db), "SUCCESS", 1, 3)
        for source, code in (("MFNAV", "001"), ("MFNAV", "002"), ("Other", "001")):
            db.add(FundScheme(source_name=source, source_identifier=code, scheme_name="Axis fixture",
                              amc_name="Axis Mutual Fund", metadata_fetched_at=NOW))
            db.add(NAVObservation(scrape_run_id=success.id, fund_name="Axis fixture", source_name=source,
                                  source_identifier=code, observation_date=NOW.date(),
                                  closing_nav=Decimal("7.1234567890"), scraped_at=NOW))
    url = BASE + "nav?" + query
    result = http.get(url)
    assert result.status_code == 200
    assert result.json()["total"] == 3 and result.json()["page_size"] == size
    filtered = http.get(url + "&source_name=MFNAV&source_identifier=001&amc_name=Axis%20Mutual%20Fund")
    row, = filtered.json()["items"]
    assert (row["source_name"], row["source_identifier"]) == ("MFNAV", "001")
    assert row["observation_date"] == NOW.date().isoformat()
    assert Decimal(row["closing_nav"]) == Decimal("7.1234567890")


def test_nav_rank_history_and_freshness(reports, monkeypatch):
    http, sessions, _ = reports
    with sessions.begin() as db:
        success = run(db, target(db), "SUCCESS", 1, 3)
        for i, (code, day) in enumerate([("a", 28), ("a", 29), ("a", 29), ("b", 28), ("c", 21)]):
            db.add(NAVObservation(scrape_run_id=success.id, fund_name=code, source_name="Feed",
                                  source_identifier=code, observation_date=date(2026, 12, day),
                                  closing_nav=Decimal("7.1234567890"), scraped_at=NOW-timedelta(seconds=10-i)))
    report = http.get(BASE + "providers?domain=a.invalid").json()
    assert report["providers"] is None
    source, = report["persisted_nav"]["items"]
    assert source["source_name"] == "Feed"
    assert (source["successful_runs"], source["manual_runs"]) == (1, 0)
    assert (source["funds"], source["observations"]) == (3, 5)
    assert http.get(BASE + "nav?view=history").json()["items"][0]["amc_name"] is None
    with sessions.begin() as db:
        for source_name in ("Feed", "Other"):
            db.add(FundScheme(source_name=source_name, source_identifier="a", scheme_name="Label",
                              amc_name=source_name + " AMC", metadata_fetched_at=NOW))
    assert http.get(BASE + "amcs?source_name=Feed").json()["items"] == [
        {"source_name": "Feed", "amc_name": "Feed AMC", "schemes": 1,
         "schemes_with_nav": 1, "nav_observations": 3, "latest_observation_date": "2026-12-29",
         "distribution_percent": "100.00", "metadata_completeness_percent": "0.00"}
    ]
    for view, count in (("history", 3), ("latest", 1)):
        matched = http.get(BASE + "nav", params={"view": view, "amc_name": "Feed AMC"}).json()
        assert matched["total"] == count
        assert all(row["fund_name"] == "a" and row["scheme_name"] == "Label"
                   and row["amc_name"] == "Feed AMC" for row in matched["items"])
    assert http.get(BASE + "nav?view=history").json()["total"] == 5
    assert http.get(BASE + "nav?view=latest&period=7d").json()["total"] == 2
    assert http.get(BASE + "nav?period=all&view=history").json()["total"] == 5
    window = "start=2026-12-28T00:00:00Z&end=2026-12-29T00:00:00Z"
    assert http.get(BASE + "nav?granularity=raw&period=custom&" + window).json()["total"] == 2
    assert http.get(BASE + "nav?view=latest&" + window).json()["total"] == 1
    assert http.get(BASE + "nav?granularity=daily&period=7d&start_date=2026-12-29").json()["total"] == 1
    assert http.get(BASE + "nav?view=latest").json()["items"][0]["freshness"] == "AVAILABLE"
    monkeypatch.setenv("SCRAPING_NAV_POLICIES", json.dumps({"Feed": calendar(expected_funds={"d": "Fund D"})}))
    latest = http.get(BASE + "nav?view=latest&source_name=Feed").json()
    assert latest["total"] == 4
    fund = "nav?source_name=Feed&source_identifier=a"
    assert http.get(BASE + fund).json()["total"] == 3
    assert http.get(BASE + fund + "&view=latest").json()["total"] == 1
    assert http.get(BASE + fund + "&status=RECENT").json()["total"] == 1
    a, b, c, d = latest["items"]
    assert a["observation_count"] == 3 and a["previous_observation_date"] == "2026-12-28"
    assert a["freshness"] == "RECENT" and a["source_updated_at"] is None
    assert Decimal(a["closing_nav"]) == Decimal("7.1234567890")
    assert b["freshness"] == "MISSING" and c["freshness"] == "STALE"
    assert d["freshness"] == "MISSING" and d["closing_nav"] is None
    assert http.get(BASE + "nav?view=history&source_identifier=a&start_date=2026-12-29").json()["total"] == 2
    assert http.get(BASE + "nav?status=STALE").json()["total"] == 1
    assert http.get(BASE + "nav?status=MISSING").json()["total"] == 2
    monkeypatch.setitem(api.app.dependency_overrides, api.clock, lambda: NOW-timedelta(minutes=50))
    assert http.get(BASE + "nav?status=DELAYED").json()["total"] == 2
    monkeypatch.setitem(api.app.dependency_overrides, api.clock, lambda: NOW-timedelta(hours=2))
    assert http.get(BASE + "nav?status=NOT_YET_EXPECTED").json()["items"][0]["source_identifier"] == "b"


def test_scheduler_health_requires_ownership_and_consumers(reports, monkeypatch):
    http, _, _ = reports
    state = Scheduler(state="RUNNING", active_consumers=2, configured_workers=2, owned=True, backend_pid=47,
                      recovery_interval=30, last_recovery_scan=NOW, recovery_healthy=True,
                      sampled_at=NOW, last_verified_at=NOW)
    monkeypatch.setattr(api, "read_snapshot", lambda now: Snapshot(scheduler=state))
    assert http.get("/scraping/health").status_code == 200
    state.recovery_healthy = False
    assert http.get("/scraping/health").status_code == 503
    state.recovery_healthy = True
    state.state = "OWNERSHIP_LOST"
    state.owned = False
    assert http.get("/scraping/health").status_code == 503
    assert http.get(BASE + "scheduler").json()["scheduler"]["state"] == "OWNERSHIP_LOST"


def test_disabled_feature_never_opens_database(reports, monkeypatch):
    http, _, _ = reports
    monkeypatch.delitem(api.app.dependency_overrides, registry_session)
    monkeypatch.setenv("SCRAPING_ENABLED", "false")
    assert http.get(OVERVIEW).status_code == 503
    response = http.get("/scraping/health")
    assert response.status_code == 503 and response.json()["database_available"] is False


def test_provider_filter_and_process_scope(reports, monkeypatch):
    from app.scraping.monitoring_schemas import Provider
    http, _, _ = reports
    row = Provider(domain="feed.invalid", provider="feed.invalid", requests=1,
                   successful=0, failed=1, cancelled=0, http_429=1, http_5xx=0,
                   http_retries=0, retry_after_count=1, retry_after_seconds=90,
                   cooldown_seconds=60, cooldown_active=True, deferrals=1,
                   concurrent=0, average_seconds=0.1)
    snapshot = Snapshot(scheduler=Scheduler(state="RUNNING", sampled_at=NOW), providers=[row])
    monkeypatch.setattr(api, "read_snapshot", lambda now: snapshot)
    response = http.get(BASE + "providers").json()
    assert response["scope"] == "scheduler_process"
    assert response["providers"]["items"][0]["http_429"] == 1
    assert http.get(BASE + "providers?domain=other.invalid").json()["providers"]["total"] == 0


def test_shared_openapi_omits_scheduled_retries_default():
    operation = api.app.openapi()["paths"][BASE + "{resource}"]["get"]
    parameter, = [p for p in operation["parameters"] if p["name"] == "scheduled_retries"]
    assert parameter["in"] == "query" and not parameter["required"]
    assert parameter["schema"].get("default") is None


def test_public_route_and_openapi_inventory():
    paths = {"/scraping/health", OVERVIEW, BASE + "{resource}"}
    routes = [r for r in api.router.routes if "GET" in r.methods]
    assert len(routes) == 3 and {r.path for r in routes} == paths
    schema = api.app.openapi()["paths"]
    registry = {
        "/scraping/targets": {"post", "get"},
        "/scraping/targets/{id}": {"get", "put"},
        "/scraping/targets/{id}/status": {"patch"},
    }
    financial = {BASE + path for path in ("schemes", "schemes/{source_identifier}", "amcs",
                                           "amcs/{amc_name}", "data-quality", "metadata-syncs")}
    operation = schema[BASE + "metadata-syncs"]["get"]
    assert {param["name"] for param in operation["parameters"]} == {
        "source_name", "status", "start_date", "end_date", "page", "page_size",
    }
    assert {"200", "422", "503"} <= operation["responses"].keys()
    assert set(schema) == paths | set(registry) | financial
    for path, operations in schema.items():
        assert set(operations) == registry.get(path, {"get"})
        tag = "Website Registry" if path in registry else "Scraping monitoring"
        assert all(operation["tags"] == [tag] for operation in operations.values())


def test_standalone_validation_errors_stay_scoped(reports):
    http, _, _ = reports
    registry = http.get("/scraping/targets/invalid")
    assert registry.status_code == 422 and registry.json() == {"detail": "Invalid request"}
    monitoring = http.get(OVERVIEW + "?page=0")
    assert monitoring.status_code == 422 and monitoring.json() == {"detail": "Invalid monitoring request"}


@pytest.mark.parametrize("path", [
    "overview", "unknown", f"targets/{uuid4()}", f"targets/{uuid4()}/history", f"runs/{uuid4()}",
    "nav/history", "nav/latest", "nav/freshness", "nav/delayed", "nav/missing", "nav/stale",
])
def test_removed_or_unknown_routes(reports, path):
    assert reports[0].get(BASE + path).status_code == 404


@pytest.mark.parametrize("state,pid", [
    ("UNAVAILABLE", 0), ("UNAVAILABLE", 42), ("NOT_STARTED", 42),
    ("UNEXPECTED_TERMINATION", 42), ("OWNERSHIP_LOST", 42),
    ("RUNNING", 0), ("RUNNING", -1), ("RUNNING", None),
])
def test_unverified_scheduler_never_reports_healthy(reports, monkeypatch, state, pid):
    snapshot = Snapshot(scheduler=Scheduler(
        state=state, backend_pid=pid, owned=True, active_consumers=2, configured_workers=2,
        recovery_interval=30, last_recovery_scan=NOW, recovery_healthy=True,
        sampled_at=NOW, last_verified_at=NOW,
    ))
    monkeypatch.setattr(api, "read_snapshot", lambda now: snapshot)
    response = reports[0].get("/scraping/health")
    body = response.json()
    assert response.status_code == 503 and body["status"] == "degraded"
    assert body["database_available"] and body["workers"]["configured"] == 2
    assert body["scheduler"]["state"] == state
    assert body["scheduler"]["backend_pid"] is None and body["scheduler"]["owned"] is not True


def test_overview_pagination_and_resource_inventory(reports, monkeypatch):
    http, sessions, _ = reports
    with sessions.begin() as db:
        target(db)
        target(db, "B")
    snapshot = Snapshot(scheduler=Scheduler(state="RUNNING", owned=True, backend_pid=23,
                                            sampled_at=NOW, last_verified_at=NOW), providers=[])
    monkeypatch.setattr(api, "read_snapshot", lambda now: snapshot)
    for resource in ("targets", "runs", "analytics", "nav", "amcs", "scheduler", "workers", "providers"):
        assert http.get(BASE + resource).status_code == 200
    report = http.get(OVERVIEW + "?period=30d&page=2&page_size=1").json()
    assert report["reliability"]["total_pages"] == 2
    assert report["reliability"]["items"][0]["company_name"] == "B"
    assert report["providers"]["total"] == 0
    assert http.get(OVERVIEW + "?status=SUCCESS").status_code == 422
    assert http.get("/scraping/health?page=1").status_code == 422
