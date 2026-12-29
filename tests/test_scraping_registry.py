"""HTTP registry tests using the existing in-memory SQLite test engine."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.api.scraping import registry_session
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.scraping.db import ScrapingBase as Base

engine = create_engine("sqlite://")
SessionLocal = sessionmaker(engine, autoflush=False, expire_on_commit=False)
from app.main import app
from app.scraping.models import ScrapeTarget


URL = "/scraping/targets"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SCRAPING_ENABLED", "false")
    if engine.url.get_backend_name() != "sqlite" or engine.url.database not in (None, "", ":memory:"):
        pytest.skip("Registry API tests require the default in-memory SQLite test setup")

    # SQLite's memory database belongs to the TestClient worker thread.
    def isolated_session():
        Base.metadata.create_all(engine, tables=[ScrapeTarget.__table__])
        with SessionLocal() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, registry_session, isolated_session)
    with TestClient(app) as http:
        yield http


def register(client, url="https://example.org/a"):
    return client.post(URL, json={"company_name": " Example ", "website_url": url})


def test_registration_and_lookup(client):
    response = register(client, "HTTPS://EXAMPLE.org.:443/a#section")
    assert response.status_code == 201
    row = response.json()
    assert row["company_name"] == "Example"
    assert row["website_url"] == "https://example.org/a"
    assert row["domain"] == "example.org" and row["is_active"] is True
    assert row["created_at"] and row["updated_at"]
    assert row["last_checked_at"] is row["last_success_at"] is None
    assert client.get(f"{URL}/{row['id']}").json() == row
    assert register(client).status_code == 409
    for suffix in ("b", "a?fund=1", "a?fund=2"):
        assert register(client, "https://example.org/" + suffix).status_code == 201
    assert client.get(URL).json()["total"] == 4


def test_update_and_conflict_rollback(client):
    path = f"{URL}/{register(client).json()['id']}"
    assert client.put(path, json={"company_name": "New"}).json()["company_name"] == "New"
    updated = client.put(path, json={"website_url": "http://NEW.org:80/a#x"}).json()
    assert updated["domain"] == "new.org" and updated["website_url"] == "http://new.org/a"
    assert client.put(path, json={"website_url": "http://new.org/a"}).status_code == 200
    assert register(client).status_code == 201
    conflict = {"company_name": "Rejected", "website_url": "https://EXAMPLE.org/a#x"}
    assert client.put(path, json=conflict).status_code == 409
    assert client.get(path).json()["company_name"] == "New"
    assert client.get(path).json()["domain"] == "new.org"
    assert client.put(path, json={}).status_code == 422
    assert client.put(path, json={"website_url": "invalid"}).status_code == 422


def test_status_and_filters(client):
    row = register(client).json()
    path = f"{URL}/{row['id']}/status"
    for active in (False, True):
        assert client.patch(path, json={"is_active": active}).json()["is_active"] is active
        assert client.get(URL, params={"is_active": active}).json()["total"] == 1
        empty = client.get(URL, params={"is_active": not active}).json()
        assert empty == dict(items=[], total=0, page=1, page_size=20, total_pages=0)
        assert register(client).status_code == 409
    assert client.patch(path, json={"is_active": "no"}).status_code == 422


def test_stable_database_pagination(client):
    rows = [register(client, f"https://example.org/{i}").json() for i in range(5)]
    expected = sorted(rows, key=lambda r: (r["created_at"], r["id"]))
    assert client.get(URL).json()["items"] == expected
    for page in (1, 2, 3, 4):
        response = client.get(URL, params={"page": page, "page_size": 2})
        assert response.json() == dict(
            items=expected[(page-1)*2:page*2], total=5, page=page, page_size=2, total_pages=3,
        )
    assert client.get(URL + "?page_size=100").status_code == 200
    for query in ("page=0", "page_size=0", "page_size=101", "is_active=bad"):
        assert client.get(URL + "?" + query).status_code == 422


def test_missing_and_invalid_targets(client):
    assert register(client, "ftp://example.org").status_code == 422
    for key, code in ((uuid4(), 404), ("invalid", 422)):
        path = f"{URL}/{key}"
        assert client.get(path).status_code == code
        assert client.put(path, json={"company_name": "New"}).status_code == code
        assert client.patch(path + "/status", json={"is_active": False}).status_code == code


def test_database_failure_is_sanitized(client, monkeypatch):
    def fail(*args, **kwargs):
        raise SQLAlchemyError("private SQL and credentials")

    monkeypatch.setattr(SessionLocal.class_, "scalar", fail)
    response = client.get(URL)
    assert response.status_code == 500
    assert response.json() == {"detail": "Website registry operation failed"}


def test_cas_routes_remain_available(client):
    assert client.get("/").status_code == 200
    assert client.get("/health").json() == {"status": "alive"}
    paths = client.get("/openapi.json").json()["paths"]
    assert "post" in paths["/reports/upload"]
    assert "get" in paths["/ready"]
