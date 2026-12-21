from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Report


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
