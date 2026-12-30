"""Read-only scheme and fund-house projections."""

from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.scraping.analytics import paginate, window_page
from app.scraping.models import FundScheme as S, NAVObservation as N


def schemes(db: Session, page: int, size: int, *, source_name=None, source_identifier=None,
            search=None, isin=None, amc_name=None, category=None, sub_category=None,
            sort_by="scheme_name", sort_order="asc", exact_amc=False):
    query = select(S.source_name, S.source_identifier, S.scheme_name, S.amc_name,
                   S.isin, S.category, S.sub_category, S.metadata_fetched_at)
    if source_name:
        query = query.where(S.source_name == source_name)
    if source_identifier:
        query = query.where(S.source_identifier == source_identifier)
    if search:
        query = query.where(S.scheme_name.icontains(search, autoescape=True))
    if exact_amc:
        query = query.where(S.amc_name == amc_name)
        amc_name = None
    for column, value in ((S.isin, isin), (S.amc_name, amc_name), (S.category, category),
                          (S.sub_category, sub_category)):
        if value:
            query = query.where(func.lower(column) == func.lower(value))
    key = {"scheme_name": S.scheme_name, "amc_name": S.amc_name, "category": S.category,
           "source_identifier": S.source_identifier}[sort_by]
    order = key.desc() if sort_order == "desc" else key.asc()
    return paginate(db, query.order_by(order.nulls_last(), S.source_name, S.source_identifier),
                    page, size)


LABELS = ("scheme_name", "amc_name", "isin", "category", "sub_category")


def cleaned(db, column):
    if db.get_bind().dialect.name == "postgresql":
        return func.nullif(func.regexp_replace(column, r"^\s+|\s+$", "", "g"), "")
    return func.nullif(func.trim(column, " \t\n\r\v\f"), "")


def percentage(part, total):
    return (Decimal(part) * 100 / total).quantize(Decimal("0.01")) if total else None


def amcs(db, page, size, source=None, name=None, search=None, sort_by="amc_name",
         sort_order="asc", exact=False):
    # Preaggregate prices so repeated collections cannot multiply scheme counts.
    nav = select(N.source_name, N.source_identifier, func.count().label("n"),
                 func.max(N.observation_date).label("latest")).where(N.run_status == "SUCCESS")
    inventory = select(func.count()).select_from(S)
    if source:
        nav = nav.where(N.source_name == source)
        inventory = inventory.where(S.source_name == source)
    total = db.scalar(inventory)
    n = nav.group_by(N.source_name, N.source_identifier).subquery()
    complete = and_(*(cleaned(db, getattr(S, key)).is_not(None) for key in LABELS))
    query = (select(S.source_name, S.amc_name, func.count().label("schemes"),
                    func.count(n.c.n).label("schemes_with_nav"),
                    func.coalesce(func.sum(n.c.n), 0).label("nav_observations"),
                    func.max(n.c.latest).label("latest_observation_date"),
                    func.count().filter(complete).label("complete"))
             .select_from(S).outerjoin(n, and_(S.source_name == n.c.source_name,
                                              S.source_identifier == n.c.source_identifier))
             .where(cleaned(db, S.amc_name).is_not(None)).group_by(S.source_name, S.amc_name))
    if source:
        query = query.where(S.source_name == source)
    if name:
        query = query.where(S.amc_name == name if exact else func.lower(S.amc_name) == func.lower(name))
    if search:
        query = query.where(S.amc_name.icontains(search, autoescape=True))
    key = query.selected_columns[sort_by]
    order = key.desc() if sort_order == "desc" else key.asc()

    def project(row):
        values = dict(row)
        values["metadata_completeness_percent"] = percentage(values.pop("complete"), row["schemes"])
        values["distribution_percent"] = percentage(row["schemes"], total)
        return values

    return window_page(db, query.order_by(order.nulls_last(), S.source_name, S.amc_name), page, size, project)


def categories(db, source, name, page, size):
    query = (select(S.category, func.count().label("schemes"))
             .where(S.source_name == source, S.amc_name == name)
             .group_by(S.category).order_by(func.count().desc(), S.category.asc().nulls_last()))
    return paginate(db, query, page, size)
