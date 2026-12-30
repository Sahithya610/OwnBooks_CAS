"""Bounded, inventory-wide quality reports. Suspected variants are never merged."""

from sqlalchemy import String, and_, cast, func, or_, select

from app.scraping.analytics import paginate
from app.scraping.models import FundScheme as S, NAVObservation as N, ScrapeRun as R
from app.scraping.scheme_queries import LABELS, cleaned, percentage


def _isin_groups(db):
    isin = func.upper(cleaned(db, S.isin))
    amc = cleaned(db, S.amc_name)
    grouped = (select(isin.label("isin"), amc.label("amc"), func.count().label("n"))
               .where(isin.is_not(None)).group_by(isin, amc).subquery())
    g = grouped.c
    return (select(g.isin, func.sum(g.n).label("schemes"), func.count(g.amc).label("distinct_amcs"),
                   (func.count().filter(and_(g.amc.is_not(None), g.n > 1)) > 0).label("within_amc"),
                   (func.count(g.amc) > 1).label("across_amcs"),
                   func.coalesce(func.sum(g.n).filter(g.amc.is_(None)), 0).label("missing_amc"))
            .group_by(g.isin).having(func.sum(g.n) > 1))


def _variants(db):
    # Normalize only the distinct labels. Return representative endpoints of
    # each candidate group rather than unbounded arrays of scheme names.
    names = select(S.amc_name.label("name")).where(cleaned(db, S.amc_name).is_not(None)).distinct().subquery()
    label = names.c.name
    if db.get_bind().dialect.name == "postgresql":
        spaces = func.regexp_replace(label, r"\s+", "", "g")
        key = func.regexp_replace(func.lower(spaces), "[[:punct:]]", "", "g")
    else:
        spaces = label
        for char in " \t\r\n":
            spaces = func.replace(spaces, char, "")
        key = func.lower(spaces)
        for char in ".-,&()/":
            key = func.replace(key, char, "")
    return (select(key.label("comparison_key"), func.count().label("spellings"),
                   func.min(label).label("first_label"), func.max(label).label("last_label"),
                   (func.count(func.lower(label).distinct()) < func.count()).label("case_variation"),
                   (func.count(spaces.distinct()) < func.count()).label("whitespace_variation"))
            .group_by(key).having(func.count() > 1).order_by(key))


def report(db, page, size):
    labels = {key: getattr(S, key) for key in LABELS}
    stats = db.execute(select(
        func.count().label("total"), func.count(cleaned(db, S.amc_name).distinct()).label("amcs"),
        *(func.count().filter(cleaned(db, col).is_(None)).label(k) for k, col in labels.items()),
        *(func.count().filter(and_(col.is_not(None), cleaned(db, col).is_(None))).label("blank_" + k)
          for k, col in labels.items()),
    )).mappings().one()
    total = stats["total"]
    missing = {key: stats[key] for key in labels}
    blank = {key: stats["blank_" + key] for key in labels}
    duplicate_codes = (select(S.source_name, S.source_identifier)
                       .group_by(S.source_name, S.source_identifier).having(func.count() > 1))
    duplicates = db.scalar(select(func.count()).select_from(duplicate_codes.subquery()))
    groups = _isin_groups(db).subquery()
    within, across = db.execute(select(
        func.count().filter(groups.c.within_amc), func.count().filter(groups.c.across_amcs)
    ).select_from(groups)).one()
    isins = paginate(db, select(groups).order_by(groups.c.isin), page, size)
    variants = paginate(db, _variants(db), page, size)

    identity = and_(S.source_name == N.source_name, S.source_identifier == N.source_identifier)
    nonfinite = cast(N.closing_nav, String).in_(("NaN", "Infinity", "-Infinity"))
    invalid = or_(R.id.is_(None), R.status != "SUCCESS", N.run_status != "SUCCESS")
    nav = db.execute(select(
        func.count().label("total_nav_observations"),
        func.count().filter(S.id.is_(None)).label("unlinked_nav"),
        func.count().filter(or_(cleaned(db, N.source_identifier).is_(None),
                                cleaned(db, N.source_name).is_(None))).label("missing_nav_identifiers"),
        func.count().filter(and_(N.closing_nav < 0, ~nonfinite)).label("negative_nav"),
        func.count().filter(nonfinite).label("nonfinite_nav"),
        func.count().filter(invalid).label("invalid_run_links"),
        func.max(N.observation_date).filter(~invalid).label("latest_observation_date"),
    ).select_from(N).outerjoin(S, identity).outerjoin(R, R.id == N.scrape_run_id)).mappings().one()
    absent = db.scalar(select(func.count()).select_from(S).where(
        ~select(N.id).where(identity, N.run_status == "SUCCESS").exists()))
    failed = db.scalar(select(func.count()).select_from(R).where(R.status == "FAILED"))

    # Per identity/date, k distinct runs imply k-1 additional retrievals.
    # Only rows beyond that first row per run are snapshot duplicate candidates.
    repeated = (select(func.count().label("n"), func.count(N.scrape_run_id.distinct()).label("runs"))
                .group_by(N.source_name, N.source_identifier, N.observation_date)
                .having(func.count() > 1).subquery())
    days, retrievals, extras = db.execute(select(
        func.count(), func.coalesce(func.sum(repeated.c.runs - 1), 0),
        func.coalesce(func.sum(repeated.c.n - repeated.c.runs), 0)
    ).select_from(repeated)).one()
    observations = nav["total_nav_observations"]
    coverage = {key: percentage(total - missing[key], total) for key in labels}
    coverage["nav_linkage"] = percentage(observations - nav["unlinked_nav"], observations)
    indicators = []
    if not total or not observations:
        indicators.append("empty_inventory_or_history")
    if duplicates or any(nav[k] for k in ("negative_nav", "nonfinite_nav", "invalid_run_links")):
        indicators.append("integrity_violation")
    if any(missing.values()) or absent or nav["unlinked_nav"] or nav["missing_nav_identifiers"]:
        indicators.append("coverage_gap")
    if extras or isins["total"] or variants["total"]:
        indicators.append("review_candidates")
    return dict(total_schemes=total, total_amcs=stats["amcs"], **nav, missing=missing, blank=blank,
                duplicate_provider_identifiers=duplicates, duplicate_isins=isins,
                repeated_isins_within_amc=within, repeated_isins_across_amcs=across,
                amc_variations=variants, repeated_valuation_groups=days, repeated_retrievals=retrievals,
                duplicate_snapshot_rows=extras, failed_collection_runs=failed,
                schemes_without_nav=absent, coverage_percent=coverage, indicators=indicators)
