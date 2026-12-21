"""Versioned, privacy-conscious CAS processing response models."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TransactionSchema(BaseModel):
    """One parsed CAS transaction; financial amounts are JSON numbers."""

    model_config = ConfigDict(extra="forbid")

    date: str | None = None
    type: str
    amount: float | str | None = None
    units: float | str | None = None
    nav: float | str | None = None


class CASDetailsSchema(BaseModel):
    """Raw, non-investor CAS details for one scheme holding."""

    model_config = ConfigDict(extra="forbid")

    opening_units: float | str | None = None
    closing_units: float | str | None = None
    closing_nav: float | str | None = None
    valuation: float | str | None = None
    as_of: str | None = None
    transactions: list[TransactionSchema] = Field(default_factory=list)


class ArbitrageSchema(BaseModel):
    """Matched reference fund information, when a candidate was selected."""

    model_config = ConfigDict(extra="forbid")

    matched_fund: str | None = None
    isin: str | None = None
    nav: float | None = None
    nav_date: str | None = None
    source: str | None = None


class MatchSchema(BaseModel):
    """Fund identification outcome, including explicit uncertainty."""

    model_config = ConfigDict(extra="forbid")

    method: Literal["ISIN", "SCHEME_CODE", "CODE", "FUZZY_NAME", "NONE"]
    confidence: float | None = None
    assumption: bool | None = None
    status: Literal["MATCHED", "UNMATCHED", "AMBIGUOUS", "INVALID"] | None = None
    reason: str | None = None


class ComparisonFieldSchema(BaseModel):
    """A comparison observation without asserting an unapproved tolerance."""

    model_config = ConfigDict(extra="forbid")

    field: str
    cas: float | None = None
    arbitrage: float | None = None
    difference: float | None = None
    equal: bool | None = None


class ComparisonSchema(BaseModel):
    """Observed comparison values; equality remains unknown without criteria."""

    model_config = ConfigDict(extra="forbid")

    fields: list[ComparisonFieldSchema] = Field(default_factory=list)
    status: Literal[
        "MATCHED", "DIFFERENCE_FOUND", "STALE_REFERENCE", "REFERENCE_NOT_FOUND",
        "DATE_MISMATCH", "SOURCE_CONFLICT", "INVALID_DATA",
    ] | None = None
    freshness: Literal["CURRENT", "ACCEPTABLE", "STALE_WARNING", "STALE"] | None = None
    cas_date: str | None = None
    reference_date: str | None = None
    reference_age_business_days: int | None = None
    absolute_difference: float | None = None
    percentage_difference: float | None = None
    tolerance: float | None = None
    reason: str | None = None


class ChangeSchema(BaseModel):
    """A historical change, reserved for a future comparison phase."""

    model_config = ConfigDict(extra="forbid")

    type: str
    detail: str


class OpportunityAnalysisSchema(BaseModel):
    """Opportunity-analysis state; no recommendation is inferred by matching."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    reason: str | None = None


class ErrorSchema(BaseModel):
    """A processing or validation error safe to return to API clients."""

    model_config = ConfigDict(extra="forbid")

    stage: str
    message: str
    code: str | None = None


class SchemeTransactionAnalysisSchema(BaseModel):
    """Transaction totals and reconciliation for one holding."""

    model_config = ConfigDict(extra="forbid")

    isin: str | None = None
    folio: str | None = None
    scheme_name: str | None = None
    total_purchase_amount: float | None = None
    total_sip_amount: float | None = None
    total_redemption_amount: float | None = None
    total_switch_in_amount: float | None = None
    total_switch_out_amount: float | None = None
    net_invested_amount: float | None = None
    net_units: float | None = None
    current_value: float | None = None
    closing_units: float | None = None
    units_difference: float | None = None
    units_match: bool | None = None


class TransactionAnalysisSchema(BaseModel):
    """Portfolio transaction totals without copying the investor's name."""

    model_config = ConfigDict(extra="forbid")

    scheme_summaries: list[SchemeTransactionAnalysisSchema] = Field(default_factory=list)
    total_invested_amount: float | None = None
    total_current_value: float | None = None


class SwitchCandidateSchema(BaseModel):
    """One unmatched holding surfaced by the existing switch-candidate logic."""

    model_config = ConfigDict(extra="forbid")

    scheme_name: str | None = None
    isin: str | None = None
    amc: str | None = None
    valuation: float | None = None
    closing_units: float | None = None


class SwitchAnalysisSchema(BaseModel):
    """Unmatched holdings and their current candidate value total."""

    model_config = ConfigDict(extra="forbid")

    candidates: list[SwitchCandidateSchema] = Field(default_factory=list)
    total_potential_value: float | None = None


class SchemeSchema(BaseModel):
    """Standardized result for one CAS holding."""

    model_config = ConfigDict(extra="forbid")

    amc_name: str | None = None
    scheme_name: str | None = None
    scheme_code: str | None = None
    isin: str | None = None
    cas: CASDetailsSchema
    arbitrage: ArbitrageSchema = Field(default_factory=ArbitrageSchema)
    match: MatchSchema
    comparison: ComparisonSchema = Field(default_factory=ComparisonSchema)
    changes: list[ChangeSchema] = Field(default_factory=list)
    opportunity_analysis: OpportunityAnalysisSchema = Field(
        default_factory=OpportunityAnalysisSchema
    )
    transaction_analysis: SchemeTransactionAnalysisSchema | None = None
    status: Literal["MATCHED", "PARTIAL", "UNMATCHED", "INVALID", "ERROR"]
    errors: list[ErrorSchema] = Field(default_factory=list)
    warnings: list[ErrorSchema] = Field(default_factory=list)


class CASResponseSchema(BaseModel):
    """Standardized response for a completed CAS processing attempt.

    IDs and investor references are nullable because the current processor
    does not provide them. Callers may supply opaque values when available.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "2.0"
    processing_id: str | None = None
    report_id: str | None = None
    processing_date: str | None = None
    investor_ref: str | None = None
    filename: str
    status: Literal["COMPLETED", "PARTIAL", "FAILED"]
    validation_status: Literal["VALID", "INVALID"]
    is_valid: bool
    schemes: list[SchemeSchema] = Field(default_factory=list)
    transaction_analysis: TransactionAnalysisSchema | None = None
    switch_analysis: SwitchAnalysisSchema | None = None
    errors: list[ErrorSchema] = Field(default_factory=list)
    warnings: list[ErrorSchema] = Field(default_factory=list)
