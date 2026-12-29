"""Registry validation without database sessions or network access."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.scraping.models import ScrapeTarget
from app.scraping.schemas import (
    ScrapeTargetCreate,
    ScrapeTargetListResponse,
    ScrapeTargetResponse,
    ScrapeTargetStatusUpdate,
    ScrapeTargetUpdate,
)
from app.scraping.urls import extract_domain, normalize_website_url


@pytest.mark.parametrize(("raw", "expected", "domain"), [
    ("http://Example.COM:80", "http://example.com", "example.com"),
    ("HTTPS://WWW.Example.com.:443/a#top", "https://www.example.com/a", "www.example.com"),
    ("https://example.org:8443/", "https://example.org:8443/", "example.org"),
    ("http://example.org:443", "http://example.org:443", "example.org"),
    ("https://BÜCHER.de./A", "https://xn--bcher-kva.de/A", "xn--bcher-kva.de"),
    ("http://192.0.2.1:80/p", "http://192.0.2.1/p", "192.0.2.1"),
    ("https://[2001:0DB8::1]:443", "https://[2001:db8::1]", "2001:db8::1"),
    ("https://X.org/A%2Fb?x=1&x=2&q=a+b#id", "https://x.org/A%2Fb?x=1&x=2&q=a+b", "x.org"),
])
def test_normalization(raw, expected, domain):
    target = ScrapeTargetCreate(company_name="  Example  ", website_url=raw)
    assert target.company_name == "Example"
    assert target.website_url == expected
    assert normalize_website_url(expected) == expected
    assert extract_domain(raw) == extract_domain(expected) == domain


@pytest.mark.parametrize("url", [
    "", "example.org", "ftp://example.org", "https:///no-host", "http://",
    "https://user@example.org", "http://user:pass@example.org", "http://@example.org",
    "http://:pass@example.org", "http://bad host.com", "http://bad..com",
    "http://-bad.org", "https://example.org:", "http://example.org:bad",
    "http://example.org:65536", "http://example.org:0", "http://[::1",
    "http://[::1]extra", "http://999.0.0.1", "http://127.1", "http://0x7f000001",
    "https://example.org/%zz", "https://example.org/\npath", "https://example.org\\path",
])
def test_invalid_urls(url):
    with pytest.raises(ValidationError):
        ScrapeTargetCreate(company_name="Example", website_url=url)
    with pytest.raises(ValidationError):
        ScrapeTargetUpdate(website_url=url)


def test_page_identity():
    urls = ["https://example.org/A", "https://example.org/a", "https://example.org/a?id=1"]
    assert len({normalize_website_url(url) for url in urls}) == 3
    assert {extract_domain(url) for url in urls} == {"example.org"}


@pytest.mark.parametrize("data", [
    {}, {"company_name": "A"}, {"website_url": "https://example.org"},
    {"company_name": " ", "website_url": "https://example.org"},
    {"company_name": "", "website_url": "https://example.org"},
    {"company_name": "A" * 256, "website_url": "https://example.org"},
    {"company_name": "A", "website_url": "https://example.org", "domain": "other.org"},
])
def test_invalid_create(data):
    with pytest.raises(ValidationError):
        ScrapeTargetCreate(**data)


@pytest.mark.parametrize("data", [
    {}, {"company_name": " "}, {"company_name": None}, {"website_url": None},
    {"company_name": "A", "website_url": None}, {"domain": "example.org"}, {"is_active": True},
])
def test_invalid_update(data):
    with pytest.raises(ValidationError):
        ScrapeTargetUpdate(**data)


def test_partial_updates():
    name = ScrapeTargetUpdate(company_name=" A ")
    url = ScrapeTargetUpdate(website_url="https://EXAMPLE.org:443/#fragment")
    assert name.model_dump(exclude_unset=True) == {"company_name": "A"}
    assert url.model_dump(exclude_unset=True) == {"website_url": "https://example.org/"}


def test_status_update():
    assert ScrapeTargetStatusUpdate(is_active=False).is_active is False
    with pytest.raises(ValidationError):
        ScrapeTargetStatusUpdate(is_active="false")


def test_orm_response_and_pagination():
    now = datetime.now(timezone.utc)
    row = ScrapeTarget(
        id=uuid4(), company_name="A", website_url="https://example.org",
        domain="example.org", is_active=True, created_at=now, updated_at=now,
    )
    response = ScrapeTargetResponse.model_validate(row)
    page = ScrapeTargetListResponse(items=[response], total=1, page=1, page_size=10, total_pages=1)
    item = page.model_dump(mode="json")["items"][0]
    assert item["id"] == str(row.id)
    assert item["last_checked_at"] is item["last_success_at"] is None
    assert ScrapeTargetListResponse.model_validate_json(page.model_dump_json()) == page
    with pytest.raises(ValidationError):
        ScrapeTargetListResponse(items=[], total=0, page=0, page_size=10, total_pages=0)
