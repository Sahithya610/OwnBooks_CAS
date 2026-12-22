"""Coordinate atomic persistence of one CAS processing snapshot."""

import hashlib
import json
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator
from uuid import UUID

from sqlalchemy.orm import Session

from app.changes.service import HistoricalComparisonService
from app.db.models import Holding, Job, Report, Result, Transaction
from app.db.repositories import (
    HoldingRepository,
    JobRepository,
    ReportRepository,
    ResultRepository,
    TransactionRepository,
)


@dataclass(frozen=True)
class PersistedSnapshot:
    report: Report
    job: Job
    holdings: list[Holding]
    transactions: list[Transaction]
    result: Result


class PersistenceAdapter:
    """Map validated pipeline output to database records using one session."""

    def __init__(self, session: Session):
        self.session = session
        self.reports = ReportRepository(session)
        self.jobs = JobRepository(session)
        self.holdings = HoldingRepository(session)
        self.transactions = TransactionRepository(session)
        self.results = ResultRepository(session)

    @contextmanager
    def _atomic(self) -> Iterator[None]:
        # Respect a caller-owned transaction while keeping this operation
        # atomic. A top-level transaction is committed by this adapter;
        # within an existing transaction, a savepoint isolates its writes.
        transaction = (
            self.session.begin_nested()
            if self.session.in_transaction()
            else self.session.begin()
        )
        with transaction:
            yield

    def persist_claimed_processing(
        self,
        job_id: UUID | str,
        claim_generation: int,
        cas_data: dict[str, Any],
        processing_result: dict[str, Any],
        *,
        items_total: int,
        items_processed: int,
        items_failed: int,
        schema_version: str = "1.0",
    ) -> PersistedSnapshot:
        """Persist output, historical comparison, and completion atomically.

        This path only updates an existing report/job. It deliberately leaves
        ``persist_processing`` unchanged for standalone callers. The
        historical service uses this session after the owned job is finished
        inside the current transaction, before any writes are committed.
        """
        if not isinstance(cas_data, dict) or not isinstance(cas_data.get("schemes"), list):
            raise ValueError("cas_data must contain a schemes list")
        if not isinstance(processing_result, dict):
            raise ValueError("processing_result must be a dictionary")
        normalized_result = _strict_json_object(processing_result)
        snapshot_date = _statement_end_date(cas_data.get("statement_period"))
        persisted_holdings: list[Holding] = []
        persisted_transactions: list[Transaction] = []

        with self._atomic():
            job = self.jobs.get_by_id(job_id)
            if (
                job is None
                or job.status != "RUNNING"
                or job.claim_generation != claim_generation
            ):
                raise RuntimeError("Job claim is no longer owned by this worker")
            report = self.reports.get_by_id(job.report_id)
            if report is None:
                raise RuntimeError("Claimed job has no associated report")

            for scheme in cas_data["schemes"]:
                if not isinstance(scheme, dict):
                    raise ValueError("Each CAS scheme must be a dictionary")
                scheme_name = scheme.get("scheme_name")
                amc = scheme.get("amc")
                if not scheme_name or not amc:
                    raise ValueError("Each persisted scheme requires scheme_name and amc")
                holding = self.holdings.create(
                    report.id,
                    amc=str(amc),
                    scheme_name=str(scheme_name),
                    isin=_optional_text(scheme.get("isin")),
                    scheme_code=_optional_text(scheme.get("scheme_code")),
                    folio_hash=_hash_folio(scheme.get("folio")),
                    opening_units=_decimal(scheme.get("opening_units")),
                    closing_units=_decimal(scheme.get("closing_units")),
                    closing_nav=_decimal(scheme.get("nav")),
                    valuation=_decimal(scheme.get("valuation")),
                    as_of_date=snapshot_date,
                )
                persisted_holdings.append(holding)
                scheme_transactions = scheme.get("transactions", [])
                if not isinstance(scheme_transactions, list):
                    raise ValueError("Scheme transactions must be a list")
                transaction_rows = [_transaction_record(item) for item in scheme_transactions]
                persisted_transactions.extend(
                    self.transactions.create_many(holding.id, transaction_rows)
                )

            result = self.results.create(
                job.id,
                result_json=normalized_result,
                schema_version=schema_version,
            )
            finish = self.jobs.finish(
                job.id,
                claim_generation,
                status="COMPLETED",
                items_total=items_total,
                items_processed=items_processed,
                items_failed=items_failed,
            )
            if not finish.finished or finish.job is None:
                raise RuntimeError(f"Job ownership was lost before completion: {finish.reason}")

            # Run historical comparison inside a nested savepoint so a
            # comparison failure can roll back only this step and allow the
            # caller to record a clean FAILED state rather than leaving the
            # job RUNNING. The job has already been finished as COMPLETED by
            # this point; a comparison error re-raises and the outer
            # _atomic() block rolls back the entire completion write,
            # reverting the job to RUNNING. The caller (DatabaseJobStore)
            # must then call persist_claimed_failure.
            historical = HistoricalComparisonService(self.session).compare_report(
                report.id, report.investor_ref
            )
            normalized_result["historical_changes"] = _historical_json_value(
                asdict(historical)
            )
            result.result_json = normalized_result
            self.session.flush()

            return PersistedSnapshot(
                report=report,
                job=finish.job,
                holdings=persisted_holdings,
                transactions=persisted_transactions,
                result=result,
            )

    def persist_claimed_failure(
        self,
        job_id: UUID | str,
        claim_generation: int,
        *,
        items_total: int,
        items_processed: int,
        items_failed: int,
        error_code: str,
        error_message: str,
        processing_result: dict[str, Any] | None = None,
        schema_version: str = "1.0",
    ) -> Job:
        """Atomically persist an existing claim's failure and optional result."""
        if processing_result is not None and not isinstance(processing_result, dict):
            raise ValueError("processing_result must be a dictionary or null")
        with self._atomic():
            job = self.jobs.get_by_id(job_id)
            if (
                job is None
                or job.status != "RUNNING"
                or job.claim_generation != claim_generation
            ):
                raise RuntimeError("Job claim is no longer owned by this worker")
            if processing_result is not None:
                self.results.create(
                    job.id,
                    result_json=_strict_json_object(processing_result),
                    schema_version=schema_version,
                )
            finish = self.jobs.finish(
                job.id,
                claim_generation,
                status="FAILED",
                items_total=items_total,
                items_processed=items_processed,
                items_failed=items_failed,
                error_code=error_code,
                error_message=error_message,
            )
            if not finish.finished or finish.job is None:
                raise RuntimeError(f"Job ownership was lost before failure was recorded: {finish.reason}")
            return finish.job

    def persist_processing(
        self,
        *,
        report_values: dict[str, Any],
        cas_data: dict[str, Any],
        processing_result: dict[str, Any],
        job_values: dict[str, Any] | None = None,
        schema_version: str = "1.0",
    ) -> PersistedSnapshot:
        """Persist report, job, CAS holdings/transactions, and result together.

        Call this after CAS validation and processing. `report_values` must
        include filename, file_hash, and the opaque investor_ref. The result
        payload is normalized to strict JSON before insertion.
        """
        if not isinstance(cas_data, dict) or not isinstance(cas_data.get("schemes"), list):
            raise ValueError("cas_data must contain a schemes list")
        if not isinstance(processing_result, dict):
            raise ValueError("processing_result must be a dictionary")

        values = dict(report_values)
        required = {"filename", "file_hash", "investor_ref"}
        missing = required - values.keys()
        if missing:
            raise ValueError(f"report_values is missing: {', '.join(sorted(missing))}")
        allowed_report_fields = required | {"description", "status"}
        unexpected = values.keys() - allowed_report_fields
        if unexpected:
            raise ValueError(f"Unsupported report fields: {', '.join(sorted(unexpected))}")

        normalized_result = _strict_json_object(processing_result)
        snapshot_date = _statement_end_date(cas_data.get("statement_period"))
        persisted_holdings: list[Holding] = []
        persisted_transactions: list[Transaction] = []

        with self._atomic():
            report = self.reports.create_snapshot(**values)
            job = self.jobs.create(report.id, **(job_values or {}))
            claim = self.jobs.claim(job.id)
            if not claim.claimed or claim.job is None:
                raise RuntimeError(f"Newly created job could not be claimed: {claim.reason}")

            for scheme in cas_data["schemes"]:
                if not isinstance(scheme, dict):
                    raise ValueError("Each CAS scheme must be a dictionary")
                scheme_name = scheme.get("scheme_name")
                amc = scheme.get("amc")
                if not scheme_name or not amc:
                    raise ValueError("Each persisted scheme requires scheme_name and amc")

                holding = self.holdings.create(
                    report.id,
                    amc=str(amc),
                    scheme_name=str(scheme_name),
                    isin=_optional_text(scheme.get("isin")),
                    scheme_code=_optional_text(scheme.get("scheme_code")),
                    folio_hash=_hash_folio(scheme.get("folio")),
                    opening_units=_decimal(scheme.get("opening_units")),
                    closing_units=_decimal(scheme.get("closing_units")),
                    closing_nav=_decimal(scheme.get("nav")),
                    valuation=_decimal(scheme.get("valuation")),
                    as_of_date=snapshot_date,
                )
                persisted_holdings.append(holding)

                transaction_rows = [
                    _transaction_record(transaction)
                    for transaction in scheme.get("transactions", [])
                ]
                persisted_transactions.extend(
                    self.transactions.create_many(holding.id, transaction_rows)
                )

            result = self.results.create(
                job.id,
                result_json=normalized_result,
                schema_version=schema_version,
            )
            finish = self.jobs.finish(
                job.id,
                claim.job.claim_generation,
                status="COMPLETED",
                items_total=len(cas_data["schemes"]),
                items_processed=len(persisted_holdings),
                items_failed=0,
            )
            if not finish.finished or finish.job is None:
                raise RuntimeError(f"Job ownership was lost before completion: {finish.reason}")
            job = finish.job

            return PersistedSnapshot(
                report=report,
                job=job,
                holdings=persisted_holdings,
                transactions=persisted_transactions,
                result=result,
            )


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value).strip() or None


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean values cannot be persisted as financial amounts")
    try:
        number = Decimal(str(value))
    except (ValueError, TypeError, ArithmeticError) as exc:
        raise ValueError(f"Invalid financial value: {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"Financial value must be finite: {value!r}")
    return number


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Invalid CAS date: {value!r}")
    for pattern in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"Unsupported CAS date: {value!r}")


def _statement_end_date(statement_period: Any) -> date | None:
    if not isinstance(statement_period, dict):
        return None
    end = statement_period.get("end")
    return _parse_date(end) if end else None


def _hash_folio(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().upper()
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _transaction_record(transaction: Any) -> dict[str, Any]:
    if not isinstance(transaction, dict):
        raise ValueError("Each CAS transaction must be a dictionary")
    transaction_date = _parse_date(transaction.get("date"))
    transaction_type = transaction.get("type")
    if not isinstance(transaction_type, str) or not transaction_type.strip():
        raise ValueError("Each CAS transaction requires a type")

    amount = _decimal(transaction.get("amount"))
    units = _decimal(transaction.get("units"))
    nav = _decimal(transaction.get("nav"))
    fingerprint_payload = {
        "date": transaction_date.isoformat(),
        "type": " ".join(transaction_type.split()).casefold(),
        "amount": str(amount) if amount is not None else None,
        "units": str(units) if units is not None else None,
        "nav": str(nav) if nav is not None else None,
    }
    dedupe_key = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "txn_date": transaction_date,
        "txn_type": transaction_type.strip(),
        "amount": amount,
        "units": units,
        "nav": nav,
        "dedupe_key": dedupe_key,
    }


def _strict_json_object(value: dict[str, Any]) -> dict[str, Any]:
    def convert(item: Any) -> Any:
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise ValueError("Result contains a non-finite Decimal")
            return float(item)
        if isinstance(item, (datetime, date)):
            return item.isoformat()
        if isinstance(item, UUID):
            return str(item)
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                raise ValueError("Result object keys must be strings")
            return {key: convert(child) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [convert(child) for child in item]
        return item

    try:
        encoded = json.dumps(convert(value), allow_nan=False)
        decoded = json.loads(encoded)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("processing_result must contain finite JSON-compatible values") from exc
    if not isinstance(decoded, dict):
        raise ValueError("processing_result must serialize to a JSON object")
    return decoded


def _historical_json_value(value: Any) -> Any:
    """Serialize historical comparison values without Decimal precision loss."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _historical_json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_historical_json_value(item) for item in value]
    return value
