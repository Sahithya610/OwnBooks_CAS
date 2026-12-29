"""Register or collect MFNAV once in the isolated scraping test database."""

import argparse
import asyncio
import os
import sys
from contextlib import closing
from datetime import datetime, timezone
from uuid import UUID

from psycopg import IsolationLevel
from sqlalchemy import func, select

from app.scraping.adapters.config import build_registry
from app.scraping.adapters.mfnav import LATEST_URL, MFNAVProvider
from app.scraping.adapters.registry import AdapterRegistry
from app.scraping.database_guard import guarded_connection
from app.scraping.db import ScrapingDatabase, dispose_scraping_database, get_scraping_database
from app.scraping.fetcher import HTTPFetcher
from app.scraping.models import NAVObservation as N, ScrapeRun as R, ScrapeTarget
from app.scraping.persistence import ScrapePersistence
from app.scraping.rate_limiter import RequestCoordinator
from app.scraping.registry import DuplicateURL, WebsiteRegistry
from app.scraping.schemas import ScrapeTargetCreate
from app.scraping.settings import TEST_RUNTIME_ROLE, ScrapingSettings, scraping_enabled
from app.scraping.worker import RunResult, ScrapeWorker, ScrapeWorkerError
from scripts import verify_scraping_recovery as recovery


class CollectionError(Exception):
    """Only controlled messages suitable for the operator."""


def preflight() -> ScrapingDatabase:
    config = ScrapingSettings.load_runtime()
    if (not scraping_enabled() or os.getenv("SCRAPING_ENVIRONMENT") != "test"
            or config.environment != "test" or config.expected != "ownbooks_scraping_test"):
        raise CollectionError("Enable scraping with the dedicated test environment.")
    report = recovery.new_report()
    with closing(guarded_connection(config, readonly=True)) as conn:
        conn.isolation_level = IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        with conn.transaction():
            identity = conn.execute(
                "SELECT session_user, current_user, rolsuper FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if identity != (TEST_RUNTIME_ROLE, TEST_RUNTIME_ROLE, False):
                raise CollectionError("Dedicated non-superuser role required.")
            recovery.audit(conn, report)
    if report["differences"] or report["current_revision"] != recovery.HEAD:
        raise CollectionError("Schema or integrity check failed. Review scripts.verify_scraping_recovery.")
    db = get_scraping_database()
    if db.config != config:
        raise CollectionError("Database configuration changed during preflight.")
    return db


def select_target(db: ScrapingDatabase, register: bool) -> ScrapeTarget:
    if register:
        try:
            with db.sessions.begin() as session:
                WebsiteRegistry(session).register(
                    ScrapeTargetCreate(company_name="MFNAV", website_url=LATEST_URL)
                )
        except DuplicateURL:
            # Re-read after the registry transaction releases its URL lock.
            pass
    with db.sessions() as session:
        matches = session.scalars(
            select(ScrapeTarget).where(ScrapeTarget.website_url == LATEST_URL).limit(2)
        ).all()
        if not matches:
            raise CollectionError("MFNAV target missing. Run with --register-only first.")
        if len(matches) != 1:
            raise CollectionError("Multiple MFNAV targets found. Review the registry.")
        target = matches[0]
        if not target.is_active or target.domain != "mfnav.in":
            raise CollectionError("MFNAV target inactive or domain inconsistent. Review the registry.")
        if target.suspended_until and target.suspended_until > datetime.now(timezone.utc):
            raise CollectionError("MFNAV target is suspended. Wait until suspension ends.")
        return target


def print_summary(db: ScrapingDatabase, target_id: UUID, result: RunResult) -> None:
    """Report only rows visible in a fresh session after completion."""
    print(f"Run ID: {result.run_id}")
    if result.status != "SUCCESS":
        raise CollectionError(f"Status: {result.status}. No successful collection.")
    query = (
        select(func.count(N.id), func.count(N.source_identifier.distinct()),
               func.min(N.observation_date), func.max(N.observation_date), func.max(N.scraped_at))
        .select_from(N).join(R, R.id == N.scrape_run_id)
        .where(R.id == result.run_id, R.target_id == target_id, R.execution_origin == "MANUAL",
               R.status == "SUCCESS", N.source_name == "MFNAV")
    )
    with db.sessions() as session:
        count, funds, first, last, scraped = session.execute(query).one()
    if not count or count != result.observation_count or first != last or not scraped:
        raise CollectionError("Committed snapshot could not be confirmed. Inspect this run before retrying.")
    print("Status: SUCCESS")
    print(f"Funds collected: {funds}")
    print(f"NAV observations saved: {count}")
    print(f"Observation date: {last.isoformat()}")
    print(f"Scraped at (last page): {scraped.astimezone(timezone.utc).isoformat()}")


async def collect(db: ScrapingDatabase, target: ScrapeTarget, registry: AdapterRegistry) -> RunResult:
    worker = ScrapeWorker(
        HTTPFetcher(coordinator=RequestCoordinator()), registry, ScrapePersistence(db.sessions)
    )
    return await worker.run(target, datetime.now(timezone.utc))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=["mfnav"])
    parser.add_argument("--register-only", action="store_true", help="Ensure registration without fetching")
    args = parser.parse_args()
    stage = "database configuration and schema preflight"
    try:
        db = preflight()
        stage = "target registration and lookup"
        target = select_target(db, args.register_only)
        registry = build_registry()
        if not isinstance(registry.for_target(target), MFNAVProvider):
            raise CollectionError("MFNAV adapter binding unavailable.")
        print(f"Provider: MFNAV\nTarget ID: {target.id}")
        if args.register_only:
            print("Registration confirmed. No collection requested.")
            return 0
        print("Execution: MANUAL", flush=True)
        stage = "collection"
        result = asyncio.run(collect(db, target, registry))
        stage = "committed observation readback"
        print_summary(db, target.id, result)
        return 0
    except CollectionError as exc:
        print(str(exc), file=sys.stderr)
    except ScrapeWorkerError as exc:
        # The worker supplies controlled stage messages. Never print its chained cause.
        print(f"Run ID: {exc.run_id}\nCollection failed: {exc}", file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print(f"Stopped during {stage}. Check configuration and run history before repeating.", file=sys.stderr)
    finally:
        dispose_scraping_database()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
