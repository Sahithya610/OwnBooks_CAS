from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Transaction


class TransactionRepository:
    """Persist transactions under their snapshot holding."""

    def __init__(self, session: Session):
        self.session = session

    def create(self, holding_id: UUID, **values) -> Transaction:
        transaction = Transaction(holding_id=holding_id, **values)
        self.session.add(transaction)
        self.session.flush()
        return transaction

    def create_many(self, holding_id: UUID, transactions: list[dict]) -> list[Transaction]:
        records = [Transaction(holding_id=holding_id, **values) for values in transactions]
        self.session.add_all(records)
        self.session.flush()
        return records

    def get_by_holding(
        self,
        holding_id: UUID,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Transaction]:
        statement = select(Transaction).where(Transaction.holding_id == holding_id)
        if start_date is not None:
            statement = statement.where(Transaction.txn_date >= start_date)
        if end_date is not None:
            statement = statement.where(Transaction.txn_date <= end_date)
        statement = statement.order_by(Transaction.txn_date, Transaction.id)
        return list(self.session.scalars(statement))
