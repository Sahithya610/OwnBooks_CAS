"""Read-only test database audit. Run with python -m scripts.verify_scraping_recovery."""

import json
import os
import re
from contextlib import closing
from importlib import import_module

from psycopg import IsolationLevel

from app.scraping.database_guard import guarded_connection
from app.scraping.settings import ScrapingSettings
from scripts.compare_scraping_baseline import COLUMNS, CONSTRAINTS, INDEXES, VERSION

DATABASE = "ownbooks_scraping_test"
BASE = "a16b7c8d9e20"
RECOVERY = "b27c8d9e0f31"
NAV = "c38d9e0f1a42"
SCHEMES = "d49e0f1a2b53"
HEAD = "e5af102b3c64"
TZ = "timestamp with time zone"
CURRENT_COLUMNS = {**COLUMNS, "fund_schemes": [
    ["id", "uuid", True, ""],
    ["source_name", "character varying", True, ""],
    ["source_identifier", "character varying", True, ""],
    ["scheme_name", "character varying", True, ""],
    ["amc_name", "character varying", False, ""],
    ["isin", "character varying", False, ""],
    ["category", "character varying", False, ""],
    ["sub_category", "character varying", False, ""],
    ["metadata_fetched_at", TZ, True, ""],
    ["created_at", TZ, True, "now()"],
    ["updated_at", TZ, True, "now()"],
], "metadata_syncs": [
    ["id", "uuid", True, ""], ["source_name", "character varying", True, ""],
    ["started_at", TZ, True, ""], ["completed_at", TZ, False, ""],
    ["status", "character varying", True, ""],
    ["feed_record_count", "integer", True, ""], ["inserted", "integer", True, ""],
    ["updated", "integer", True, ""], ["unchanged", "integer", True, ""],
    ["unresolved_count", "integer", True, ""], ["error_summary", "character varying", False, ""],
]}
AMC_INDEX = "CREATE INDEX ix_fund_schemes_amc_name ON public.fund_schemes (amc_name)"
# Same format as the frozen inventory: name, format_type, attnotnull, default.
ADDITIONS = {
    "scrape_runs": [
        ["next_retry_at", TZ, False, ""],
        ["lease_token", "uuid", False, ""],
        ["lease_expires_at", TZ, False, ""],
        ["failure_category", "character varying(50)", False, ""],
        ["worker_id", "character varying(128)", False, ""],
        ["last_heartbeat_at", TZ, False, ""],
        ["last_attempt_at", TZ, False, ""],
        ["retry_deadline_at", TZ, False, ""],
        ["execution_origin", "character varying(16)", True, ""],
    ],
    "scrape_targets": [
        ["consecutive_failures", "integer", True, "0"],
        ["last_failure_at", TZ, False, ""],
        ["last_failure_category", "character varying(50)", False, ""],
        ["suspended_until", TZ, False, ""],
    ],
}


def recovery_inventory():
    """Read revision constants only. Never submit migration SQL to the server."""
    revision = import_module("migrations_scraping.versions.b27c8d9e0f31_scraping_recovery")
    nav = import_module("migrations_scraping.versions.c38d9e0f1a42_nonnegative_nav")
    schemes = import_module("migrations_scraping.versions.d49e0f1a2b53_fund_schemes")
    sync = import_module("migrations_scraping.versions.e5af102b3c64_metadata_sync")
    if ((revision.down_revision, revision.revision) != (BASE, RECOVERY)
            or (nav.down_revision, nav.revision) != (RECOVERY, NAV)
            or (schemes.down_revision, schemes.revision) != (NAV, SCHEMES)
            or (sync.down_revision, sync.revision) != (SCHEMES, HEAD)):
        raise ValueError("Unexpected lineage")
    checks, indexes = {}, {}
    for statement in revision.UP:
        match = re.fullmatch(r"ALTER TABLE public\.(\w+) ADD CONSTRAINT (\w+) (CHECK .+)", statement, re.S)
        if match:
            table, name, definition = match.groups()
            checks[name] = (table, definition)
        if statement.startswith("CREATE INDEX "):
            definition = index_definition(statement)
            indexes[definition[0]] = definition
    if set(checks) != {
        "ck_scrape_run_execution_origin", "ck_scrape_run_lease",
        "ck_scrape_run_retry", "ck_target_failure_count",
    } or set(indexes) != {"ix_scrape_run_due", "ix_scrape_run_expiry", "ix_scrape_run_pending_slot"}:
        raise ValueError("Unexpected recovery inventory")
    return checks, indexes


def expression(value):
    """Parse the limited CHECK and predicate grammar. Reject unknown syntax."""
    if not value:
        return None
    # Tokenize literals before interpreting keywords, casts or parentheses.
    tokens = [
        token if token.startswith("'") else token.lower()
        for token in re.findall(r"'(?:''|[^'])*'|\w+|::|<>|>=|<=|\S", value)
    ]
    pos = 0

    def accept(token):
        nonlocal pos
        if pos < len(tokens) and tokens[pos] == token:
            pos += 1
            return True
        return False

    def require(token):
        if not accept(token):
            raise ValueError("Unexpected SQL token")

    def sequence(end):
        items = [atom()]
        while accept(","):
            items.append(atom())
        require(end)
        return tuple(items)

    def atom():
        nonlocal pos
        if accept("("):
            node = boolean("or")
            require(")")
        elif accept("array"):
            require("[")
            node = ("array", sequence("]"))
        elif accept("length"):
            require("(")
            node = ("length", atom())
            require(")")
        elif accept("trim") or accept("btrim"):
            require("(")
            if accept("both"):
                require("from")
            node = ("trim", atom())
            require(")")
        else:
            if pos >= len(tokens) or not re.fullmatch(r"\w+|'(?:''|[^'])*'", tokens[pos]):
                raise ValueError("Unsupported operand")
            node = tokens[pos]
            pos += 1

        # Only discard casts PostgreSQL emits for these specific operands.
        while accept("::"):
            if accept("numeric"):
                if node == "'NaN'":
                    node = ("numeric", node)
                    continue
                if node not in ("0", "'0'"):
                    raise ValueError("Unexpected numeric cast")
                node = "0"
            elif accept("text"):
                if accept("["):
                    require("]")
                    if not isinstance(node, tuple) or node[0] != "array":
                        raise ValueError("Unexpected array cast")
                elif not isinstance(node, str) or not (node.startswith("'") or node in {
                    "status", "run_status", "execution_origin", "worker_id",
                    "failure_category", "error_message",
                }):
                    raise ValueError("Unexpected text cast")
            else:
                require("character")
                require("varying")
                if not isinstance(node, str) or not node.startswith("'"):
                    raise ValueError("Unexpected varchar cast")
        return node

    def comparison():
        left = atom()
        if accept("is"):
            op = "is not" if accept("not") else "is"
            require("null")
            return (op, left, "null")
        if accept("in"):
            require("(")
            return ("in", left, sequence(")"))
        for op in ("=", "<>", ">", "<", ">=", "<="):
            if accept(op):
                if op == "=" and accept("any"):
                    require("(")
                    array = atom()
                    require(")")
                    if not isinstance(array, tuple) or array[0] != "array":
                        raise ValueError("Expected literal array")
                    return ("in", left, array[1])
                return (op, left, atom())
        return left

    def boolean(op):
        def operand():
            return boolean("and") if op == "or" else comparison()

        children = [operand()]
        while accept(op):
            children.append(operand())
        if len(children) == 1:
            return children[0]
        # PostgreSQL can flatten associative groups, never mixed AND/OR groups.
        result = [op]
        for child in children:
            if isinstance(child, tuple) and child[0] == op:
                result.extend(child[1:])
            else:
                result.append(child)
        return tuple(result)

    is_check = accept("check")
    if is_check:
        require("(")
    tree = boolean("or")
    if is_check:
        require(")")
    if pos != len(tokens):
        raise ValueError("Unsupported SQL expression")
    return ("check", tree) if is_check else tree


def index_definition(ddl):
    """Parse simple public indexes, making implicit btree ordering explicit."""
    match = re.fullmatch(
        r"\s*CREATE\s+INDEX\s+(\w+)\s+ON\s+(?:public\s*\.\s*)?(\w+)"
        r"(?:\s+USING\s+(\w+))?\s*\(([^()]+)\)(?:\s+WHERE\s+(.+))?\s*",
        ddl, re.I | re.S,
    )
    if not match:
        raise ValueError("Unsupported index definition")
    name, table, method, keys, predicate = match.groups()
    columns = []
    for key in keys.split(","):
        item = re.fullmatch(
            r"\s*(\w+)(?:\s+(asc|desc))?(?:\s+nulls\s+(first|last))?\s*", key.lower()
        )
        if not item:
            raise ValueError("Unsupported index key")
        column, direction, nulls = item.groups()
        direction = direction or "asc"
        columns.append((column, direction, nulls or ("last" if direction == "asc" else "first")))
    return name.lower(), table.lower(), (method or "btree").lower(), tuple(columns), expression(predicate)


def check(report, section, key, passed):
    report[section][key] = passed
    if not passed:
        report["differences"].append(f"{section}.{key}")


def inspect_columns(conn, report, tables):
    counts = {"scrape_targets": 13, "scrape_runs": 19,
              "fund_observations": 7, "nav_observations": 10}
    if set(COLUMNS) != set(counts):
        raise ValueError("Incomplete frozen inventory")
    counts["fund_schemes"] = 11
    counts["metadata_syncs"] = 11
    for table, original in CURRENT_COLUMNS.items():
        rows = conn.execute("""
            SELECT a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull,
                   coalesce(pg_get_expr(d.adbin,d.adrelid),''),
                   a.attidentity <> '' OR a.attgenerated <> ''
            FROM pg_attribute a LEFT JOIN pg_attrdef d
              ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE a.attrelid=to_regclass(%s) AND a.attnum>0 AND NOT a.attisdropped
            ORDER BY a.attnum
        """, ("public." + table,)).fetchall() if table in tables else []
        expected = original + ADDITIONS.get(table, [])
        if len(expected) != counts[table] or len({col[0] for col in expected}) != counts[table]:
            raise ValueError("Incomplete column inventory")
        check(report, "baseline_schema", table + ".column_count", len(rows) == counts[table])
        for i, spec in enumerate(expected):
            section = "baseline_schema" if i < len(original) else "recovery_columns"
            valid = False
            if i < len(rows):
                name, datatype, required, default, generated = rows[i]
                if spec[3] in ("'PENDING'", "'SUCCESS'") and default == spec[3] + "::character varying":
                    default = spec[3]
                valid = not generated and [name, datatype, required, default] == spec
            check(report, section, f"{table}.{spec[0]}", valid)


def inspect_constraints(conn, report, tables, recovery):
    expected = {(table, name): ddl for table, items in CONSTRAINTS.items()
                for name, ddl in items.items()}
    expected.update({(table, name): ddl for name, (table, ddl) in recovery.items()})
    expected["fund_schemes", "fund_schemes_pkey"] = "PRIMARY KEY (id)"
    expected["metadata_syncs", "metadata_syncs_pkey"] = "PRIMARY KEY (id)"
    expected["metadata_syncs", "ck_metadata_sync_status"] = (
        "CHECK (status IN ('RUNNING', 'SUCCESS', 'PARTIAL', 'FAILED'))"
    )
    expected["metadata_syncs", "ck_metadata_sync_counts"] = (
        "CHECK (feed_record_count >= 0 AND inserted >= 0 AND updated >= 0 "
        "AND unchanged >= 0 AND unresolved_count >= 0)"
    )
    expected["metadata_syncs", "ck_metadata_sync_timestamps"] = (
        "CHECK (completed_at IS NULL OR completed_at >= started_at)"
    )
    expected["metadata_syncs", "ck_metadata_sync_completion"] = (
        "CHECK ((status = 'RUNNING' AND completed_at IS NULL) OR "
        "(status IN ('SUCCESS', 'PARTIAL', 'FAILED') AND completed_at IS NOT NULL))"
    )
    expected["fund_schemes", "uq_fund_scheme_source"] = "UNIQUE (source_name, source_identifier)"
    # Overlay the current revision without changing the frozen adoption inventory.
    del expected["nav_observations", "check_nav_positive"]
    expected["nav_observations", "check_nav_nonnegative"] = (
        "CHECK (closing_nav >= 0 AND closing_nav <> 'NaN'::numeric)"
    )
    actual = {}
    for table, name, valid, ddl in conn.execute("""
        SELECT t.relname,c.conname,c.convalidated,pg_get_constraintdef(c.oid)
        FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid
        WHERE t.relnamespace='public'::regnamespace AND t.relname=ANY(%s)
          AND c.contype <> 'n'
    """, (sorted(tables),)):
        actual[table, name] = (valid, ddl)
    for table, name in sorted(expected.keys() | actual.keys()):
        valid, ddl = actual.get((table, name), (False, ""))
        wanted = expected.get((table, name), "")
        if not valid or not wanted or not ddl:
            same = False
        elif wanted.startswith("CHECK "):
            try:
                same = expression(ddl) == expression(wanted)
            except ValueError:
                same = False
        else:
            same = re.sub(r"\s+", "", ddl.replace("REFERENCES public.", "REFERENCES ")) == re.sub(
                r"\s+", "", wanted
            )
        check(report, "constraints", f"{table}.{name}", valid and same)


def inspect_indexes(conn, report, tables, recovery):
    expected = {item[0]: item for item in map(index_definition, INDEXES)}
    if len(expected) != 10 or expected.keys() & recovery.keys():
        raise ValueError("Unexpected index inventory")
    expected.update(recovery)
    actual = {}
    for name, valid, ddl in conn.execute("""
        SELECT idx.relname,i.indisvalid AND i.indisready AND i.indislive,
               pg_get_indexdef(i.indexrelid)
        FROM pg_index i JOIN pg_class idx ON idx.oid=i.indexrelid
        JOIN pg_class t ON t.oid=i.indrelid
        WHERE t.relnamespace='public'::regnamespace AND t.relname=ANY(%s)
          AND NOT EXISTS (SELECT FROM pg_constraint c WHERE c.conindid=i.indexrelid
                          AND c.contype IN ('u','p','x'))
    """, (sorted(tables),)):
        try:
            actual[name] = index_definition(ddl) if valid else None
        except ValueError:
            actual[name] = None
    for name in sorted(expected.keys() | actual.keys()):
        check(report, "indexes", name, name in expected and actual.get(name) == expected[name])


def inspect_data(conn, report, tables):
    # Identifiers below come exclusively from the fixed local inventory.
    for table in sorted(tables):
        report["row_counts"][table] = conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]
    for table, field, operator in (
        ("nav_observations", "closing_nav", "<"),
        ("fund_observations", "closing_units", "<"),
    ):
        if not {table, "scrape_runs"} <= tables:
            check(report, "observation_integrity", table, False)
            continue
        bad_runs, bad_values = conn.execute(f"""
            SELECT count(*) FILTER (WHERE o.run_status IS DISTINCT FROM 'SUCCESS'
                OR r.status IS DISTINCT FROM 'SUCCESS'),
                count(*) FILTER (WHERE o.{field} IS NULL OR o.{field} {operator} 0
                    OR o.{field}::text IN ('NaN','Infinity','-Infinity'))
            FROM public.{table} o LEFT JOIN public.scrape_runs r ON r.id=o.scrape_run_id
        """).fetchone()
        check(report, "observation_integrity", table + ".successful_runs", bad_runs == 0)
        check(report, "observation_integrity", table + "." + field, bad_values == 0)
        report["invalid_rows"][table] = {"run": bad_runs, "value": bad_values}


def inspect_relations(conn, report, required, explicit):
    """Allow only permanent public tables (r) and their expected indexes (i).

    Allow PK/unique backing indexes, including the version table's PK. Explicit
    scraping indexes undergo separate definition checks. Reject extra tables,
    sequences (S), views (v), materialized views (m), foreign tables (f),
    composites (c), partitioned tables/indexes (p/I), TOAST (t) and unknown
    public kinds. PostgreSQL's internal pg_toast and system schemas are outside
    this public inventory. Reject partitions, inheritance and row-level security.
    """
    tables = set()
    for name, kind, permanent, restricted, owner, backing in conn.execute("""
        SELECT r.relname, r.relkind, r.relpersistence='p',
               r.relrowsecurity OR r.relhassubclass OR r.relispartition
               OR EXISTS (SELECT FROM pg_inherits h WHERE h.inhrelid=r.oid),
               t.relname,
               EXISTS (SELECT FROM pg_constraint c WHERE c.conindid=r.oid
                       AND c.conrelid=t.oid AND (c.contype='p'
                            OR (c.contype='u' AND t.relname <> 'alembic_version_scraping')))
        FROM pg_class r LEFT JOIN pg_index i ON i.indexrelid=r.oid
        LEFT JOIN pg_class t ON t.oid=i.indrelid AND t.relnamespace=r.relnamespace
        WHERE r.relnamespace='public'::regnamespace ORDER BY r.relname
    """):
        if permanent and not restricted:
            if kind == "r" and name in required:
                tables.add(name)
                continue
            if kind == "i" and owner in required and (
                backing or (owner != VERSION and name in explicit)
            ):
                continue
        report["unexpected_relations"].append({"name": name, "kind": kind})
    if report["unexpected_relations"]:
        report["differences"].append("Unexpected or unsupported public relations")
    for name in sorted(required):
        check(report, "tables", name, name in tables)
    return tables


def audit(conn, report):
    if conn.execute("SELECT current_database()").fetchone() != (DATABASE,):
        report["differences"].append("Unexpected database identity")
        return
    report["database"] = DATABASE
    if conn.execute("SHOW transaction_read_only").fetchone() != ("on",):
        report["differences"].append("Read-only transaction required")
        return
    report["postgresql_version"] = conn.execute("SHOW server_version").fetchone()[0]
    checks, indexes = recovery_inventory()
    amc_index = index_definition(AMC_INDEX)
    indexes[amc_index[0]] = amc_index
    explicit = {index_definition(ddl)[0] for ddl in INDEXES} | set(indexes)
    tables = inspect_relations(conn, report, set(CURRENT_COLUMNS) | {VERSION}, explicit)
    if VERSION in tables:
        versions = conn.execute("SELECT version_num FROM public.alembic_version_scraping LIMIT 2").fetchall()
        if len(versions) == 1 and re.fullmatch("[a-f0-9]{12}", versions[0][0] or ""):
            report["current_revision"] = versions[0][0]
        check(report, "history", "single_recovery_head", versions == [(HEAD,)])
    else:
        check(report, "history", "single_recovery_head", False)
    tables.discard(VERSION)
    inspect_columns(conn, report, tables)
    inspect_constraints(conn, report, tables, checks)
    inspect_indexes(conn, report, tables, indexes)
    # Avoid querying missing or incompatible observation columns.
    readable = {table for table in tables if all(
        report["baseline_schema"][f"{table}.{spec[0]}"] for spec in CURRENT_COLUMNS[table]
    )}
    inspect_data(conn, report, readable)


def new_report() -> dict:
    """Initialize the same audit inventory for CLI and collection preflight."""
    report = {key: {} for key in (
        "tables", "history", "baseline_schema", "recovery_columns", "constraints",
        "indexes", "observation_integrity", "row_counts", "invalid_rows",
    )}
    report.update(database=None, postgresql_version=None, current_revision=None,
                  baseline_revision=BASE, expected_revision=HEAD, differences=[],
                  unexpected_relations=[])
    return report


def main() -> int:
    report = new_report()
    try:
        config = ScrapingSettings.load()
        if (os.getenv("SCRAPING_ENVIRONMENT") != "test" or config.environment != "test"
                or config.expected != DATABASE or config.url.database != DATABASE):
            report["differences"].append("Explicit scraping test configuration required")
        else:
            with closing(guarded_connection(config, readonly=True)) as conn:
                conn.isolation_level = IsolationLevel.REPEATABLE_READ
                conn.read_only = True
                with conn.transaction():
                    audit(conn, report)
    except Exception:
        # Driver/configuration errors may include connection details. Never print them.
        report["differences"].append("Audit incomplete. Check configuration, connectivity and schema.")
    report["status"] = "FAIL" if report["differences"] else "PASS"
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report["status"] == "FAIL")


if __name__ == "__main__":
    raise SystemExit(main())
