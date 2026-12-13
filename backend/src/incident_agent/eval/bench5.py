"""Seeded stress benchmark. Measure time without tracemalloc overhead."""
import json
import random
import statistics
import time
import tracemalloc
from pathlib import Path

from .priority import Signal
from .scale5 import solve

OUT = Path("docs/selector/phase5")


def fixture(n):
    rng = random.Random(57)
    items, scores, truth = [], {}, set()
    for i in range(n):
        k = str(i)
        p = rng.betavariate(1, 6)
        protected = rng.random() < .13
        items.append(Signal(k, rng.randint(100, 15000), .1, protected=protected,
                            dependency=rng.random() < .3))
        scores[k] = p
        if rng.random() < p:
            truth.add(k)
    return items, scores, truth


def measure(fn):
    times = []
    for _ in range(3):
        t = time.perf_counter_ns()
        result = fn()
        times.append((time.perf_counter_ns()-t)/1e6)
    tracemalloc.start()
    try:
        assert result == fn()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return result, statistics.median(times), peak


def benchmark():
    records = []
    for n in (18, 50, 100, 500, 1000, 5000, 10000):
        items, scores, truth = fixture(n)
        budget = sum(x.duration_ms for x in items)//4
        best = None
        for method in ("exact", "greedy", "dp", "hybrid", "auto"):
            if n > 18 and method == "exact":
                continue
            r, ms, peak = measure(lambda budget=budget, items=items, method=method, scores=scores: solve(items, scores, critical=True,
                                                algorithm=method, budget_ms=budget))
            if method == "exact":
                best = r.score
            records.append(dict(n=n, method=method, actual=r.algorithm, latency_ms=ms,
                                peak_bytes=peak, objective=r.score, budget_ms=budget,
                                selected_ms=r.ms, count=len(r.selected), deferred=len(r.deferred),
                                violation=r.ms > budget, critical_hits=len(truth.intersection(r.selected)),
                                critical_total=len(truth), gap=None if best is None else
                                (best-r.score)/abs(best)))
    return records


if __name__ == "__main__":
    (OUT/"scale.json").write_text(json.dumps(benchmark(), indent=2))
