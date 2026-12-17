
def analyze_transactions(cas_data):
    schemes = cas_data["schemes"]

    result = {
        "investor_name": cas_data["investor_name"],
        "scheme_summaries": []
    }

    total_invested = 0
    total_current_value = 0

    for scheme in schemes:
        purchase = 0
        purchase_units = 0
        redemption = 0
        redemption_units = 0

        for transaction in scheme["transactions"]:
            if transaction["type"] == "Purchase":
                purchase += transaction["amount"]
                purchase_units += transaction["units"]

            elif transaction["type"] == "Redemption":
                redemption += transaction["amount"]
                redemption_units += transaction["units"]

        net_invested = purchase + redemption
        net_units = purchase_units + redemption_units
        current_value = net_units * scheme["nav"]

        closing_units = scheme.get("closing_units")
        if closing_units is not None:
            units_difference = closing_units - net_units
            units_match = abs(units_difference) < 0.0001
        else:
            units_difference = None
            units_match = None

        result["scheme_summaries"].append({
            "scheme_name": scheme["scheme_name"],
            "total_purchase_amount": purchase,
            "total_redemption_amount": redemption,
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
