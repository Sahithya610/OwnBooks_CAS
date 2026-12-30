"""Synchronize scheme metadata without writing NAV history."""

import asyncio
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.scraping.adapters.mfnav import MFNAVProvider, _Scheme
from app.scraping.collect_nav import CollectionError, preflight
from app.scraping.db import dispose_scraping_database
from app.scraping.fetcher import HTTPFetcher
from app.scraping.models import FundScheme, MetadataSync, NAVObservation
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


def _category(first, alternate):
    labels = {_label(first), _label(alternate)} - {None}
    if len(labels) > 1:
        raise ValueError("Conflicting category fields")
    return next(iter(labels), None)


def _metadata(row: _Scheme) -> dict:
    name = _label(_repair_scheme_name(row.scheme_name))
    if not name:
        raise ValueError("Missing scheme name")
    return dict(scheme_name=name, amc_name=_label(row.fund_house), isin=_label(row.isin),
                category=_category(row.category, row.scheme_category),
                sub_category=_category(row.sub_category, row.scheme_sub_category))


def _lock(session):
    if session.get_bind().dialect.name == "postgresql" and not session.scalar(text(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('scraping:MFNAV:schemes', 0))"
    )):
        raise CollectionError("MFNAV metadata synchronization already active.")


def _existing(session, codes):
    ordered = sorted(codes)
    for i in range(0, len(ordered), 500):
        batch = ordered[i:i + 500]
        found = {s.source_identifier: s for s in session.scalars(
            select(FundScheme).where(FundScheme.source_name == SOURCE,
                                     FundScheme.source_identifier.in_(batch)).with_for_update()
        )}
        for code in batch:
            yield code, found.get(code)
        session.flush()


def enrich(session: Session, rows: list[tuple[_Scheme, datetime]], *, include_new=False) -> dict:
    """Caller owns the transaction. Never write prices, targets or run history."""
    if not rows:
        raise CollectionError("Empty provider snapshot. No changes made.")
    _lock(session)
    known = select(NAVObservation.source_identifier).where(
        NAVObservation.source_name == SOURCE
    ).distinct()
    if include_new:
        known = known.union(select(FundScheme.source_identifier).where(FundScheme.source_name == SOURCE))
    codes = set(session.scalars(known))
    if include_new:
        codes.update(str(row.scheme_code) for row, _ in rows)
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
    for code, scheme in _existing(session, codes):
        if code in problems:
            continue
        if code not in candidates:
            problems[code] = "absent_from_latest_feed"
            continue
        fields, fetched_at = candidates[code]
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
            continue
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


def synchronize(sessions, rows=None, *, interval: timedelta | None = None, owner=None):
    """Serialize manual and scheduled attempts under the existing transaction lock.

    Publish RUNNING separately. Only the metadata transaction may commit a
    successful outcome. PostgreSQL READ COMMITTED sees the short audit commit.
    """
    started = datetime.now(timezone.utc)
    attempt = uuid4()
    active = False
    count = 0
    try:
        with sessions.begin() as db:
            _lock(db)
            if owner is not None and not owner.is_owned:
                return None
            if interval and db.scalar(select(MetadataSync.id).where(
                    MetadataSync.source_name == SOURCE,
                    MetadataSync.status.in_(("SUCCESS", "PARTIAL")),
                    MetadataSync.completed_at > started - interval).limit(1)):
                return None
            with sessions.begin() as audit:
                # Acquiring the same lock proves any previous writer has exited.
                audit.execute(update(MetadataSync).where(
                    MetadataSync.source_name == SOURCE, MetadataSync.status == "RUNNING"
                ).values(status="FAILED", completed_at=started, error_summary="Interrupted"))
                audit.add(MetadataSync(id=attempt, source_name=SOURCE, started_at=started,
                                       status="RUNNING"))
            active = True
            if rows is None:
                rows = asyncio.run(_fetch())
            count = len(rows)
            report = enrich(db, rows, include_new=True)
            reasons = Counter(item["reason"] for item in report["unresolved"])
            summary = ", ".join(f"{k}={v}" for k, v in sorted(reasons.items()))
            result = db.execute(update(MetadataSync).where(
                MetadataSync.id == attempt, MetadataSync.status == "RUNNING"
            ).values(status="PARTIAL" if reasons else "SUCCESS", completed_at=datetime.now(timezone.utc),
                     feed_record_count=count, error_summary=summary or None,
                     **{k: report[k] for k in ("inserted", "updated", "unchanged", "unresolved_count")}))
            if result.rowcount != 1:
                raise CollectionError("Metadata attempt no longer active.")
            if owner is not None and not owner.is_owned:
                raise CollectionError("Scheduler ownership lost before metadata commit.")
        return report
    except (Exception, KeyboardInterrupt):
        if active:
            # An uncertain commit must never overwrite a committed success.
            with sessions.begin() as audit:
                audit.execute(update(MetadataSync).where(
                    MetadataSync.id == attempt, MetadataSync.status == "RUNNING"
                ).values(status="FAILED", completed_at=datetime.now(timezone.utc),
                         feed_record_count=count, error_summary="Metadata refresh failed"))
        raise


def main() -> int:
    stage = "scraping test database preflight"
    try:
        db = preflight()
        stage = "MFNAV metadata synchronization"
        report = synchronize(db.sessions)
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
