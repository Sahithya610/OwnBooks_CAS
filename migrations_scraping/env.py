"""Independent scraping revision graph. Never resolve the CAS engine."""

from alembic import command as alembic_command, context
from sqlalchemy import inspect

from app.scraping import models  # register isolated scraping tables
from app.scraping.db import ScrapingBase, ScrapingDatabase
from app.scraping.settings import ScrapingSettings

BASE_TABLES = frozenset({"scrape_targets", "scrape_runs", "fund_observations", "nav_observations"})
SCHEME_TABLES = BASE_TABLES | {"fund_schemes"}
TABLES = SCHEME_TABLES | {"metadata_syncs"}
VERSION = "alembic_version_scraping"
metadata = ScrapingBase.metadata
if set(metadata.tables) != TABLES:
    raise RuntimeError("Unexpected scraping metadata")


def include_name(name, type_, parents):
    return type_ != "table" or name in TABLES


def include_object(obj, name, type_, reflected, compare_to):
    table = obj if type_ == "table" else getattr(obj, "table", None)
    return table is not None and table.name in TABLES and table.schema in {None, "public"}


options = dict(target_metadata=metadata, version_table=VERSION, version_table_schema="public",
               include_name=include_name, include_object=include_object,
               compare_type=True, compare_server_default=True)
config = ScrapingSettings.load()


def online() -> None:
    database = ScrapingDatabase(config)
    try:
        with database.engine.connect() as conn:
            with conn.begin():
                if conn.dialect.default_schema_name != "public":
                    raise RuntimeError("Unexpected scraping schema")
                existing = set(inspect(conn).get_table_names(schema="public"))
                if existing - TABLES - {VERSION}:
                    raise RuntimeError("Unexpected tables in dedicated scraping database")
                revisions = set(conn.exec_driver_sql(
                    "SELECT version_num FROM public.alembic_version_scraping"
                ).scalars()) if VERSION in existing else set()
                expected = BASE_TABLES if revisions <= {
                    "a16b7c8d9e20", "b27c8d9e0f31", "c38d9e0f1a42"
                } else SCHEME_TABLES if revisions == {"d49e0f1a2b53"} else TABLES
                if revisions and (existing - {VERSION} != expected or len(revisions) != 1):
                    raise RuntimeError("Inconsistent scraping history or incomplete table inventory")
                command = getattr(context.config.cmd_opts, "cmd", None)
                if isinstance(command, (tuple, list)) and command:
                    command = command[0]
                stamping = command is alembic_command.stamp or (
                    isinstance(command, str) and command == "stamp"
                )
                if stamping and (revisions or existing - {VERSION} != BASE_TABLES):
                    raise RuntimeError("Only a complete unversioned baseline can be adopted")
                if existing & TABLES and not revisions:
                    # Only explicitly reviewed adoption may introduce a version marker.
                    args = context.get_x_argument(as_dictionary=True)
                    if (args.get("adopt") != "reviewed-baseline" or not stamping
                            or context.get_revision_argument() not in (
                                "a16b7c8d9e20", ("a16b7c8d9e20",), ["a16b7c8d9e20"],
                            )):
                        raise RuntimeError("Compare and review the unversioned baseline before adoption")
                    from scripts.compare_scraping_baseline import compare
                    if compare(conn, config.expected)["differences"]:
                        raise RuntimeError("Scraping baseline mismatch")
            context.configure(connection=conn, **options)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        database.engine.dispose()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True, **options)
    with context.begin_transaction():
        context.run_migrations()
else:
    online()
