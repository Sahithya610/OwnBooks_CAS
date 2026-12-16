
import re


def parse_cas_text(text):

    cas_data = {
        "investor_name": None,
        "pan": None,
        "schemes": []
    }

    lines = [line.strip() for line in text.splitlines() if line.strip()]

    # 1. Extract investor details
    for line in lines:
        if line.startswith("Investor Name:"):
            cas_data["investor_name"] = line.split(":", 1)[1].strip()

        elif line.startswith("PAN:"):
            cas_data["pan"] = line.split(":", 1)[1].strip()

    # 2. Find the beginning of each scheme section
    field_indices = [
        i for i, line in enumerate(lines)
        if line == "Field Details"
    ]

    # 3. Extract each scheme
    for index, start in enumerate(field_indices):

        end = (
            field_indices[index + 1]
            if index + 1 < len(field_indices)
            else len(lines)
        )

        section = lines[start:end]

        # AMC and scheme name appear before "Field Details"
        amc = lines[start - 2]
        scheme_name = lines[start - 1]

        scheme = {
            "amc": amc,
            "scheme_name": scheme_name,
            "scheme_code": None,
            "isin": None,
            "folio": None,
            "closing_units": None,
            "nav": None,
            "valuation": None,
            "transactions": []
        }

        # 4. Extract scheme metadata
        for line in section:

            if line.startswith("Scheme Code"):
                scheme["scheme_code"] = line.split(maxsplit=2)[-1]

            elif line.startswith("ISIN"):
                scheme["isin"] = line.split(maxsplit=1)[-1] if len(line.split(maxsplit=1)) > 1 else ""

            elif line.startswith("Folio"):
                scheme["folio"] = line.split(maxsplit=1)[-1]

            elif line.startswith("Closing Units"):
                scheme["closing_units"] = float(line.split(maxsplit=2)[-1])

            elif line.startswith("NAV"):
                scheme["nav"] = float(line.split(maxsplit=1)[-1])

            elif line.startswith("Valuation"):
                scheme["valuation"] = float(line.split(maxsplit=1)[-1])

        # 5. Extract transactions
        transaction_pattern = (
            r"^(\d{2}-\d{2}-\d{4})\s+"
            r"(Purchase|Redemption)\s+"
            r"(-?\d+(?:\.\d+)?)\s+"
            r"(-?\d+(?:\.\d+)?)\s+"
            r"(-?\d+(?:\.\d+)?)$"
        )

        for line in section:

            match = re.match(transaction_pattern, line)

            if match:
                date, transaction_type, amount, units, nav = match.groups()

                scheme["transactions"].append({
                    "date": date,
                    "type": transaction_type,
                    "amount": float(amount),
                    "units": float(units),
                    "nav": float(nav)
                })

        cas_data["schemes"].append(scheme)

    return cas_data
