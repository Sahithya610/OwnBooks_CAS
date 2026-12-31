"""Deployment boundaries. No provider or database access."""

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.scraping_monitoring import app
from app.scraping import run_scheduler, scheduler_health
from app.scraping.monitoring_schemas import Scheduler, Snapshot
from scripts import compose_migrate


@pytest.mark.parametrize("value", [None, "", "false", "0", "typo"])
def test_scheduler_fails_closed(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SCRAPING_SCHEDULER_ENABLED", raising=False)
    else:
        monkeypatch.setenv("SCRAPING_SCHEDULER_ENABLED", value)
    with pytest.raises(SystemExit, match="disabled"):
        asyncio.run(run_scheduler.main())


def test_monitor_liveness_does_not_require_scheduler(monkeypatch):
    monkeypatch.setenv("SCRAPING_ENABLED", "false")
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "alive"}
        assert client.get("/scraping/health").status_code == 401


def test_scheduler_probe_requires_ownership_and_workers(monkeypatch):
    now = datetime.now(timezone.utc)
    state = Scheduler(state="RUNNING", owned=True, configured_workers=2, active_consumers=2,
                      sampled_at=now, last_verified_at=now, recovery_healthy=True,
                      last_recovery_scan=now, recovery_interval=30, backend_pid=10)
    monkeypatch.setattr(scheduler_health, "read_snapshot", lambda now: Snapshot(scheduler=state))
    assert scheduler_health.healthy()
    state.active_consumers = 1
    assert not scheduler_health.healthy()
    state.active_consumers = 2
    state.owned = False
    assert not scheduler_health.healthy()


@pytest.mark.parametrize("target,host,name", [
    ("cas", "scraping-db", "cas"), ("cas", "db", "nav"),
    ("scraping", "db", "nav"), ("scraping", "scraping-db", "cas"),
])
def test_automatic_migrations_reject_wrong_destination(monkeypatch, target, host, name):
    monkeypatch.setenv("POSTGRES_DB", "cas")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("SCRAPING_ENVIRONMENT", "development")
    monkeypatch.setenv("SCRAPING_EXPECTED_DATABASE", name)
    key = "DATABASE_URL" if target == "cas" else "SCRAPING_DATABASE_URL"
    monkeypatch.setenv(key, f"postgresql+psycopg://test@{host}:5432/{name}")
    monkeypatch.setattr(compose_migrate.command, "upgrade", lambda *args: pytest.fail("unexpected DDL"))
    with pytest.raises(SystemExit, match="Expected"):
        compose_migrate.main(target)
