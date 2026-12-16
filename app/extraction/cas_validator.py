
def validate_cas(cas_data):

    errors = []

    # 1. Check missing ISINs
    for scheme in cas_data["schemes"]:
        if not scheme["isin"]:
            errors.append(
                f"Missing ISIN for {scheme['scheme_name']}"
            )

    # 2. Check duplicate transactions
    for scheme in cas_data["schemes"]:

        seen_transactions = set()

        for transaction in scheme["transactions"]:

            transaction_key = (
                transaction["date"],
                transaction["type"],
                transaction["amount"],
                transaction["units"],
                transaction["nav"]
            )

            if transaction_key in seen_transactions:
                errors.append(
                    f"Duplicate transaction found in {scheme['scheme_name']}: "
                    f"{transaction['date']}"
                )
            else:
                seen_transactions.add(transaction_key)

    # 3. Check transaction units against closing units
    for scheme in cas_data["schemes"]:
        total_units = sum(
            transaction["units"]
            for transaction in scheme["transactions"]
        )

        if abs(total_units - scheme["closing_units"]) > 0.001:
            errors.append(
                f"Transaction units total ({total_units}) does not match "
                f"closing units ({scheme['closing_units']}) for "
                f"{scheme['scheme_name']}"
            )
    # 4. Check valuation consistency
    for scheme in cas_data["schemes"]:
        expected_valuation = scheme["closing_units"] * scheme["nav"]

        if abs(expected_valuation - scheme["valuation"]) > 0.01:
            errors.append(
                f"Valuation mismatch for {scheme['scheme_name']}: "
                f"expected {expected_valuation}, "
                f"but got {scheme['valuation']}"
            )
    return errors