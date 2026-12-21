from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import ArbitrageFund
from app.arbitrage.reference_errors import ReferenceNAVConflictError


class ArbitrageReferenceConflictError(ReferenceNAVConflictError, ValueError):
    """Raised when the latest eligible date has competing source records."""

    def __init__(self, isin: str, nav_date: date, records: list[ArbitrageFund]):
        self.isin = isin
        self.nav_date = nav_date
        self.records = tuple(records)
        sources = ", ".join(sorted({record.source for record in records}))
        super().__init__(
            f"Conflicting reference sources for ISIN {isin} on "
            f"{nav_date.isoformat()}: {sources}"
        )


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

    def get_latest_nav_on_or_before(
        self,
        isin: str,
        statement_date: date,
        source: str | None = None,
    ) -> ArbitrageFund | None:
        """Return the newest eligible NAV, or ``None`` when none exists.

        If ``source`` is omitted and multiple source rows exist on the latest
        eligible date, raise :class:`ArbitrageReferenceConflictError`; callers
        can pass a configured source to resolve source selection explicitly.
        Same-source duplicate rows are resolved by newest ``loaded_at``, then
        UUID for deterministic behavior.
        """
        if not isinstance(isin, str) or not isin.strip():
            return None
        if not isinstance(statement_date, date):
            raise TypeError("statement_date must be a date")
        normalized_isin = isin.strip().upper()
        statement = (
            select(ArbitrageFund)
            .where(
                func.upper(func.trim(ArbitrageFund.isin)) == normalized_isin,
                ArbitrageFund.nav_date <= statement_date,
                ArbitrageFund.nav.is_not(None),
                ArbitrageFund.nav > 0,
            )
            .order_by(
                ArbitrageFund.nav_date.desc(),
                ArbitrageFund.loaded_at.desc(),
                ArbitrageFund.id,
            )
        )
        if source is not None:
            if not isinstance(source, str) or not source.strip():
                raise ValueError("source must be a nonempty string when provided")
            statement = statement.where(ArbitrageFund.source == source.strip())
        records = list(self.session.scalars(statement))
        if not records:
            return None
        latest_date = records[0].nav_date
        latest_records = [record for record in records if record.nav_date == latest_date]
        if source is None and len({record.source for record in latest_records}) > 1:
            raise ArbitrageReferenceConflictError(
                normalized_isin, latest_date, latest_records
            )
        return records[0]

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
        latest_records_by_isin: dict[str, list[ArbitrageFund]] = {}
        for fund in self.session.scalars(statement):
            normalized_isin = fund.isin.strip().upper()
            existing = latest_records_by_isin.get(normalized_isin)
            if existing is None:
                latest_records_by_isin[normalized_isin] = [fund]
                continue
            if fund.nav_date == existing[0].nav_date:
                existing.append(fund)

        for normalized_isin, records in latest_records_by_isin.items():
            latest_date = records[0].nav_date
            if source is None and len({record.source for record in records}) > 1:
                raise ArbitrageReferenceConflictError(
                    normalized_isin, latest_date, records
                )
            fund = records[0]
            latest_by_isin[normalized_isin] = {
                "amc": fund.amc,
                "scheme_name": fund.scheme_name,
                "isin": normalized_isin,
                "scheme_code": fund.scheme_code,
                "nav": Decimal(fund.nav),
                "nav_date": fund.nav_date.isoformat(),
                "source": fund.source,
            }
        return list(latest_by_isin.values())
