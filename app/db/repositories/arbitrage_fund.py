from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import ArbitrageFund


class ArbitrageFundRepository:
    """Store NAV observations and retrieve reference rows."""

    def __init__(self, session: Session):
        self.session = session

    def create(self, **values) -> ArbitrageFund:
        fund = ArbitrageFund(**values)
        self.session.add(fund)
        self.session.flush()
        return fund

    def create_many(self, funds: list[dict]) -> list[ArbitrageFund]:
        records = [ArbitrageFund(**values) for values in funds]
        self.session.add_all(records)
        self.session.flush()
        return records

    def get_nav_history(self, isin: str) -> list[ArbitrageFund]:
        normalized_isin = isin.strip().upper()
        statement = (
            select(ArbitrageFund)
            .where(func.upper(func.trim(ArbitrageFund.isin)) == normalized_isin)
            .order_by(ArbitrageFund.nav_date, ArbitrageFund.loaded_at, ArbitrageFund.id)
        )
        return list(self.session.scalars(statement))

    def get_latest_reference_data(self, *, source: str | None = None) -> list[dict]:
        """Return latest positive, dated NAV rows, optionally for one source."""
        statement = (
            select(ArbitrageFund)
            .where(
                ArbitrageFund.isin.is_not(None),
                ArbitrageFund.nav.is_not(None),
                ArbitrageFund.nav > 0,
                ArbitrageFund.nav_date.is_not(None),
            )
            .order_by(
                func.upper(func.trim(ArbitrageFund.isin)),
                ArbitrageFund.nav_date.desc(),
                ArbitrageFund.loaded_at.desc(),
                ArbitrageFund.id,
            )
        )
        if source is not None:
            statement = statement.where(ArbitrageFund.source == source)
        latest_by_isin: dict[str, dict] = {}
        for fund in self.session.scalars(statement):
            normalized_isin = fund.isin.strip().upper()
            if normalized_isin in latest_by_isin:
                continue
            latest_by_isin[normalized_isin] = {
                "amc": fund.amc,
                "scheme_name": fund.scheme_name,
                "isin": normalized_isin,
                "scheme_code": fund.scheme_code,
                "nav": float(fund.nav),
                "nav_date": fund.nav_date.isoformat(),
                "source": fund.source,
            }
        return list(latest_by_isin.values())
