"""Pure comparison of two historical CAS holding snapshots."""

from dataclasses import dataclass
from decimal import Decimal
from datetime import date
from typing import Literal
from uuid import UUID

from app.normalization.normalize import normalize_isin


ChangeType = Literal[
    "NEW_HOLDING",
    "REMOVED_HOLDING",
    "UNITS_INCREASED",
    "UNITS_DECREASED",
    "UNITS_UNCHANGED",
    "UNITS_UNAVAILABLE",
    "AMBIGUOUS_MATCH",
]


@dataclass(frozen=True)
class HoldingSnapshot:
    """One holding in a CAS report snapshot.

    ``folio_hash`` is the persisted privacy-preserving folio identity. Units
    must be ``Decimal`` values or ``None``; floats are rejected to avoid
    introducing binary rounding into comparisons.
    """

    holding_id: UUID | str
    folio_hash: str | None
    isin: str | None
    scheme_code: str | None = None
    scheme_code_namespace: str | None = None
    scheme_name: str | None = None
    amc: str | None = None
    closing_units: Decimal | None = None
    closing_nav: Decimal | None = None
    valuation: Decimal | None = None


@dataclass(frozen=True)
class ReportSnapshot:
    """A report’s investor, statement date, completeness and holdings."""

    report_id: UUID | str
    investor_ref: str
    statement_date: date | None
    status: str
    is_complete: bool
    holdings: tuple[HoldingSnapshot, ...]


@dataclass(frozen=True)
class HoldingChange:
    """One holding comparison, retaining both unit observations and IDs."""

    change_type: ChangeType
    prior_holding_id: UUID | str | None
    current_holding_id: UUID | str | None
    folio_hash: str | None
    isin: str | None
    scheme_name: str | None
    prior_units: Decimal | None
    current_units: Decimal | None
    units_delta: Decimal | None
    detail: str
    prior_holding_ids: tuple[UUID | str, ...] = ()
    current_holding_ids: tuple[UUID | str, ...] = ()


@dataclass(frozen=True)
class ChangeDetectionResult:
    """Deterministic historical changes plus stable machine-readable warnings."""

    status: Literal["COMPARED", "FIRST_REPORT", "INCOMPLETE"]
    current_report_id: UUID | str
    previous_report_id: UUID | str | None
    changes: tuple[HoldingChange, ...]
    warnings: tuple[str, ...]


def detect_historical_changes(
    current: ReportSnapshot,
    previous: ReportSnapshot | None,
) -> ChangeDetectionResult:
    """Compare holdings by normalized ``(folio_hash, ISIN)`` identity only.

    Scheme codes, names and AMCs are descriptive data and never act as
    alternative matching keys. Incomplete identity keys and duplicate keys
    produce one ambiguity detail containing every affected holding ID.
    """
    _validate_snapshot(current, "current")
    if previous is not None:
        if not isinstance(previous, ReportSnapshot):
            raise TypeError("previous must be a ReportSnapshot")
        if not isinstance(previous.investor_ref, str) or not previous.investor_ref.strip():
            raise ValueError("previous.investor_ref must be a nonempty string")
        if current.investor_ref != previous.investor_ref:
            raise ValueError("Cannot compare reports belonging to different investors")
        if not isinstance(previous.is_complete, bool):
            raise ValueError("previous.is_complete must be a boolean")
        if not previous.is_complete:
            return _result(
                "INCOMPLETE",
                current,
                previous,
                [],
                ["PREVIOUS_SNAPSHOT_INCOMPLETE; comparisons were not performed"],
            )
        _validate_snapshot(previous, "previous")

    if previous is None:
        if not current.is_complete:
            changes = _ambiguous_changes(current.holdings, (), "current")
            warnings = ["CURRENT_SNAPSHOT_INCOMPLETE; first-report holdings were not classified"]
            warnings.extend(_identity_warnings(current.holdings, (), "current"))
            return _result("INCOMPLETE", current, None, changes, warnings)

        current_groups = _group_holdings(current.holdings)
        changes = _ambiguities(current_groups, {})
        for key, rows in current_groups.items():
            if key is not None and len(rows) == 1:
                holding = rows[0]
                changes.append(_change(
                    "NEW_HOLDING", current=holding, detail="Holding appears in the first report.",
                ))
        return _result("FIRST_REPORT", current, None, changes,
                       _identity_warnings(current.holdings, (), "current"))

    current_groups = _group_holdings(current.holdings)
    previous_groups = _group_holdings(previous.holdings)
    changes = _ambiguities(current_groups, previous_groups)
    warnings = _identity_warnings(current.holdings, previous.holdings, "both")

    all_keys = set(current_groups) | set(previous_groups)
    for key in all_keys:
        if key is None:
            continue
        current_rows = current_groups.get(key, [])
        previous_rows = previous_groups.get(key, [])
        if len(current_rows) > 1 or len(previous_rows) > 1:
            continue
        if len(current_rows) == 1 and len(previous_rows) == 1:
            changes.append(_compare_units(previous_rows[0], current_rows[0]))
        elif len(current_rows) == 1 and current.is_complete and previous.is_complete:
            changes.append(_change(
                "NEW_HOLDING", current=current_rows[0],
                detail="Holding appears in the current report only.",
            ))
        elif len(previous_rows) == 1 and current.is_complete:
            changes.append(_change(
                "REMOVED_HOLDING", prior=previous_rows[0],
                detail="Holding appears in the previous report only.",
            ))

    if not current.is_complete:
        warnings.append("CURRENT_SNAPSHOT_INCOMPLETE; unmatched holdings were not classified")
    return _result("INCOMPLETE" if not current.is_complete else "COMPARED",
                   current, previous, changes, warnings)


def _validate_snapshot(snapshot: ReportSnapshot, label: str) -> None:
    if not isinstance(snapshot, ReportSnapshot):
        raise TypeError(f"{label} must be a ReportSnapshot")
    if not isinstance(snapshot.investor_ref, str) or not snapshot.investor_ref.strip():
        raise ValueError(f"{label}.investor_ref must be a nonempty string")
    if not isinstance(snapshot.is_complete, bool):
        raise ValueError(f"{label}.is_complete must be a boolean")
    if not isinstance(snapshot.holdings, tuple):
        raise TypeError(f"{label}.holdings must be a tuple")
    for holding in snapshot.holdings:
        if not isinstance(holding, HoldingSnapshot):
            raise TypeError(f"{label}.holdings entries must be HoldingSnapshot values")
        for field_name in ("closing_units", "closing_nav", "valuation"):
            value = getattr(holding, field_name)
            if value is not None and (not isinstance(value, Decimal) or not value.is_finite()):
                raise ValueError(f"{label} holding {field_name} must be a finite Decimal or None")


def _key(holding: HoldingSnapshot) -> tuple[str, str] | None:
    folio = holding.folio_hash.strip().casefold() if isinstance(holding.folio_hash, str) else ""
    isin = normalize_isin(holding.isin)
    if not folio or not isin:
        return None
    return folio, isin


def _group_holdings(holdings: tuple[HoldingSnapshot, ...]) -> dict[tuple[str, str] | None, list[HoldingSnapshot]]:
    groups: dict[tuple[str, str] | None, list[HoldingSnapshot]] = {}
    for holding in holdings:
        groups.setdefault(_key(holding), []).append(holding)
    for rows in groups.values():
        rows.sort(key=lambda item: str(item.holding_id))
    return groups


def _ambiguities(current_groups, previous_groups) -> list[HoldingChange]:
    changes = []
    for key in set(current_groups) | set(previous_groups):
        current_rows = current_groups.get(key, [])
        previous_rows = previous_groups.get(key, [])
        if key is None or len(current_rows) > 1 or len(previous_rows) > 1:
            current_ids = tuple(row.holding_id for row in current_rows)
            previous_ids = tuple(row.holding_id for row in previous_rows)
            changes.append(HoldingChange(
                change_type="AMBIGUOUS_MATCH",
                prior_holding_id=previous_ids[0] if len(previous_ids) == 1 else None,
                current_holding_id=current_ids[0] if len(current_ids) == 1 else None,
                folio_hash=key[0] if key is not None else None,
                isin=key[1] if key is not None else None,
                scheme_name=(current_rows or previous_rows)[0].scheme_name,
                prior_units=None,
                current_units=None,
                units_delta=None,
                detail="Holding identity is incomplete or duplicated; no holding was paired.",
                prior_holding_ids=previous_ids,
                current_holding_ids=current_ids,
            ))
    return changes


def _ambiguous_changes(current, previous, scope):
    current_groups = _group_holdings(current) if scope in {"current", "both"} else {}
    previous_groups = _group_holdings(previous) if scope in {"previous", "both"} else {}
    return _ambiguities(current_groups, previous_groups)


def _identity_warnings(current, previous, scope):
    warnings = []
    snapshots = []
    if scope in {"current", "both"}:
        snapshots.append(("current", current))
    if scope in {"previous", "both"}:
        snapshots.append(("previous", previous))
    for label, holdings in snapshots:
        groups = _group_holdings(holdings)
        for key, rows in groups.items():
            if key is None:
                ids = ",".join(sorted(str(row.holding_id) for row in rows))
                warnings.append(f"{label.upper()}_IDENTITY_INCOMPLETE:{ids}")
            elif len(rows) > 1:
                ids = ",".join(sorted(str(row.holding_id) for row in rows))
                warnings.append(f"{label.upper()}_IDENTITY_DUPLICATE:{key[0]}:{key[1]}:{ids}")
    return warnings


def _compare_units(prior: HoldingSnapshot, current: HoldingSnapshot) -> HoldingChange:
    prior_units = prior.closing_units
    current_units = current.closing_units
    delta = None if prior_units is None or current_units is None else current_units - prior_units
    if delta is None:
        kind: ChangeType = "UNITS_UNAVAILABLE"
        detail = "Units are missing from at least one snapshot."
    elif delta > 0:
        kind, detail = "UNITS_INCREASED", "Closing units increased."
    elif delta < 0:
        kind, detail = "UNITS_DECREASED", "Closing units decreased."
    else:
        kind, detail = "UNITS_UNCHANGED", "Closing units are unchanged."
    return HoldingChange(
        change_type=kind,
        prior_holding_id=prior.holding_id,
        current_holding_id=current.holding_id,
        folio_hash=_key(current)[0],
        isin=_key(current)[1],
        scheme_name=current.scheme_name,
        prior_units=prior_units,
        current_units=current_units,
        units_delta=delta,
        detail=detail,
        prior_holding_ids=(prior.holding_id,),
        current_holding_ids=(current.holding_id,),
    )


def _change(change_type, *, prior=None, current=None, detail):
    selected = current or prior
    key = _key(selected)
    prior_ids = (prior.holding_id,) if prior is not None else ()
    current_ids = (current.holding_id,) if current is not None else ()
    return HoldingChange(
        change_type=change_type,
        prior_holding_id=prior.holding_id if prior is not None else None,
        current_holding_id=current.holding_id if current is not None else None,
        folio_hash=key[0] if key else None,
        isin=key[1] if key else None,
        scheme_name=selected.scheme_name,
        prior_units=prior.closing_units if prior is not None else None,
        current_units=current.closing_units if current is not None else None,
        units_delta=None,
        detail=detail,
        prior_holding_ids=prior_ids,
        current_holding_ids=current_ids,
    )


def _result(status, current, previous, changes, warnings):
    changes.sort(key=lambda item: (
        item.folio_hash or "", item.isin or "", item.change_type,
        str(item.prior_holding_id or ""), str(item.current_holding_id or ""),
        tuple(map(str, item.prior_holding_ids)), tuple(map(str, item.current_holding_ids)),
    ))
    return ChangeDetectionResult(
        status=status,
        current_report_id=current.report_id,
        previous_report_id=previous.report_id if previous is not None else None,
        changes=tuple(changes),
        warnings=tuple(sorted(set(warnings))),
    )
