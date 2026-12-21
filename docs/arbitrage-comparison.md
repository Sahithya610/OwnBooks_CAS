# Arbitrage NAV comparison interface

`app.comparison.comparator` compares one CAS NAV with one reference NAV after
the caller has completed fund identification and explicitly selected a
reference source. It does not select funds or sources, and a reported NAV
difference is an observation for review. It is not evidence of fraud or proof
that an investment is incorrect.

## Public interface

```python
compare_fund_nav(
    cas_nav,
    reference_nav,
    cas_date,
    reference_date,
    policy=None,
    *,
    source_conflict=False,
) -> NAVComparisonResult
```

`ComparisonPolicy` and `NAVComparisonResult` are frozen dataclasses.
`ComparisonStatus` and `ReferenceFreshness` are string enums. Result financial
values remain `Decimal` and must be converted at a JSON serialization boundary.

Set `source_conflict=True` when reference selection found multiple sources and
no explicit source was selected. The comparator returns `SOURCE_CONFLICT`
without evaluating one candidate. Missing CAS NAV returns `INVALID_DATA`;
missing reference NAV/date returns `REFERENCE_NOT_FOUND`; a future reference
date returns `DATE_MISMATCH`.

## Provisional defaults

The default policy is configurable per call:

| Setting | Default |
| --- | ---: |
| Absolute tolerance | `Decimal("0.01")` |
| Relative tolerance | `Decimal("0.0005")` (0.05%) |
| Stale warning begins after | 3 business days |
| Maximum reference age | 5 business days |

These values are provisional project defaults, not manager-approved financial
rules. The comparison tolerance is:

```text
max(absolute_tolerance, reference_nav * relative_tolerance)
```

An absolute difference at or below that value is `MATCHED`; a greater value is
`DIFFERENCE_FOUND`. Percentage difference is
`(absolute_difference / reference_nav) * 100`.

## Freshness and status meanings

Business-day age counts weekdays after the reference date through the CAS date.
Weekends are excluded. An optional `ComparisonPolicy.holidays` set excludes
additional dates; the initial implementation has no market holiday calendar.
Future references are always rejected. Age bands are `CURRENT` (same date),
`ACCEPTABLE` (1–3 business days), `STALE_WARNING` (4–5), and `STALE` (over 5).
An over-limit reference yields `STALE_REFERENCE` and no definitive match or
difference status.

Other statuses are `REFERENCE_NOT_FOUND`, `DATE_MISMATCH`, `SOURCE_CONFLICT`,
and `INVALID_DATA`. Fund identification status remains separate from this NAV
comparison outcome.
