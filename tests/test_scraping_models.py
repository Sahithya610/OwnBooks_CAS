"""Database checks for website monitoring history."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy.exc import IntegrityError

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.scraping.db import ScrapingBase as Base

engine = create_engine("sqlite://")
SessionLocal = sessionmaker(engine, autoflush=False, expire_on_commit=False)
from app.scraping.models import FundObservation, ScrapeRun, ScrapeTarget


SLOT = datetime(2026, 12, 28, 11, 30, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def scraping_tables():
    Base.metadata.create_all(engine, tables=[
        ScrapeTarget.__table__, ScrapeRun.__table__, FundObservation.__table__,
    ])


@pytest.fixture
def db():
    with engine.connect() as connection:
        sqlite = connection.dialect.name == "sqlite"
        if sqlite:
            original = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
        try:
            with SessionLocal(bind=connection) as session:
                yield session
        finally:
            if sqlite and not original:
                connection.exec_driver_sql("PRAGMA foreign_keys=OFF")


def target(path="funds"):
    return ScrapeTarget(
        company_name="Example", domain="example.org",
        website_url=f"https://example.org/{path}",
    )


def observation(run, units=Decimal("123.456789")):
    return FundObservation(
        run=run, fund_name="Example Fund", observation_date=SLOT.date(),
        closing_units=units,
    )


def test_scrape_run_defaults_to_pending(db):
    run = ScrapeRun(execution_origin="MANUAL", target=target(), scheduled_at=SLOT)
    db.add(run)
    db.flush()
    assert run.status == "PENDING"
    db.refresh(run)
    assert run.status == "PENDING"


def test_history_and_defaults(db):
    site = target()
    run = ScrapeRun(execution_origin="MANUAL", target=site, scheduled_at=SLOT, status="SUCCESS")
    item = observation(run)
    db.add_all([item, target("other")])
    db.flush()
    assert all(isinstance(row.id, UUID) for row in (site, run, item))
    assert site.is_active and site.created_at and site.updated_at
    assert site.last_checked_at is None and site.last_success_at is None
    assert run.retry_count == 0 and run.created_at
    assert run.started_at is None and run.completed_at is None
    db.expire_all()
    assert site.runs == [run] and run.target is site
    assert run.observations == [item] and item.run is run
    assert item.scraped_at and item.closing_units == Decimal("123.456789")
    assert item.observation_date == SLOT.date()


@pytest.mark.parametrize("status", [
    "PENDING", "RUNNING", "SUCCESS", "FAILED", "SKIPPED", "RATE_LIMITED",
])
def test_valid_status(db, status):
    db.add(ScrapeRun(execution_origin="MANUAL", target=target(), scheduled_at=SLOT, status=status))
    db.flush()


@pytest.mark.parametrize("status,retries", [("INVALID", 0), ("PENDING", -1)])
def test_invalid_run(db, status, retries):
    db.add(ScrapeRun(execution_origin="MANUAL", target=target(), scheduled_at=SLOT, status=status, retry_count=retries))
    with pytest.raises(IntegrityError):
        db.flush()


@pytest.mark.parametrize("units", [Decimal("-0.000001"), None])
def test_invalid_units(db, units):
    run = ScrapeRun(execution_origin="MANUAL", target=target(), scheduled_at=SLOT, status="SUCCESS")
    db.add(observation(run, units))
    with pytest.raises(IntegrityError):
        db.flush()


def test_repeated_observations(db):
    site = target()
    first = ScrapeRun(execution_origin="MANUAL", target=site, scheduled_at=SLOT, status="SUCCESS")
    second = ScrapeRun(execution_origin="MANUAL", target=site, scheduled_at=SLOT + timedelta(minutes=30), status="SUCCESS")
    db.add_all([observation(first), observation(first), observation(second)])
    db.flush()
    db.expire_all()
    assert len(first.observations) == 2
    assert len(second.observations) == 1


def test_duplicate_slot(db):
    site = target()
    db.add(ScrapeRun(execution_origin="MANUAL", target=site, scheduled_at=SLOT, status="FAILED"))
    db.flush()
    db.add(ScrapeRun(execution_origin="MANUAL", target=site, scheduled_at=SLOT, status="PENDING"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_failed_run_cannot_receive_observation_by_id(db):
    run = ScrapeRun(execution_origin="MANUAL", target=target(), scheduled_at=SLOT, status="FAILED")
    db.add(run)
    db.flush()
    db.add(FundObservation(
        scrape_run_id=run.id, fund_name="Example Fund",
        observation_date=SLOT.date(), closing_units=Decimal("0"),
    ))
    with pytest.raises(IntegrityError):
        db.flush()


@pytest.mark.parametrize("action", ["delete_target", "delete_run", "mark_failed"])
def test_preserve_history(db, action):
    run = ScrapeRun(execution_origin="MANUAL", target=target(), scheduled_at=SLOT, status="SUCCESS")
    db.add(observation(run))
    db.flush()
    if action == "mark_failed":
        run.status = "FAILED"
    else:
        db.delete(run.target if action == "delete_target" else run)
    with pytest.raises(IntegrityError):
        db.flush()
