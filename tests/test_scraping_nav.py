"""Offline NAV contract and provider tests. No network or database needed."""

import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import Mock, call, create_autospec, patch
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.scraping.adapters import AdapterRegistry, NAVBatch, NAVResult
from app.scraping.adapters import mfnav
from app.scraping.enrich_schemes import _metadata, enrich
from app.scraping.fetcher import FetchResult, HTTPFetcher, UnsupportedContentTypeError

from app.scraping.models import ScrapeTarget
from app.scraping.persistence import ScrapePersistence
from app.scraping.worker import ScrapeWorker, ScrapeWorkerError


DAY = date(2026, 12, 18)
FETCHED = datetime(2026, 12, 19, 7, tzinfo=timezone.utc)
DATED = mfnav.date_url(DAY)
ROW = {"scheme_code": 100033, "scheme_name": "Example Fund", "nav": 980}


def response(body, url=DATED):
    return FetchResult(url, url, 200, "application/json", body, FETCHED, len(body.encode()), 0)


def page(**changes):
    body = dict(nav_date=DAY.isoformat(), data=[ROW], page=1, page_size=10000, total=1)
    body.update(changes)
    return response(json.dumps(body))


def setup_worker(url, provider):
    target = ScrapeTarget(id=uuid4(), website_url=url, domain="example.org", company_name="Test")
    registry = AdapterRegistry()
    registry.register(url, provider)
    fetcher = create_autospec(HTTPFetcher, instance=True)
    store = create_autospec(ScrapePersistence, instance=True)
    store.create_run.return_value = uuid4()
    store.save_results.return_value = "SUCCESS"
    return ScrapeWorker(fetcher, registry, store), target, fetcher, store


@pytest.mark.parametrize("method, media, allowed", [
    ("fetch_json", "application/json", True),
    ("fetch_json", "text/html", False),
    ("fetch", "application/json", False),
    ("fetch", "text/html", True),
])
def test_media_policies_without_network(method, media, allowed):
    body = b'{"nav":1.2300}' if media == "application/json" else b"<html></html>"

    def serve(request):
        assert request.headers["host"] == "example.org"
        assert request.headers["accept"].startswith(
            "application/json" if method == "fetch_json" else "text/html"
        )
        return httpx.Response(
            200, headers={"Content-Type": media}, stream=httpx.ByteStream(body),
        )

    with (
        patch("app.scraping.fetcher._resolve", return_value="93.184.216.34"),
        patch("app.scraping.fetcher.httpx.AsyncHTTPTransport", return_value=httpx.MockTransport(serve)),
    ):
        request = getattr(HTTPFetcher(), method)("https://example.org/data")
        if allowed:
            assert asyncio.run(request).content == body.decode()
        else:
            with pytest.raises(UnsupportedContentTypeError):
                asyncio.run(request)


@pytest.mark.parametrize("raw, expected", [
    ("Fund \u0080", "Fund €"),
    ("Fund \u0093Regular”", "Fund “Regular”"),
    ("\u0080\u0093Fund\u0093\u0080", "€“Fund“€"),
    ("निधि – Café “Growth” €", "निधि – Café “Growth” €"),
])
def test_scheme_name_repairs_only_known_artifacts(raw, expected):
    row = mfnav._Scheme(**dict(ROW, scheme_name=raw))
    assert _metadata(row)["scheme_name"] == expected
    assert row.scheme_name == raw and row.nav == ROW["nav"]


@pytest.mark.parametrize("name", ["Fund\u0080\u0081", "Fund\u0094", "\u0085Fund", "Fund\x00"])
def test_scheme_name_rejects_unrecognized_controls(name):
    with pytest.raises(ValueError, match="Invalid label"):
        _metadata(mfnav._Scheme(**dict(ROW, scheme_name=name)))


@pytest.mark.parametrize("name", ["", "   ", " N/A ", "unknown", "-", "null"])
def test_scheme_name_still_required(name):
    with pytest.raises(ValueError, match="Missing scheme name"):
        _metadata(mfnav._Scheme(**dict(ROW, scheme_name=name)))


@pytest.mark.parametrize("field", ["fund_house", "isin", "category", "sub_category"])
def test_scheme_repair_does_not_apply_to_other_metadata(field):
    with pytest.raises(ValueError, match="Invalid label"):
        _metadata(mfnav._Scheme(**ROW, **{field: "Value\u0093"}))


def test_repaired_and_clean_names_match_without_hiding_conflicts():
    raw = mfnav._Scheme(**dict(ROW, scheme_name="Fund \u0080", fund_house="Example AMC"))
    clean = raw.model_copy(update={"scheme_name": "Fund €"})
    rows = [(raw, FETCHED), (clean, FETCHED)]
    session = Mock()
    session.scalars.side_effect = [["100033"], []]
    result = enrich(session, rows)
    assert result["inserted"] == 1 and result["unresolved"] == []
    stored = session.add.call_args.args[0]
    assert stored.scheme_name == "Fund €" and stored.source_identifier == "100033"
    session.scalars.side_effect = [["100033"], [stored]]
    assert enrich(session, rows)["unchanged"] == 1
    other = raw.model_copy(update={"scheme_name": "Different \u0080"})
    session.scalars.side_effect = [["100033"], [stored]]
    report = enrich(session, [*rows, (other, FETCHED)])
    assert report["unresolved"] == [{"scheme_code": "100033", "reason": "conflicting_feed_rows"}]
    session.add.assert_called_once()


def test_metadata_enrichment_is_code_scoped_and_repeatable():
    fetcher = create_autospec(HTTPFetcher, instance=True)
    item = dict(ROW, fund_house="Example AMC", isin="Example ISIN",
                category="Example category", sub_category="Example subcategory")
    fetcher.fetch_json.side_effect = [
        response('{"latest_nav_date":"2026-12-18"}', mfnav.LATEST_URL),
        page(total=3, data=[item, item, dict(item, scheme_code=100034)]),
    ]
    rows = asyncio.run(mfnav.MFNAVProvider().metadata_rows(fetcher))
    session = Mock()
    session.scalars.side_effect = [["100033", "100035"], []]
    result = enrich(session, rows)
    session.add.assert_called_once()
    stored = session.add.call_args.args[0]
    assert (stored.source_name, stored.source_identifier) == ("MFNAV", "100033")
    assert stored.amc_name == item["fund_house"] and stored.isin == item["isin"]
    assert (stored.category, stored.sub_category) == (item["category"], item["sub_category"])
    assert result["duplicate_rows"] == 1 and result["inserted"] == 1
    assert result["unresolved"] == [{"scheme_code": "100035", "reason": "absent_from_latest_feed"}]
    session.scalars.side_effect = [["100033"], [stored]]
    assert enrich(session, rows)["unchanged"] == 1
    session.add.assert_called_once()
    session.commit.assert_not_called()

    conflicting = rows[0][0].model_copy(update={"fund_house": "Different label"})
    session.scalars.side_effect = [["100033"], [stored]]
    report = enrich(session, [*rows, (conflicting, FETCHED)])
    assert report["unresolved"][0]["reason"] == "conflicting_feed_rows"
    assert stored.amc_name == item["fund_house"]
    session.scalars.side_effect = [["100033"], [stored]]
    sparse = rows[0][0].model_copy(update={"fund_house": None})
    assert enrich(session, [(sparse, FETCHED)])["unresolved"][0]["reason"] == "missing_fund_house"
    assert stored.amc_name == item["fund_house"]


def test_latest_date_and_paginated_json_bypass_html(monkeypatch):
    monkeypatch.setattr(mfnav, "_PAGE_SIZE", 1)
    worker, target, fetcher, store = setup_worker(mfnav.LATEST_URL, mfnav.MFNAVProvider())
    first = page(total=2, page_size=1)
    fetcher.fetch_json.side_effect = [
        response('{"latest_nav_date":"2026-12-18"}', mfnav.LATEST_URL),
        response(first.content.replace("980", "980.5900123456")),
        page(page=2, total=2, page_size=1, data=[dict(ROW, scheme_code=100034)]),
    ]
    with patch("app.scraping.worker.HTMLParser") as parser:
        outcome = asyncio.run(worker.run(target, FETCHED))
        parser.assert_not_called()
    fetcher.fetch.assert_not_awaited()
    assert fetcher.fetch_json.await_args_list == [
        call(mfnav.LATEST_URL), call(DATED + "?page=1&page_size=1"),
        call(DATED + "?page=2&page_size=1"),
    ]
    assert outcome.status == "SUCCESS" and outcome.observation_count == 2
    store.save_results.assert_called_once()
    first_price, second_price = store.save_results.call_args.args[1]
    assert first_price == NAVResult(
        fund_name="Example Fund", closing_nav=Decimal("980.5900123456"),
        observation_date=DAY, scraped_at=FETCHED, source_name="MFNAV",
        source_identifier="100033", source_updated_at=None,
    )
    assert second_price.source_identifier == "100034"


@pytest.mark.parametrize("token", ["0", "0.0000", "1.1234567890"])
def test_reported_nav_is_preserved_in_complete_batch(token):
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    body = page(total=2, data=[ROW, dict(ROW, nav="NAV_TOKEN")]).content
    fetcher.fetch_json.return_value = response(body.replace('"NAV_TOKEN"', token))
    outcome = asyncio.run(worker.run(target, FETCHED))
    assert outcome.status == "SUCCESS" and outcome.observation_count == 2
    store.save_results.assert_called_once()
    first, second = store.save_results.call_args.args[1]
    assert first.closing_nav == Decimal(ROW["nav"])
    assert second.closing_nav.as_tuple() == Decimal(token).as_tuple()
    store.record_failure.assert_not_called()


@pytest.mark.parametrize("fields", [
    {}, {"closing_nav": None}, {"closing_nav": Decimal("-0.00000000001")},
    {"closing_nav": Decimal("NaN")}, {"closing_nav": Decimal("Infinity")},
    {"closing_nav": Decimal("-Infinity")}, {"closing_nav": 0.0},
])
def test_nav_result_rejects_missing_invalid_or_inexact_input(fields):
    with pytest.raises(ValidationError) as error:
        NAVResult(fund_name=ROW["scheme_name"], observation_date=DAY, scraped_at=FETCHED,
                  source_name="MFNAV", source_identifier=str(ROW["scheme_code"]), **fields)
    assert error.value.errors()[0]["loc"] == ("closing_nav",)


@pytest.mark.parametrize("bad", [
    page(data=[dict(ROW, nav=None)]), page(data=[{k: v for k, v in ROW.items() if k != "nav"}]),
    page(data=[dict(ROW, nav=-1)]), page(data=[dict(ROW, scheme_name=" ")]),
    page(data=[{"nav": 1}]), page(nav_date="2026-12-17"), page(page=2),
    page(total=2), response("not JSON"), response('{"data":[],"data":[]}'),
])
def test_invalid_source_never_reaches_persistence_as_success(bad):
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    fetcher.fetch_json.return_value = bad
    with pytest.raises(ScrapeWorkerError):
        asyncio.run(worker.run(target, FETCHED))
    store.save_results.assert_not_called()
    store.record_failure.assert_called_once()


def test_mfnav_second_page_diagnostics_are_bounded_and_redacted(monkeypatch, caplog):
    monkeypatch.setattr(mfnav, "_PAGE_SIZE", 2)
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    secret = "postgresql://sensitive-user:sensitive-password@private-host/db"
    fetcher.fetch_json.side_effect = [
        page(total=4, page_size=2, data=[ROW, ROW]),
        page(total=4, page_size=2, page=2, data=[
            ROW, dict(ROW, scheme_code=secret, scheme_name=None),
        ]),
    ]
    with pytest.raises(ScrapeWorkerError) as caught:
        asyncio.run(worker.run(target, FETCHED))
    diagnostic = caught.value.__cause__
    assert isinstance(diagnostic, mfnav.MFNAVValidationError)
    assert isinstance(diagnostic.__cause__, ValidationError)
    assert diagnostic.diagnostic == {
        "model": "_Page", "page": 2, "record_index": 1, "field": "scheme_code",
        "code": "int_type", "error_count": 2,
    }
    message = str(caught.value)
    assert "page=2 record_index=1 field=scheme_code code=int_type error_count=2" in message
    store.record_failure.assert_called_once_with(caught.value.run_id, message, response_code=None)
    store.save_results.assert_not_called()
    detail, = [json.loads(record.getMessage()) for record in caplog.records
               if "mfnav_validation_detail" in record.getMessage()]
    assert detail == dict(diagnostic.diagnostic, event="mfnav_validation_detail",
                          run_id=str(caught.value.run_id))
    for forbidden in ("sensitive-password", "private-host", ROW["scheme_name"], "input_value"):
        assert forbidden not in message + caplog.text


@pytest.mark.parametrize("bad_page, model, index, field, code", [
    (page(total="2"), "_Page", None, "total", "int_type"),
    (page(data=[dict(ROW, nav=-1)]), "NAVResult", 0, "closing_nav", "greater_than_equal"),
    (page(data=[dict(ROW, scheme_name=" ")]), "NAVResult", 0, "fund_name", "string_too_short"),
    (page(data=[{}]), "_Page", 0, "scheme_code", "missing"),
])
def test_mfnav_diagnostic_positions(bad_page, model, index, field, code):
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    fetcher.fetch_json.return_value = bad_page
    with pytest.raises(ScrapeWorkerError) as caught:
        asyncio.run(worker.run(target, FETCHED))
    detail = caught.value.__cause__.diagnostic
    assert (detail["model"], detail["page"], detail["record_index"]) == (model, 1, index)
    assert (detail["field"], detail["code"]) == (field, code)
    store.save_results.assert_not_called()
    store.record_failure.assert_called_once()


@pytest.mark.parametrize("token", ["-0.0000004000", "-123.456789012345678900"])
def test_only_rejected_scheme_is_reported_with_exact_nav(token, caplog):
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    name = "Example\r\nIncome\tFund " + "Growth " * 30
    body = page(total=3, data=[
        dict(ROW, scheme_name="Unrelated Prefix"),
        dict(ROW, scheme_code=100034, scheme_name=name, nav="NAV_TOKEN", other="private-extra"),
        dict(ROW, scheme_name="Unrelated Suffix"),
    ]).content
    fetcher.fetch_json.return_value = response(body.replace('"NAV_TOKEN"', token))
    with pytest.raises(ScrapeWorkerError) as caught:
        asyncio.run(worker.run(target, FETCHED))
    wrapped = caught.value.__cause__
    assert isinstance(wrapped.__cause__, ValidationError)
    detail = wrapped.diagnostic
    assert (detail["page"], detail["record_index"], detail["field"]) == (1, 1, "closing_nav")
    assert detail["scheme_code"] == 100034
    assert detail["scheme_name"] == " ".join(name.split())[:160]
    assert detail["nav_value"] == str(Decimal(token))
    event, = [json.loads(r.getMessage()) for r in caplog.records
              if "mfnav_validation_detail" in r.getMessage()]
    assert event == dict(detail, event="mfnav_validation_detail", run_id=str(caught.value.run_id))
    message = str(caught.value)
    assert f"nav_value={detail['nav_value']}" in message
    assert not any(s in message + caplog.text for s in ("Unrelated", "private-extra"))
    store.record_failure.assert_called_once_with(caught.value.run_id, message, response_code=None)
    store.save_results.assert_not_called()


@pytest.mark.parametrize("name", [
    "Authorization: Bearer hidden-value",
    "postgresql://user:hidden-value@host/db",
    "Example\x1b[31mhidden-value",
    "Example\u202ehidden-value",
    "API Key hidden-value",
    "hidden-value " + "Growth " * 30 + "password",
])
def test_bad_nav_redacts_unsafe_scheme_names(name, caplog):
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    fetcher.fetch_json.return_value = page(data=[dict(ROW, scheme_name=name, nav=-1)])
    with pytest.raises(ScrapeWorkerError) as caught:
        asyncio.run(worker.run(target, FETCHED))
    assert caught.value.__cause__.diagnostic["scheme_name"] == "[redacted]"
    assert "hidden-value" not in str(caught.value) + caplog.text + str(store.record_failure.call_args)
    store.save_results.assert_not_called()


def test_incomplete_second_page_discards_first(monkeypatch):
    monkeypatch.setattr(mfnav, "_PAGE_SIZE", 1)
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    fetcher.fetch_json.side_effect = [
        page(total=2, page_size=1), page(total=3, page_size=1, page=2),
    ]
    with pytest.raises(ScrapeWorkerError):
        asyncio.run(worker.run(target, FETCHED))
    store.save_results.assert_not_called()
    store.record_failure.assert_called_once()


def test_empty_day_uses_existing_failure_policy():
    worker, target, fetcher, store = setup_worker(DATED, mfnav.MFNAVProvider())
    fetcher.fetch_json.return_value = page(data=[], total=0)
    store.save_results.return_value = "FAILED"
    outcome = asyncio.run(worker.run(target, FETCHED))
    assert outcome.status == "FAILED" and outcome.observation_count == 0
    store.save_results.assert_called_once_with(outcome.run_id, [], response_code=200)


def test_another_provider_uses_same_worker_and_storage():
    price = NAVResult(
        fund_name="Example", observation_date=DAY, closing_nav=Decimal("12.50"),
        scraped_at=FETCHED, source_name="AMC", source_identifier="scheme-A",
    )

    class AnotherProvider:
        async def collect(self, *, website_url, fetcher):
            return NAVBatch(observations=(price, price), response_code=200)

    worker, target, _, store = setup_worker("https://example.org/nav", AnotherProvider())
    outcome = asyncio.run(worker.run(target, FETCHED))
    store.save_results.assert_called_once_with(outcome.run_id, [price, price], response_code=200)
    with pytest.raises(ValidationError):
        NAVResult.model_validate({**price.model_dump(), "closing_nav": 12.5})
