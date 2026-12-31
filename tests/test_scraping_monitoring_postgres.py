"""Opt-in PostgreSQL read-only smoke coverage. Uses the guarded runtime preflight."""

import pytest
from fastapi.testclient import TestClient

from app.api.scraping_monitoring import app
from app.api.scraping_access import ScrapingAccess, trusted_scraping_access
from app.scraping.db import dispose_scraping_database
from app.scraping.settings import scraping_enabled
from tests.scraping_pg_runtime_support import Level, runtime


@runtime(Level.READ_ONLY)
async def test_monitoring_postgres_reports(summary):
    if not scraping_enabled():
        pytest.skip("Enable SCRAPING_ENABLED for the standalone monitoring API")
    try:
        with pytest.MonkeyPatch.context() as patch, TestClient(app, raise_server_exceptions=False) as client:
            patch.setitem(app.dependency_overrides, trusted_scraping_access,
                          lambda: ScrapingAccess(monitor=True))
            assert client.get("/scraping/monitoring").status_code == 200
            for report in ("analytics", "runs", "targets", "scheduler",
                           "workers", "amcs", "nav?view=history", "nav?view=latest",
                           "schemes", "data-quality", "nav?granularity=daily", "nav?as_of_date=2026-12-28"):
                response = client.get("/scraping/monitoring/" + report)
                assert response.status_code == 200, report
                if report == "targets":
                    assert response.json()["total"] == summary["rows"]["scrape_targets"]
                if report == "nav?view=history":
                    assert response.json()["total"] == summary["rows"]["nav_observations"]
                if report == "schemes":
                    assert response.json()["total"] == summary["rows"]["fund_schemes"]
                if report == "data-quality":
                    assert response.json()["total_nav_observations"] == summary["rows"]["nav_observations"]
                    assert response.json()["total_schemes"] == summary["rows"]["fund_schemes"]
            providers = client.get("/scraping/monitoring/providers")
            if providers.status_code == 503:
                assert providers.json()["detail"] == "Provider telemetry unavailable"
            else:
                assert providers.status_code == 200
            assert client.get("/scraping/health").status_code in (200, 503)
    finally:
        dispose_scraping_database()
