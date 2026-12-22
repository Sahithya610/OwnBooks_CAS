from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db.models import Job, Report, Result


class ReportRepository:
    """Create and query immutable CAS report snapshots."""

    def __init__(self, session: Session):
        self.session = session

    def create_snapshot(self, **values) -> Report:
        report = Report(**values)
        self.session.add(report)
        self.session.flush()
        return report

    def get_by_id(self, report_id: UUID) -> Report | None:
        return self.session.get(Report, report_id)

    def find_by_file_hash(self, file_hash: str) -> list[Report]:
        statement = (
            select(Report)
            .where(Report.file_hash == file_hash)
            .order_by(Report.received_at.desc(), Report.id.desc())
        )
        return list(self.session.scalars(statement))

    def find_by_investor_ref(self, investor_ref: str) -> list[Report]:
        statement = (
            select(Report)
            .where(Report.investor_ref == investor_ref)
            .order_by(Report.received_at.desc(), Report.id.desc())
        )
        return list(self.session.scalars(statement))

    def get_completed_snapshot(
        self, report_id: UUID, investor_ref: str
    ) -> tuple[Report, Result] | None:
        """Return this investor's report only when a completed job has a result."""
        statement = (
            select(Report, Result)
            .join(Job, Job.report_id == Report.id)
            .join(Result, Result.job_id == Job.id)
            .where(
                Report.id == report_id,
                Report.investor_ref == investor_ref,
                Job.status == "COMPLETED",
            )
            .order_by(Job.finished_at.desc(), Job.id.desc())
            .limit(1)
        )
        row = self.session.execute(statement).first()
        return (row[0], row[1]) if row is not None else None

    def get_latest_completed_snapshot_before(
        self, investor_ref: str, report: Report
    ) -> tuple[Report, Result] | None:
        """Return the immediately preceding eligible upload for this investor.

        Upload order uses ``received_at`` and report ID as a deterministic
        tie-breaker. Statement-date ordering remains a separate policy choice.
        """
        precedes_report = or_(
            Report.received_at < report.received_at,
            and_(Report.received_at == report.received_at, Report.id < report.id),
        )
        statement = (
            select(Report, Result)
            .join(Job, Job.report_id == Report.id)
            .join(Result, Result.job_id == Job.id)
            .where(
                Report.investor_ref == investor_ref,
                Report.id != report.id,
                precedes_report,
                Job.status == "COMPLETED",
            )
            .order_by(Report.received_at.desc(), Report.id.desc())
            .limit(1)
        )
        row = self.session.execute(statement).first()
        return (row[0], row[1]) if row is not None else None
