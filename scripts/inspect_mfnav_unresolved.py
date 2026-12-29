"""Inspect seven MFNAV metadata records without a database or persistent output.

Run from the repository root with python -m scripts.inspect_mfnav_unresolved.
"""

import asyncio
import json
import re
import unicodedata
from decimal import Decimal

from app.scraping.adapters import mfnav
from app.scraping.enrich_schemes import _label
from app.scraping.fetcher import HTTPFetcher
from app.scraping.rate_limiter import RequestCoordinator
from app.scraping.validation import parse_observation_date


CODES = (154336, 154337, 154338, 154834, 154835, 154836, 154837)
FIELDS = ("scheme_name", "fund_house", "isin", "category", "sub_category")
JSON_TYPES = {str: "string", int: "number", Decimal: "number", bool: "boolean",
              list: "array", dict: "object", type(None): "null"}


def display(value: object) -> str | None:
    """Show only bounded label text. Never serialize nested input or arbitrary values."""
    if value is None:
        return None
    if not isinstance(value, str):
        return "[non-text value withheld]"
    if not value.strip():
        return ""
    clean = "".join(c if c.isprintable() else " " for c in value)
    compact = re.sub("[^a-z0-9]", "", clean.casefold())
    if re.search(r"password|passwd|secret|credential|token|apikey|accesskey|privatekey|"
                 r"authorization|bearer|cookie|sessionid|connectionstring|postgresql", compact):
        return "[redacted]"
    return mfnav._diagnostic_name(clean)


def inspect_field(row: dict, key: str) -> dict:
    """Validate the original input. Sanitization affects presentation only."""
    value = row.get(key)
    result = {
        "json_type": JSON_TYPES[type(value)] if key in row else "missing",
        "value": display(value),
    }
    if isinstance(value, str):
        points = []
        count = 0
        for index, char in enumerate(value):
            if not char.isprintable():
                count += 1
                if len(points) < 20:
                    points.append({"index": index, "code": f"U+{ord(char):04X}",
                                   "name": unicodedata.name(char, "CONTROL OR UNNAMED")})
        if count:
            result["non_printable_count"] = count
            result["first_non_printable"] = points

    try:
        label = _label(value)
    except ValueError as exc:
        result["validation"] = "failed"
        result["error"] = (exc.args[0] if exc.args in (("Invalid label",), ("Expected text",))
                           else "Unexpected label validation error")
        return result

    if label is not None:
        result["validation"] = "valid"
        return result

    result["absence"] = ("missing" if key not in row else "null" if value is None
                         else "blank" if not value.strip() else "placeholder")
    if key == "scheme_name":
        result.update(validation="failed", error="Missing scheme name")
    else:
        result["validation"] = "accepted_as_absent"
    return result


async def inspect_feed() -> dict:
    fetcher = HTTPFetcher(coordinator=RequestCoordinator())
    latest = mfnav._payload(await fetcher.fetch_json(mfnav.LATEST_URL))
    day = parse_observation_date(latest.get("latest_nav_date"))
    matches = {code: [] for code in CODES}
    received = 0
    total = None
    size = mfnav._PAGE_SIZE
    # Use the adapter's raw decoder before _Page validation. A missing or
    # non-string scheme_name would otherwise abort inspection of every row.
    for number in range(1, mfnav._MAX_PAGES + 1):
        url = f"{mfnav.date_url(day)}?page={number}&page_size={size}"
        page = mfnav._payload(await fetcher.fetch_json(url))
        if total is None:
            total = page.get("total")
        rows = page.get("data")
        if (any(type(page.get(k)) is not int for k in ("total", "page", "page_size"))
                or total < 0 or page["total"] != total or page["page"] != number
                or page["page_size"] != size or parse_observation_date(page.get("nav_date")) != day
                or not isinstance(rows, list) or len(rows) != min(size, total - received)):
            raise ValueError("Inconsistent daily feed")
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError("Invalid feed row")
            code = row.get("scheme_code")
            if type(code) is not int or code not in matches:
                continue
            fields = {key: inspect_field(row, key) for key in FIELDS}
            failures = [key for key in FIELDS if fields[key]["validation"] == "failed"]
            matches[code].append({
                "page": number, "record_index": index, "fields": fields,
                "failed_fields": failures,
                "first_failure": failures[0] if failures else None,
            })
        received += len(rows)
        if received == total:
            break
    else:
        raise ValueError("Daily feed exceeded the adapter page limit")

    return {
        "nav_date": day.isoformat(),
        "schemes": [
            {"scheme_code": code, "status": "absent" if not records else
             "duplicate" if len(records) > 1 else "found", "records": records}
            for code, records in matches.items()
        ],
    }


def main() -> int:
    try:
        report = asyncio.run(inspect_feed())
    except (Exception, KeyboardInterrupt):
        # Provider and validation exceptions may contain full input or URLs.
        print(json.dumps({"error": "MFNAV inspection incomplete. No partial results reported."}))
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
