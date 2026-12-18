import math

from app.extraction.transaction_types import canonical_transaction_type


_INCOMING_TYPES = {"purchase", "sip", "switch_in"}
_OUTGOING_TYPES = {"redemption", "switch_out"}
_VALUATION_TOLERANCE = 0.01
_UNIT_TOLERANCE = 0.001


def _scheme_context(scheme):
    return (
        f"{scheme.get('scheme_name') or 'Unknown scheme'} "
        f"(folio {scheme.get('folio') or 'unknown'})"
    )


def _numeric_value(value, field, context, errors, *, required=False, minimum=None, strictly_positive=False):
    if value is None:
        if required:
            errors.append(f"{context}: missing required field '{field}'")
        return None

    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        errors.append(f"{context}: field '{field}' must be numeric; got {value!r}")
        return None

    if not math.isfinite(number):
        errors.append(f"{context}: field '{field}' must be finite; got {value!r}")
        return None
    if strictly_positive and number <= 0:
        errors.append(f"{context}: field '{field}' must be greater than zero; got {value!r}")
        return None
    if minimum is not None and number < minimum:
        errors.append(f"{context}: field '{field}' must be nonnegative; got {value!r}")
        return None
    return number


def validate_financial_data(cas_data):
    """Return financial-domain and reconciliation errors without mutating CAS data."""
    errors = []
    for scheme in cas_data.get("schemes", []):
        context = _scheme_context(scheme)
        opening = _numeric_value(
            scheme.get("opening_units"), "opening_units", context, errors, minimum=0
        )
        closing = _numeric_value(
            scheme.get("closing_units"), "closing_units", context, errors, minimum=0
        )
        nav = _numeric_value(
            scheme.get("nav"), "nav", context, errors, required=True, strictly_positive=True
        )
        valuation = _numeric_value(
            scheme.get("valuation"), "valuation", context, errors, minimum=0
        )

        transaction_units = 0.0
        all_transaction_units_available = True
        for index, transaction in enumerate(scheme.get("transactions", []), start=1):
            transaction_context = (
                f"{context}, transaction {index} ({transaction.get('type')!r} "
                f"on {transaction.get('date')!r})"
            )
            amount = _numeric_value(
                transaction.get("amount"), "amount", transaction_context, errors, required=True
            )
            units = _numeric_value(
                transaction.get("units"), "units", transaction_context, errors, required=True
            )
            _numeric_value(
                transaction.get("nav"), "transaction_nav", transaction_context, errors,
                strictly_positive=True,
            )

            canonical_type = canonical_transaction_type(transaction.get("type"))
            if canonical_type is None:
                errors.append(
                    f"{transaction_context}: Unsupported transaction type "
                    f"{transaction.get('type')!r}"
                )
            else:
                direction = 1 if canonical_type in _INCOMING_TYPES else -1
                sign = "nonnegative" if direction > 0 else "nonpositive"
                wrong_fields = []
                if amount is not None and amount * direction < 0:
                    wrong_fields.append("amount")
                if units is not None and units * direction < 0:
                    wrong_fields.append("units")
                if wrong_fields:
                    errors.append(
                        f"{transaction_context}: Incorrect transaction sign; "
                        f"field(s) {', '.join(wrong_fields)} "
                        f"must be {sign} for transaction type {transaction.get('type')!r}"
                    )

            if units is None:
                all_transaction_units_available = False
            else:
                transaction_units += units

        # Missing opening balances are distinct from an explicit zero. Without
        # an opening balance, the statement-period transaction list may not be
        # sufficient to reconcile the closing position.
        if opening is not None and closing is not None and all_transaction_units_available:
            expected_closing = opening + transaction_units
            if abs(expected_closing - closing) > _UNIT_TOLERANCE:
                errors.append(
                    f"{context}: field 'closing_units' does not reconcile; "
                    f"opening_units + transaction units = {expected_closing}, "
                    f"got {closing}"
                )

        if closing is not None and nav is not None and valuation is not None:
            expected_valuation = round(closing * nav, 2)
            actual_valuation = round(valuation, 2)
            if abs(expected_valuation - actual_valuation) > _VALUATION_TOLERANCE:
                errors.append(
                    f"{context}: field 'valuation' does not match closing_units × nav; "
                    f"expected {expected_valuation:.2f}, got {actual_valuation:.2f}"
                )
    return errors


def validate_cas(cas_data):
    errors = []

    for scheme in cas_data.get("schemes", []):
        if not scheme.get("isin"):
            errors.append(
                f"Missing ISIN for {_scheme_context(scheme)} (field 'isin')"
            )

        seen_transactions = set()
        for transaction in scheme.get("transactions", []):
            transaction_key = tuple(
                _hashable(transaction.get(field))
                for field in ("date", "type", "amount", "units", "nav")
            )
            if transaction_key in seen_transactions:
                errors.append(
                    f"Duplicate transaction found in {_scheme_context(scheme)} "
                    f"(field 'transactions'): {transaction.get('date')}"
                )
            else:
                seen_transactions.add(transaction_key)

    errors.extend(validate_financial_data(cas_data))

    for scheme in cas_data.get("schemes", []):
        context = _scheme_context(scheme)
        for field in ("closing_units", "valuation"):
            if scheme.get(field) is None:
                errors.append(f"{context}: missing required field '{field}'")

    return errors


def _hashable(value):
    try:
        hash(value)
        return value
    except TypeError:
        return repr(value)
