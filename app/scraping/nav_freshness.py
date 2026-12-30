"""Source-specific market calendars and set-based NAV inventory queries."""

import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import get_args
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import and_, case, func, literal, select, union_all
from sqlalchemy.orm import Session

from app.scraping.analytics import paginate, window_page
from app.scraping.models import FundScheme as S, NAVObservation as N
from app.scraping.monitoring_schemas import Freshness


class PublicationPolicy(BaseModel):
    """Operators attest calendar coverage. Unknown calendars never generate alerts."""
    model_config = ConfigDict(extra="forbid")
    timezone: str
    publication: time
    holidays: set[date]
    valid_from: date
    valid_through: date
    grace_minutes: int = Field(ge=0, le=1440)
    stale_days: int = Field(default=3, ge=2, le=60)
    expected_funds: dict[str, str] = Field(default_factory=dict, max_length=200)

    def calendar(self, now: datetime):
        local = now.astimezone(ZoneInfo(self.timezone))
        if self.publication.tzinfo or self.valid_from > self.valid_through:
            raise ValueError("Invalid publication policy")
        today = local.date()
        if not self.valid_from <= today <= self.valid_through:
            return None

        def trading(day):
            return day.weekday() < 5 and day not in self.holidays

        cutoff = datetime.combine(today, self.publication, tzinfo=local.tzinfo)
        before = trading(today) and local < cutoff
        day = today - timedelta(days=1) if before else today
        dates = []
        for _ in range(366):
            if day < self.valid_from:
                break
            if trading(day):
                dates.append(day)
                if len(dates) > self.stale_days:
                    break
            day -= timedelta(days=1)
        if not dates:
            return None
        deadline = datetime.combine(dates[0], self.publication, tzinfo=local.tzinfo)
        return (today, dates[0], before, local < deadline + timedelta(minutes=self.grace_minutes),
                dates[-1] if len(dates) > self.stale_days else None)


def policies() -> dict[str, PublicationPolicy]:
    rules = TypeAdapter(dict[str, PublicationPolicy]).validate_json(
        os.getenv("SCRAPING_NAV_POLICIES", "{}"))
    if len(rules) > 32 or sum(len(p.expected_funds) for p in rules.values()) > 200:
        raise ValueError("Calendar or watchlist limit exceeded")
    return rules


def classify(day, calendar):
    today, expected, before, delayed, stale = calendar
    checks = [(day > today, "AVAILABLE"), (day == today, "RECENT")]
    if before:
        checks.append((day >= expected, "NOT_YET_EXPECTED"))
    checks.append((day >= expected, "RECENT"))
    if stale:
        checks.append((day <= stale, "STALE"))
    return case(*checks, else_="DELAYED" if delayed else "MISSING")


def filters(source=None, identifier=None, start=None, end=None):
    # The composite FK requires the matching run's status to equal run_status.
    yield N.run_status == "SUCCESS"
    if source:
        yield N.source_name == source
    if identifier:
        yield N.source_identifier == identifier
    if start:
        yield N.observation_date >= start
    if end:
        yield N.observation_date <= end


def _with_metadata(query, identity, amc_name):
    """A unique provider/code pair keeps historical row counts unchanged."""
    query = query.add_columns(
        S.scheme_name, S.amc_name, S.isin, S.category, S.sub_category, S.metadata_fetched_at,
    ).outerjoin(S, and_(S.source_name == identity.source_name,
                        S.source_identifier == identity.source_identifier))
    return query.where(S.amc_name == amc_name) if amc_name else query


def daily_rank():
    return func.row_number().over(
        partition_by=(N.source_name, N.source_identifier, N.observation_date),
        order_by=(N.scraped_at.desc(), N.id.desc()),
    ).label("daily_rank")


def history(db: Session, page: int, size: int, amc_name=None, granularity="raw", **params):
    query = _with_metadata(select(N.__table__).select_from(N), N, amc_name)
    if granularity == "daily":
        ranked = select(N.id, daily_rank()).where(*filters(**params)).subquery()
        query = query.join(ranked, ranked.c.id == N.id).where(ranked.c.daily_rank == 1)
    else:
        query = query.where(*filters(**params))
    query = query.order_by(N.observation_date.desc(), N.scraped_at.desc(), N.id.desc())
    return (window_page if granularity == "daily" else paginate)(db, query, page, size)


def inventory(now: datetime, rules: dict[str, PublicationPolicy], source=None, identifier=None,
              start=None, end=None, amc_name=None, as_of_date=None):
    """Rank by valuation date, then retrieval time. Keep every snapshot in the count."""
    key = (N.source_name, N.source_identifier)
    ranked = select(
        *key, N.fund_name, N.observation_date, N.closing_nav, N.scraped_at, N.source_updated_at,
        func.count().over(partition_by=key).label("observation_count"),
        daily_rank(),
    ).where(*filters(source, identifier, end=as_of_date)).cte("ranked_nav")
    r = ranked.c
    order = dict(partition_by=(r.source_name, r.source_identifier), order_by=r.observation_date.desc())
    daily = select(ranked, func.lead(r.observation_date, type_=r.observation_date.type).over(**order).label("previous_observation_date"),
                   func.lead(r.closing_nav, type_=r.closing_nav.type).over(**order).label("previous_nav"),
                   func.row_number().over(**order).label("latest")).where(r.daily_rank == 1).cte("daily_nav")
    d = daily.c
    rows = select(d.source_name, d.source_identifier, d.fund_name, d.observation_date, d.closing_nav,
                  d.scraped_at, d.source_updated_at, d.observation_count,
                  d.previous_observation_date, d.previous_nav).where(d.latest == 1)
    # A small explicit inventory lets an operator track never-observed instruments.
    watch = [select(literal(name).label("source_name"), literal(code).label("source_identifier"),
                    literal(fund).label("fund_name"))
             for name, policy in rules.items() if not source or source == name
             for code, fund in policy.expected_funds.items() if not identifier or identifier == code]
    if watch:
        expected = union_all(*watch).cte("watched")
        w = expected.c
        absent = select(w.source_name, w.source_identifier, w.fund_name,
                        literal(None), literal(None), literal(None), literal(None), literal(0), literal(None), literal(None)
                        ).where(~select(1).select_from(ranked).where(
                            r.source_name == w.source_name, r.source_identifier == w.source_identifier).exists())
        rows = rows.union_all(absent)
    funds = rows.cte("funds")
    f = funds.c
    categories, dates = [], []
    for name, rule in rules.items():
        calendar = rule.calendar(now)
        if calendar:
            categories.append((f.source_name == name, classify(f.observation_date, calendar)))
            dates.append((f.source_name == name, calendar[1]))
    fallback = case((f.observation_date.is_not(None), "AVAILABLE"))
    status = case(*categories, else_=fallback) if categories else fallback
    expected_date = case(*dates) if dates else literal(None)
    query = select(funds, status.label("freshness"), expected_date.label("expected_date")).select_from(funds)
    query = _with_metadata(query, f, amc_name)
    if start:
        query = query.where(f.observation_date >= start)
    if end:
        query = query.where(f.observation_date <= end)
    return query.subquery()


def changes(current: Decimal | None, previous: Decimal | None):
    """Signed price movement. Round only the percentage, never the stored NAV."""
    if current is None or previous is None:
        return None, None
    with localcontext() as ctx:
        ctx.prec = 60
        delta = current - previous
        percent = None if previous == 0 else (delta * 100 / previous).quantize(
            Decimal("0.000001"), rounding=ROUND_HALF_EVEN
        )
        return delta, percent


def latest(db: Session, now: datetime, page: int, size: int, freshness=None, as_of_date=None, **params):
    funds = inventory(now, {} if as_of_date else policies(), as_of_date=as_of_date, **params)
    query = select(funds)
    if freshness:
        query = query.where(funds.c.freshness == freshness)

    def project(row):
        row["absolute_change"], row["percentage_change"] = changes(row["closing_nav"], row["previous_nav"])
        row.update(current_nav=row["closing_nav"], current_observation_date=row["observation_date"],
                   as_of_date=as_of_date, exact_match=row["observation_date"] == as_of_date if as_of_date else None)
        return row

    return window_page(db, query.order_by(funds.c.source_name, funds.c.source_identifier), page, size, project)


def counts(db: Session, now: datetime, **params) -> dict[str, int]:
    funds = inventory(now, policies(), **params)
    result = dict.fromkeys(get_args(Freshness), 0)
    for status, count in db.execute(select(funds.c.freshness, func.count()).group_by(funds.c.freshness)):
        result[status or "UNAVAILABLE"] = count
    return dict(result, total=sum(result.values()))
