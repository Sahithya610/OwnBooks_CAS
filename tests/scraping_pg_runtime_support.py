"""Run serially with --noconftest in a fresh process and a dedicated test role.

Set SCRAPING_PG_RUNTIME_TESTS=1 and SCRAPING_PG_TEST_ROLE alongside the explicit
scraping test settings. Run test_scraping_pg_runtime_preflight.py with -s first.
SCRAPING_PG_EXCLUSIVE=1 attests external reservation of an empty test database.
Only then opt into SCRAPING_ALLOW_GLOBAL_RECOVERY_TESTS=1 and, separately,
SCRAPING_ALLOW_BACKEND_TERMINATION=1. Stop on failures or BLOCKED skips.
After a hard process kill, review leftover pgtest- targets manually. Never
adopt a previous test's records or PIDs for cleanup or termination.
"""

import asyncio
import json
import os
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import time, timedelta, timezone
from enum import IntEnum
from threading import Event, current_thread
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import event, select, text

from app.scraping.database_guard import guarded_connection
from app.scraping.db import dispose_scraping_database, get_scraping_database
from app.scraping.models import FundObservation, NAVObservation, ScrapeRun, ScrapeTarget
from app.scraping.persistence import ScrapePersistence
from app.scraping.schedule_config import ScheduleConfig
from app.scraping.scheduler_guard import SchedulerOwnershipGuard
from app.scraping.settings import TEST_RUNTIME_ROLE, ScrapingSettings
from scripts.verify_scraping_recovery import audit


DATABASE = "ownbooks_scraping_test"
HEAD = "e5af102b3c64"
TABLES = ("scrape_targets", "scrape_runs", "fund_observations", "nav_observations", "fund_schemes",
          "metadata_syncs")
LOCKS = """
    SELECT l.pid FROM pg_catalog.pg_locks l,
      (SELECT pg_catalog.hashtextextended('ownbooks:scraping:scheduler',0) AS k) AS lock_key
    WHERE l.database=(SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database())
      AND l.locktype='advisory' AND l.mode='ExclusiveLock' AND l.granted AND l.objsubid=1
      AND l.classid::bigint=((k>>32) & 4294967295) AND l.objid::bigint=(k & 4294967295)
"""
IDENTITY = """
    SELECT datid, pid, backend_start, usename, application_name
    FROM pg_catalog.pg_stat_activity WHERE pid=pg_backend_pid()
      AND datname=current_database() AND usename=current_user AND backend_type='client backend'
"""


class Level(IntEnum):
    READ_ONLY = 0
    TARGETED_MUTATION_SAFE = 1
    GLOBAL_RECOVERY_SAFE = 2
    BACKEND_TERMINATION_SAFE = 3


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def enabled(name):
    return os.environ.get(name) == "1"


def settings(request):
    if not request.config.getoption("noconftest") or not enabled("SCRAPING_PG_RUNTIME_TESTS"):
        pytest.skip("BLOCKED: require --noconftest and SCRAPING_PG_RUNTIME_TESTS=1")
    require("PYTEST_XDIST_WORKER" not in os.environ, "Parallel runtime testing forbidden")
    config = ScrapingSettings.load_runtime()
    require(os.getenv("SCRAPING_ENVIRONMENT") == config.environment == "test"
            and config.expected == config.url.database == DATABASE
            and config.expected != "ownbooks_cas"
            and os.getenv("SCRAPING_PG_TEST_ROLE") == config.url.username == TEST_RUNTIME_ROLE,
            "Expected an explicitly identified scraping test role and test destination")
    return config


def snapshot(conn):
    # Compare every original row after cleanup without printing financial data.
    return {name: conn.execute(
        f"SELECT id, to_jsonb(t)::text FROM public.{name} t ORDER BY id"
    ).fetchall() for name in TABLES}


def preflight(config):
    report = {key: {} for key in ("tables", "history", "baseline_schema", "recovery_columns",
                                  "constraints", "indexes", "observation_integrity",
                                  "row_counts", "invalid_rows")}
    report.update(current_revision=None, differences=[], unexpected_relations=[])
    with closing(guarded_connection(config, readonly=True)) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        with conn.transaction():
            audit(conn, report)
            require(not report["differences"] and report["current_revision"] == HEAD
                    and set(report["row_counts"]) == set(TABLES), "Schema or integrity preflight failed")
            oid, pid, _, role, _ = conn.execute(IDENTITY).fetchone()
            require(role == config.url.username == TEST_RUNTIME_ROLE and oid > 0 and
                    conn.info.server_version // 10000 == 14, "Wrong PostgreSQL identity or version")
            owners = conn.execute(LOCKS).fetchall()
            clients, active = conn.execute("""
                SELECT count(*), count(*) FILTER (WHERE state='active')
                FROM pg_catalog.pg_stat_activity WHERE datid=%s
                AND (backend_type='client backend' OR backend_type IS NULL)
                AND pid<>pg_backend_pid()
            """, (oid,)).fetchone()
            writable, dangerous, signal = conn.execute("""
                SELECT NOT pg_is_in_recovery() AND NOT EXISTS (
                    SELECT FROM pg_class c WHERE c.relnamespace='public'::regnamespace
                      AND c.relkind='r' AND c.relname<>'alembic_version_scraping'
                      AND (NOT has_table_privilege(c.oid,'INSERT')
                        OR NOT has_table_privilege(c.oid,'UPDATE')
                        OR (c.relname NOT IN ('fund_schemes','metadata_syncs')
                            AND NOT has_table_privilege(c.oid,'DELETE'))
                        OR EXISTS (SELECT FROM pg_trigger t WHERE t.tgrelid=c.oid AND NOT t.tgisinternal)
                        OR c.relhasrules OR c.relrowsecurity)),
                    rolsuper, has_function_privilege('pg_catalog.pg_terminate_backend(integer,bigint)', 'EXECUTE')
                FROM pg_roles WHERE rolname=current_user
            """).fetchone()
            level = Level.READ_ONLY
            require(not dangerous, "The dedicated scraping test role must not be a superuser")
            if writable and not owners and not clients:
                level = Level.TARGETED_MUTATION_SAFE
                if (not any(report["row_counts"].values()) and enabled("SCRAPING_PG_EXCLUSIVE")
                        and enabled("SCRAPING_ALLOW_GLOBAL_RECOVERY_TESTS")):
                    level = Level.GLOBAL_RECOVERY_SAFE
                    if not dangerous and signal and enabled("SCRAPING_ALLOW_BACKEND_TERMINATION"):
                        level = Level.BACKEND_TERMINATION_SAFE
            summary = dict(database=DATABASE, oid=oid, role_verified=True, superuser=dangerous,
                           version=report["postgresql_version"], revision=HEAD,
                           rows=report["row_counts"], lock_owners=len(owners),
                           other_clients=clients, active_clients=active, classification=level.name)
            return level, summary, snapshot(conn) if level > Level.READ_ONLY else {}


@dataclass(frozen=True)
class Backend:
    oid: int
    pid: int
    started: object
    role: str
    marker: str


class Ledger:
    """Per-test resources. Only committed test identities authorize deletion."""

    def __init__(self, config, level, summary, baseline):
        self.config, self.level, self.baseline = config, level, baseline
        self.oid = summary["oid"]
        self.tag = "pgtest-" + uuid4().hex
        self.targets, self.runs, self.observations = {}, {}, {}
        self.guards, self.owners, self.backends = [], {}, {}
        self.tasks, self.gates, self.links = [], [], []
        self.workers, self.protected = set(), set()
        self.writes, self.listeners = [], []
        self.db = get_scraping_database()
        require(self.db.config == config and self.db.engine.pool.checkedout() == 0,
                "Unexpected application binding or outstanding checkout")
        require(self.db.engine.pool.checkedin() == 0, "Use a fresh process with an empty pool")
        self.listen(self.db.engine, "connect", self._connect)
        self.listen(self.db.engine, "before_cursor_execute", self._trace)
        for model in (FundObservation, NAVObservation):
            self.listen(model, "after_insert", self._register_observation)

    def listen(self, source, name, fn):
        event.listen(source, name, fn)
        self.listeners.append((source, name, fn))

    def _identify(self, conn, kind):
        require(conn.execute("SELECT current_database()").fetchone() == (DATABASE,),
                "Unexpected physical destination")
        marker = self.tag + "-" + kind + "-" + uuid4().hex[:8]
        conn.execute("SELECT set_config('application_name', %s, false)", (marker,))
        identity = Backend(*conn.execute(IDENTITY).fetchone())
        require(identity.oid == self.oid and identity.role == self.config.url.username
                and identity.marker == marker and identity.pid == conn.info.backend_pid
                and identity.started is not None, "Physical identity mismatch")
        self.backends[conn] = identity
        return identity

    def _connect(self, conn, record):
        conn.autocommit = True
        try:
            kind = "guard" if current_thread().name.startswith("scraping-guard_") else "app"
            self._identify(conn, kind)
        finally:
            conn.autocommit = False

    def raw(self, kind, readonly=True):
        conn = guarded_connection(self.config, readonly=readonly)
        self.links.append(conn)
        conn.autocommit = True
        identity = self._identify(conn, kind)
        self.protected.add(identity.pid)
        return conn

    def start(self):
        self.observer = self.raw("observer")
        self.control = self.raw("control", readonly=False)
        self.protected.add(self.observer.info.backend_pid)
        self.now = self.observer.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        zone = "UTC" if 2 <= self.now.hour <= 21 else "Asia/Kolkata"
        self.schedule = ScheduleConfig(timezone=zone, start=time(0), end=time(23, 59))
        self.slot = self.now - timedelta(minutes=1, microseconds=uuid4().int % 1000000)
        self.store = ScrapePersistence(self.db.sessions, schedule=self.schedule, batch_size=1)
        self.check_clients()
        require(not self.locks() and snapshot(self.observer) == self.baseline, "Preflight changed")

    def _trace(self, link, cursor, sql, params, context, many):
        raw = cursor.connection
        backend = self.backends[raw]
        require(raw.info.backend_pid == backend.pid, "Driver PID changed")
        if raw not in [entry[1] for entry in self.owners.values()]:
            self.workers.add(backend.pid)
        if sql.lstrip().split()[0].upper() in ("INSERT", "UPDATE", "DELETE"):
            self.writes.append((link, raw, backend.pid, sql.lstrip().split()[0].upper()))

    def _register_observation(self, mapper, link, row):
        require(row.scrape_run_id in self.runs, "Unregistered observation parent")
        self.observations[row.id] = (row.__tablename__, row.scrape_run_id)

    def locks(self):
        return [r[0] for r in self.observer.execute(LOCKS)]

    def check_clients(self):
        known = {identity for conn, identity in self.backends.copy().items() if not conn.closed}
        clients = self.observer.execute("""
            SELECT datid,pid,backend_start,usename,application_name FROM pg_stat_activity
            WHERE datid=%s AND (backend_type='client backend' OR backend_type IS NULL)
        """, (self.oid,))
        require(all(Backend(*row) in known for row in clients), "Unregistered client present")

    async def wait_unlocked(self):
        async with asyncio.timeout(3):
            while self.locks():
                await asyncio.sleep(0.02)

    def owner(self, guard):
        link, raw, identity = self.owners[guard]
        require(guard._link is link and guard._connection is raw and guard._pid == identity.pid
                and self.backends.get(raw) == identity, "Guard identity changed")
        return identity

    def verify_owner(self, guard):
        backend = self.owner(guard)
        row = self.observer.execute("""
            SELECT datid,pid,backend_start,usename,application_name FROM pg_stat_activity
            WHERE pid=%s AND backend_type='client backend'
        """, (backend.pid,)).fetchone()
        require(row is not None and Backend(*row) == backend and self.locks() == [backend.pid],
                "Expected exactly the original advisory-lock owner")
        return backend

    async def acquire(self, config=None):
        guard = SchedulerOwnershipGuard(config or self.schedule)
        self.guards.append(guard)
        await guard.acquire()
        raw = guard._connection
        self.owners[guard] = (guard._link, raw, self.backends[raw])
        self.verify_owner(guard)
        return guard

    def assert_admission(self, guard, start, verb):
        link, raw, identity = self.owners[guard]
        writes = self.writes[start:]
        require(any(w[3] == verb for w in writes) and all(
            w[0] is link and w[1] is raw and w[2] == identity.pid for w in writes
        ), "Admission did not execute on the original backend")
        self.verify_owner(guard)

    def task(self, operation):
        task = asyncio.create_task(operation)
        self.tasks.append(task)
        return task

    def barrier(self):
        arrived, release = asyncio.Event(), Event()
        self.gates.append(release)
        loop = asyncio.get_running_loop()

        def pause():
            loop.call_soon_threadsafe(arrived.set)
            require(release.wait(12), "Synchronization timed out")

        return arrived, release, pause

    def seed(self, *, pending=True, slot=None, suspended=False):
        key, run = uuid4(), uuid4()
        url = f"https://{key.hex}.invalid/{self.tag}"
        slot = slot or self.slot
        with self.db.sessions.begin() as db:
            db.add(ScrapeTarget(id=key, company_name=self.tag, domain=key.hex + ".invalid",
                                website_url=url, created_at=slot - timedelta(hours=1),
                                suspended_until=self.now + timedelta(hours=1) if suspended else None))
            db.flush()
            if pending:
                db.add(ScrapeRun(id=run, target_id=key, scheduled_at=slot, execution_origin="SCHEDULED"))
        self.targets[key] = url
        if pending:
            self.runs[run] = (key, slot)
        return key, run

    def state(self, key):
        require(key in self.runs, "Unknown run")
        with self.db.sessions() as db:
            return db.get(ScrapeRun, key)

    def expire(self, key):
        require(key in self.runs, "Unowned lease")
        with self.db.sessions.begin() as db:
            row = db.get(ScrapeRun, key, with_for_update=True)
            require(row.target_id in self.targets and row.status == "RUNNING", "Unexpected lease")
            row.started_at = row.last_attempt_at = self.slot - timedelta(minutes=3)
            row.last_heartbeat_at = self.slot - timedelta(minutes=2)
            row.lease_expires_at = self.slot - timedelta(minutes=1)

    async def disconnect(self, guard):
        async with guard._operation:
            await asyncio.get_running_loop().run_in_executor(guard._executor, guard._connection.close)
        await self.wait_unlocked()

    def broad(self, operation, *args, _session, **kwargs):
        """Lock before proving the global candidate set contains only our own IDs."""
        require(self.level >= Level.GLOBAL_RECOVERY_SAFE and enabled("SCRAPING_PG_EXCLUSIVE")
                and enabled("SCRAPING_ALLOW_GLOBAL_RECOVERY_TESTS"), "Broad recovery forbidden")
        self.check_clients()
        _session.execute(text("LOCK TABLE public.scrape_targets, public.scrape_runs, "
                              "public.fund_observations, public.nav_observations, public.fund_schemes, "
                              "public.metadata_syncs "
                              "IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
        require(not _session.scalar(text("SELECT EXISTS (SELECT 1 FROM public.fund_schemes "
                                         "UNION ALL SELECT 1 FROM public.metadata_syncs)")),
                "Existing scheme metadata detected")
        for model, allowed in ((ScrapeTarget, self.targets), (ScrapeRun, self.runs),
                               (FundObservation, self.observations), (NAVObservation, self.observations)):
            require(set(_session.scalars(select(model.id))) <= allowed.keys(), "Foreign rows detected")
        result = operation(*args, _session=_session, **kwargs)
        _session.flush()
        if operation == self.store.prepare_slot:
            for run in _session.scalars(select(ScrapeRun).where(ScrapeRun.scheduled_at == args[0])):
                require(run.target_id in self.targets, "Unowned slot")
                self.runs[run.id] = (run.target_id, run.scheduled_at)
        return result

    def terminate(self, guard):
        """Only the original, currently lock-owning test guard may be interrupted."""
        if self.level != Level.BACKEND_TERMINATION_SAFE or not all(enabled(name) for name in (
            "SCRAPING_ALLOW_BACKEND_TERMINATION", "SCRAPING_PG_EXCLUSIVE",
            "SCRAPING_ALLOW_GLOBAL_RECOVERY_TESTS", "SCRAPING_PG_RUNTIME_TESTS",
        )):
            pytest.skip("BLOCKED: backend termination disabled")
        try:
            self.check_clients()
            target = self.verify_owner(guard)
            link, raw, _ = self.owners[guard]
            require(not link.closed and not link.invalidated and not raw.closed
                    and raw.info.backend_pid == target.pid
                    and link.connection.dbapi_connection is raw, "Guard connection changed")
        except Exception:
            pytest.skip("BLOCKED: guard identity or reservation uncertain")
        forbidden = self.protected | self.workers | {
            b.pid for c, b in self.backends.items() if c is not raw
        }
        if (not guard.is_owned or target.pid in forbidden or not target.marker.startswith(self.tag + "-guard-")
                or target.oid != self.oid or target.role != self.config.url.username
                or self.config != ScrapingSettings.load() or raw.closed):
            pytest.skip("BLOCKED: cannot establish exclusive test backend identity")
        try:
            answer = self.control.execute(f"""
                SELECT pg_catalog.pg_terminate_backend(a.pid, 2000)
                FROM pg_catalog.pg_stat_activity a
                WHERE current_database()=%s AND a.datname=current_database()
                AND a.datid=%s AND a.pid=%s AND a.backend_start=%s
                AND a.usename=%s AND a.usename=current_user AND a.application_name=%s
                AND a.backend_type='client backend' AND a.pid<>pg_backend_pid()
                AND NOT (a.pid=ANY(%s)) AND a.pid IN ({LOCKS})
            """, (DATABASE, self.oid, target.pid, target.started, target.role, target.marker,
                  list(forbidden))).fetchall()
        except psycopg.errors.InsufficientPrivilege:
            pytest.skip("BLOCKED: role cannot terminate its test guard")
        if answer != [(True,)]:
            pytest.skip("BLOCKED: no verified test guard terminated")
        require(not self.locks(), "Terminated guard lock remains")

    def cleanup_records(self):
        with self.control.transaction():
            for key, url in self.targets.items():
                require(self.control.execute(
                    "SELECT company_name,website_url FROM public.scrape_targets WHERE id=%s FOR UPDATE",
                    (key,)).fetchone() == (self.tag, url), "Cannot establish target ownership")
            for key, pair in self.runs.items():
                row = self.control.execute(
                    "SELECT target_id,scheduled_at FROM public.scrape_runs WHERE id=%s FOR UPDATE",
                    (key,)).fetchone()
                require(row is None or (row == pair and pair[0] in self.targets), "Cannot establish run ownership")
            for key, (table, parent) in self.observations.items():
                require(table in ("fund_observations", "nav_observations") and parent in self.runs,
                        "Unknown observation")
                self.control.execute(f"DELETE FROM public.{table} WHERE id=%s AND scrape_run_id=%s",
                                     (key, parent))
            for key, (target, slot) in self.runs.items():
                self.control.execute("DELETE FROM public.scrape_runs WHERE id=%s AND target_id=%s AND scheduled_at=%s",
                                     (key, target, slot))
            for key, url in self.targets.items():
                self.control.execute("DELETE FROM public.scrape_targets WHERE id=%s AND company_name=%s AND website_url=%s",
                                     (key, self.tag, url))
            owned = self.targets.keys() | self.runs.keys() | self.observations.keys()
            require(all(key not in owned for rows in snapshot(self.control).values() for key, _ in rows),
                    "Test-owned records remain")

    async def finish(self):
        for gate in self.gates:
            gate.set()
        close_errors = []
        try:
            for guard in self.guards:
                guard.close_admission()
            for guard in self.guards:
                try:
                    await guard.close()
                except Exception as error:
                    close_errors.append(type(error).__name__)
                finally:
                    await asyncio.to_thread(guard._executor.shutdown, wait=True)
                    raw = guard._connection
                    if raw in self.backends and not raw.closed:
                        close_errors.append("Guard connection remained open")
                        raw.close()
            if self.tasks:
                await asyncio.wait_for(asyncio.gather(*self.tasks, return_exceptions=True), 20)
            require(all(t.done() for t in self.tasks), "Outstanding test tasks")
            if hasattr(self, "control"):
                self.cleanup_records()
                await self.wait_unlocked()
                require(self.observer.execute(
                    "SELECT version_num FROM public.alembic_version_scraping"
                ).fetchall() == [(HEAD,)], "Migration revision changed")
        finally:
            for source, name, fn in reversed(self.listeners):
                event.remove(source, name, fn)
            dispose_scraping_database()
            for conn in self.links:
                conn.close()
        require(not close_errors and all(conn.closed for conn in self.backends),
                "Connection cleanup incomplete")
        with closing(guarded_connection(self.config, readonly=True)) as check:
            check.autocommit = True
            require(snapshot(check) == self.baseline, "Final record inventory changed")
            async with asyncio.timeout(3):
                while check.execute("SELECT 1 FROM pg_stat_activity WHERE datid=%s "
                                    "AND application_name LIKE %s", (self.oid, self.tag + "%")).fetchall():
                    await asyncio.sleep(0.02)


def runtime(level=Level.TARGETED_MUTATION_SAFE):
    """Explicit opt-in with sanitized failures. A BLOCKED skip is never acceptance."""
    def decorate(test):
        def run(request):
            async def scenario():
                config = settings(request)
                actual, summary, baseline = preflight(config)
                if level == Level.READ_ONLY:
                    await test(summary)
                    print(json.dumps(summary, sort_keys=True))
                    return
                if actual < level:
                    pytest.skip(f"BLOCKED: {actual.name}, requires {level.name}")
                ledger = Ledger(config, actual, summary, baseline)
                print(f"{test.__name__} {ledger.tag} {actual.name}")
                try:
                    ledger.start()
                    await asyncio.wait_for(test(ledger), 90)
                finally:
                    await ledger.finish()

            try:
                asyncio.run(scenario())
            except Exception as exc:
                frame = exc.__traceback__
                location = ""
                while frame:
                    filename = os.path.basename(frame.tb_frame.f_code.co_filename)
                    if "scraping_pg" in filename:
                        location = f"{filename}:{frame.tb_lineno}"
                    frame = frame.tb_next
                pytest.fail(f"{test.__name__} failed ({type(exc).__name__}) at {location}", pytrace=False)
        run.__name__ = test.__name__
        return run
    return decorate
