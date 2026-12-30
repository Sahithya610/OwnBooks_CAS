"""Run independently with pytest --noconftest tests/test_scraping_persistence.py.

The shared conftest creates tables. This suite requires the existing PostgreSQL
scraping tables and requires the explicit test SCRAPING_DATABASE_URL.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, event, literal_column, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from sqlalchemy.orm import sessionmaker
from app.scraping.database_guard import guarded_connection
from app.scraping.settings import ScrapingSettings

SessionLocal = sessionmaker(autoflush=False, expire_on_commit=False)
from app.scraping.adapters.base import ExtractionResult, NAVResult
from app.scraping.models import FundObservation, ScrapeRun, ScrapeTarget
from app.scraping.persistence import RunStateError, ScrapePersistence
from app.scraping.retry_policy import Category, Failure
from app.scraping.schedule_config import ScheduleConfig


DATABASE = "ownbooks_scraping_test"
SLOT = datetime(2026, 12, 28, 11, 30, tzinfo=timezone.utc)
SOURCE_DATE = date(2026, 12, 27)


@pytest.fixture(scope="module")
def pg_engine(request):
    if not request.config.getoption("noconftest"):
        pytest.skip("Run separately with --noconftest to bypass shared schema creation")
    config = ScrapingSettings.load_runtime()
    if config.environment != "test" or config.expected != DATABASE:
        pytest.fail("Expected only the dedicated PostgreSQL test database")
    engine = create_engine(
        "postgresql+psycopg://",
        creator=lambda: guarded_connection(config), poolclass=NullPool, isolation_level="READ COMMITTED",
    )
    try:
        yield engine
    finally:
        engine.dispose()


def new_target():
    return ScrapeTarget(
        id=uuid4(), company_name="Persistence test", domain="example.org",
        website_url=f"https://example.org/{uuid4().hex}",
    )


def test_dedicated_postgres_recovery_schema(pg_engine):
    from sqlalchemy import inspect
    from app.scraping.db import ScrapingBase

    with pg_engine.connect() as connection:
        catalog = inspect(connection)
        assert set(catalog.get_table_names(schema="public")) == set(ScrapingBase.metadata.tables) | {
            "alembic_version_scraping",
        }
        assert connection.exec_driver_sql(
            "SELECT version_num FROM public.alembic_version_scraping"
        ).scalar_one() == "e5af102b3c64"
        for name, table in ScrapingBase.metadata.tables.items():
            columns = {c["name"]: c for c in catalog.get_columns(name)}
            assert set(columns) == set(table.c.keys())
            for column in table.c:
                assert columns[column.name]["nullable"] == column.nullable
            constraints = {c["name"] for c in catalog.get_check_constraints(name)}
            assert constraints == {c.name for c in table.constraints if hasattr(c, "sqltext")}
            indexes = {i["name"] for i in catalog.get_indexes(name) if not i.get("duplicates_constraint")}
            assert indexes == {i.name for i in table.indexes}
        for name in ("nav_observations", "fund_observations"):
            fk, = catalog.get_foreign_keys(name)
            assert fk["constrained_columns"] == ["scrape_run_id", "run_status"]
            assert fk["referred_columns"] == ["id", "status"]
            assert fk["options"]["ondelete"] == "RESTRICT"


def result(units="123.456789", name="Example Fund"):
    return ExtractionResult(
        fund_name=name, observation_date=SOURCE_DATE, closing_units=Decimal(units),
    )


@pytest.fixture
def sessions(pg_engine):
    # Each service call owns a fresh session. Commits release only its savepoint.
    with pg_engine.connect() as connection:
        outer = connection.begin()
        try:
            yield lambda: SessionLocal(bind=connection, join_transaction_mode="create_savepoint")
        finally:
            outer.rollback()


@pytest.fixture
def target_id(sessions):
    target = new_target()
    with sessions() as db, db.begin():
        db.add(target)
    return target.id


@pytest.fixture
def service(sessions):
    return ScrapePersistence(sessions)


@pytest.fixture
def running(service, target_id):
    run_id = service.create_run(target_id, SLOT)
    service.start_run(run_id)
    return run_id


@pytest.mark.parametrize("value", ["0.0000", "1.1234567890"])
def test_postgres_nonnegative_nav_round_trip(service, running, value):
    price = NAVResult(
        fund_name="Test", observation_date=SOURCE_DATE, closing_nav=Decimal(value),
        scraped_at=SLOT, source_name="Example", source_identifier="A",
    )
    assert service.save_results(running, [price, price]) == "SUCCESS"
    assert service.get_nav_observations(running) == [price, price]


@pytest.mark.parametrize("invalid", ["-0.0000000001", "NaN"])
def test_postgres_rejects_invalid_nav_at_database_level(service, running, sessions, invalid):
    from app.scraping.models import NAVObservation

    price = NAVResult(
        fund_name="Test", observation_date=SOURCE_DATE, closing_nav=Decimal("0"),
        scraped_at=SLOT, source_name="Example", source_identifier="A",
    )
    assert service.save_results(running, [price]) == "SUCCESS"
    # Generate NaN in PostgreSQL itself to bypass Python and driver conversion.
    value = literal_column("'NaN'::numeric") if invalid == "NaN" else Decimal(invalid)
    with pytest.raises(IntegrityError) as error, sessions() as db, db.begin():
        db.add(NAVObservation(scrape_run_id=running, closing_nav=value,
                              **price.model_dump(exclude={"closing_nav"})))
    assert error.value.orig.sqlstate == "23514"
    assert error.value.orig.diag.constraint_name == "check_nav_nonnegative"
    assert service.get_nav_observations(running) == [price]


def test_nav_provenance_and_repeated_prices(service, target_id, running):
    price = NAVResult(
        fund_name="Example Fund", observation_date=SOURCE_DATE,
        closing_nav=Decimal("980.5900"), scraped_at=SLOT,
        source_name="MFNAV", source_identifier="100033",
    )
    service.save_results(running, [price, price])
    other_run = service.create_run(target_id, SLOT + timedelta(minutes=30))
    other = price.model_copy(update={
        "source_name": "Example AMC", "closing_nav": Decimal("980.6100"),
        "scraped_at": SLOT + timedelta(minutes=30), "source_updated_at": SLOT,
    })
    service.save_results(other_run, [other])
    assert service.get_nav_observations(running) == [price, price]
    assert service.get_nav_observations(other_run) == [other]
    assert service.get_observations(running) == []


def test_nav_storage_refuses_rounding(service, running, sessions):
    price = NAVResult(
        fund_name="Example Fund", observation_date=SOURCE_DATE,
        closing_nav=Decimal("1.12345678901"), scraped_at=SLOT,
        source_name="Example AMC", source_identifier="A",
    )
    with pytest.raises(ValueError, match="NUMERIC"):
        service.save_results(running, [price])
    assert_unfinished(sessions, running)
    assert service.get_nav_observations(running) == []


def test_create_pending_and_start(service, sessions, target_id):
    run_id = service.create_run(target_id, SLOT)
    with sessions() as db:
        run = db.get(ScrapeRun, run_id)
        assert run.status == "PENDING" and run.retry_count == 0
        assert run.target_id == target_id and run.scheduled_at == SLOT
        assert run.started_at is None and run.completed_at is None
    service.start_run(run_id)
    with sessions() as db:
        run = db.get(ScrapeRun, run_id)
        assert run.status == "RUNNING" and run.started_at.utcoffset() is not None
        assert run.completed_at is None


def test_single_success_and_timestamps(service, sessions, running):
    assert service.save_results(running, [result()], response_code=200) == "SUCCESS"
    with sessions() as db:
        run = db.get(ScrapeRun, running)
        assert run.status == "SUCCESS" and run.error_message is None
        assert run.response_code == 200 and run.started_at <= run.completed_at
        assert run.completed_at.utcoffset() is not None
        assert run.target.last_checked_at == run.target.last_success_at == run.completed_at
        row, = run.observations
        assert row.scrape_run_id == running and row.run_status == "SUCCESS"
        assert row.scraped_at == run.completed_at
        assert row.observation_date == SOURCE_DATE
        assert row.closing_units == Decimal("123.456789")
        assert row.fund_name == "Example Fund"


def test_multiple_and_identical_observations_after_session_close(service, running):
    first = result()
    second = result("0", "Second Fund")
    assert service.save_results(running, [first, second, first]) == "SUCCESS"
    # get_observations has closed its own session before returning these values.
    rows = service.get_observations(running)
    assert all(isinstance(row, ExtractionResult) for row in rows)
    assert len(rows) == 3 and rows.count(first) == 2 and rows.count(second) == 1
    assert all(row.observation_date == SOURCE_DATE for row in rows)


@pytest.mark.parametrize("units", ["0", "1.123456000", "99999999999999.999999"])
def test_exact_numeric_storage(service, running, units):
    service.save_results(running, [result(units)])
    row, = service.get_observations(running)
    assert row.closing_units == Decimal(units)
    assert row.closing_units.as_tuple().exponent == -6


def assert_unfinished(sessions, run_id):
    with sessions() as db:
        run = db.get(ScrapeRun, run_id)
        assert run.status == "RUNNING" and run.completed_at is None
        assert run.response_code is None and run.error_message is None
        assert run.target.last_checked_at is None and run.target.last_success_at is None
        assert run.observations == []


@pytest.mark.parametrize("units", ["1.1234567", "0.0000001", "100000000000000"])
def test_unrepresentable_batch_rejected(service, sessions, running, units):
    batch = [result(), result(units)]
    with pytest.raises(ValueError, match="NUMERIC"):
        service.save_results(running, batch)
    assert_unfinished(sessions, running)


@pytest.mark.parametrize("units", ["-1", "-0.0000004", "NaN", "Infinity", "-Infinity"])
def test_invalid_decimal_rejected_at_both_boundaries(service, sessions, running, units):
    with pytest.raises(ValidationError):
        result(units)
    # Exercise the storage guard independently without altering production validation.
    invalid = result().model_copy(update={"closing_units": Decimal(units)})
    with pytest.raises(ValueError, match="finite nonnegative"):
        service.save_results(running, [result(), invalid])
    assert_unfinished(sessions, running)


def test_empty_results_record_failure(service, sessions, running):
    assert service.save_results(running, iter(()), response_code=200) == "FAILED"
    with sessions() as db:
        run = db.get(ScrapeRun, running)
        assert run.status == "FAILED" and run.response_code == 200
        assert "no observations" in run.error_message
        assert run.target.last_success_at is None and run.observations == []
        assert run.completed_at is not None and run.target.last_checked_at == run.completed_at


def test_failure_preserves_previous_success(service, sessions, target_id, running):
    service.save_results(running, [result()])
    with sessions() as db:
        previous = db.get(ScrapeTarget, target_id).last_success_at
        assert previous is not None
    failed = service.create_run(target_id, SLOT + timedelta(minutes=30))
    service.start_run(failed)
    service.record_failure(failed, "Source unavailable", response_code=503)
    with sessions() as db:
        run = db.get(ScrapeRun, failed)
        assert run.status == "FAILED" and run.response_code == 503
        assert run.error_message == "Source unavailable" and run.observations == []
        assert run.target.last_success_at == previous
        assert run.target.last_checked_at == run.completed_at > previous
    assert service.get_observations(running) == [result()]


def test_database_insert_failure_rolls_back_entire_completion(service, sessions, running):
    inserted = []

    def force_duplicate_key(mapper, connection, row):
        # Fail inside PostgreSQL after a real observation INSERT has succeeded.
        if row.scrape_run_id == running:
            inserted.append(row.id)
            connection.execute(FundObservation.__table__.insert().values(
                id=row.id, scrape_run_id=running, fund_name=row.fund_name,
                observation_date=row.observation_date, closing_units=row.closing_units,
            ))

    event.listen(FundObservation, "after_insert", force_duplicate_key)
    try:
        with pytest.raises(IntegrityError) as exc:
            service.save_results(running, [result(), result("2")], response_code=200)
        assert inserted and exc.value.orig.sqlstate == "23505"
    finally:
        event.remove(FundObservation, "after_insert", force_duplicate_key)
    assert_unfinished(sessions, running)
    service.record_failure(running, "Storage failed")
    assert service.get_observations(running) == []


@pytest.mark.parametrize("terminal", ["SUCCESS", "FAILED"])
def test_invalid_transitions(service, sessions, running, terminal):
    with pytest.raises(RunStateError):
        service.start_run(running)
    if terminal == "SUCCESS":
        service.save_results(running, [result()])
    else:
        service.record_failure(running, "Unavailable")
    with pytest.raises(RunStateError):
        service.start_run(running)
    with pytest.raises(RunStateError):
        service.record_failure(running, "Overwrite")
    with pytest.raises(RunStateError):
        service.save_results(running, [result("2")])
    with sessions() as db:
        assert db.get(ScrapeRun, running).status == terminal
    assert service.get_observations(running) == ([result()] if terminal == "SUCCESS" else [])


def test_concurrent_completions_have_one_winner(pg_engine):
    """Independent connections need a committed seed visible to both writers."""
    target = new_target()
    run_id = uuid4()
    target_id = target.id
    barrier = Barrier(2, timeout=10)

    def sessions():
        return SessionLocal(bind=pg_engine)

    def complete(outcome):
        def synchronized_session():
            db = sessions()

            @event.listens_for(db, "after_begin", once=True)
            def rendezvous(session, transaction, connection):
                barrier.wait()

            return db

        service = ScrapePersistence(synchronized_session)
        try:
            if outcome == "SUCCESS":
                return service.save_results(run_id, [result()], response_code=200)
            service.record_failure(run_id, "Unavailable", response_code=503)
            return "FAILED"
        except RunStateError:
            return "REJECTED"

    # Only enter the cleanup block after both fresh UUIDs were inserted together.
    with sessions() as db, db.begin():
        db.add(ScrapeRun(
            id=run_id, target=target, scheduled_at=SLOT, status="RUNNING", execution_origin="MANUAL",
            started_at=datetime.now(timezone.utc),
        ))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(complete, ["SUCCESS", "FAILED"]))
        assert outcomes.count("REJECTED") == 1
        with sessions() as db:
            run = db.get(ScrapeRun, run_id)
            assert run.status in outcomes and run.completed_at is not None
            assert run.target.last_checked_at == run.completed_at
            if run.status == "SUCCESS":
                assert run.response_code == 200 and run.error_message is None
                assert run.target.last_success_at == run.completed_at
                row, = run.observations
                assert row.closing_units == result().closing_units
            else:
                assert run.status == "FAILED" and run.response_code == 503
                assert run.error_message == "Unavailable" and run.observations == []
                assert run.target.last_success_at is None
    finally:
        with sessions() as db, db.begin():
            db.execute(delete(FundObservation).where(FundObservation.scrape_run_id == run_id))
            db.execute(delete(ScrapeRun).where(ScrapeRun.id == run_id, ScrapeRun.target_id == target_id))
            db.execute(delete(ScrapeTarget).where(ScrapeTarget.id == target_id))


def live_schedule():
    """Choose a daytime test zone without replacing PostgreSQL's real clock."""
    now = datetime.now(timezone.utc)
    zone = "UTC" if 2 <= now.hour <= 21 else "Asia/Kolkata"
    config = ScheduleConfig(timezone=zone, start=time(0), end=time(23, 59))
    return config, now - timedelta(minutes=1)


def test_postgres_racing_claims_and_recovery(pg_engine):
    """Two real connections race on one fresh run. Never scan unrelated leases."""
    target = new_target()
    key, target_id = uuid4(), target.id
    schedule, slot = live_schedule()

    def factory():
        return SessionLocal(bind=pg_engine)

    store = ScrapePersistence(factory, schedule=schedule)
    with factory() as db, db.begin():
        db.add(ScrapeRun(id=key, target=target, scheduled_at=slot, execution_origin="SCHEDULED"))

    def race(operation):
        gate = Barrier(2, timeout=10)

        def compete(_):
            gate.wait()
            try:
                return operation()
            except RunStateError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(compete, range(2)))

    try:
        claims = race(lambda: store.claim_pending(key, slot))
        assert claims.count(None) == 1
        owner = next(c for c in claims if c is not None)
        # Simulate abrupt termination immediately after the claim commit.
        with factory() as db, db.begin():
            run = db.get(ScrapeRun, key, with_for_update=True)
            run.started_at = run.last_attempt_at = slot - timedelta(minutes=4)
            run.last_heartbeat_at = slot - timedelta(minutes=3)
            run.lease_expires_at = slot - timedelta(minutes=1)
        assert sorted(race(lambda: store.recover_expired_leases(run_id=key))) == [0, 1]
        with factory() as db, db.begin():
            run = db.get(ScrapeRun, key, with_for_update=True)
            assert run.status == "PENDING" and run.next_retry_at is not None
            run.next_retry_at = slot - timedelta(seconds=1)
        replacement = store.claim_pending(key, slot)
        assert replacement.token != owner.token
        with pytest.raises(RunStateError):
            store.save_results(key, [result()], token=owner.token)
        store.fail_attempt(key, replacement.token, Failure(Category.INVALID), "Invalid data")
        assert store.get_observations(key) == []
    finally:
        with factory() as db, db.begin():
            db.execute(delete(FundObservation).where(FundObservation.scrape_run_id == key))
            db.execute(delete(ScrapeRun).where(ScrapeRun.id == key, ScrapeRun.target_id == target_id))
            db.execute(delete(ScrapeTarget).where(ScrapeTarget.id == target_id))


def test_leased_batch_interruption_and_lost_commit_ack(sessions, target_id):
    """Simulate failure during insertion and a lost acknowledgement after savepoint commit."""
    schedule, slot = live_schedule()
    store = ScrapePersistence(sessions, schedule=schedule)
    key = uuid4()
    with sessions() as db, db.begin():
        db.add(ScrapeRun(id=key, target_id=target_id, scheduled_at=slot, execution_origin="SCHEDULED"))
    owner = store.claim_pending(key, slot)
    price = NAVResult(
        fund_name="Fund", observation_date=SOURCE_DATE, closing_nav=Decimal("12.1234567890"),
        scraped_at=SLOT, source_name="Provider", source_identifier="1",
    )
    from app.scraping.models import NAVObservation

    def interrupt(mapper, connection, row):
        if row.scrape_run_id == key:
            raise RuntimeError("lost worker")

    event.listen(NAVObservation, "after_insert", interrupt)
    try:
        with pytest.raises(RuntimeError, match="lost worker"):
            store.save_results(key, [price, price], token=owner.token)
    finally:
        event.remove(NAVObservation, "after_insert", interrupt)
    assert store.get_nav_observations(key) == []

    calls = 0

    def uncertain():
        nonlocal calls
        calls += 1
        db = sessions()
        if calls != 2:  # lease extension, observation commit, reconciliation
            return db

        @event.listens_for(db, "after_commit", once=True)
        def lost_reply(session):
            raise ConnectionError("lost acknowledgement")

        return db

    assert ScrapePersistence(uncertain, schedule=schedule).save_results(
        key, [price, price], token=owner.token,
    ) == "SUCCESS"
    assert calls == 3
    with pytest.raises(RunStateError):
        store.fail_attempt(key, owner.token, Failure(Category.NETWORK, True), "Lost reply")
    assert store.get_nav_observations(key) == [price, price]


@pytest.mark.parametrize("missing", [
    "lease_token", "lease_expires_at", "worker_id", "last_heartbeat_at",
    "last_attempt_at", "started_at", "retry_deadline_at",
])
def test_incomplete_scheduled_lease_rejected(sessions, target_id, missing):
    run = ScrapeRun(
        target_id=target_id, scheduled_at=SLOT, execution_origin="SCHEDULED",
        status="RUNNING", lease_token=uuid4(), worker_id="worker",
        started_at=SLOT, last_attempt_at=SLOT, last_heartbeat_at=SLOT,
        lease_expires_at=SLOT + timedelta(minutes=2), retry_deadline_at=SLOT + timedelta(minutes=25),
    )
    setattr(run, missing, None)
    with pytest.raises(IntegrityError) as error, sessions() as db, db.begin():
        db.add(run)
    assert error.value.orig.diag.constraint_name == "ck_scrape_run_lease"


@pytest.mark.parametrize("offset", [None, 0, 25, 30])
def test_incomplete_or_invalid_scheduled_retry(sessions, target_id, offset):
    with pytest.raises(IntegrityError) as error, sessions() as db, db.begin():
        db.add(ScrapeRun(
            target_id=target_id, scheduled_at=SLOT, execution_origin="SCHEDULED",
            started_at=SLOT, last_attempt_at=SLOT, failure_category="NETWORK", error_message="Timeout",
            retry_deadline_at=SLOT + timedelta(minutes=25),
            next_retry_at=None if offset is None else SLOT + timedelta(minutes=offset),
        ))
    assert error.value.orig.diag.constraint_name == "ck_scrape_run_retry"


@pytest.mark.parametrize("status", ["PENDING", "RUNNING", "FAILED", "SKIPPED", "RATE_LIMITED"])
def test_postgres_nav_requires_success(sessions, target_id, status):
    from app.scraping.models import NAVObservation

    key = uuid4()
    with sessions() as db, db.begin():
        db.add(ScrapeRun(id=key, target_id=target_id, execution_origin="LEGACY",
                         scheduled_at=SLOT, status=status))
    with pytest.raises(IntegrityError) as error, sessions() as db, db.begin():
        db.add(NAVObservation(scrape_run_id=key, fund_name="Test", observation_date=SOURCE_DATE,
                              closing_nav=Decimal("12.0000000001"), scraped_at=SLOT,
                              source_name="Example", source_identifier="A"))
    assert error.value.orig.diag.constraint_name == "fk_nav_successful_run"


def test_large_nav_batch_and_renewal(sessions, target_id):
    schedule, slot = live_schedule()
    store = ScrapePersistence(sessions, batch_size=100, schedule=schedule)
    key = uuid4()
    with sessions() as db, db.begin():
        db.add(ScrapeRun(id=key, target_id=target_id, execution_origin="SCHEDULED", scheduled_at=slot))
    owner = store.claim_pending(key, slot)
    extended = store.renew_lease(key, owner.token, finalizing=True)
    store.renew_lease(key, owner.token)
    with sessions() as db:
        assert db.get(ScrapeRun, key).lease_expires_at >= extended
    price = NAVResult(fund_name="Bulk", closing_nav=Decimal("1.0000000001"),
                      observation_date=SOURCE_DATE, source_name="P", source_identifier="X", scraped_at=SLOT)
    store.save_results(key, [price] * 1001, token=owner.token)
    assert store.get_nav_observations(key) == [price] * 1001


def test_postgres_concurrent_probe_admission(pg_engine):
    def factory():
        return SessionLocal(bind=pg_engine)

    schedule, slot = live_schedule()
    store = ScrapePersistence(factory, schedule=schedule)
    gate = Barrier(2, timeout=10)
    target = new_target()
    target_id = target.id
    target.suspended_until = datetime.now(timezone.utc) - timedelta(hours=1)
    target.consecutive_failures = 5
    slots = {uuid4(): slot, uuid4(): slot - timedelta(minutes=30)}
    with factory() as db, db.begin():
        for key, slot in slots.items():
            db.add(ScrapeRun(id=key, target=target, scheduled_at=slot, execution_origin="SCHEDULED"))

    def probe(key):
        gate.wait()
        return store.claim_pending(key, slots[key])

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(probe, slots))
        assert results.count(None) == 1
        with factory() as db:
            assert sorted(db.scalars(select(ScrapeRun.status).where(
                ScrapeRun.target_id == target_id))) == ["RUNNING", "SKIPPED"]
    finally:
        with factory() as db, db.begin():
            db.execute(delete(ScrapeRun).where(ScrapeRun.target_id == target_id,
                                               ScrapeRun.id.in_(list(slots))))
            db.execute(delete(ScrapeTarget).where(ScrapeTarget.id == target_id))
