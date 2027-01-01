"""Exercise both real router mounts through trusted test-only permissions."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.scraping import registry_session
from app.api.scraping_access import ScrapingAccess, trusted_scraping_access
from app.api.scraping_monitoring import app as monitoring
from app.main import app as cas
from tests.test_scraping_registry import registry_sessions

TARGETS = "/scraping/targets"
DATA = {"company_name": "Private Example", "website_url": "https://example.org/private"}


@pytest.fixture(params=[cas, monitoring], ids=["cas", "monitoring"])
def mounted(request, monkeypatch, registry_sessions):
    app = request.param
    monkeypatch.setenv("SCRAPING_ENABLED", "false")
    opened = Mock()

    def isolated():
        opened()
        with registry_sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, registry_session, isolated)
    with TestClient(app) as client:
        def grant(**kwargs):
            monkeypatch.setitem(app.dependency_overrides, trusted_scraping_access,
                                lambda: ScrapingAccess(**kwargs))
        yield client, grant, opened


def test_anonymous_and_monitor_cannot_write(mounted, caplog):
    client, grant, opened = mounted
    path = f"{TARGETS}/{uuid4()}"
    client.headers.update({"Authorization": "Bearer private-test", "X-Role": "admin"})
    assert client.get(TARGETS).status_code == 401
    for status in (401, 403):
        assert client.post(TARGETS, json=DATA).status_code == status
        assert client.put(path, json=DATA).status_code == status
        assert client.patch(path + "/status", json={"is_active": False}).status_code == status
        grant(monitor=True)
    opened.assert_not_called()
    assert client.get(TARGETS).json()["total"] == 0
    audit = [record for record in caplog.records if record.name == "ownbooks.registry.audit"]
    assert len(audit) == 6
    assert all(record.status == "denied" for record in audit)


def test_authorized_admin_commit_and_rollback(mounted, caplog):
    client, grant, _ = mounted
    grant(administer_registry=True)
    assert client.get(TARGETS).status_code == 403
    created = client.post(TARGETS, json=DATA)
    assert created.status_code == 201
    path = f"{TARGETS}/{created.json()['id']}"
    assert client.post(TARGETS, json=DATA).status_code == 409
    assert client.put(path, json={"company_name": "Changed"}).status_code == 200
    assert client.patch(path + "/status", json={"is_active": False}).status_code == 200
    grant(monitor=True)
    assert client.get(path).json()["is_active"] is False
    audit = [record for record in caplog.records if record.name == "ownbooks.registry.audit"]
    assert [record.status for record in audit] == ["committed", "failed", "committed", "committed"]
    assert all("private" not in record.getMessage().lower() and "example" not in record.getMessage().lower()
               for record in audit)


def test_all_monitoring_paths_require_protected_reads(monkeypatch):
    paths = [path for path in monitoring.openapi()["paths"]
             if path.startswith("/scraping/") and not path.startswith(TARGETS)]
    assert "/scraping/health" in paths and "/scraping/monitoring" in paths
    with TestClient(monitoring) as client:
        for status in (401, 403):
            for path in paths:
                assert client.get(path).status_code == status, path
            monkeypatch.setitem(monitoring.dependency_overrides, trusted_scraping_access,
                                lambda: ScrapingAccess(administer_registry=True))
        assert client.get("/health").status_code == 200
