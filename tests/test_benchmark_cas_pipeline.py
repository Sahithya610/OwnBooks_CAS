import json

import pytest

from scripts.benchmark_cas_pipeline import FIXTURES, benchmark_fixture, run_benchmarks


@pytest.mark.parametrize("fixture", FIXTURES)
def test_benchmark_fixture_checks_existing_expected_counts(fixture):
    result = benchmark_fixture(fixture, runs=1, warmups=0)

    expected_path = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "data" / "synthetic_cas" / f"{fixture}.expected.json"
    )
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    assert result["correctness"] == "passed"
    assert result["expected_scheme_count"] == expected["scheme_count"]
    assert result["expected_transaction_count"] == expected["transaction_count"]
    assert result["total_seconds"]["mean"] > 0
    assert result["peak_python_memory_bytes"]["max"] > 0


def test_run_benchmarks_returns_structured_fixture_results():
    result = run_benchmarks(fixtures=["cas_demo"], runs=2, warmups=1)

    assert result["benchmark"] == "ownbooks_cas_pipeline"
    assert len(result["results"]) == 1
    case = result["results"][0]
    assert case["total_seconds"]["p95"] >= case["total_seconds"]["min"]
    assert case["throughput_runs_per_second"] > 0
    assert set(case["stage_seconds_mean"]) == {
        "pdf_extraction", "parsing", "validation", "fund_matching", "transaction_analysis"
    }


@pytest.mark.parametrize("runs,warmups", [(0, 1), (1, -1)])
def test_benchmark_fixture_rejects_invalid_repeat_counts(runs, warmups):
    with pytest.raises(ValueError):
        benchmark_fixture("cas_demo", runs=runs, warmups=warmups)
