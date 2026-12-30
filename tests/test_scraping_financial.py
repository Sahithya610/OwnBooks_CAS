"""Offline financial API and sync contracts using the monitoring suite's isolated fixtures."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.scraping import enrich_schemes as sync
from app.scraping.adapters.mfnav import LATEST_URL, MFNAVProvider, _Scheme
from app.scraping.models import FundScheme, MetadataSync, NAVObservation
from app.scraping.nav_freshness import changes
from app.scraping.run_scheduler import SnapshotSync
from tests.test_scraping_monitoring import BASE, NOW, reports, run, target
from tests.test_scraping_nav import FETCHED, ROW, page, response


@pytest.mark.parametrize("status,completion", [
    ("RUNNING", NOW), ("SUCCESS", None), ("PARTIAL", None), ("FAILED", None),
])
def test_sync_completion_matches_status(reports, status, completion):
    with pytest.raises(IntegrityError, match="ck_metadata_sync_completion"):
        with reports[1].begin() as db:
            db.add(MetadataSync(source_name="MFNAV", started_at=NOW, status=status,
                                completed_at=completion))


def test_sync_invalid_status(reports):
    # An unknown status also violates the lifecycle rule. Check the status
    # constraint independently of the database's constraint evaluation order.
    assert "ck_metadata_sync_status" in {c.name for c in MetadataSync.__table__.constraints}
    with pytest.raises(IntegrityError, match="ck_metadata_sync_(status|completion)"):
        with reports[1].begin() as db:
            db.add(MetadataSync(source_name="MFNAV", started_at=NOW, status="UNKNOWN"))


@pytest.mark.parametrize("counter", [
    "feed_record_count", "inserted", "updated", "unchanged", "unresolved_count",
])
def test_sync_negative_counter(reports, counter):
    with pytest.raises(IntegrityError, match="ck_metadata_sync_counts"):
        with reports[1].begin() as db:
            db.add(MetadataSync(source_name="MFNAV", started_at=NOW, status="RUNNING",
                                **{counter: -1}))


def test_sync_completion_before_start(reports):
    with pytest.raises(IntegrityError, match="ck_metadata_sync_timestamps"):
        with reports[1].begin() as db:
            db.add(MetadataSync(source_name="MFNAV", started_at=NOW, status="SUCCESS",
                                completed_at=NOW - timedelta(seconds=1)))


@pytest.mark.parametrize("status", ["RUNNING", "SUCCESS", "PARTIAL", "FAILED"])
def test_sync_valid_boundaries(reports, status):
    with reports[1].begin() as db:
        row = MetadataSync(source_name="MFNAV", started_at=NOW, status=status,
                           completed_at=None if status == "RUNNING" else NOW,
                           unresolved_count=2 if status == "PARTIAL" else 0)
        db.add(row)
        db.flush()
        assert row.feed_record_count == row.inserted == row.updated == row.unchanged == 0
    url = BASE + "metadata-syncs"
    day = NOW.date().isoformat()
    result = reports[0].get(url, params=dict(source_name="MFNAV", status=status,
                                            start_date=day, end_date=day)).json()
    item, = result["items"]
    assert item["id"] == str(row.id) and item["status"] == status
    assert item["duration"] == (None if status == "RUNNING" else 0)
    assert item["completed_at"] == (None if status == "RUNNING" else item["started_at"])
    assert item["unresolved_count"] == row.unresolved_count
    assert reports[0].get(url + "?source_name=Other").json()["total"] == 0
    assert reports[0].get(url + "?end_date=2026-12-28").json()["total"] == 0
    assert reports[0].get(url + "?start_date=2026-12-30").json()["total"] == 0


def scheme(code, source="Feed", amc="Feed AMC", isin="ABC"):
    return FundScheme(source_name=source, source_identifier=code, scheme_name="Example Fund " + code,
                      amc_name=amc, isin=isin, category="Equity", sub_category="Index",
                      metadata_fetched_at=NOW)


def test_search_filters_order_pages_and_provider_identity(reports):
    http, sessions, _ = reports
    with sessions.begin() as db:
        db.add_all([scheme("a"), scheme("b"), scheme("a", "Other")])
    url = BASE + "schemes"
    params = dict(source_name="Feed", search="PLE fu", category="equity", sub_category="INDEX",
                  amc_name="feed amc", isin="abc", sort_by="source_identifier", sort_order="desc",
                  page_size=1)
    result = http.get(url, params=params).json()
    assert (result["total"], result["total_pages"], result["items"][0]["source_identifier"]) == (2, 2, "b")
    assert http.get(url, params=dict(params, page=2)).json()["items"][0]["source_identifier"] == "a"
    assert http.get(url, params=dict(params, source_identifier="b")).json()["total"] == 1
    for key in ("search", "isin", "amc_name", "category", "sub_category", "source_name"):
        assert http.get(url, params={key: "%"}).json()["items"] == []
    assert http.get(url + "/a").status_code == 409
    assert http.get(url + "/a?source_name=Other").json()["source_name"] == "Other"
    assert http.get(url + "/missing").status_code == 404
    assert http.get(BASE + "amcs/Feed%20AMC").status_code == 409


@pytest.mark.parametrize("suffix", ["schemes?page=0", "schemes?page_size=101", "schemes?sort_by=price",
                                    "amcs?sort_order=invalid", "data-quality?search=bad",
                                    "nav?view=latest&granularity=daily", "nav?granularity=hourly",
                                    "nav?view=history&as_of_date=2026-12-28"])
def test_invalid_filters(reports, suffix):
    assert reports[0].get(BASE + suffix).status_code == 422


@pytest.mark.parametrize("now,prior,absolute,percent", [
    ("100", "0", "100", None), ("0", "100", "-100", "-100"), ("0", "0", "0", None),
    ("100", "50", "50", "100"), ("1.0000000001", "1", "0.0000000001", "0"),
    ("4", "3", "1", "33.333333"),
])
def test_decimal_movements(now, prior, absolute, percent):
    assert changes(Decimal(now), Decimal(prior)) == (Decimal(absolute), Decimal(percent) if percent else None)
    assert changes(Decimal(now), None) == (None, None)


def prices(sessions):
    with sessions.begin() as db:
        t = target(db)
        first, second = run(db, t, "SUCCESS", 3), run(db, t, "SUCCESS", 2)
        run(db, t, "FAILED", 1)
        db.add(scheme("a"))
        for i, (day, price, job) in enumerate([(26, "50", first), (29, "80", first),
                                                (29, "90", second), (29, "100", second)], 1):
            db.add(NAVObservation(id=UUID(int=i), scrape_run_id=job.id, fund_name="Example Fund",
                                  source_name="Feed", source_identifier="a", observation_date=date(2026, 12, day),
                                  closing_nav=Decimal(price), scraped_at=NOW - timedelta(hours=1 if job is first else 0)))


def test_daily_raw_latest_as_of_and_tied_retrievals(reports):
    http, sessions, _ = reports
    prices(sessions)
    url = BASE + "nav?source_name=Feed&source_identifier=a"
    assert http.get(url).json()["total"] == 4
    assert http.get(url + "&granularity=raw&start_date=2026-12-29").json()["total"] == 3
    days = http.get(url + "&granularity=daily").json()
    assert days["total"] == 2 and [Decimal(i["closing_nav"]) for i in days["items"]] == [100, 50]
    assert http.get(url + "&granularity=daily&end_date=2026-12-28").json()["total"] == 1
    row, = http.get(url + "&view=latest").json()["items"]
    assert row["observation_count"] == 4 and row["previous_observation_date"] == "2026-12-26"
    assert [Decimal(row[k]) for k in ("current_nav", "previous_nav", "absolute_change", "percentage_change")] == [
        100, 50, 50, 100]
    assert row["isin"] == "ABC" and row["amc_name"] == "Feed AMC"
    early, = http.get(url + "&as_of_date=2026-12-28").json()["items"]
    assert early["exact_match"] is False and early["current_observation_date"] == "2026-12-26"
    assert early["previous_nav"] is early["percentage_change"] is early["absolute_change"] is None
    assert http.get(url + "&as_of_date=2026-12-29").json()["items"][0]["exact_match"] is True
    assert http.get(url + "&as_of_date=2026-12-25").json()["total"] == 0


def test_amc_and_quality_review_groups(reports):
    http, sessions, _ = reports
    prices(sessions)
    with sessions.begin() as db:
        db.add_all([scheme("b"), scheme("c", amc="feed AMC", isin="abc"),
                    scheme("d", amc="Feed  AMC", isin="  ")])
    summary, = http.get(BASE + "amcs?sort_by=nav_observations&sort_order=desc&page_size=1").json()["items"]
    assert summary["schemes"] == 2 and summary["schemes_with_nav"] == 1
    assert summary["nav_observations"] == 4 and Decimal(summary["distribution_percent"]) == 50
    detail = http.get(BASE + "amcs/Feed%20AMC?page_size=1").json()
    assert detail["associated_schemes"]["total_pages"] == 2
    assert detail["category_distribution"]["items"] == [{"category": "Equity", "schemes": 2}]
    assert http.get(BASE + "amcs/missing").status_code == 404
    report = http.get(BASE + "data-quality").json()
    assert report["missing"]["isin"] == report["blank"]["isin"] == 1
    assert report["repeated_isins_within_amc"] == report["repeated_isins_across_amcs"] == 1
    assert report["duplicate_isins"]["items"][0]["schemes"] == 3
    group, = report["amc_variations"]["items"]
    assert group["case_variation"] and group["whitespace_variation"]
    assert report["repeated_retrievals"] == report["duplicate_snapshot_rows"] == 1
    assert report["schemes_without_nav"] == 3 and report["failed_collection_runs"] == 1
    assert Decimal(report["coverage_percent"]["isin"]) == 75
    assert "integrity_violation" not in report["indicators"]


def test_sync_new_changed_absent_sparse_and_conflict(reports):
    _, sessions, _ = reports
    row = _Scheme(**ROW, fund_house="Example AMC", isin="ABC", scheme_category="Equity")
    other = row.model_copy(update={"scheme_code": 100034})
    rows = [(row, FETCHED), (other, FETCHED)]
    assert sync.synchronize(sessions, rows)["inserted"] == 2
    assert sync.synchronize(sessions, rows)["unchanged"] == 2
    assert sync.synchronize(sessions, rows, interval=timedelta(hours=24)) is None
    sparse = row.model_copy(update={"isin": None, "scheme_category": "Changed"})
    result = sync.synchronize(sessions, [(sparse, NOW)])
    assert result["updated"] == 1 and result["unresolved"][0]["reason"] == "absent_from_latest_feed"
    conflict = row.model_copy(update={"isin": "DEF"})
    result = sync.synchronize(sessions, [(conflict, NOW), (other, NOW)])
    assert result["unresolved"] == [{"scheme_code": "100033", "reason": "isin_conflict"}]
    with sessions() as db:
        item = db.scalar(select(FundScheme).where(FundScheme.source_identifier == "100033"))
        assert item.isin == "ABC" and item.category == "Changed"
        assert sorted(db.scalars(select(MetadataSync.status))) == ["PARTIAL", "PARTIAL", "SUCCESS", "SUCCESS"]
        assert db.scalar(select(NAVObservation.id)) is None
        expected = list(db.scalars(select(MetadataSync).where(MetadataSync.status == "PARTIAL")
                                   .order_by(MetadataSync.started_at.desc(), MetadataSync.id.desc())))
    for number, attempt in enumerate(expected, 1):
        result = reports[0].get(BASE + "metadata-syncs", params={
            "status": "PARTIAL", "page_size": 1, "page": number,
        }).json()
        assert result["total"] == result["total_pages"] == 2
        item, = result["items"]
        assert item["id"] == str(attempt.id)
        assert item["error_summary"] == attempt.error_summary
        assert item["duration"] == (attempt.completed_at - attempt.started_at).total_seconds()
        for key in ("feed_record_count", "inserted", "updated", "unchanged", "unresolved_count"):
            assert item[key] == getattr(attempt, key)


def test_failed_transaction_retains_only_sanitized_audit(reports, monkeypatch):
    _, sessions, _ = reports

    def fail(db, rows, **kwargs):
        db.add(scheme("a"))
        db.flush()
        raise RuntimeError("private details")

    monkeypatch.setattr(sync, "enrich", fail)
    with pytest.raises(RuntimeError):
        sync.synchronize(sessions, [(_Scheme(**ROW), FETCHED)])
    with sessions() as db:
        assert db.scalar(select(FundScheme.id)) is None
        log = db.scalars(select(MetadataSync)).one()
        assert log.status == "FAILED" and log.inserted == 0 and log.completed_at
        assert "private" not in log.error_summary


def test_abandoned_sync_recovery_and_ownership_loss(reports):
    _, sessions, _ = reports
    with sessions.begin() as db:
        db.add(MetadataSync(source_name="MFNAV", status="RUNNING", started_at=FETCHED))
    rows = [(_Scheme(**ROW, fund_house="Example AMC"), NOW)]
    assert sync.synchronize(sessions, rows, owner=Mock(is_owned=False)) is None
    assert sync.synchronize(sessions, rows)["inserted"] == 1
    with sessions() as db:
        lost = db.scalars(select(MetadataSync).where(MetadataSync.status == "FAILED")).one()
        assert lost.error_summary == "Interrupted" and lost.completed_at


def test_scheduler_reuses_complete_snapshot_and_coalesces(reports, monkeypatch):
    _, sessions, _ = reports
    monkeypatch.setattr("app.scraping.run_scheduler.get_scraping_database", lambda: Mock(sessions=sessions))
    service = SnapshotSync(24)
    service.guard = Mock(is_owned=True)
    provider = MFNAVProvider(on_snapshot=service.offer)
    fetcher = Mock(fetch_json=AsyncMock(side_effect=[
        response('{"latest_nav_date":"2026-12-18"}', LATEST_URL),
        page(data=[dict(ROW, fund_house="Example AMC")]),
    ]))

    async def exercise():
        batch = await provider.collect(website_url=LATEST_URL, fetcher=fetcher)
        assert len(batch.observations) == 1 and fetcher.fetch_json.await_count == 2
        task = service.task
        service.offer([])
        assert task is service.task
        await task
        await service.drain()
        service.offer([])
        assert service.task is task

    asyncio.run(exercise())
    with sessions() as db:
        assert db.scalars(select(MetadataSync.status)).one() == "SUCCESS"
        assert db.scalars(select(FundScheme.source_identifier)).one() == str(ROW["scheme_code"])
