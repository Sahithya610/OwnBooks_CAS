
import csv
from pathlib import Path


def match_funds(cas_data):

    csv_path = (
        Path(__file__).resolve().parents[2]
        / "data"
        / "sample"
        / "arbitrage.csv"
    )

    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    funds = []

    with open(csv_path, "r", newline="", encoding="utf-8-sig") as file:
        # Ignore empty lines before DictReader chooses its header row.
        reader = csv.DictReader(line for line in file if line.strip())
        if not reader.fieldnames:
            raise ValueError(f"CSV has no header row: {csv_path}")

        # Normalize headers before DictReader uses them as row keys. This also
        # handles a BOM, surrounding whitespace, and case differences.
        normalized_headers = [
            (header or "").strip().lower().lstrip("\ufeff")
            for header in reader.fieldnames
        ]
        if len(set(normalized_headers)) != len(normalized_headers):
            raise ValueError(f"CSV contains duplicate headers after normalization: {csv_path}")
        missing_headers = {"isin", "nav"} - set(normalized_headers)
        if missing_headers:
            raise ValueError(
                f"CSV is missing required column(s): {', '.join(sorted(missing_headers))}"
            )
        reader.fieldnames = normalized_headers

        for line_number, row in enumerate(reader, start=2):
            # DictReader stores surplus fields under the None key and missing
            # fields as None values; neither should become a silent mismatch.
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Malformed CSV row at line {line_number}: incorrect number of columns")

            cleaned_row = {
                key: value.strip() if isinstance(value, str) else ""
                for key, value in row.items()
            }
            isin = cleaned_row.get("isin", "").upper()
            if not isin:
                raise ValueError(f"CSV row at line {line_number} has an empty ISIN")
            try:
                float(cleaned_row.get("nav", ""))
            except ValueError as exc:
                raise ValueError(f"CSV row at line {line_number} has an invalid NAV") from exc
            cleaned_row["isin"] = isin
            funds.append(cleaned_row)

    if not funds:
        raise ValueError(f"CSV contains no valid fund records: {csv_path}")

    # Create ISIN lookup
    fund_lookup = {
        fund["isin"].upper(): fund
        for fund in funds
    }

    matched = []
    unmatched = []

    for scheme in cas_data["schemes"]:

        isin = str(scheme.get("isin") or "").strip().upper()

        if isin in fund_lookup:

            reference_fund = fund_lookup[isin]

            cas_nav = float(scheme["nav"])
            reference_nav = float(reference_fund["nav"])

            matched.append({
                "cas_scheme": scheme,
                "reference_fund": reference_fund,
                "nav_comparison": {
                    "cas_nav": cas_nav,
                    "reference_nav": reference_nav,
                    "difference": round(cas_nav - reference_nav, 4)
                }
            })

        else:
            unmatched.append(scheme)

    return {
        "matched": matched,
        "unmatched": unmatched,
        "total_schemes": len(cas_data["schemes"]),
        "matched_count": len(matched),
        "unmatched_count": len(unmatched)
    }
