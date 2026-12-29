"""Convert raw HTML field text to exact values for website adapters."""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import TypeAdapter

from app.scraping.adapters.base import ExtractionResult, FundName


_fund_name = TypeAdapter(FundName)


def parse_fund_name(value: str | None) -> str:
    """Apply the result model's name rules without rewriting internal text."""
    return _fund_name.validate_python(value)


def parse_observation_date(
    value: str | None, *, date_format: str = "%Y-%m-%d",
) -> date:
    """Parse one exact source format with a full year, month and day.

    Use %Y, %d and one of %m, %b or %B. Never infer missing components
    or try a different day/month order when parsing fails.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Observation date is required")
    directives = re.findall(r"%.", date_format)
    if (
        len(directives) != 3
        or "%Y" not in directives
        or "%d" not in directives
        or not {"%m", "%b", "%B"}.intersection(directives)
    ):
        raise ValueError("Date format must specify a full year, month and day")

    source = value.strip()
    try:
        parsed = datetime.strptime(source, date_format).date()
    except ValueError as exc:
        raise ValueError("Invalid observation date for the configured format") from exc
    # strptime alone permits ambiguous short fields in compact numeric dates.
    if parsed.strftime(date_format).casefold() != source.casefold():
        raise ValueError("Observation date does not match the exact source format")
    return parsed


def parse_closing_units(
    value: str | None,
    *,
    decimal_separator: Literal[".", ","] = ".",
    thousands_separator: Literal[",", ".", " "] | None = None,
) -> Decimal:
    """Parse unsigned decimal text without inferring a locale or rounding.

    Grouping is opt-in. When present, each group after the first must
    contain exactly three digits. Only the integer part may be grouped.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Closing units must be supplied as nonempty text")
    if decimal_separator not in (".", ",") or thousands_separator not in (None, ",", ".", " "):
        raise ValueError("Unsupported numeric separator")
    if decimal_separator == thousands_separator:
        raise ValueError("Decimal and thousands separators must differ")

    integer, point, fraction = value.strip().partition(decimal_separator)
    if thousands_separator and thousands_separator in integer:
        grouping = rf"[0-9]{{1,3}}(?:{re.escape(thousands_separator)}[0-9]{{3}})+"
        if not re.fullmatch(grouping, integer):
            raise ValueError("Invalid thousands grouping in closing units")
        integer = integer.replace(thousands_separator, "")

    # Restrict source syntax before conversion. Decimal also accepts signs,
    # special values, exponents and underscores, which are not source digits.
    if not re.fullmatch(r"[0-9]+", integer) or (point and not re.fullmatch(r"[0-9]+", fraction)):
        raise ValueError("Expected unsigned closing units in the configured format")
    return Decimal(f"{integer}.{fraction}" if point else integer)


def parse_observation(
    *,
    fund_name: str | None,
    observation_date: str | None,
    closing_units: str | None,
    date_format: str = "%Y-%m-%d",
    decimal_separator: Literal[".", ","] = ".",
    thousands_separator: Literal[",", ".", " "] | None = None,
) -> ExtractionResult:
    """Build one validated observation or raise ValueError for invalid input."""
    return ExtractionResult(
        fund_name=parse_fund_name(fund_name),
        observation_date=parse_observation_date(observation_date, date_format=date_format),
        closing_units=parse_closing_units(
            closing_units,
            decimal_separator=decimal_separator,
            thousands_separator=thousands_separator,
        ),
    )
