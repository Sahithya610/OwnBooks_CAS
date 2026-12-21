from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Holding, Report


class HoldingRepository:
    """Persist and retrieve holdings scoped to report snapshots."""

    def __init__(self, session: Session):
        self.session = session

    def create(self, report_id: UUID, **values) -> Holding:
        holding = Holding(report_id=report_id, **values)
        self.session.add(holding)
        self.session.flush()
        return holding

    def create_many(self, report_id: UUID, holdings: list[dict]) -> list[Holding]:
        records = [Holding(report_id=report_id, **values) for values in holdings]
        self.session.add_all(records)
        self.session.flush()
        return records

    def get_by_report(self, report_id: UUID) -> list[Holding]:
        statement = (
            select(Holding)
            .where(Holding.report_id == report_id)
            .order_by(Holding.id)
        )
        return list(self.session.scalars(statement))

    def get_by_investor_ref(self, investor_ref: str) -> list[Holding]:
        statement = (
            select(Holding)
            .join(Report, Holding.report_id == Report.id)
            .where(Report.investor_ref == investor_ref)
            .order_by(Report.received_at.desc(), Holding.id)
        )
        return list(self.session.scalars(statement))
