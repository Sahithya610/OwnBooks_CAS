from datetime import date
from decimal import Decimal

import pytest

from app.comparison.comparator import (
    ComparisonPolicy,
    ComparisonStatus,
    ReferenceFreshness,
    compare_fund_nav,
)


def compare(cas_nav="100", reference_nav="100", cas_date=date(2026, 6, 1), reference_date=date(2026, 6, 1), **kwargs):
    return compare_fund_nav(
        cas_nav, reference_nav, cas_date, reference_date, **kwargs
    )


def test_exact_nav_equality_matches_with_decimal_result():
    result = compare("123.450001", "123.450001")

    assert result.status is ComparisonStatus.MATCHED
    assert result.absolute_difference == Decimal("0")
    assert result.percentage_difference == Decimal("0")
    assert result.freshness is ReferenceFreshness.CURRENT


def test_absolute_tolerance_boundary_is_inclusive():
    result = compare("10.01", "10.00")

    assert result.status is ComparisonStatus.MATCHED
    assert result.tolerance == Decimal("0.01")
    assert result.absolute_difference == Decimal("0.01")


def test_relative_tolerance_boundary_is_inclusive():
    result = compare("200.100", "200")

    assert result.status is ComparisonStatus.MATCHED
    assert result.tolerance == Decimal("0.1000")
    assert result.absolute_difference == Decimal("0.100")
    assert result.percentage_difference == Decimal("0.0500")


def test_difference_outside_both_tolerances_is_reported_for_review():
    result = compare("200.1001", "200")

    assert result.status is ComparisonStatus.DIFFERENCE_FOUND
    assert result.absolute_difference == Decimal("0.1001")
    assert "fraud" not in (result.reason or "").lower()


@pytest.mark.parametrize(
    "cas_nav,reference_nav",
    [("10", "0"), ("10", "-1"), ("0", "10"), ("NaN", "10"), (True, "10")],
)
def test_zero_or_invalid_nav_values_return_invalid_data(cas_nav, reference_nav):
    result = compare(cas_nav, reference_nav)

    assert result.status is ComparisonStatus.INVALID_DATA
    assert result.absolute_difference is None


def test_missing_cas_nav_is_invalid_data():
    result = compare(None, "10")
    assert result.status is ComparisonStatus.INVALID_DATA
    assert result.reason == "CAS NAV is missing"


@pytest.mark.parametrize(
    "reference_nav,reference_date",
    [(None, date(2026, 6, 1)), ("10", None)],
)
def test_missing_reference_is_not_found(reference_nav, reference_date):
    result = compare("10", reference_nav, reference_date=reference_date)
    assert result.status is ComparisonStatus.REFERENCE_NOT_FOUND


def test_future_reference_date_is_rejected():
    result = compare(
        "10", "10", cas_date=date(2026, 6, 1), reference_date=date(2026, 6, 2)
    )
    assert result.status is ComparisonStatus.DATE_MISMATCH
    assert result.absolute_difference is None


def test_same_date_has_zero_business_day_age():
    result = compare("10", "10", cas_date=date(2026, 6, 1), reference_date=date(2026, 6, 1))
    assert result.status is ComparisonStatus.MATCHED
    assert result.reference_age_business_days == 0
    assert result.freshness is ReferenceFreshness.CURRENT


@pytest.mark.parametrize(
    "cas_date,expected_age,expected_freshness,expected_status",
    [
        (date(2026, 6, 4), 3, ReferenceFreshness.ACCEPTABLE, ComparisonStatus.MATCHED),
        (date(2026, 6, 5), 4, ReferenceFreshness.STALE_WARNING, ComparisonStatus.MATCHED),
        (date(2026, 6, 8), 5, ReferenceFreshness.STALE_WARNING, ComparisonStatus.MATCHED),
        (date(2026, 6, 9), 6, ReferenceFreshness.STALE, ComparisonStatus.STALE_REFERENCE),
    ],
)
def test_business_day_freshness_boundaries(
    cas_date, expected_age, expected_freshness, expected_status
):
    result = compare("10", "10", cas_date=cas_date, reference_date=date(2026, 6, 1))

    assert result.reference_age_business_days == expected_age
    assert result.freshness is expected_freshness
    assert result.status is expected_status
    if expected_status is ComparisonStatus.STALE_REFERENCE:
        assert result.absolute_difference is None


def test_weekends_are_excluded_from_business_day_age():
    # Friday through Monday is one business day, not three calendar days.
    result = compare(
        "10", "10", cas_date=date(2026, 6, 8), reference_date=date(2026, 6, 5)
    )
    assert result.reference_age_business_days == 1
    assert result.freshness is ReferenceFreshness.ACCEPTABLE


def test_policy_holidays_are_excluded_and_policy_is_configurable():
    policy = ComparisonPolicy(
        absolute_tolerance=Decimal("0.02"),
        relative_tolerance=Decimal("0"),
        max_reference_age_business_days=1,
        stale_warning_after_business_days=1,
        holidays=frozenset({date(2026, 6, 8)}),
    )
    result = compare(
        "10.02", "10", cas_date=date(2026, 6, 9),
        reference_date=date(2026, 6, 5), policy=policy,
    )
    assert result.reference_age_business_days == 1
    assert result.status is ComparisonStatus.MATCHED
    assert result.tolerance == Decimal("0.02")


def test_decimal_precision_is_preserved_without_float_conversion():
    result = compare("10.000000000000000001", "10")

    assert result.absolute_difference == Decimal("0.000000000000000001")
    assert isinstance(result.absolute_difference, Decimal)
    assert result.status is ComparisonStatus.MATCHED


def test_explicit_source_conflict_is_returned_without_comparing_candidate_values():
    result = compare("10", "10", source_conflict=True)

    assert result.status is ComparisonStatus.SOURCE_CONFLICT
    assert result.absolute_difference is None
    assert "explicit selection" in result.reason


def test_invalid_date_types_return_invalid_data():
    result = compare("10", "10", cas_date="2026-06-01")
    assert result.status is ComparisonStatus.INVALID_DATA
