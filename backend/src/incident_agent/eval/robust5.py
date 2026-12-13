"""Policy stress only, fixed scores, no model fitting or access to assessment."""
import json
from dataclasses import replace

from .bench5 import OUT, fixture
from .scale5 import solve


def stress():
    items, scores, truth = fixture(100)
    items = [replace(t, runs=100, defects=5, service_risk=True) for t in items]
    cap = sum(t.duration_ms for t in items)//4
    cases = {
        "control": {},
        "unknown_service": dict(service_risk=False),
        "dependency_added": dict(dependency=True),
        "cold": dict(runs=0, defects=0),
        "sparse": dict(runs=2, defects=0),
        "missing_duration": dict(duration_ms=None),
        "high_flakes": dict(flakes=80),
        "incomplete": dict(runs=None, defects=None, flakes=None),
        "unseen_ids": {},
        "rare_positives": {},
        "duration_shift": {},
    }
    result = {}
    for name, change in cases.items():
        suite = [replace(t, **change) if i % 2 == 0 else t for i, t in enumerate(items)]
        if name == "duration_shift":
            suite = [replace(t, duration_ms=2*t.duration_ms) for t in suite]
        predictions = dict(scores)
        if name == "unseen_ids":
            predictions.pop(suite[0].test_id)
        labels = set(sorted(truth)[::5]) if name == "rare_positives" else truth
        plan = solve(suite, predictions, critical=True, budget_ms=cap)
        result[name] = dict(hits=len(labels.intersection(plan.selected)), positives=len(labels),
                            ms=plan.ms, violation=plan.ms > cap, unknown=len(plan.unknown),
                            deferred=plan.deferred, fallback=plan.fallback, review=plan.review_required)
    return result


if __name__ == "__main__":
    (OUT/"stress.json").write_text(json.dumps(stress(), indent=2))
