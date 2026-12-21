"""Deterministic, Decimal-based comparison of CAS and reference NAV values.

This module compares values after fund and reference-source selection. It does
not identify a fund, choose a provider, or make claims about fraud or whether
an investment is correct.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Iterable


class ComparisonStatus(str, Enum):
    """Machine-readable result of one NAV comparison."""

    MATCHED = "MATCHED"
    DIFFERENCE_FOUND = "DIFFERENCE_FOUND"
    STALE_REFERENCE = "STALE_REFERENCE"
    REFERENCE_NOT_FOUND = "REFERENCE_NOT_FOUND"
    DATE_MISMATCH = "DATE_MISMATCH"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
    INVALID_DATA = "INVALID_DATA"


class ReferenceFreshness(str, Enum):
    """Age category for an eligible reference NAV."""

    CURRENT = "CURRENT"
    ACCEPTABLE = "ACCEPTABLE"
    STALE_WARNING = "STALE_WARNING"
    STALE = "STALE"


@dataclass(frozen=True)
class ComparisonPolicy:
    """Configurable provisional policy for NAV tolerance and freshness.

    Relative tolerance is a fraction (``Decimal("0.0005")`` means 0.05%).
    Business-day age excludes weekends and dates listed in ``holidays``.
    The default holiday set is empty; no market calendar is bundled.
    """

    absolute_tolerance: Decimal = Decimal("0.01")
    relative_tolerance: Decimal = Decimal("0.0005")
    max_reference_age_business_days: int = 5
    stale_warning_after_business_days: int = 3
    holidays: frozenset[date] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        for name in ("absolute_tolerance", "relative_tolerance"):
            value = getattr(self, name)
            try:
                parsed = _to_decimal(value, name)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            if parsed < 0:
                raise ValueError(f"{name} must be nonnegative")
            object.__setattr__(self, name, parsed)
        if (isinstance(self.max_reference_age_business_days, bool)
                or not isinstance(self.max_reference_age_business_days, int)
                or self.max_reference_age_business_days < 0):
            raise ValueError("max_reference_age_business_days must be a nonnegative integer")
        if (isinstance(self.stale_warning_after_business_days, bool)
                or not isinstance(self.stale_warning_after_business_days, int)
                or self.stale_warning_after_business_days < 0):
            raise ValueError("stale_warning_after_business_days must be a nonnegative integer")
        if self.stale_warning_after_business_days > self.max_reference_age_business_days:
            raise ValueError(
                "stale_warning_after_business_days cannot exceed maximum reference age"
            )
        if any(not isinstance(day, date) or isinstance(day, datetime) for day in self.holidays):
            raise ValueError("holidays must contain date values")


@dataclass(frozen=True)
class NAVComparisonResult:
    """Comparison outcome; financial fields remain Decimal values."""

    status: ComparisonStatus
    cas_nav: Decimal | None
    reference_nav: Decimal | None
    cas_date: date | None
    reference_date: date | None
    reference_age_business_days: int | None = None
    freshness: ReferenceFreshness | None = None
    absolute_difference: Decimal | None = None
    percentage_difference: Decimal | None = None
    tolerance: Decimal | None = None
    reason: str | None = None


def _to_decimal(value: object, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a finite positive number")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite positive number") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field_name} must be a finite positive number")
    return parsed


def _valid_date(value: object) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _business_day_age(
    reference_date: date,
    cas_date: date,
    holidays: Iterable[date],
) -> int:
    """Count weekdays after reference_date through cas_date, excluding holidays."""
    holiday_set = set(holidays)
    age = 0
    day = reference_date + timedelta(days=1)
    while day <= cas_date:
        if day.weekday() < 5 and day not in holiday_set:
            age += 1
        day += timedelta(days=1)
    return age


def compare_fund_nav(
    cas_nav: object | None,
    reference_nav: object | None,
    cas_date: date,
    reference_date: date | None,
    policy: ComparisonPolicy | None = None,
    *,
    source_conflict: bool = False,
) -> NAVComparisonResult:
    """Compare a CAS NAV with an explicitly selected reference observation.

    ``source_conflict=True`` returns ``SOURCE_CONFLICT`` without selecting a
    candidate. Missing CAS NAV is ``INVALID_DATA``; missing reference NAV/date
    is ``REFERENCE_NOT_FOUND``. A future reference date is ``DATE_MISMATCH``.
    References older than the policy's maximum age return ``STALE_REFERENCE``
    without a match/mismatch decision. Differences are review observations and
    carry no inference about fraud or investment correctness.

    ``policy`` defaults to provisional settings of ₹0.01 absolute tolerance,
    0.05% relative tolerance, a three-business-day stale-warning boundary, and
    a five-business-day maximum age. Business days exclude weekends and the
    optional policy holiday dates; no market holiday calendar is assumed.
    """
    active_policy = policy or ComparisonPolicy()
    if source_conflict:
        return NAVComparisonResult(
            ComparisonStatus.SOURCE_CONFLICT, None, None,
            cas_date if _valid_date(cas_date) else None,
            reference_date if _valid_date(reference_date) else None,
            reason="Multiple reference sources require explicit selection",
        )
    if cas_nav is None:
        return NAVComparisonResult(
            ComparisonStatus.INVALID_DATA, None, None,
            cas_date if _valid_date(cas_date) else None,
            reference_date if _valid_date(reference_date) else None,
            reason="CAS NAV is missing",
        )
    if reference_nav is None or reference_date is None:
        return NAVComparisonResult(
            ComparisonStatus.REFERENCE_NOT_FOUND, None, None,
            cas_date if _valid_date(cas_date) else None,
            reference_date if _valid_date(reference_date) else None,
            reason="Reference NAV or reference date is missing",
        )
    if not _valid_date(cas_date) or not _valid_date(reference_date):
        return NAVComparisonResult(
            ComparisonStatus.INVALID_DATA, None, None, None,
            reference_date if _valid_date(reference_date) else None,
            reason="CAS and reference dates must be calendar dates",
        )
    try:
        cas_value = _to_decimal(cas_nav, "CAS NAV")
        reference_value = _to_decimal(reference_nav, "reference NAV")
    except ValueError as exc:
        return NAVComparisonResult(
            ComparisonStatus.INVALID_DATA, None, None, cas_date, reference_date,
            reason=str(exc),
        )
    if cas_value <= 0 or reference_value <= 0:
        return NAVComparisonResult(
            ComparisonStatus.INVALID_DATA, cas_value, reference_value,
            cas_date, reference_date,
            reason="CAS NAV and reference NAV must be positive",
        )
    if reference_date > cas_date:
        return NAVComparisonResult(
            ComparisonStatus.DATE_MISMATCH, cas_value, reference_value,
            cas_date, reference_date,
            reason="Reference NAV date is after the CAS statement date",
        )

    age = _business_day_age(reference_date, cas_date, active_policy.holidays)
    if age == 0:
        freshness = ReferenceFreshness.CURRENT
    elif age <= active_policy.stale_warning_after_business_days:
        freshness = ReferenceFreshness.ACCEPTABLE
    elif age <= active_policy.max_reference_age_business_days:
        freshness = ReferenceFreshness.STALE_WARNING
    else:
        freshness = ReferenceFreshness.STALE
    if age > active_policy.max_reference_age_business_days:
        return NAVComparisonResult(
            ComparisonStatus.STALE_REFERENCE, cas_value, reference_value,
            cas_date, reference_date, age, freshness,
            reason="Reference NAV exceeds the maximum acceptable business-day age",
        )

    absolute_difference = abs(cas_value - reference_value)
    percentage_difference = (absolute_difference / reference_value) * Decimal("100")
    tolerance = max(
        active_policy.absolute_tolerance,
        reference_value * active_policy.relative_tolerance,
    )
    status = (
        ComparisonStatus.MATCHED
        if absolute_difference <= tolerance
        else ComparisonStatus.DIFFERENCE_FOUND
    )
    return NAVComparisonResult(
        status, cas_value, reference_value, cas_date, reference_date,
        age, freshness, absolute_difference, percentage_difference, tolerance,
    )
