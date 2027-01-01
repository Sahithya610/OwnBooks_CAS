"""Provision only dedicated OwnBooks databases. Run before Alembic on each deployment."""

import os
import sys

import psycopg
from psycopg import sql

from app.compose_database import password
from app.scraping.settings import ScrapingSettings

TABLES = {
    "cas": {"reports", "holdings", "jobs", "transactions", "results", "config_rules",
            "arbitrage_funds", "alembic_version"},
    "nav": {"scrape_targets", "scrape_runs", "fund_observations", "nav_observations",
            "fund_schemes", "metadata_syncs", "alembic_version_scraping"},
}


def provision(kind: str) -> None:
    nav = kind == "nav"
    names = TABLES[kind]
    roles = [kind + suffix for suffix in ("_migrate", "_runtime", "_monitor")]
    if nav:
        roles.append("nav_registry")
    admin = os.environ["ADMIN_USER"]
    db = os.environ["POSTGRES_DB"]
    mode = os.getenv("CAS_SSLMODE", "prefer")
    if nav:
        # Run the same destination checks as Alembic before any administrator DDL.
        settings = ScrapingSettings.load()
        if settings.url.host != "scraping-db" or settings.expected == db:
            raise ValueError("Expected independent scraping database")
        db = settings.expected
        mode = "verify-full" if settings.environment == "production" else "prefer"
    if db.lower() in {"postgres", "template0", "template1"} or admin in roles:
        raise ValueError("Invalid administrator or database")
    credentials = {role: password(role) for role in roles}
    credentials[admin] = password(kind + "_admin")
    if len(set(credentials.values())) != len(credentials):
        raise ValueError("Use distinct passwords for each role")

    def connect(role):
        return psycopg.connect(host="scraping-db" if nav else "db", port=5432, dbname=db,
                               sslmode=mode, user=role, password=credentials[role],
                               connect_timeout=10, options="-c search_path=pg_catalog -c lock_timeout=5000")

    with connect(admin) as conn:
        if conn.execute("SELECT current_database(), current_user").fetchone() != (db, admin):
            raise ValueError("Unexpected administrator binding")
        owners = dict(conn.execute("SELECT tablename, tableowner FROM pg_tables WHERE schemaname='public'"))
        if owners.keys() - names:
            raise ValueError("Unexpected public tables")
        migrate = roles[0]
        for table, owner in owners.items():
            if owner != migrate and (owner != admin or os.getenv("ADOPT_EXISTING_TABLES") != "true"):
                raise ValueError("Review table ownership before adoption")
        for role in roles:
            ident = sql.Identifier(role)
            flags = conn.execute("""
                SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
                    OR NOT rolcanlogin OR EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
                    OR EXISTS (SELECT FROM pg_database WHERE datdba=r.oid)
                    OR EXISTS (SELECT FROM pg_namespace WHERE nspowner=r.oid)
                FROM pg_roles r WHERE rolname=%s
            """, (role,)).fetchone()
            if flags is None:
                verifier = conn.pgconn.encrypt_password(credentials[role].encode(), role.encode(),
                                                        b"scram-sha-256").decode()
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(ident, sql.Literal(verifier)))
            else:
                if flags[0]:
                    raise ValueError("Unexpected privileges on managed role")
                # Refuse collisions and password changes instead of resetting an existing role.
                with connect(role):
                    pass
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(sql.Identifier(db), ident))
            conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(db), ident))
            conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(ident))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident))
        conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db)))
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(sql.Identifier(migrate)))
        for table, owner in owners.items():
            if owner != migrate:
                conn.execute(sql.SQL("ALTER TABLE public.{} OWNER TO {}").format(
                    sql.Identifier(table), sql.Identifier(migrate)))


def grant_access(conn, kind: str) -> None:
    """Called as the DDL owner after upgrade. No blanket grants on future tables."""
    if conn.execute("SELECT current_user").fetchone() != (kind + "_migrate",):
        raise ValueError("Wrong migration account")
    if kind == "cas":
        conn.execute("GRANT SELECT ON alembic_version TO cas_monitor, cas_runtime")
        conn.execute("GRANT SELECT ON arbitrage_funds, config_rules TO cas_runtime")
        conn.execute("GRANT SELECT, INSERT, UPDATE ON reports, jobs, holdings, transactions, results TO cas_runtime")
        conn.execute("GRANT DELETE ON reports, holdings, transactions TO cas_runtime")
    else:
        conn.execute("""GRANT SELECT ON alembic_version_scraping, scrape_targets, scrape_runs,
                     fund_observations, nav_observations, fund_schemes, metadata_syncs
                     TO nav_monitor, nav_runtime""")
        conn.execute("""GRANT INSERT, UPDATE ON scrape_runs, fund_schemes, metadata_syncs TO nav_runtime""")
        conn.execute("GRANT INSERT ON nav_observations, fund_observations TO nav_runtime")
        conn.execute("""GRANT UPDATE (last_checked_at, last_success_at, consecutive_failures,
                     last_failure_at, last_failure_category, suspended_until, updated_at)
                     ON scrape_targets TO nav_runtime""")
        conn.execute("""GRANT SELECT, INSERT, UPDATE (company_name, website_url, domain, is_active, updated_at)
                     ON scrape_targets TO nav_registry""")
    # A legacy grant (including a grant to PUBLIC) must not silently turn a
    # monitoring login into a writer or an application login into a DDL owner.
    roles = [kind + "_runtime", kind + "_monitor"]
    if kind == "nav":
        roles.append("nav_registry")
    for role in roles:
        unsafe = conn.execute("""
            SELECT has_schema_privilege(r.oid, 'public', 'CREATE')
                OR has_database_privilege(r.oid, current_database(), 'CREATE,TEMP')
                OR EXISTS (
                    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='public' AND c.relkind IN ('r','p')
                    AND (c.relowner=r.oid
                        OR has_table_privilege(r.oid,c.oid,'TRUNCATE,TRIGGER')
                        OR ((r.rolname=%s OR c.relname LIKE 'alembic_version%%')
                            AND (has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE')
                                 OR has_table_privilege(r.oid,c.oid,'DELETE'))))
                )
            FROM pg_roles r WHERE r.rolname=%s
        """, (kind + "_monitor", role)).fetchone()
        if unsafe != (False,):
            raise ValueError("Unsafe existing role grants. Review database ACLs before startup.")


if __name__ == "__main__":
    try:
        provision(sys.argv[1])
    except Exception as exc:
        sys.exit(f"Role provisioning stopped ({type(exc).__name__}). Check secrets, ownership and database inventory.")
