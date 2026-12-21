"""Load and retrieve versioned arbitrage reference NAV observations."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import ArbitrageFund
from app.db.repositories.arbitrage_fund import ArbitrageFundRepository
from app.services.fund_matcher import ReferenceDataError, load_reference_data


class ArbitrageDataError(ReferenceDataError):
    """Reference input was invalid or could not be persisted."""


class ArbitrageReferenceUnavailableError(ReferenceDataError):
    """No usable database reference rows exist for the requested source."""


@dataclass(frozen=True)
class ArbitrageLoadSummary:
    source: str
    inserted_count: int
    isins: tuple[str, ...]


def load_arbitrage_funds(
    session: Session,
    csv_path: str | Path,
    *,
    source: str,
) -> ArbitrageLoadSummary:
    """Validate a CSV and append its NAV observations without replacing history.

    Input columns are `amc,scheme_name,isin,scheme_code,nav,nav_date`;
    `scheme_code` is optional. Invalid input rejects the complete load before
    any rows are added to the session.
    """
    if not isinstance(source, str) or not source.strip():
        raise ArbitrageDataError("A nonempty reference data source is required")
    source = source.strip()

    try:
        rows = load_reference_data(csv_path)
    except ReferenceDataError as exc:
        raise ArbitrageDataError(str(exc)) from exc

    required_fields = {"amc", "scheme_name", "isin", "nav", "nav_date"}
    missing = required_fields - set(rows[0])
    if missing:
        raise ArbitrageDataError(
            "Reference CSV is missing required column(s): "
            + ", ".join(sorted(missing))
        )

    records: list[dict] = []
    seen_observations: set[tuple[str, date]] = set()
    errors: list[str] = []
    for line_number, row in enumerate(rows, start=2):
        context = f"line {line_number}"
        isin = row.get("isin", "").strip().upper()
        amc = row.get("amc", "").strip()
        scheme_name = row.get("scheme_name", "").strip()
        raw_nav = row.get("nav", "").strip()
        raw_nav_date = row.get("nav_date", "").strip()

        if not isin:
            errors.append(f"{context}: ISIN is required")
            continue
        if not amc:
            errors.append(f"{context}: AMC is required")
            continue
        if not scheme_name:
            errors.append(f"{context}: scheme_name is required")
            continue
        try:
            nav = Decimal(raw_nav)
            if not nav.is_finite() or nav <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"{context}: NAV must be a finite positive number")
            continue
        try:
            nav_date = date.fromisoformat(raw_nav_date)
        except ValueError:
            errors.append(f"{context}: nav_date must use YYYY-MM-DD format")
            continue

        observation_key = (isin, nav_date)
        if observation_key in seen_observations:
            errors.append(
                f"{context}: duplicate observation for ISIN {isin} on {nav_date.isoformat()}"
            )
            continue
        seen_observations.add(observation_key)
        records.append({
            "amc": amc,
            "scheme_name": scheme_name,
            "isin": isin,
            "scheme_code": row.get("scheme_code", "").strip() or None,
            "nav": nav,
            "nav_date": nav_date,
            "source": source,
        })

    if errors:
        raise ArbitrageDataError("Invalid reference CSV: " + "; ".join(errors))

    repository = ArbitrageFundRepository(session)
    try:
        with session.begin_nested():
            isins = {record["isin"] for record in records}
            dates = {record["nav_date"] for record in records}
            # Check existing source/ISIN/date keys before inserting. Identical
            # observations are no-ops; changed content under an existing key
            # is rejected rather than silently rewriting historical provenance.
            existing_rows = list(session.scalars(
                select(ArbitrageFund).where(
                    ArbitrageFund.source == source,
                    func.upper(func.trim(ArbitrageFund.isin)).in_(isins),
                    ArbitrageFund.nav_date.in_(dates),
                )
            ))
            existing_by_key: dict[tuple[str, date], list[ArbitrageFund]] = {}
            for fund in existing_rows:
                existing_by_key.setdefault(
                    (fund.isin.strip().upper(), fund.nav_date), []
                ).append(fund)
            pending = []
            for record in records:
                key = (record["isin"], record["nav_date"])
                existing_matches = existing_by_key.get(key, [])
                if not existing_matches:
                    pending.append(record)
                    continue
                for existing in existing_matches:
                    same_observation = (
                        existing.amc == record["amc"]
                        and existing.scheme_name == record["scheme_name"]
                        and (existing.scheme_code or None) == record["scheme_code"]
                        and Decimal(existing.nav) == record["nav"]
                    )
                    if same_observation:
                        continue
                    raise ArbitrageDataError(
                        "Conflicting repeated reference observation for "
                        f"{record['isin']} on {record['nav_date'].isoformat()} "
                        f"from source {source!r}"
                    )
            inserted = repository.create_many(pending) if pending else []
    except ArbitrageDataError:
        raise
    except Exception as exc:
        raise ArbitrageDataError("Unable to persist reference NAV data") from exc

    return ArbitrageLoadSummary(
        source=source,
        inserted_count=len(inserted),
        isins=tuple(sorted({record["isin"] for record in records})),
    )


def get_database_reference_data(session: Session, *, source: str) -> list[dict]:
    """Get matcher-compatible current NAVs from one explicit database source."""
    if not isinstance(source, str) or not source.strip():
        raise ArbitrageDataError("A nonempty reference data source is required")
    records = ArbitrageFundRepository(session).get_latest_reference_data(
        source=source.strip()
    )
    if not records:
        raise ArbitrageReferenceUnavailableError(
            f"No valid arbitrage reference NAV data available for source {source!r}"
        )
    return records
