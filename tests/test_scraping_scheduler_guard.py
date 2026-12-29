"""Offline ownership tests. Use --noconftest to avoid application database fixtures."""

import asyncio
from threading import Event, get_ident
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.pool import QueuePool

from app.scraping import run_scheduler, scheduler_guard
from app.scraping.schedule_config import ScheduleConfig
from app.scraping.scheduler_guard import AdmissionClosed, OwnershipLost, SchedulerOwnershipGuard


class Session:
    """Private fake session with controllable acquisition and probe boundaries."""

    def __init__(self):
        self.info = SimpleNamespace(backend_pid=73)
        self.connection = SimpleNamespace(dbapi_connection=self)
        self.invalidated = False
        self.pid = 73
        self.autocommit = False
        self.closed = False
        self.granted = True
        self.held = True
        self.acquire_error = self.probe_error = None
        self.on_acquire = self.on_probe = lambda: None
        self.calls = []
        self.threads = set()

    def execute(self, sql, params=None):
        self.threads.add(get_ident())
        assert not self.closed
        if sql.startswith(("SET TRANSACTION", "SELECT pg_catalog.set_config")):
            assert not self.autocommit
            return
        assert self.autocommit or getattr(self, "in_transaction", False)
        if "pg_try_advisory_lock" in sql:
            self.calls.append("acquire")
            assert "ownbooks:scraping:scheduler" in sql
            self.on_acquire()
            if self.acquire_error:
                raise self.acquire_error
            answer = self.pid, self.granted
        else:
            self.calls.append("probe")
            assert "pg_catalog.pg_locks" in sql and "pg_backend_pid()" in sql
            assert "ExclusiveLock" in sql and "l.granted" in sql
            assert "ownbooks:scraping:scheduler" in sql and "objsubid = 1" in sql
            self.on_probe()
            if self.probe_error:
                raise self.probe_error
            answer = self.pid, self.held
        return SimpleNamespace(fetchone=lambda: answer)

    def close(self):
        self.threads.add(get_ident())
        self.calls.append("close")
        self.closed = True


@pytest.fixture
def session(monkeypatch):
    fake = Session()
    database = SimpleNamespace(config=object(), sessions=object())
    monkeypatch.setattr(scheduler_guard, "get_scraping_database", lambda: database)
    monkeypatch.setattr(run_scheduler, "get_scraping_database", lambda: database)
    monkeypatch.setattr(scheduler_guard, "_checkout", Mock(return_value=fake))
    return fake


def pause_operation():
    """Signal the event loop from the executor and block until explicitly released."""
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), Event()

    def pause():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "test did not release the guard operation"

    return pause, entered, release


def test_detached_proxy_retains_original_psycopg_session(session):
    """Exercise SQLAlchemy's real detach semantics with a fake DBAPI session."""
    pool = QueuePool(lambda: session, reset_on_return=None)
    proxy = pool.connect()
    proxy.detach()
    link = SimpleNamespace(connection=proxy, closed=False, invalidated=False, close=proxy.close)
    scheduler_guard._checkout.return_value = link

    async def scenario():
        guard = SchedulerOwnershipGuard()
        try:
            await guard.acquire()
            assert guard._connection is session
            await guard.verify()
        finally:
            await guard.close()

    asyncio.run(scenario())
    assert session.calls == ["acquire", "probe", "probe", "close"]
    assert session.closed


def test_original_session_and_idempotent_close(session):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        await guard.verify()
        assert guard.is_owned and not guard.ownership_lost.is_set()
        await asyncio.gather(guard.close(), guard.close())
        await guard.close()
        assert not guard.is_owned
        with pytest.raises(RuntimeError):
            await guard.acquire()
        with pytest.raises(OwnershipLost):
            await guard.verify()

    asyncio.run(scenario())
    assert session.calls == ["acquire", "probe", "probe", "close"]
    assert len(session.threads) == 1 and get_ident() not in session.threads


@pytest.mark.parametrize("busy", [True, False])
def test_rejected_or_failed_acquisition_closes(session, busy):
    session.granted = not busy
    if not busy:
        session.acquire_error = ConnectionError("unavailable")
    scheduler = Mock(config=ScheduleConfig(), start=AsyncMock())
    with pytest.raises(RuntimeError if busy else ConnectionError):
        asyncio.run(run_scheduler.serve(scheduler, asyncio.Event()))
    scheduler.start.assert_not_awaited()
    assert session.calls == ["acquire", "close"]


@pytest.mark.parametrize("loss", ["disconnect", "missing", "pid", "driver_pid", "closed"])
def test_loss_is_permanent(session, loss):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        if loss == "disconnect":
            session.probe_error = ConnectionError("disconnected")
        elif loss == "missing":
            session.held = False
        elif loss == "pid":
            session.pid += 1
        elif loss == "driver_pid":
            session.info.backend_pid += 1
        else:
            session.closed = True
        try:
            with pytest.raises(OwnershipLost):
                await guard.verify()
            assert guard.ownership_lost.is_set() and not guard.is_owned
            with pytest.raises(RuntimeError):
                await guard.acquire()
            with pytest.raises(OwnershipLost):
                await guard.verify()
            scheduler_guard._checkout.assert_called_once()
        finally:
            await guard.close()

    asyncio.run(scenario())
    assert session.calls.count("acquire") == 1


def test_probe_timeout_is_permanent_and_close_waits(session, monkeypatch):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        session.on_probe, entered, release = pause_operation()
        # Expire the real asyncio timeout only once the probe is in the executor.
        finished = asyncio.Event()
        loop = asyncio.get_running_loop()
        pause = session.on_probe

        def delayed_success():
            pause()
            loop.call_soon_threadsafe(finished.set)

        session.on_probe = delayed_success
        deadline = asyncio.timeout(None)
        timeout = Mock(return_value=deadline)
        with monkeypatch.context() as patch:
            patch.setattr(scheduler_guard.asyncio, "timeout", timeout)
            probe = asyncio.create_task(guard.verify())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                deadline.reschedule(asyncio.get_running_loop().time())
                with pytest.raises(OwnershipLost, match="timed out"):
                    await probe
                timeout.assert_called_once_with(5.0)
                assert guard.ownership_lost.is_set() and not session.closed
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
                assert not guard.is_owned and guard.ownership_lost.is_set()
                with pytest.raises(OwnershipLost):
                    await guard.verify()
            finally:
                release.set()
                await guard.close()
        assert guard.ownership_lost.is_set() and not guard.is_owned

    asyncio.run(scenario())
    assert session.calls == ["acquire", "probe", "probe", "close"]


def test_cancel_during_acquisition(session):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        session.on_acquire, entered, release = pause_operation()
        task = asyncio.create_task(guard.acquire())
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            await asyncio.wait_for(guard.ownership_lost.wait(), 3)
            assert not session.closed
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session.closed and not guard.is_owned

    asyncio.run(scenario())


def test_serialized_verification_and_cancelled_cleanup(session):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        session.on_probe, entered, release = pause_operation()
        first = asyncio.create_task(guard.verify())
        second_started = asyncio.Event()
        closing = asyncio.Event()

        async def another_probe():
            second_started.set()
            await guard.verify()

        async def cleanup():
            closing.set()
            await guard.close()

        try:
            await asyncio.wait_for(entered.wait(), 3)
            second = asyncio.create_task(another_probe())
            await second_started.wait()
            close = asyncio.create_task(cleanup())
            await closing.wait()
            close.cancel()
            assert session.calls == ["acquire", "probe", "probe"]
            assert not session.closed
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await close
        assert session.closed
        for task in (first, second):
            with pytest.raises(OwnershipLost):
                await task
        await guard.close()

    asyncio.run(scenario())
    assert len(session.threads) == 1 and session.calls.count("close") == 1


def test_old_cleanup_never_touches_replacement(session):
    replacement = Session()
    replacement.pid = replacement.info.backend_pid = 99
    scheduler_guard._checkout.side_effect = [session, replacement]

    async def scenario():
        old, new = SchedulerOwnershipGuard(), SchedulerOwnershipGuard()
        await old.acquire()
        session.held = False
        with pytest.raises(OwnershipLost):
            await old.verify()
        await new.acquire()
        try:
            await old.close()
            assert session.closed and not replacement.closed
            await new.verify()
            assert new.is_owned
        finally:
            await new.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("event", ["return", "exception", "cancel", "startup", "stop", "loss"])
def test_serve_surfaces_monitor_exit_and_cleans_up(session, monkeypatch, event):
    async def scenario():
        stop = asyncio.Event()

        async def start():
            if event == "startup":
                raise ValueError("startup failed")
            if event == "stop":
                stop.set()
            if event == "loss":
                session.held = False

        async def unexpected(guard):
            if event == "exception":
                raise ValueError("monitor failed")
            if event == "cancel":
                raise asyncio.CancelledError

        if event in ("return", "exception", "cancel"):
            monkeypatch.setattr(SchedulerOwnershipGuard, "monitor", unexpected)
        scheduler = Mock(config=ScheduleConfig(ownership_check_interval=0.01),
                         start=AsyncMock(side_effect=start), shutdown=AsyncMock(),
                         uses_factory=Mock(return_value=True))
        service = asyncio.wait_for(run_scheduler.serve(scheduler, stop), 3)
        if event == "stop":
            await service
        else:
            with pytest.raises(ValueError if event in ("startup", "exception") else OwnershipLost):
                await service
        scheduler.shutdown.assert_awaited_once()
        assert session.closed and session.calls.count("close") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["ownership_check_timeout", "ownership_check_interval", "admission_timeout"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), True])
def test_invalid_monitor_settings(field, value):
    with pytest.raises(ValueError):
        ScheduleConfig(**{field: value})


@pytest.fixture
def transactions(session):
    """Model transaction outcomes separately from the simulated physical session."""
    outcomes = []

    @contextmanager
    def begin():
        session.in_transaction = True
        try:
            yield
        except BaseException:
            outcomes.append("rollback")
            raise
        else:
            outcomes.append("commit")
            if getattr(session, "lost_reply", False):
                raise ConnectionError("acknowledgement lost")
        finally:
            session.in_transaction = False

    @contextmanager
    def factory(*, bind):
        assert bind is session and not session.autocommit
        yield SimpleNamespace(begin=begin, connection=lambda: bind, flush=lambda: None)

    scheduler_guard.get_scraping_database().sessions = factory
    return outcomes


def test_serialized_admission_and_transaction_rollback(session, transactions):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        pause, entered, release = pause_operation()
        sequence = []

        def operation(number, *, _session):
            assert _session.connection() is session
            assert get_ident() in session.threads and session.in_transaction
            sequence.append(number)
            if number == 1:
                pause()
            if number == 3:
                raise ValueError("operation rejected")
            return number

        try:
            first = asyncio.create_task(guard.admit(operation, 1))
            await asyncio.wait_for(entered.wait(), 3)
            waiting = asyncio.Event()

            async def next_operation():
                waiting.set()
                return await guard.admit(operation, 2)

            second = asyncio.create_task(next_operation())
            await waiting.wait()
            assert sequence == [1]
            release.set()
            assert await asyncio.gather(first, second) == [1, 2]
            with pytest.raises(ValueError, match="operation rejected"):
                await guard.admit(operation, 3)
            await guard.verify()
            assert sequence == [1, 2, 3] and guard.is_owned
            assert transactions == ["commit", "commit", "rollback"]
        finally:
            release.set()
            await guard.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["prepare_slot", "claim_pending", "recover_expired_leases",
                                  "expire_pending", "skip_suspended"])
def test_loss_during_admission_aborts_and_blocks_resubmission(session, transactions, name):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        pause, entered, release = pause_operation()
        operation = Mock(name=name, side_effect=lambda **kwargs: pause())
        pending = asyncio.create_task(guard.admit(operation))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            guard.mark_lost()
            release.set()
            with pytest.raises((AdmissionClosed, OwnershipLost)):
                await pending
            with pytest.raises(OwnershipLost):
                await guard.admit(operation)
            operation.assert_called_once()
            assert transactions == ["rollback"]
        finally:
            release.set()
            await guard.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["replacement", "missing", "commit"])
def test_no_replay_or_fallback(session, transactions, reason):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        operation = Mock()
        if reason == "replacement":
            session.connection.dbapi_connection = Session()
        elif reason == "missing":
            session.held = False
        else:
            session.lost_reply = True
        try:
            for _ in range(2):
                with pytest.raises(OwnershipLost):
                    await guard.admit(operation)
            assert operation.call_count == int(reason == "commit")
            assert transactions == (["commit"] if reason == "commit" else [])
            assert guard.ownership_lost.is_set()
            scheduler_guard._checkout.assert_called_once()
        finally:
            await guard.close()
        if reason == "replacement":
            assert not session.connection.dbapi_connection.closed

    asyncio.run(scenario())


def test_cancelling_waiter_does_not_abandon_transaction(session, transactions):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        pause, entered, release = pause_operation()
        pending = asyncio.create_task(guard.admit(lambda **kwargs: pause()))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            guard.close_admission()
            pending.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert transactions == ["rollback"]
            with pytest.raises(AdmissionClosed):
                await guard.admit(Mock())
        finally:
            release.set()
            await guard.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["prepare_slot", "claim_pending", "recover_expired_leases",
                                  "expire_pending", "skip_suspended"])
def test_real_mutations_use_supplied_transaction(name):
    from datetime import datetime, timezone
    from uuid import uuid4
    from app.scraping.persistence import ScrapePersistence

    # Stop at the first ORM call. No engine, connection or statement execution.
    factory = Mock(side_effect=AssertionError("unexpected independent admission session"))
    store = ScrapePersistence(factory)
    bound = Mock()
    bound.in_transaction.return_value = True
    bound.get_bind.side_effect = LookupError("bound operation")
    bound.scalar.side_effect = LookupError("bound operation")
    slot = datetime(2026, 12, 28, 11, 30, tzinfo=timezone.utc)
    args = {"prepare_slot": (slot,), "claim_pending": (uuid4(), slot)}.get(name, ())
    with pytest.raises(LookupError, match="bound operation"):
        getattr(store, name)(*args, _session=bound)
    factory.assert_not_called()
    bound.in_transaction.assert_called_once()


def test_admission_deadline_signals_loss_before_driver_returns(session, transactions, monkeypatch):
    async def scenario():
        guard = SchedulerOwnershipGuard()
        await guard.acquire()
        pause, entered, release = pause_operation()
        deadline = asyncio.timeout(None)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(scheduler_guard.asyncio, "timeout", Mock(return_value=deadline))
                operation = asyncio.create_task(guard.admit(lambda **kw: pause()))
                await asyncio.wait_for(entered.wait(), 3)
                deadline.reschedule(asyncio.get_running_loop().time())
                await asyncio.wait_for(guard.ownership_lost.wait(), 3)
                assert not guard.is_owned and not session.closed
                release.set()
                with pytest.raises(OwnershipLost):
                    await operation
                assert transactions == ["rollback"]
        finally:
            release.set()
            await guard.close()

    asyncio.run(scenario())
