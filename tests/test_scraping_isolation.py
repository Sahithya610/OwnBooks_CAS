"""Offline contracts. Use --noconftest to avoid the CAS schema fixture."""

from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.scraping import models
from app.scraping.database_guard import guarded_connection
from app.scraping.db import ScrapingBase, dispose_scraping_database, get_scraping_database
from app.scraping.settings import ScrapingConfigurationError, ScrapingSettings
from scripts.compare_scraping_baseline import COLUMNS, INDEXES, compare


ROOT = Path(__file__).resolve().parents[1]
URL = "postgresql+psycopg://ownbooks_scraping_runtime_test@127.0.0.1:5432/ownbooks_scraping_test"
BASE = import_module("migrations_scraping.versions.a16b7c8d9e20_scraping_baseline")
REC = import_module("migrations_scraping.versions.b27c8d9e0f31_scraping_recovery")
NAV = import_module("migrations_scraping.versions.c38d9e0f1a42_nonnegative_nav")
SCHEMES = import_module("migrations_scraping.versions.d49e0f1a2b53_fund_schemes")
SYNC = import_module("migrations_scraping.versions.e5af102b3c64_metadata_sync")


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ("PGSERVICE", "PGHOSTADDR", "SCRAPING_DATABASE_URL", "SCRAPING_EXPECTED_DATABASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SCRAPING_ENVIRONMENT", "test")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("SCRAPING_ENABLED", "false")
    dispose_scraping_database()
    yield
    dispose_scraping_database()


def test_disabled_cas_and_no_database_fallback(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/scraping/targets").status_code == 401
    with pytest.raises(ScrapingConfigurationError, match="SCRAPING_DATABASE_URL"):
        get_scraping_database()
    monkeypatch.setenv("SCRAPING_ENABLED", "true")
    with pytest.raises(ScrapingConfigurationError):
        with TestClient(app):
            pytest.fail("Missing configuration allowed")


@pytest.mark.parametrize("raw", [
    URL.replace("ownbooks_scraping_test", "ownbooks_cas"), URL + "?dbname=ownbooks_cas",
    URL.replace("127.0.0.1", "example.org"), "postgresql+psycopg://user:private@bad:invalid/x",
    URL.replace("ownbooks_scraping_runtime_test", "postgres"),
    URL.replace("127.0.0.1", "localhost"),
    URL.replace(":5432", ":5433"),
])
def test_rejected_before_connect(monkeypatch, raw):
    monkeypatch.setenv("SCRAPING_DATABASE_URL", raw)
    with patch("psycopg.connect") as connect, pytest.raises(ScrapingConfigurationError) as error:
        get_scraping_database()
    connect.assert_not_called()
    assert "private" not in str(error.value)


def test_inspection_role_remains_separate_from_runtime(monkeypatch):
    inspection = URL.replace("ownbooks_scraping_runtime_test", "inspector").replace("127.0.0.1", "localhost")
    monkeypatch.setenv("SCRAPING_DATABASE_URL", inspection)
    assert ScrapingSettings.load().url.username == "inspector"
    with pytest.raises(ScrapingConfigurationError):
        ScrapingSettings.load_runtime()


def test_wrong_physical_identity_closes_connection(monkeypatch):
    monkeypatch.setenv("SCRAPING_DATABASE_URL", URL)
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = ("wrong",)
    with patch("psycopg.connect", return_value=conn), pytest.raises(ScrapingConfigurationError):
        guarded_connection(ScrapingSettings.load())
    conn.execute.assert_called_once_with("SELECT current_database()")
    conn.close.assert_called_once()


def test_api_and_scheduler_share_scraping_binding(monkeypatch):
    from app.api.scraping import registry_session
    from app.scraping.run_scheduler import build_scheduler
    monkeypatch.setenv("SCRAPING_DATABASE_URL", URL)
    monkeypatch.setenv("SCRAPING_ENABLED", "true")
    with patch("psycopg.connect") as connect:
        database = get_scraping_database()
        from starlette.requests import Request
        dependency = registry_session(Request({"type": "http", "method": "GET"}))
        try:
            assert next(dependency).get_bind() is database.engine
            assert build_scheduler(Mock()).uses_factory(database.sessions)
        finally:
            dependency.close()
        connect.assert_not_called()


def test_disjoint_metadata_and_revision_graphs():
    from app.db import models as cas
    assert set(ScrapingBase.metadata.tables) == set(COLUMNS) | {"fund_schemes", "metadata_syncs"}
    assert set(cas.Base.metadata.tables).isdisjoint(ScrapingBase.metadata.tables)
    for ini, head in (("alembic.ini", "3b6a1df9c42e"), ("alembic_scraping.ini", SYNC.revision)):
        graph = ScriptDirectory.from_config(Config(str(ROOT / ini)))
        assert graph.get_heads() == [head]
        if ini == "alembic_scraping.ini":
            assert graph.get_bases() == [BASE.revision]
            assert REC.down_revision == BASE.revision
            assert NAV.down_revision == REC.revision
            assert SCHEMES.down_revision == NAV.revision
            assert SYNC.down_revision == SCHEMES.revision


def test_frozen_inventory_and_recovery_scope():
    tables = [ddl for ddl in BASE.DDL if ddl.startswith("CREATE TABLE")]
    assert {ddl.split()[2] for ddl in tables} == {"public." + t for t in COLUMNS}
    assert len(tables) == 4
    counts = {name: len(columns) for name, columns in COLUMNS.items()}
    assert counts == {
        "scrape_targets": 9,
        "scrape_runs": 10,
        "fund_observations": 7,
        "nav_observations": 10,
    }
    assert sum(counts.values()) == 36
    assert len(INDEXES) == 10
    for ddl in (*REC.UP, *REC.DOWN):
        assert "observations" not in ddl
        assert ddl.startswith(("ALTER TABLE public.scrape_runs ", "ALTER TABLE public.scrape_targets ",
                               "ALTER TABLE public.scrape_runs\n", "ALTER TABLE public.scrape_targets\n",
                               "UPDATE public.scrape_runs SET execution_origin",
                               "CREATE INDEX ix_scrape_run_", "DROP INDEX public.ix_scrape_run_"))
    assert sum(stmt.count("ADD COLUMN") for stmt in REC.UP) == 13
    assert not any("SET status" in stmt for stmt in REC.UP)
    for table in (models.ScrapeTarget.__table__, models.ScrapeRun.__table__):
        for check in table.constraints:
            if check.name and check.name.startswith("ck_"):
                assert any(f"CONSTRAINT {check.name} CHECK ({check.sqltext})" in s for s in REC.UP)
        for index in table.indexes:
            where = index.dialect_options["postgresql"].get("where")
            if where is not None:
                assert any(index.name in stmt and str(where) in stmt for stmt in REC.UP)


def test_reject_incomplete_inventory():
    conn = Mock()
    conn.exec_driver_sql.return_value.one.return_value = ("dedicated", "16")
    conn.exec_driver_sql.return_value.all.return_value = []
    assert compare(conn, "dedicated")["differences"]


def test_nav_downgrade_validation_failure_keeps_nonnegative_check():
    with patch.object(NAV, "op") as op:
        op.create_check_constraint.side_effect = RuntimeError("existing zero NAV")
        with pytest.raises(RuntimeError, match="existing zero NAV"):
            NAV.downgrade()
        op.create_check_constraint.assert_called_once_with(
            "check_nav_positive", "nav_observations", "closing_nav > 0", schema="public"
        )
        op.drop_constraint.assert_not_called()


def test_recovery_downgrade_refuses_live_work():
    with patch.object(REC, "context") as ctx, patch.object(REC, "op") as op:
        ctx.is_offline_mode.return_value = False
        ctx.get_x_argument.return_value = {"discard": "reviewed"}
        op.get_bind.return_value.scalar.return_value = True
        with pytest.raises(RuntimeError):
            REC.downgrade()
        assert op.execute.call_count == 1  # lock only


def test_frozen_upgrade_emits_exact_historical_inventory():
    with patch.object(BASE, "op") as operations:
        BASE.upgrade()
        statements = [call.args[0] for call in operations.execute.call_args_list]
    assert len(statements) == 14
    for table, expected in COLUMNS.items():
        ddl, = [s for s in statements if s.startswith(f"CREATE TABLE public.{table} (")]
        columns = [line.strip().split()[0] for line in ddl.splitlines()[1:-1]
                   if not line.strip().startswith("CONSTRAINT")]
        assert columns == [item[0] for item in expected]
    assert "execution_origin" not in "".join(statements)


def test_cas_migration_lineage_unchanged():
    graph = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert [item.revision for item in graph.walk_revisions()] == [
        "3b6a1df9c42e", "7f4c2d9a1b60", "2c812cc180a9", "50fb9affa74b",
        "9625309a516f", "32631028b938", "c77b531c1bfc", "0195020c7491", "e0275c35e243",
    ]
