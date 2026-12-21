import pytest

from scripts.benchmark_fund_matcher import benchmark_case, generate_dataset


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("matched", 5), ("unmatched", 0), ("mixed", 3)],
)
def test_generate_dataset_is_deterministic_and_has_expected_match_count(scenario, expected):
    first = generate_dataset(5, scenario)
    second = generate_dataset(5, scenario)

    assert first == second
    cas_data, reference_data, match_count = first
    assert len(cas_data["schemes"]) == 5
    assert len(reference_data) == 5
    assert match_count == expected


@pytest.mark.parametrize("size,scenario,expected", [(4, "matched", 4), (5, "mixed", 3), (3, "unmatched", 0)])
def test_benchmark_case_checks_actual_matcher_accuracy(size, scenario, expected):
    result = benchmark_case(size, scenario, runs=2)

    assert result["actual_matches"] == expected
    assert result["actual_unmatched"] == size - expected
    assert result["accuracy"] == 1.0
    assert result["accuracy_check"] == "passed"
    assert result["execution_seconds"]["mean"] > 0
    assert result["throughput_schemes_per_second"] > 0
    assert result["peak_python_memory_bytes"]["max"] > 0


@pytest.mark.parametrize("size,scenario", [(0, "matched"), (True, "matched"), (2, "bad")])
def test_generate_dataset_rejects_invalid_arguments(size, scenario):
    with pytest.raises(ValueError):
        generate_dataset(size, scenario)
