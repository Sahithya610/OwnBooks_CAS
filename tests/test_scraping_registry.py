"""HTTP registry tests with one private in-memory SQLite database per test."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.scraping import registry_session
from app.api.scraping_access import ScrapingAccess, trusted_scraping_access
from app.main import app
from app.scraping.models import ScrapeTarget


URL = "/scraping/targets"


@pytest.fixture
def registry_sessions():
    # SQLite memory databases belong to a connection. Sequential requests may
    # use different TestClient worker threads but must see the same database.
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    try:
        ScrapeTarget.__table__.create(engine)
        yield sessionmaker(engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture
def client(monkeypatch, registry_sessions):
    monkeypatch.setenv("SCRAPING_ENABLED", "false")

    def isolated_session():
        with registry_sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, registry_session, isolated_session)
    monkeypatch.setitem(app.dependency_overrides, trusted_scraping_access,
                        lambda: ScrapingAccess(monitor=True, administer_registry=True))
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


@pytest.mark.parametrize("tie_timestamps", [False, True], ids=["as-created", "same-timestamp"])
def test_stable_database_pagination(client, registry_sessions, tie_timestamps):
    rows = []
    for i in range(5):
        response = register(client, f"https://example.org/{i}")
        assert response.status_code == 201
        rows.append(response.json())
    if tie_timestamps:
        # Reuse a real registration timestamp even if the requests crossed a second.
        with registry_sessions.begin() as db:
            targets = db.scalars(select(ScrapeTarget)).all()
            assert len(targets) == len(rows)
            for target in targets:
                target.created_at = targets[0].created_at
        rows = [client.get(f"{URL}/{row['id']}").json() for row in rows]
        assert len({row["created_at"] for row in rows}) == 1
    expected = sorted(rows, key=lambda r: (r["created_at"], r["id"]))
    assert client.get(URL).json()["items"] == expected
    for page in (1, 2, 3, 4):
        response = client.get(URL, params={"page": page, "page_size": 2})
        assert response.json() == dict(
            items=expected[(page-1)*2:page*2], total=5, page=page, page_size=2, total_pages=3,
        )
        assert client.get(URL, params={"page": page, "page_size": 2}).json() == response.json()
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


def test_database_failure_is_sanitized(client, monkeypatch, registry_sessions):
    def fail(*args, **kwargs):
        raise SQLAlchemyError("private SQL and credentials")

    monkeypatch.setattr(registry_sessions.class_, "scalar", fail)
    response = client.get(URL)
    assert response.status_code == 500
    assert response.json() == {"detail": "Website registry operation failed"}


def test_cas_routes_remain_available(client):
    assert client.get("/").status_code == 200
    assert client.get("/health").json() == {"status": "alive"}
    paths = client.get("/openapi.json").json()["paths"]
    assert "post" in paths["/reports/upload"]
    assert "get" in paths["/ready"]
