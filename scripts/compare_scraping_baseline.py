"""Read-only pre-Phase-6 adoption report, restricted to ownbooks_scraping_test."""

import json
import re
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import Connection
from sqlalchemy.pool import NullPool

from app.scraping.database_guard import guarded_connection
from app.scraping.settings import ScrapingSettings

# Independent expected catalog, including numeric typmods and column order.
COLUMNS = {
  "scrape_targets": [
    [
      "id",
      "uuid",
      True,
      ""
    ],
    [
      "company_name",
      "character varying(255)",
      True,
      ""
    ],
    [
      "website_url",
      "character varying",
      True,
      ""
    ],
    [
      "domain",
      "character varying(255)",
      True,
      ""
    ],
    [
      "is_active",
      "boolean",
      True,
      "true"
    ],
    [
      "last_checked_at",
      "timestamp with time zone",
      False,
      ""
    ],
    [
      "last_success_at",
      "timestamp with time zone",
      False,
      ""
    ],
    [
      "created_at",
      "timestamp with time zone",
      True,
      "now()"
    ],
    [
      "updated_at",
      "timestamp with time zone",
      True,
      "now()"
    ]
  ],
  "scrape_runs": [
    [
      "id",
      "uuid",
      True,
      ""
    ],
    [
      "target_id",
      "uuid",
      True,
      ""
    ],
    [
      "scheduled_at",
      "timestamp with time zone",
      True,
      ""
    ],
    [
      "started_at",
      "timestamp with time zone",
      False,
      ""
    ],
    [
      "completed_at",
      "timestamp with time zone",
      False,
      ""
    ],
    [
      "status",
      "character varying(20)",
      True,
      "'PENDING'"
    ],
    [
      "response_code",
      "integer",
      False,
      ""
    ],
    [
      "error_message",
      "character varying(2000)",
      False,
      ""
    ],
    [
      "retry_count",
      "integer",
      True,
      "0"
    ],
    [
      "created_at",
      "timestamp with time zone",
      True,
      "now()"
    ]
  ],
  "fund_observations": [
    [
      "id",
      "uuid",
      True,
      ""
    ],
    [
      "scrape_run_id",
      "uuid",
      True,
      ""
    ],
    [
      "run_status",
      "character varying(20)",
      True,
      "'SUCCESS'"
    ],
    [
      "fund_name",
      "character varying(255)",
      True,
      ""
    ],
    [
      "observation_date",
      "date",
      True,
      ""
    ],
    [
      "closing_units",
      "numeric(20,6)",
      True,
      ""
    ],
    [
      "scraped_at",
      "timestamp with time zone",
      True,
      "now()"
    ]
  ],
  "nav_observations": [
    [
      "id",
      "uuid",
      True,
      ""
    ],
    [
      "scrape_run_id",
      "uuid",
      True,
      ""
    ],
    [
      "run_status",
      "character varying(20)",
      True,
      "'SUCCESS'"
    ],
    [
      "fund_name",
      "character varying",
      True,
      ""
    ],
    [
      "observation_date",
      "date",
      True,
      ""
    ],
    [
      "closing_nav",
      "numeric(24,10)",
      True,
      ""
    ],
    [
      "scraped_at",
      "timestamp with time zone",
      True,
      ""
    ],
    [
      "source_name",
      "character varying",
      True,
      ""
    ],
    [
      "source_identifier",
      "character varying",
      True,
      ""
    ],
    [
      "source_updated_at",
      "timestamp with time zone",
      False,
      ""
    ]
  ]
}
CONSTRAINTS = {
    "scrape_targets": {
        "scrape_targets_pkey": "PRIMARY KEY (id)"
    },
    "scrape_runs": {
        "scrape_runs_pkey": "PRIMARY KEY (id)",
        "scrape_runs_target_id_fkey": "FOREIGN KEY (target_id) REFERENCES scrape_targets (id) ON DELETE RESTRICT",
        "uq_scrape_run_slot": "UNIQUE (target_id, scheduled_at)",
        "uq_scrape_run_id_status": "UNIQUE (id, status)",
        "check_scrape_run_status": "CHECK (status IN ('PENDING', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED', 'RATE_LIMITED'))",
        "check_scrape_run_retry_count": "CHECK (retry_count >= 0)"
    },
    "fund_observations": {
        "fund_observations_pkey": "PRIMARY KEY (id)",
        "check_observation_closing_units": "CHECK (closing_units >= 0)",
        "check_observation_success": "CHECK (run_status = 'SUCCESS')",
        "fk_observation_successful_run": "FOREIGN KEY (scrape_run_id, run_status) REFERENCES scrape_runs (id, status) ON DELETE RESTRICT"
    },
    "nav_observations": {
        "nav_observations_pkey": "PRIMARY KEY (id)",
        "check_nav_positive": "CHECK (closing_nav > 0)",
        "check_nav_success": "CHECK (run_status = 'SUCCESS')",
        "fk_nav_successful_run": "FOREIGN KEY (scrape_run_id, run_status) REFERENCES scrape_runs (id, status) ON DELETE RESTRICT"
    }
}
INDEXES = [
    "CREATE INDEX ix_scrape_targets_domain ON public.scrape_targets USING btree (domain)",
    "CREATE INDEX ix_scrape_targets_is_active ON public.scrape_targets USING btree (is_active)",
    "CREATE INDEX ix_scrape_runs_scheduled_at ON public.scrape_runs USING btree (scheduled_at)",
    "CREATE INDEX ix_scrape_runs_status ON public.scrape_runs USING btree (status)",
    "CREATE INDEX ix_fund_observations_scrape_run_id ON public.fund_observations USING btree (scrape_run_id)",
    "CREATE INDEX ix_fund_observations_fund_name ON public.fund_observations USING btree (fund_name)",
    "CREATE INDEX ix_fund_observations_observation_date ON public.fund_observations USING btree (observation_date)",
    "CREATE INDEX ix_nav_observations_scrape_run_id ON public.nav_observations USING btree (scrape_run_id)",
    "CREATE INDEX ix_nav_observations_observation_date ON public.nav_observations USING btree (observation_date)",
    "CREATE INDEX ix_nav_observations_source_identifier ON public.nav_observations USING btree (source_identifier)"
]
VERSION = "alembic_version_scraping"


def normalize(expression: str) -> str:
    """Only normalize casts/parentheses emitted for these simple baseline checks."""
    value = re.sub(r"::(?:character varying|text|numeric)(?:\[\])?", "", expression)
    value = value.replace("public.", "").replace("'0'", "0")
    if value.startswith("CHECK"):
        value = value.replace("= ANY", "IN").replace("ARRAY[", "").replace("]", "")
        value = value.replace("(", "").replace(")", "")
    return re.sub(r"\s+", "", value)


def compare(conn: Connection, expected: str) -> dict:
    database, version = conn.exec_driver_sql(
        "SELECT current_database(), current_setting('server_version')"
    ).one()
    if database != expected:
        raise RuntimeError("Unexpected database")
    problems = []
    report = dict(database=database, postgres=version, differences=problems, history={}, rows={})
    relations = dict(conn.exec_driver_sql("""
        SELECT relname, relkind FROM pg_class WHERE relnamespace='public'::regnamespace
        AND relkind IN ('r','p','v','m','f','S')
    """).all())
    report["relations"] = relations
    for name in ("alembic_version", VERSION):
        if relations.get(name) == "r":
            report["history"][name] = list(conn.exec_driver_sql(
                f"SELECT version_num FROM public.{name}"
            ).scalars())
            if name != VERSION or report["history"][name] != ["a16b7c8d9e20"]:
                problems.append("Unexpected revision history")
    if set(relations) - {VERSION} != set(COLUMNS):
        problems.append("Table inventory mismatch")
    actual_indexes = set()
    for table, expected_columns in COLUMNS.items():
        if relations.get(table) != "r":
            problems.append(f"{table}: missing or wrong relation type")
            continue
        columns = conn.exec_driver_sql("""
            SELECT a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull,
                   coalesce(pg_get_expr(d.adbin,d.adrelid),'')
            FROM pg_attribute a LEFT JOIN pg_attrdef d
              ON (a.attrelid,a.attnum)=(d.adrelid,d.adnum)
            WHERE a.attrelid=%s::regclass AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
        """, ("public." + table,)).all()
        if len(columns) != len(expected_columns):
            problems.append(f"{table}: column count")
        for actual, wanted in zip(columns, expected_columns):
            if list(actual[:3]) != wanted[:3] or normalize(actual[3]) != normalize(wanted[3]):
                problems.append(f"{table}.{wanted[0]}: name/order/type/nullability/default")
        constraints = conn.exec_driver_sql("""
            SELECT conname, pg_get_constraintdef(oid), convalidated
            FROM pg_constraint WHERE conrelid=%s::regclass AND contype <> 'n'
        """, ("public." + table,)).all()
        actual_constraints = {name: normalize(definition) for name, definition, valid in constraints if valid}
        if len(constraints) != len(actual_constraints) or actual_constraints != {
            name: normalize(expr) for name, expr in CONSTRAINTS[table].items()
        }:
            problems.append(f"{table}: constraint definition, name or validation")
        for definition, valid in conn.exec_driver_sql("""
            SELECT pg_get_indexdef(i.indexrelid), i.indisvalid AND i.indisready
            FROM pg_index i WHERE i.indrelid=%s::regclass
              AND NOT EXISTS (SELECT FROM pg_constraint c WHERE c.conindid=i.indexrelid
                              AND c.contype IN ('p','u'))
        """, ("public." + table,)):
            actual_indexes.add(definition)
            if not valid:
                problems.append(f"{table}: invalid index")
        if conn.exec_driver_sql("""
            SELECT EXISTS(SELECT FROM pg_trigger WHERE tgrelid=%s::regclass AND NOT tgisinternal)
                OR EXISTS(SELECT FROM pg_class WHERE oid=%s::regclass AND relrowsecurity)
        """, ("public." + table, "public." + table)).scalar_one():
            problems.append(f"{table}: unexpected trigger or row security")
        report["rows"][table] = conn.exec_driver_sql(f"SELECT count(*) FROM public.{table}").scalar_one()
    if actual_indexes != set(INDEXES):
        problems.append("Explicit index definitions or predicates differ")
    if not problems:
        report["statuses"] = dict(conn.exec_driver_sql(
            "SELECT status, count(*) FROM public.scrape_runs GROUP BY status"
        ).all())
        for name, column, invalid in (("nav_observations", "closing_nav", "<= 0"),
                                      ("fund_observations", "closing_units", "< 0")):
            count = conn.exec_driver_sql(f"""
                SELECT count(*) FROM public.{name} o LEFT JOIN public.scrape_runs r
                  ON r.id=o.scrape_run_id
                WHERE r.status IS DISTINCT FROM 'SUCCESS' OR o.run_status <> 'SUCCESS'
                   OR o.{column} {invalid} OR o.{column} = 'NaN'::numeric
            """).scalar_one()
            report[name + "_invalid"] = count
            if count:
                problems.append(f"{name}: observation integrity")
    return report


def main() -> int:
    settings = ScrapingSettings.load()
    if settings.environment != "test":
        raise RuntimeError("Only the dedicated test profile is supported")
    engine = create_engine("postgresql+psycopg://", poolclass=NullPool, hide_parameters=True,
                           isolation_level="REPEATABLE READ",
                           creator=lambda: guarded_connection(settings, readonly=True))
    try:
        with engine.connect() as conn:
            result = compare(conn, settings.expected)
            print(json.dumps(result, indent=2))
            return 1 if result["differences"] else 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit("Inspection failed. Check the test profile, identity, privileges and schema.")
