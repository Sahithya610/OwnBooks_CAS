"""Read-only MFNAV field inspection. Run from the repository root with
python -m scripts.inspect_mfnav_amc. No database, credentials or scheduler.
"""

import asyncio
import json
import re
from decimal import Decimal
from itertools import islice

from app.scraping.adapters import mfnav
from app.scraping.fetcher import HTTPFetcher
from app.scraping.rate_limiter import RequestCoordinator
from app.scraping.validation import parse_observation_date


SIZE = 3
# Discovery hints only. Report the provider's original spelling and path.
_LABELS = {"amc", "amcname", "fundhouse", "fundhousename",
           "assetmanagementcompany", "assetmanagementcompanyname"}
_PRIVATE = re.compile(
    r"password|passwd|secret|authorization|cookie|token|credential|session|header|"
    r"apikey|privatekey|accesskey|email|phone|address|connection|userinfo|signature"
)
_TYPES = {dict: "object", list: "array", str: "string", int: "number",
          Decimal: "number", bool: "boolean", type(None): "null"}


def canonical(key: str) -> str:
    return re.sub("[^a-z0-9]", "", key.lower())


def safe_label(value: object) -> str | None:
    """Never render arbitrary values, placeholders, identifiers or clipped names."""
    if not isinstance(value, str) or not 1 <= len(value) <= 160 or not value.isprintable():
        return None
    label = value.strip()
    if (not label or not re.search("[A-Za-z]", label)
            or label.lower() in {"null", "none", "unknown", "na", "n/a", "not available"}
            or _PRIVATE.search(canonical(label)) or mfnav._diagnostic_name(label) == "[redacted]"):
        return None
    return label


def inspect_fields(obj: dict, root: str, report: dict, *, skip_data=False) -> tuple[set, set]:
    """Inventory safe keys and JSON types. Collect candidate names and scheme IDs separately."""
    codes, names = set(), set()
    budget = 150

    def visit(node, path, depth, parent="", associated=True):
        nonlocal budget
        if depth > 5 or budget <= 0:
            report["limited"] = True
            return
        if isinstance(node, list):
            if len(node) > SIZE:
                report["limited"] = True
            for item in node[:SIZE]:
                visit(item, path + "[*]", depth + 1, parent, associated and len(node) == 1)
            return
        if not isinstance(node, dict):
            return
        if len(node) > 64:
            report["limited"] = True
        for key, value in islice(node.items(), 64):
            if budget <= 0:
                report["limited"] = True
                return
            budget -= 1
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", key):
                report["limited"] = True
                continue
            tag = canonical(key)
            if _PRIVATE.search(tag):
                report["limited"] = True
                continue
            field = f"{path}.{key}"
            kind = _TYPES[type(value)]
            report["fields"].setdefault(field, set()).add(kind)
            if skip_data and depth == 0 and key == "data":
                continue
            if associated and tag == "schemecode":
                if type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,19}", str(value)):
                    codes.add(str(value))
                else:
                    codes.add(None)
            is_name = tag in _LABELS or (parent in _LABELS and tag in {"name", "legalname"})
            if is_name or tag.startswith(("amc", "fundhouse", "assetmanagementcompany")):
                report["candidate_fields"].add(field)
            if associated and is_name and (label := safe_label(value)):
                names.add((field, label))
            if isinstance(value, (dict, list)):
                # Inventory related objects, but only attribute values through
                # single-scheme envelopes or explicit AMC/fund-house objects.
                envelope = tag in {"data", "result", "fund", "scheme", "details", "metadata", "meta"}
                visit(value, field, depth + 1, tag, associated and (envelope or tag in _LABELS))

    visit(obj, root, 0)
    return codes, names


def match(code, codes, names):
    if codes != {code} or len({name for _, name in names}) != 1:
        return None
    field, name = sorted(names)[0]
    return {"field": field, "type": "string", "value": name}


async def inspect(report):
    fetcher = HTTPFetcher(coordinator=RequestCoordinator())

    async def get(url):
        return mfnav._payload(await fetcher.fetch_json(url))

    report["stage"] = "latest"
    latest = await get(mfnav.LATEST_URL)
    inspect_fields(latest, "latest", report)
    day = parse_observation_date(latest.get("latest_nav_date"))
    report["nav_date"] = day.isoformat()
    report["stage"] = "daily"
    samples = {}
    total = None
    pages = [1]
    while pages:
        number = pages.pop(0)
        page = await get(f"{mfnav.date_url(day)}?page={number}&page_size={SIZE}")
        inspect_fields(page, "daily", report, skip_data=True)
        if total is None:
            total = page.get("total")
            if type(total) is not int or total <= 0:
                raise ValueError
            report["provider_total"] = total
            last = (total + SIZE - 1) // SIZE
            pages.extend(sorted({(last + 1) // 2, last} - {1}))
        rows = page.get("data")
        if (parse_observation_date(page.get("nav_date")) != day
                or any(type(page.get(k)) is not int for k in ("page", "page_size", "total"))
                or (page["page"], page["page_size"], page["total"]) != (number, SIZE, total)
                or not isinstance(rows, list) or len(rows) != min(SIZE, total - (number - 1) * SIZE)):
            raise ValueError
        report["pages"].append(number)
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            codes, names = inspect_fields(row, "daily.data[*]", report)
            raw = row.get("scheme_code")
            if type(raw) is not int or not 0 < raw < 10**20:
                raise ValueError
            code = str(raw)
            samples.setdefault(code, []).append(match(code, codes, names))

    report["sampled_codes"] = len(samples)
    report["stage"] = "scheme_detail"
    # Spread fallback lookups across the sampled pages before adjacent rows.
    ordered = list(samples)
    for code in (key for offset in range(SIZE) for key in ordered[offset::SIZE]):
        rows = samples[code]
        values = {row["value"] for row in rows if row}
        if len(values) > 1:
            report["conflicts"] += 1
            continue
        if all(rows):
            source, found = "daily", rows[0]
        elif report["detail_requests"] < 3:
            report["detail_requests"] += 1
            detail = await get(f"https://mfnav.in/api/funds/{code}")
            codes, names = inspect_fields(detail, "detail", report)
            if codes != {code} or len({name for _, name in names} | values) > 1:
                report["conflicts"] += 1
                continue
            source, found = "detail", match(code, codes, names)
        else:
            continue
        if found:
            report["matched"][source] += 1
            if len(report["examples"]) < 3:
                report["examples"].append({"scheme_code": code, **found})

    matched = sum(report["matched"].values())
    report["unresolved"] = len(samples) - matched
    report["stage"] = "complete"
    if report["conflicts"] or report["limited"]:
        report["next_step"] = "Review ambiguous identifiers, name fields or inspection limits before mapping."
    elif report["matched"]["daily"] == len(samples):
        report["next_step"] = "Confirm daily field semantics and coverage before mapping by MFNAV scheme code."
    elif report["matched"]["detail"]:
        report["next_step"] = "Confirm detail field semantics and bulk alternatives before caching by MFNAV scheme code."
    else:
        report["next_step"] = "Confirm an authoritative scheme master or provider field before enrichment."


def main() -> int:
    report = dict(stage="setup", pages=[], fields={}, candidate_fields=set(), limited=False,
                  matched={"daily": 0, "detail": 0}, detail_requests=0, conflicts=0, examples=[],
                  scope="Sample only. Code matches do not establish legal AMC identity or full coverage.")
    try:
        asyncio.run(inspect(report))
    except Exception:
        report["next_step"] = "Inspection incomplete. Review provider availability and response contract."
    report["fields"] = {key: sorted(types) for key, types in report["fields"].items()}
    report["candidate_fields"] = sorted(report["candidate_fields"])
    print(json.dumps(report, indent=2))
    return int(report["stage"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
