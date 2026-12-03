"""Evaluation and reproducible fault-injection harness."""

from __future__ import annotations

from typing import Any

__all__ = [
    "SCENARIOS",
    "BenchmarkComparisonReport",
    "EvalResult",
    "FaultTelemetryServer",
    "ScenarioBenchmarkMetrics",
    "evaluate_scenario",
    "run_benchmark_comparison",
]


def __getattr__(name: str) -> Any:
    if name in ("SCENARIOS", "EvalResult", "FaultTelemetryServer", "evaluate_scenario"):
        from . import fault_injection

        return getattr(fault_injection, name)
    if name in ("BenchmarkComparisonReport", "ScenarioBenchmarkMetrics", "run_benchmark_comparison"):
        from . import benchmark

        return getattr(benchmark, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
