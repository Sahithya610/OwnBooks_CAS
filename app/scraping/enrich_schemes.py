"""Enrich previously observed MFNAV codes from a complete latest daily feed."""

import asyncio
import json
import re
import sys
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.scraping.adapters.mfnav import MFNAVProvider, _Scheme
from app.scraping.collect_nav import CollectionError, preflight
from app.scraping.db import dispose_scraping_database
from app.scraping.fetcher import HTTPFetcher
from app.scraping.models import FundScheme, NAVObservation
from app.scraping.rate_limiter import RequestCoordinator

SOURCE = "MFNAV"


def _label(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected text")
    value = value.strip()
    if not value or value.casefold() in {"none", "null", "n/a", "na", "unknown", "-", "not available"}:
        return None
    if not value.isprintable():
        raise ValueError("Invalid label")
    return value


def _repair_scheme_name(value: str) -> str:
    """Repair only the two observed Windows-1252 bytes decoded as C1 controls."""
    repaired = value.replace("\u0080", "\u20ac").replace("\u0093", "\u201c")
    # Reject other controls before strip() can hide them at either edge.
    if re.search(r"[\x00-\x1f\x7f-\x9f]", repaired):
        raise ValueError("Invalid label")
    return repaired


def _metadata(row: _Scheme) -> dict:
    name = _label(_repair_scheme_name(row.scheme_name))
    if not name:
        raise ValueError("Missing scheme name")
    return dict(scheme_name=name, amc_name=_label(row.fund_house), isin=_label(row.isin),
                category=_label(row.category), sub_category=_label(row.sub_category))


def enrich(session: Session, rows: list[tuple[_Scheme, datetime]]) -> dict:
    """Caller owns the transaction. Never write prices, targets or run history."""
    if not rows:
        raise CollectionError("Empty provider snapshot. No changes made.")
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('scraping:MFNAV:schemes', 0))"))
    codes = set(session.scalars(select(NAVObservation.source_identifier).where(
        NAVObservation.source_name == SOURCE
    ).distinct()))
    existing = {s.source_identifier: s for s in session.scalars(
        select(FundScheme).where(FundScheme.source_name == SOURCE).with_for_update()
    )}
    candidates = {}
    problems = {}
    duplicates = 0
    for row, fetched_at in rows:
        code = str(row.scheme_code)
        if code not in codes:
            continue
        try:
            fields = _metadata(row)
        except ValueError:
            problems[code] = "invalid_metadata"
            continue
        if code in candidates:
            duplicates += 1
            if fields != candidates[code][0]:
                problems[code] = "conflicting_feed_rows"
            continue
        candidates[code] = fields, fetched_at

    inserted = updated = unchanged = 0
    for code in sorted(codes):
        if code in problems:
            continue
        if code not in candidates:
            problems[code] = "absent_from_latest_feed"
            continue
        fields, fetched_at = candidates[code]
        scheme = existing.get(code)
        if scheme is not None:
            if scheme.isin and fields["isin"] and scheme.isin != fields["isin"]:
                problems[code] = "isin_conflict"
                continue
            previous = scheme.metadata_fetched_at
            if previous.tzinfo is None and session.get_bind().dialect.name == "sqlite":
                # SQLite drops the offset on the fetcher's UTC timestamps.
                previous = previous.replace(tzinfo=timezone.utc)
            if fetched_at < previous:
                problems[code] = "older_snapshot"
                continue
        if not fields["amc_name"]:
            problems[code] = "missing_fund_house"
        if scheme is None:
            session.add(FundScheme(source_name=SOURCE, source_identifier=code,
                                   metadata_fetched_at=fetched_at, **fields))
            inserted += 1
            continue
        # A sparse provider row must never clear a previously verified field.
        changes = {k: v for k, v in fields.items() if v is not None and getattr(scheme, k) != v}
        if not changes:
            unchanged += 1
            continue
        for key, value in changes.items():
            setattr(scheme, key, value)
        scheme.metadata_fetched_at = fetched_at
        updated += 1

    return dict(source=SOURCE, observed_codes=len(codes), feed_rows=len(rows),
                duplicate_rows=duplicates, inserted=inserted, updated=updated, unchanged=unchanged,
                matched_amc=len(codes) - len(problems), unresolved_count=len(problems),
                unresolved=[{"scheme_code": code if re.fullmatch(r"[1-9][0-9]{0,19}", code) else "[redacted]",
                             "reason": reason} for code, reason in sorted(problems.items())])


async def _fetch():
    return await MFNAVProvider().metadata_rows(HTTPFetcher(coordinator=RequestCoordinator()))


def main() -> int:
    stage = "scraping test database preflight"
    try:
        db = preflight()
        stage = "MFNAV daily feed"
        rows = asyncio.run(_fetch())
        stage = "metadata transaction"
        with db.sessions.begin() as session:
            report = enrich(session, rows)
        print(json.dumps(report, indent=2))
        return 2 if report["unresolved_count"] else 0
    except CollectionError as exc:
        print(str(exc), file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print(f"Enrichment stopped during {stage}. Check state before retrying.", file=sys.stderr)
    finally:
        dispose_scraping_database()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
