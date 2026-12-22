"""Short-lived-session access to database-backed arbitrage NAV data.

Database modules are imported lazily inside the methods so importing this
provider (and ``app.main``) never requires database configuration. CSV-only
deployments can therefore start without ``DATABASE_URL``; database mode is
only initialized when database functionality is actually requested.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.arbitrage.reference_errors import ReferenceNAVConflictError


SessionFactory = Callable[[], Session]


class DatabaseArbitrageReferenceProvider:
    """Provide matcher rows and CAS-date NAV observations from one source.

    The provider owns no persistent session. Each call opens and closes a
    session from the injected factory, returning plain mappings so callers can
    keep processing after the session has closed.
    """

    def __init__(self, session_factory: SessionFactory, *, source: str) -> None:
        if not callable(session_factory):
            raise TypeError("session_factory must be callable")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("A nonempty reference data source is required")
        self._session_factory = session_factory
        self.source = source.strip()

    def get_reference_data(self) -> list[dict[str, Any]]:
        """Return current matcher-compatible rows for the configured source."""
        # Imported on first database use so a missing DATABASE_URL surfaces
        # here (and is mapped by callers) instead of at module import time.
        from app.arbitrage.loader import get_database_reference_data

        with self._session_factory() as session:
            return get_database_reference_data(session, source=self.source)

    def __call__(self) -> list[dict[str, Any]]:
        """Allow use as an injectable reference-data provider."""
        return self.get_reference_data()

    def get_nav_on_or_before(
        self,
        isin: str,
        statement_date: date,
        source: str | None = None,
    ) -> dict[str, Any] | None:
        """Return a detached latest eligible observation for one CAS scheme.

        ``source`` is accepted for compatibility with the CAS processor lookup
        callback. A caller cannot override the provider's configured source.
        The repository remains responsible for as-of selection and conflict
        handling.
        """
        selected_source = self._validated_lookup_source(source)
        with self._session_factory() as session:
            from app.db.repositories.arbitrage_fund import ArbitrageFundRepository

            fund = ArbitrageFundRepository(session).get_latest_nav_on_or_before(
                isin,
                statement_date,
                source=selected_source,
            )
            if fund is None:
                return None
            return {
                "amc": fund.amc,
                "scheme_name": fund.scheme_name,
                "isin": fund.isin.strip().upper() if fund.isin else None,
                "scheme_code": fund.scheme_code,
                "nav": Decimal(fund.nav) if fund.nav is not None else None,
                "nav_date": fund.nav_date.isoformat() if fund.nav_date else None,
                "source": fund.source,
            }

    def _validated_lookup_source(self, source: str | None) -> str:
        if source is None:
            return self.source
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a nonempty string when provided")
        if source.strip() != self.source:
            raise ValueError(
                "Lookup source must match the provider's configured source"
            )
        return self.source
