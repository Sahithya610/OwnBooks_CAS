"""Benchmark the existing CAS PDF processing pipeline on synthetic fixtures.

Example (repository root)::

    python scripts/benchmark_cas_pipeline.py --runs 5 --warmups 1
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import cas_processor
from scripts.make_synthetic_cas import PASSWORD


FIXTURES = (
    "cas_demo",
    "cas_multi_page",
    "cas_multiple_folios",
    "cas_opening_balance",
    "cas_switch_transactions",
    "cas_password_protected",
)
STAGES = (
    "pdf_extraction",
    "parsing",
    "validation",
    "fund_matching",
    "transaction_analysis",
)


def _percentile95(values: list[float]) -> float:
    return sorted(values)[max(0, math.ceil(0.95 * len(values)) - 1)]


def _fixture_paths(name: str) -> tuple[Path, Path]:
    pdf = ROOT / "data" / "synthetic_cas" / f"{name}.pdf"
    expected = ROOT / "data" / "synthetic_cas" / f"{name}.expected.json"
    if not pdf.is_file() or not expected.is_file():
        raise FileNotFoundError(f"Missing synthetic fixture or expectation for {name}; run scripts/make_synthetic_cas.py")
    return pdf, expected


def _check_correctness(result: dict[str, Any], expected: dict[str, Any], fixture: str) -> None:
    actual = result["cas_data"]
    checks = {
        "scheme_count": len(actual["schemes"]),
        "transaction_count": sum(len(scheme["transactions"]) for scheme in actual["schemes"]),
        "is_valid": result["is_valid"],
    }
    wanted = {
        "scheme_count": expected["scheme_count"],
        "transaction_count": expected["transaction_count"],
        "is_valid": not expected.get("errors"),
    }
    if checks != wanted:
        raise AssertionError(f"{fixture} correctness mismatch: expected {wanted}, got {checks}")


def benchmark_fixture(name: str, runs: int = 5, warmups: int = 1) -> dict[str, Any]:
    if runs < 1 or warmups < 0:
        raise ValueError("runs must be positive and warmups must be nonnegative")
    pdf_path, expected_path = _fixture_paths(name)
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    password = PASSWORD if name == "cas_password_protected" else None
    stage_samples: dict[str, list[float]] = {stage: [] for stage in STAGES}

    original = {stage: getattr(cas_processor, attr) for stage, attr in {
        "pdf_extraction": "extract_text_from_pdf",
        "parsing": "parse_cas_text",
        "validation": "validate_cas",
        "fund_matching": "match_funds",
        "transaction_analysis": "analyze_transactions",
    }.items()}

    def invoke(measure_stages: bool):
        wrappers = {}
        for stage, function in original.items():
            def wrapped(*args, _stage=stage, _function=function, **kwargs):
                start = time.perf_counter()
                try:
                    return _function(*args, **kwargs)
                finally:
                    if measure_stages:
                        stage_samples[_stage].append(time.perf_counter() - start)
            wrappers[stage] = wrapped
        for stage, attr in {
            "pdf_extraction": "extract_text_from_pdf", "parsing": "parse_cas_text",
            "validation": "validate_cas", "fund_matching": "match_funds",
            "transaction_analysis": "analyze_transactions",
        }.items():
            setattr(cas_processor, attr, wrappers[stage])
        try:
            return cas_processor.process_cas_pdf(str(pdf_path), pdf_path.name, password=password)
        finally:
            for stage, attr in {
                "pdf_extraction": "extract_text_from_pdf", "parsing": "parse_cas_text",
                "validation": "validate_cas", "fund_matching": "match_funds",
                "transaction_analysis": "analyze_transactions",
            }.items():
                setattr(cas_processor, attr, original[stage])

    try:
        for _ in range(warmups):
            _check_correctness(invoke(False), expected, name)

        durations = []
        peaks = []
        for _ in range(runs):
            started = time.perf_counter()
            result = invoke(True)
            durations.append(time.perf_counter() - started)
            _check_correctness(result, expected, name)

            # Memory tracing is a separate pass so its overhead does not skew latency.
            tracemalloc.start()
            try:
                measured = invoke(False)
                _, peak = tracemalloc.get_traced_memory()
                peaks.append(peak)
            finally:
                tracemalloc.stop()
            _check_correctness(measured, expected, name)
    finally:
        for stage, attr in {
            "pdf_extraction": "extract_text_from_pdf", "parsing": "parse_cas_text",
            "validation": "validate_cas", "fund_matching": "match_funds",
            "transaction_analysis": "analyze_transactions",
        }.items():
            setattr(cas_processor, attr, original[stage])

    mean_time = statistics.mean(durations)
    return {
        "fixture": name,
        "runs": runs,
        "warmups": warmups,
        "expected_scheme_count": expected["scheme_count"],
        "expected_transaction_count": expected["transaction_count"],
        "correctness": "passed",
        "total_seconds": {
            "mean": mean_time, "median": statistics.median(durations),
            "min": min(durations), "max": max(durations),
            "p95": _percentile95(durations) if runs >= 2 else None,
        },
        "throughput_runs_per_second": 1 / mean_time if mean_time else None,
        "peak_python_memory_bytes": {"mean": statistics.mean(peaks), "max": max(peaks)},
        "stage_seconds_mean": {
            stage: statistics.mean(samples) if samples else None
            for stage, samples in stage_samples.items()
        },
        "stage_timing_note": "Stage wrappers add slight instrumentation overhead; memory is measured in a separate uninstrumented pass.",
    }


def run_benchmarks(fixtures=FIXTURES, runs=5, warmups=1) -> dict[str, Any]:
    return {
        "benchmark": "ownbooks_cas_pipeline",
        "version": 1,
        "results": [benchmark_fixture(name, runs, warmups) for name in fixtures],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5, help="measured runs per fixture")
    parser.add_argument("--warmups", type=int, default=1, help="unmeasured warm-up runs per fixture")
    parser.add_argument("--fixtures", nargs="+", choices=FIXTURES, default=list(FIXTURES))
    parser.add_argument("--output", type=Path, default=Path("benchmark-results/cas-pipeline.json"))
    args = parser.parse_args(argv)
    if args.runs < 1 or args.warmups < 0:
        parser.error("--runs must be positive and --warmups must be nonnegative")
    result = run_benchmarks(args.fixtures, args.runs, args.warmups)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(result['results'])} fixture results to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
