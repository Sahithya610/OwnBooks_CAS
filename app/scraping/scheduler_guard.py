"""One-shot scheduler ownership on a private, identity-checked psycopg session."""

import asyncio
from contextvars import copy_context
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

from sqlalchemy import event

from app.scraping.db import get_scraping_database
from app.scraping.schedule_config import DEFAULT_SCHEDULE, ScheduleConfig


_KEY = "pg_catalog.hashtextextended('ownbooks:scraping:scheduler', 0)"
_ACQUIRE = f"SELECT pg_catalog.pg_backend_pid(), pg_catalog.pg_try_advisory_lock({_KEY})"
# PostgreSQL splits a single bigint advisory key across two unsigned OIDs.
# objsubid=1 distinguishes it from the two-integer advisory lock namespace.
_VERIFY = f"""
    SELECT pg_catalog.pg_backend_pid(), EXISTS (
        SELECT 1 FROM pg_catalog.pg_locks AS l
        WHERE l.locktype = 'advisory' AND l.granted AND l.mode = 'ExclusiveLock'
          AND l.pid = pg_catalog.pg_backend_pid()
          AND l.database = (SELECT oid FROM pg_catalog.pg_database
                            WHERE datname = pg_catalog.current_database())
          AND l.objsubid = 1
          AND l.classid::bigint = (({_KEY} >> 32) & 4294967295)
          AND l.objid::bigint = ({_KEY} & 4294967295)
    )
"""


class OwnershipLost(RuntimeError):
    """The original scheduler session can no longer establish ownership."""


class AdmissionClosed(RuntimeError):
    """Local shutdown cancelled admission before commit."""


def _checkout(database, before_statement):
    """Detach an engine checkout created by the scraping database guard."""
    link = database.engine.connect()
    try:
        link.detach()
        event.listen(link, "before_cursor_execute", before_statement)
        return link
    except BaseException:
        link.close()
        raise


class SchedulerOwnershipGuard:
    """Single event-loop owner. Only the private executor touches the connection.

    Acquisition, probes and admission transactions share a single serialized
    lane. Close queues behind any outstanding operation, including on timeout.
    """

    def __init__(self, config: ScheduleConfig = DEFAULT_SCHEDULE):
        self._config = config
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scraping-guard")
        self._operation = asyncio.Lock()
        self._started = False
        self._owned = False
        self._monitoring = False
        self._wake = asyncio.Event()
        self.ownership_lost = asyncio.Event()
        self._closing: asyncio.Future | None = None
        self._connection = None
        self._link = None
        self._sessions = None
        self._closed_gate = Event()
        self._deadline = None
        self._probe_ready = asyncio.Event()
        self._probe_ready.set()
        self._pid: int | None = None
        self.last_verified_at: datetime | None = None

    @property
    def owned_pid(self) -> int | None:
        return self._pid if self.is_owned else None

    @property
    def is_owned(self) -> bool:
        return self._owned and self._closing is None and not self.ownership_lost.is_set()

    def _lose(self) -> None:
        self.close_admission()
        self._owned = False
        self.ownership_lost.set()
        self._wake.set()

    def close_admission(self) -> None:
        """Irreversible, including for transactions already running in the executor."""
        self._closed_gate.set()

    def mark_lost(self) -> None:
        self._lose()

    def _open(self) -> bool:
        database = get_scraping_database()
        self._sessions = database.sessions
        self._link = _checkout(database, self._before_statement)
        # Detach clears the pool record used by driver_connection. The proxy
        # retains the original synchronous psycopg session in dbapi_connection.
        conn = self._link.connection.dbapi_connection
        self._connection = conn
        conn.autocommit = True
        pid, acquired = conn.execute(_ACQUIRE).fetchone()
        if not acquired:
            return False
        self._pid = pid
        # pg_locks has no session-vs-transaction flag. A session lock survives
        # the acquisition statement's autocommit boundary on this private PID.
        self._check()
        return True

    def _check(self, *, transactional=False) -> None:
        conn = self._connection
        # Check invalidation before accessing .connection, which can reconnect.
        if (conn is None or conn.closed or self._link.closed or self._link.invalidated
                or self._link.connection.dbapi_connection is not conn
                or conn.autocommit == transactional or conn.info.backend_pid != self._pid):
            raise OwnershipLost("Original scheduler session unavailable")
        try:
            ownership = conn.execute(_VERIFY).fetchone()
        except Exception:
            raise OwnershipLost("Scheduler ownership query failed") from None
        if ownership != (self._pid, True):
            raise OwnershipLost("Scheduler backend or advisory lock changed")
        self.last_verified_at = datetime.now(timezone.utc)

    def _before_statement(self, link, cursor, statement, parameters, context, many):
        """Enforce the overall budget between statements of a multi-row scan."""
        if link is not self._link or cursor.connection is not self._connection:
            raise OwnershipLost("Admission attempted on a replacement connection")
        if self._closed_gate.is_set():
            raise AdmissionClosed()
        if self._deadline is None or monotonic() >= self._deadline:
            raise OwnershipLost("Admission budget exhausted")

    def _transaction(self, operation, args, kwargs, deadline):
        """Only the executor invokes this. Never replay an uncertain commit."""
        if self._closed_gate.is_set():
            raise AdmissionClosed()
        conn = self._connection
        committing = False
        try:
            self._check()
            conn.autocommit = False
            self._deadline = deadline
            try:
                with self._sessions(bind=self._link) as session, session.begin():
                    # Explicitly start READ COMMITTED on the pinned physical session.
                    session.connection()
                    ms = max(1, int((deadline - monotonic()) * 1000))
                    conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                    conn.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true)",
                                 (str(ms),))
                    if self._closed_gate.is_set() or monotonic() >= deadline:
                        raise AdmissionClosed()
                    result = operation(*args, _session=session, **kwargs)
                    session.flush()
                    self._check(transactional=True)
                    if self._closed_gate.is_set() or monotonic() >= deadline:
                        raise AdmissionClosed()
                    committing = True
                return result
            finally:
                self._deadline = None
                if not conn.closed:
                    conn.autocommit = True
        except OwnershipLost:
            raise
        except Exception:
            if committing:
                raise OwnershipLost("Admission commit unconfirmed") from None
            # Only a rollback on a still-owned session is an ordinary job error.
            try:
                self._check()
            except Exception:
                raise OwnershipLost("Admission session unavailable") from None
            if monotonic() >= deadline:
                raise OwnershipLost("Admission deadline exceeded") from None
            raise

    def _require_admission(self):
        if not self.is_owned:
            raise OwnershipLost("Scheduler no longer owns admission")
        if self._closed_gate.is_set():
            raise AdmissionClosed()

    async def admit(self, operation, *args, **kwargs):
        """Serialize scheduler writes. A waiting probe has priority over the next write."""
        self._require_admission()
        while True:
            await self._probe_ready.wait()
            async with self._operation:
                self._require_admission()
                if not self._probe_ready.is_set():
                    continue
                timeout = self._config.admission_timeout
                pending = asyncio.get_running_loop().run_in_executor(
                    self._executor, copy_context().run, self._transaction, operation, args, kwargs, monotonic() + timeout,
                )
                try:
                    async with asyncio.timeout(timeout):
                        result = await asyncio.shield(pending)
                except asyncio.CancelledError:
                    # A caller disappearing is not proof of rollback. No new
                    # admission may follow a cancelled, unresolved transaction.
                    self.close_admission()
                    if pending.done() and not pending.cancelled() and isinstance(pending.exception(), OwnershipLost):
                        self._lose()
                    raise
                except (TimeoutError, OwnershipLost) as exc:
                    self._lose()
                    if isinstance(exc, TimeoutError):
                        raise OwnershipLost("Admission transaction timed out") from None
                    raise
                finally:
                    # Keep the lane reserved until the driver finishes. Cancellation
                    # cannot undo COMMIT. No uncertain mutation is ever resubmitted.
                    if not pending.done():
                        try:
                            await asyncio.shield(pending)
                        except OwnershipLost:
                            self._lose()
                            raise
                        except Exception:
                            pass  # The original timeout/cancellation takes precedence.
                if not self.is_owned:
                    raise OwnershipLost("Scheduler lost during admission")
                return result

    async def acquire(self) -> None:
        if self._started or self._closing is not None:
            raise RuntimeError("Scheduler guard is single-use")
        self._started = True
        try:
            async with asyncio.timeout(self._config.ownership_check_timeout):
                acquired = await asyncio.get_running_loop().run_in_executor(self._executor, self._open)
            if not acquired:
                raise RuntimeError("Another scraping scheduler owns this database")
            if self._closing is not None:
                raise OwnershipLost("Guard closed during acquisition")
            self._owned = True
        except BaseException:
            self._lose()
            await self.close()
            raise

    async def verify(self) -> None:
        """Never probe by reacquiring the reentrant lock."""
        if not self.is_owned:
            raise OwnershipLost("Scheduler guard is not active")
        self._probe_ready.clear()
        try:
            async with asyncio.timeout(self._config.ownership_check_timeout):
                async with self._operation:
                    if not self.is_owned:
                        raise OwnershipLost("Scheduler guard is not active")
                    await asyncio.get_running_loop().run_in_executor(self._executor, self._check)
                    if not self.is_owned:
                        raise OwnershipLost("Guard stopped during verification")
        except asyncio.CancelledError:
            if self._closing is None:
                self._lose()
            raise
        except Exception as exc:
            if self._closing is not None:
                raise OwnershipLost("Scheduler guard closed") from None
            self._lose()
            message = "Scheduler ownership check timed out" if isinstance(exc, TimeoutError) else (
                "Scheduler ownership verification failed"
            )
            raise OwnershipLost(message) from None
        finally:
            self._probe_ready.set()

    async def monitor(self) -> None:
        """Run until close or permanent loss. A failed monitor cannot be restarted."""
        if self._monitoring or not self.is_owned:
            raise RuntimeError("Expected an active, unmonitored scheduler guard")
        self._monitoring = True
        try:
            while self.is_owned:
                try:
                    await asyncio.wait_for(self._wake.wait(), self._config.ownership_check_interval)
                except TimeoutError:
                    if self.is_owned:
                        try:
                            await self.verify()
                        except OwnershipLost:
                            if self._closing is None or self.ownership_lost.is_set():
                                raise
                            return
            if self.ownership_lost.is_set():
                raise OwnershipLost("Scheduler ownership lost")
        finally:
            if self._closing is None:
                self._lose()

    def _disconnect(self) -> None:
        if self._link is not None:
            if (self._connection is not None and not self._link.closed and not self._link.invalidated
                    and self._link.connection.dbapi_connection is not self._connection):
                self._connection.close()
            else:
                self._link.close()

    async def close(self) -> None:
        """Close only our session, behind any outstanding operation, even on cancellation."""
        if self._closing is None:
            self.close_admission()
            self._owned = False
            self._wake.set()
            self._closing = asyncio.get_running_loop().run_in_executor(self._executor, self._disconnect)
            self._executor.shutdown(wait=False)
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        if cancelled:
            raise asyncio.CancelledError
