
from app.extraction.transaction_types import canonical_transaction_type
from app.extraction.cas_validator import validate_financial_data


def analyze_transactions(cas_data):
    financial_errors = validate_financial_data(cas_data)
    if financial_errors:
        raise ValueError(
            "Cannot analyze financially invalid CAS data: "
            + "; ".join(financial_errors)
        )

    schemes = cas_data["schemes"]

    result = {
        "investor_name": cas_data["investor_name"],
        "scheme_summaries": []
    }

    total_invested = 0
    total_current_value = 0

    for scheme in schemes:
        purchase = 0
        sip = 0
        redemption = 0
        switch_in = 0
        switch_out = 0
        net_units = 0

        for transaction in scheme["transactions"]:
            transaction_type = canonical_transaction_type(transaction.get("type"))
            if transaction_type == "purchase":
                purchase += transaction["amount"]
                net_units += transaction["units"]
            elif transaction_type == "sip":
                sip += transaction["amount"]
                net_units += transaction["units"]
            elif transaction_type == "redemption":
                redemption += transaction["amount"]
                net_units += transaction["units"]
            elif transaction_type == "switch_in":
                switch_in += transaction["amount"]
                net_units += transaction["units"]
            elif transaction_type == "switch_out":
                switch_out += transaction["amount"]
                net_units += transaction["units"]

        # Switch amounts are internal transfers within the portfolio, not new
        # cash invested or withdrawn. SIPs remain external contributions.
        net_invested = purchase + sip + redemption
        opening_units = scheme.get("opening_units")
        opening_units = 0 if opening_units is None else opening_units
        holdings_units = opening_units + net_units
        current_value = holdings_units * scheme["nav"]

        closing_units = scheme.get("closing_units")
        if closing_units is not None:
            units_difference = closing_units - holdings_units
            units_match = abs(units_difference) < 0.0001
        else:
            units_difference = None
            units_match = None

        result["scheme_summaries"].append({
            "isin": scheme.get("isin"),
            "folio": scheme.get("folio"),
            "scheme_name": scheme["scheme_name"],
            "total_purchase_amount": purchase,
            "total_sip_amount": sip,
            "total_redemption_amount": redemption,
            "total_switch_in_amount": switch_in,
            "total_switch_out_amount": switch_out,
            "net_invested_amount": net_invested,
            "net_units": net_units,
            "current_value": current_value,
            "closing_units": closing_units,
            "units_difference": units_difference,
            "units_match": units_match
        })

        total_invested += net_invested
        total_current_value += current_value

    result["total_invested_amount"] = total_invested
    result["total_current_value"] = total_current_value

    return result
