from datetime import date
from decimal import Decimal

import pytest

from app.changes import (
    HoldingSnapshot,
    ReportSnapshot,
    detect_historical_changes,
)


def holding(
    holding_id,
    *,
    folio="folio-hash-1",
    isin="INF000000001",
    units=Decimal("10"),
    nav=None,
    valuation=None,
    scheme_code=None,
    scheme_name="Example Fund",
):
    return HoldingSnapshot(
        holding_id=holding_id,
        folio_hash=folio,
        isin=isin,
        scheme_code=scheme_code,
        scheme_name=scheme_name,
        closing_units=units,
        closing_nav=nav,
        valuation=valuation,
    )


def report(report_id, holdings=(), *, investor="INV-1", complete=True):
    return ReportSnapshot(
        report_id=report_id,
        investor_ref=investor,
        statement_date=date(2026, 6, 30),
        status="COMPLETED" if complete else "PARTIAL",
        is_complete=complete,
        holdings=tuple(holdings),
    )


def changes_by_type(result):
    return {change.change_type: change for change in result.changes}


def test_first_report_is_explicit_without_fabricating_new_holdings():
    result = detect_historical_changes(report("current", [holding("h1")]), None)

    assert result.status == "FIRST_REPORT"
    assert result.previous_report_id is None
    assert result.changes == ()


def test_new_and_removed_holdings_are_reported_for_complete_snapshots():
    previous = report("previous", [holding("old", isin="INF000000001")])
    current = report("current", [holding("new", isin="INF000000002")])

    result = detect_historical_changes(current, previous)

    kinds = {change.change_type for change in result.changes}
    assert kinds == {"NEW_HOLDING", "REMOVED_HOLDING"}
    removed = next(c for c in result.changes if c.change_type == "REMOVED_HOLDING")
    assert removed.prior_units == Decimal("10")
    assert removed.current_units is None
    added = next(c for c in result.changes if c.change_type == "NEW_HOLDING")
    assert added.prior_units is None
    assert added.current_units == Decimal("10")


@pytest.mark.parametrize(
    ("current_units", "expected"),
    [
        (Decimal("12.25"), "UNITS_INCREASED"),
        (Decimal("8.75"), "UNITS_DECREASED"),
        (Decimal("10.00"), "UNITS_UNCHANGED"),
    ],
)
def test_decimal_unit_comparison(current_units, expected):
    previous = report("previous", [holding("old", units=Decimal("10.00"))])
    current = report("current", [holding("new", units=current_units)])

    result = detect_historical_changes(current, previous)
    change = next(change for change in result.changes if change.change_type.startswith("UNITS_"))

    assert change.change_type == expected
    assert change.prior_units == Decimal("10.00")
    assert change.current_units == current_units
    assert change.units_delta == current_units - Decimal("10.00")


def test_missing_units_remain_none_and_are_not_treated_as_zero():
    previous = report("previous", [holding("old", units=None)])
    current = report("current", [holding("new", units=Decimal("0"))])

    change = next(
        change
        for change in detect_historical_changes(current, previous).changes
        if change.change_type == "UNITS_UNAVAILABLE"
    )

    assert change.change_type == "UNITS_UNAVAILABLE"
    assert change.prior_units is None
    assert change.current_units == Decimal("0")
    assert change.units_delta is None


@pytest.mark.parametrize(
    ("field", "prior_value", "current_value", "expected"),
    [
        ("nav", Decimal("10.25"), Decimal("11.00"), "NAV_INCREASED"),
        ("nav", Decimal("10.25"), Decimal("9.50"), "NAV_DECREASED"),
        ("nav", Decimal("10.25"), Decimal("10.250"), "NAV_UNCHANGED"),
        (
            "valuation", Decimal("100.00"), Decimal("120.00"),
            "VALUATION_INCREASED",
        ),
        (
            "valuation", Decimal("100.00"), Decimal("80.00"),
            "VALUATION_DECREASED",
        ),
        (
            "valuation", Decimal("100.00"), Decimal("100.000"),
            "VALUATION_UNCHANGED",
        ),
    ],
)
def test_nav_and_valuation_are_compared_with_exact_decimal_values(
    field, prior_value, current_value, expected
):
    previous = report("previous", [holding("old", **{field: prior_value})])
    current = report("current", [holding("new", **{field: current_value})])

    changes = detect_historical_changes(current, previous).changes
    change = next(item for item in changes if item.change_type == expected)

    assert getattr(change, f"prior_{field}") == prior_value
    assert getattr(change, f"current_{field}") == current_value
    assert getattr(change, f"{field}_delta") == current_value - prior_value
    assert str(prior_value) in change.detail
    if expected.endswith("UNCHANGED"):
        assert prior_value == current_value
    else:
        assert str(current_value) in change.detail


@pytest.mark.parametrize(
    ("field", "unavailable_type"),
    [("nav", "NAV_UNAVAILABLE"), ("valuation", "VALUATION_UNAVAILABLE")],
)
@pytest.mark.parametrize("missing_side", ["previous", "current"])
def test_missing_nav_and_valuation_remain_unavailable_not_zero(
    field, unavailable_type, missing_side
):
    previous_value = None if missing_side == "previous" else Decimal("25.00")
    current_value = None if missing_side == "current" else Decimal("30.00")
    previous = report("previous", [holding("old", **{field: previous_value})])
    current = report("current", [holding("new", **{field: current_value})])

    change = next(
        item
        for item in detect_historical_changes(current, previous).changes
        if item.change_type == unavailable_type
    )

    assert getattr(change, f"prior_{field}") == previous_value
    assert getattr(change, f"current_{field}") == current_value
    assert getattr(change, f"{field}_delta") is None


def test_multiple_holdings_report_independent_metric_changes():
    previous = report("previous", [
        holding("prior-a", folio="folio-a", nav=Decimal("10"), valuation=Decimal("100")),
        holding("prior-b", folio="folio-b", nav=Decimal("20"), valuation=Decimal("200")),
    ])
    current = report("current", [
        holding("current-a", folio="folio-a", nav=Decimal("11"), valuation=Decimal("90")),
        holding("current-b", folio="folio-b", nav=Decimal("18"), valuation=Decimal("200")),
    ])

    changes = detect_historical_changes(current, previous).changes

    assert {change.change_type for change in changes} == {
        "UNITS_UNCHANGED",
        "NAV_INCREASED",
        "NAV_DECREASED",
        "VALUATION_DECREASED",
        "VALUATION_UNCHANGED",
    }
    assert {
        (change.folio_hash, change.change_type)
        for change in changes
        if change.change_type != "UNITS_UNCHANGED"
    } == {
        ("folio-a", "NAV_INCREASED"),
        ("folio-a", "VALUATION_DECREASED"),
        ("folio-b", "NAV_DECREASED"),
        ("folio-b", "VALUATION_UNCHANGED"),
    }


def test_different_investors_are_rejected():
    with pytest.raises(ValueError, match="different investors"):
        detect_historical_changes(report("current", investor="A"), report("previous", investor="B"))


def test_isin_case_and_whitespace_are_normalized_for_matching():
    previous = report("previous", [holding("old", folio=" FOLIO-HASH-1 ", isin="inf 000000001")])
    current = report("current", [holding("new", folio="folio-hash-1", isin="INF000000001")])

    result = detect_historical_changes(current, previous)

    assert {change.change_type for change in result.changes} == {
        "UNITS_UNCHANGED",
        "NAV_UNAVAILABLE",
        "VALUATION_UNAVAILABLE",
    }


def test_different_isins_under_same_folio_are_distinct_holdings():
    previous = report("previous", [holding("old", isin="INF000000001")])
    current = report("current", [holding("new", isin="INF000000002")])

    kinds = {c.change_type for c in detect_historical_changes(current, previous).changes}

    assert kinds == {"NEW_HOLDING", "REMOVED_HOLDING"}


def test_scheme_code_only_overlap_does_not_match():
    previous = report("previous", [holding("old", folio=None, isin=None, scheme_code="1001")])
    current = report("current", [holding("new", folio=None, isin=None, scheme_code="1001")])

    result = detect_historical_changes(current, previous)

    assert len(result.changes) == 1
    assert result.changes[0].change_type == "AMBIGUOUS_MATCH"
    assert result.changes[0].prior_holding_ids == ("old",)
    assert result.changes[0].current_holding_ids == ("new",)


@pytest.mark.parametrize("duplicate_side", ["current", "previous", "both"])
def test_duplicate_keys_are_ambiguous_and_include_all_ids(duplicate_side):
    unique = holding("unique")
    first = holding("duplicate-a")
    second = holding("duplicate-b")
    previous_rows = [unique]
    current_rows = [holding("current")]
    if duplicate_side in {"previous", "both"}:
        previous_rows = [first, second]
    if duplicate_side in {"current", "both"}:
        current_rows = [first, second]

    result = detect_historical_changes(report("current", current_rows), report("previous", previous_rows))

    ambiguous = [c for c in result.changes if c.change_type == "AMBIGUOUS_MATCH"]
    assert len(ambiguous) == 1
    if duplicate_side in {"previous", "both"}:
        assert set(ambiguous[0].prior_holding_ids) == {"duplicate-a", "duplicate-b"}
    if duplicate_side in {"current", "both"}:
        assert set(ambiguous[0].current_holding_ids) == {"duplicate-a", "duplicate-b"}


@pytest.mark.parametrize(
    "missing_field",
    ["folio", "isin"],
)
def test_missing_identity_field_is_ambiguous(missing_field):
    values = {"folio": "folio-hash-1", "isin": "INF000000001"}
    values[missing_field] = None
    result = detect_historical_changes(
        report("current", [holding("h1", **values)]),
        report("previous", []),
    )

    assert len(result.changes) == 1
    assert result.changes[0].change_type == "AMBIGUOUS_MATCH"
    assert result.changes[0].current_holding_ids == ("h1",)


def test_incomplete_current_compares_unique_matches_but_not_unmatched_rows():
    previous = report("previous", [
        holding("matched-old", folio="folio-match"),
        holding("removed", folio="folio-removed", isin="INF000000002"),
    ])
    current = report("current", [
        holding("matched-new", folio="folio-match"),
        holding("new", folio="folio-new", isin="INF000000003"),
    ], complete=False)

    result = detect_historical_changes(current, previous)

    assert result.status == "INCOMPLETE"
    assert {change.change_type for change in result.changes} == {
        "UNITS_UNCHANGED",
        "NAV_UNAVAILABLE",
        "VALUATION_UNAVAILABLE",
    }
    assert any("unmatched holdings were not classified" in warning for warning in result.warnings)


def test_incomplete_first_report_does_not_classify_holdings_as_new():
    result = detect_historical_changes(report("current", [holding("h1")], complete=False), None)

    assert result.status == "INCOMPLETE"
    assert result.changes == ()
    assert result.warnings


def test_incomplete_previous_returns_without_comparing_holdings():
    result = detect_historical_changes(
        report("current", [holding("current", units=Decimal("20"))]),
        report("previous", [holding("previous", units=Decimal("10"))], complete=False),
    )

    assert result.status == "INCOMPLETE"
    assert result.changes == ()
    assert any("comparisons were not performed" in warning for warning in result.warnings)


def test_incomplete_previous_skips_duplicate_and_missing_identity_analysis():
    previous = report(
        "previous",
        [
            holding("duplicate-a"),
            holding("duplicate-b"),
            holding("missing-identity", folio=None, isin=None),
        ],
        complete=False,
    )

    result = detect_historical_changes(report("current", [holding("current")]), previous)

    assert result.status == "INCOMPLETE"
    assert result.previous_report_id == "previous"
    assert result.changes == ()
    assert result.warnings == (
        "PREVIOUS_SNAPSHOT_INCOMPLETE; comparisons were not performed",
    )


@pytest.mark.parametrize("invalid", [1.25, float("nan"), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_or_nonfinite_unit_values_are_rejected(invalid):
    with pytest.raises(ValueError, match="finite Decimal"):
        detect_historical_changes(report("current", [holding("h1", units=invalid)]), None)


def test_result_and_warning_order_is_independent_of_input_holding_order():
    prior_rows = [
        holding("prior-z", folio="z", isin="INF000000002"),
        holding("prior-a", folio="a", isin="INF000000001"),
        holding("prior-dup-2", folio="d", isin="INF000000003"),
        holding("prior-dup-1", folio="d", isin="INF000000003"),
    ]
    current_rows = [
        holding("current-a", folio="a", isin="INF000000001"),
        holding("current-z", folio="z", isin="INF000000002"),
        holding("current-dup", folio="d", isin="INF000000003"),
    ]

    first = detect_historical_changes(report("current", current_rows), report("previous", prior_rows))
    second = detect_historical_changes(
        report("current", reversed(current_rows)),
        report("previous", reversed(prior_rows)),
    )

    assert first == second


def test_detector_does_not_mutate_inputs():
    previous_holdings = (holding("prior", units=Decimal("2")),)
    current_holdings = (holding("current", units=Decimal("3")),)
    previous = report("previous", previous_holdings)
    current = report("current", current_holdings)

    detect_historical_changes(current, previous)

    assert previous.holdings == previous_holdings
    assert current.holdings == current_holdings

