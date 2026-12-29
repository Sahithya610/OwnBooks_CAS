"""Shared types for site-specific extraction from already supplied content."""

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

if TYPE_CHECKING:
    from app.scraping.fetcher import HTTPFetcher


NonBlankText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
FundName = NonBlankText


class ExtractionResult(BaseModel):
    """Legacy unit observation. Units and prices are distinct quantities."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fund_name: FundName
    observation_date: date
    closing_units: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)

    @field_validator("observation_date", mode="before")
    @classmethod
    def validate_source_date(cls, value: object) -> date:
        """Accept calendar dates without interpreting numbers as timestamps."""
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, str):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        raise ValueError("Expected a date or YYYY-MM-DD")

    @field_validator("closing_units", mode="before")
    @classmethod
    def require_exact_input(cls, value: object) -> Decimal | str | int:
        """Reject floats before Pydantic can convert an approximate value."""
        if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
            raise ValueError("Expected Decimal, decimal text or an integer")
        return value


class WebsiteTarget(Protocol):
    """Only the registered URL is required for adapter selection."""

    @property
    def website_url(self) -> str: ...


class WebsiteAdapter(Protocol):
    """Site-specific extraction contract independent of transport and storage."""

    def extract(self, *, website_url: str, content: str) -> list[ExtractionResult]:
        """Return one result per source observation, preserving repeated rows."""
        ...


class NAVResult(BaseModel):
    """One dated price with provider identity and actual retrieval time."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    fund_name: FundName
    observation_date: date = Field(strict=True)
    closing_nav: Decimal = Field(strict=True, ge=0, allow_inf_nan=False)
    scraped_at: AwareDatetime = Field(strict=True)
    source_name: NonBlankText
    source_identifier: NonBlankText
    source_updated_at: Annotated[AwareDatetime, Field(strict=True)] | None = None


class NAVBatch(BaseModel):
    """A complete collection; a provider must raise if any page failed."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    observations: tuple[NAVResult, ...]
    response_code: int = Field(strict=True, ge=200, lt=300)


@runtime_checkable
class NAVProvider(Protocol):
    """Providers own source-specific requests, parsing and identifier mapping."""

    async def collect(self, *, website_url: str, fetcher: "HTTPFetcher") -> NAVBatch:
        """Use fetch() for HTML or fetch_json() for JSON. Preserve repeated rows."""
        ...
