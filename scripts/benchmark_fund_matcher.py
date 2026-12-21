"""Repeatable, deterministic performance benchmark for the exact fund matcher.

Run from the repository root with::

    python scripts/benchmark_fund_matcher.py --runs 5 --output benchmark-results/fund-matcher.json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from app.services.fund_matcher import match_funds


DEFAULT_SIZES = (100, 500, 1000, 5000, 10000)
DEFAULT_RUNS = 5
SCENARIOS = ("matched", "unmatched", "mixed")


def generate_dataset(size: int, scenario: str) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Build valid, deterministic holdings and reference rows.

    ``mixed`` means the first half of holdings match and the remainder use
    identifiers absent from the reference set. Each scenario has ``size``
    reference rows and exactly ``size`` holdings.
    """
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise ValueError("size must be a positive integer")
    if scenario not in SCENARIOS:
        raise ValueError(f"scenario must be one of: {', '.join(SCENARIOS)}")

    references = [
        {"isin": f"INF{index:09d}", "nav": 10.0 + (index % 1000) / 100.0}
        for index in range(size)
    ]
    match_count = size if scenario == "matched" else 0 if scenario == "unmatched" else (size + 1) // 2
    schemes = []
    for index in range(size):
        if index < match_count:
            isin = references[index]["isin"]
        else:
            isin = f"CAS{index:09d}"
        schemes.append({
            "isin": isin,
            "scheme_name": f"Synthetic Scheme {index:05d}",
            "folio": f"FOL-{index % 17:02d}",
            "opening_units": 0.0,
            "closing_units": 0.0,
            "nav": 10.0,
            "valuation": 0.0,
            "transactions": [],
        })
    return {"schemes": schemes}, references, match_count


def _percentile_95(values: list[float]) -> float:
    ordered = sorted(values)
    # Nearest-rank percentile, stable for small repeat counts.
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def benchmark_case(size: int, scenario: str, runs: int = DEFAULT_RUNS) -> dict[str, Any]:
    """Measure repeated end-to-end calls to the public ``match_funds`` API."""
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        raise ValueError("runs must be a positive integer")
    cas_data, reference_data, expected_matches = generate_dataset(size, scenario)
    durations: list[float] = []
    peak_bytes: list[int] = []
    last_result = None

    for _ in range(runs):
        tracemalloc.start()
        started = time.perf_counter()
        try:
            last_result = match_funds(cas_data, reference_data=reference_data)
            durations.append(time.perf_counter() - started)
            _, peak = tracemalloc.get_traced_memory()
            peak_bytes.append(peak)
        finally:
            tracemalloc.stop()

    assert last_result is not None
    correct = (
        last_result["total_schemes"] == size
        and last_result["matched_count"] == expected_matches
        and last_result["unmatched_count"] == size - expected_matches
        and last_result["matched_count"] + last_result["unmatched_count"] == size
    )
    if not correct:
        raise RuntimeError(f"Matcher accuracy check failed for {scenario}/{size}")

    mean_seconds = statistics.mean(durations)
    return {
        "scenario": scenario,
        "schemes": size,
        "runs": runs,
        "expected_matches": expected_matches,
        "actual_matches": last_result["matched_count"],
        "actual_unmatched": last_result["unmatched_count"],
        "accuracy": 1.0,
        "accuracy_check": "passed",
        "execution_seconds": {
            "mean": mean_seconds,
            "median": statistics.median(durations),
            "p95": _percentile_95(durations),
            "min": min(durations),
            "max": max(durations),
        },
        "throughput_schemes_per_second": size / mean_seconds if mean_seconds else None,
        "peak_python_memory_bytes": {
            "mean": statistics.mean(peak_bytes),
            "max": max(peak_bytes),
        },
    }


def run_benchmarks(sizes=DEFAULT_SIZES, runs=DEFAULT_RUNS) -> dict[str, Any]:
    """Run all configured size and match-ratio combinations."""
    results = [benchmark_case(size, scenario, runs) for size in sizes for scenario in SCENARIOS]
    return {
        "benchmark": "ownbooks_exact_fund_matcher",
        "version": 1,
        "measurement": "time.perf_counter and tracemalloc; dataset construction excluded",
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="repetitions per case (default: 5)")
    parser.add_argument("--sizes", type=int, nargs="+", default=list(DEFAULT_SIZES), help="scheme counts")
    parser.add_argument("--output", type=Path, default=Path("benchmark-results/fund-matcher.json"), help="JSON output path")
    args = parser.parse_args(argv)
    if args.runs < 1 or any(size < 1 for size in args.sizes):
        parser.error("--runs and all --sizes values must be positive")

    payload = run_benchmarks(args.sizes, args.runs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(payload['results'])} benchmark cases to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
