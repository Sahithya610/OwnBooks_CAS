"""Database-backed loading for the pure historical CAS change detector."""

from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.changes.detector import (
    ChangeDetectionResult,
    HoldingSnapshot,
    ReportSnapshot,
    detect_historical_changes,
)
from app.db.models import Holding, Report, Result
from app.db.repositories.holding import HoldingRepository
from app.db.repositories.report import ReportRepository


class HistoricalComparisonService:
    """Load completed snapshots for one investor and delegate comparison.

    Snapshot completeness is signalled explicitly by the processing pipeline:
    the parser records ``is_complete`` in the processor result, which is
    persisted into ``Result.result_json``. This service trusts only an
    explicit boolean ``is_complete`` in result JSON; absent, null or invalid
    values map to incomplete. Job completion and ``is_valid`` alone are not
    considered proof that a CAS snapshot is complete.
    """

    def __init__(self, session: Session):
        self.session = session
        self.reports = ReportRepository(session)
        self.holdings = HoldingRepository(session)

    def compare_report(
        self, report_id: UUID | str, investor_ref: str
    ) -> ChangeDetectionResult:
        """Compare a completed report with the prior eligible investor upload.

        The current and prior reports must both have a COMPLETED job and an
        associated Result. Previous selection follows upload order
        (``received_at``, then report ID), not statement-date order.
        """
        if not isinstance(investor_ref, str) or not investor_ref.strip():
            raise ValueError("investor_ref must be a nonempty trusted string")
        try:
            normalized_report_id = (
                report_id if isinstance(report_id, UUID) else UUID(str(report_id))
            )
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("report_id must be a UUID or UUID string") from exc

        current_pair = self.reports.get_completed_snapshot(
            normalized_report_id, investor_ref
        )
        if current_pair is None:
            raise LookupError(
                "No completed report with a persisted result exists for this investor"
            )
        current_report, current_result = current_pair
        current_holdings = self.holdings.get_by_report(current_report.id)
        current = _snapshot(current_report, current_result, current_holdings)

        previous_pair = self.reports.get_latest_completed_snapshot_before(
            investor_ref, current_report
        )
        if previous_pair is None:
            previous = None
        else:
            previous_report, previous_result = previous_pair
            previous_holdings = self.holdings.get_by_report(previous_report.id)
            previous = _snapshot(previous_report, previous_result, previous_holdings)

        return detect_historical_changes(current, previous)


def _snapshot(
    report: Report, result: Result, holdings: list[Holding]
) -> ReportSnapshot:
    result_json = result.result_json if isinstance(result.result_json, dict) else {}
    # Only an explicit boolean proves a complete snapshot. Any other value,
    # including legacy result JSON without the field, is treated as incomplete.
    explicit_completeness = result_json.get("is_complete")
    is_complete = explicit_completeness if isinstance(explicit_completeness, bool) else False

    cas_data = result_json.get("cas_data")
    period = cas_data.get("statement_period") if isinstance(cas_data, dict) else None
    statement_date = _parse_statement_date(
        period.get("end") if isinstance(period, dict) else None
    )
    if statement_date is None:
        statement_date = next(
            (holding.as_of_date for holding in holdings if holding.as_of_date is not None),
            None,
        )

    holding_snapshots = tuple(
        HoldingSnapshot(
            holding_id=holding.id,
            folio_hash=holding.folio_hash,
            isin=holding.isin,
            scheme_code=holding.scheme_code,
            # The current schema has no scheme-code namespace field.
            scheme_code_namespace=None,
            scheme_name=holding.scheme_name,
            amc=holding.amc,
            closing_units=holding.closing_units,
            closing_nav=holding.closing_nav,
            valuation=holding.valuation,
        )
        for holding in holdings
    )
    return ReportSnapshot(
        report_id=report.id,
        investor_ref=report.investor_ref,
        statement_date=statement_date,
        status="COMPLETED",
        is_complete=is_complete,
        holdings=holding_snapshots,
    )


def _parse_statement_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    for pattern in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None
