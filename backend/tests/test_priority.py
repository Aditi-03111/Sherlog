from dataclasses import replace
from itertools import combinations

import pytest

from incident_agent.eval import eval_priority as ev
from incident_agent.eval.priority import Signal, prioritize, signal
from incident_agent.models import CandidateTest
from incident_agent.models import TestSelectionRequest as Request


def item(key, ms=1000, score=.5, **kw):
    return Signal(key, ms, score, **kw)


@pytest.mark.parametrize("limits", [dict(max_tests=3), dict(max_tests=5),
    dict(budget_ms=15000), dict(budget_ms=30000), dict(max_tests=2, budget_ms=7600),
    dict(max_tests=0), dict(budget_ms=0)])
def test_limits(limits):
    tests = [item(str(i), ms=5000+i, protected=i%2 == 0) for i in range(8)]
    out = prioritize(tests, {}, **limits)
    assert len(out.selected) <= limits.get("max_tests", 8)
    assert out.estimated_ms <= limits.get("budget_ms", 999999)
    assert out.estimated_ms == sum(t.duration_ms for t in tests if t.test_id in out.selected)
    assert set(out.deferred_critical) == {"0","2","4","6"} - set(out.selected)


def test_protect_even_zero_probability_and_report_shortfall():
    tests = [item("a", protected=True), item("b", protected=True), item("c")]
    out = prioritize(tests, {"a":0, "b":0, "c":1}, max_tests=1)
    assert out.selected == ("a",) and out.deferred_critical == ("b",)
    assert not out.used_fallback


def test_protection_uses_observable_risk():
    t = CandidateTest(test_id="a", target="a", services=["payments"])
    q = Request(dependent_services=["payments"], incident_severity="critical")
    assert signal(t, q, [], (0,0,0), .1).protected
    q = Request(affected_services=["payments"], incident_severity="high")
    assert signal(t, q, ["state"], (0,0,0), .1).protected
    assert not signal(t, q, ["latency"], (0,0,0), .1).protected
    assert signal(t, Request(changed_files=["pyproject.toml"]), [], (0,0,0), .1).protected


@pytest.mark.parametrize("values", [None, {}, {"a":1}, {"a":float("nan"), "b":.1}])
def test_missing_predictions_use_deterministic_scores(values):
    out = prioritize([item("a", score=.1), item("b", score=.9)], values, max_tests=1)
    assert out.used_fallback and out.selected == ("b",)
    assert not prioritize([], {}).selected


@pytest.mark.parametrize("ms", [None, 0, -1, float("nan"), float("inf")])
def test_unknown_duration_never_treated_as_free(ms):
    out = prioritize([item("a", ms, protected=True)], None, budget_ms=1000)
    assert out.unknown_duration == out.deferred_critical == ("a",)
    assert not out.selected


def test_flakes_are_not_defect_hits():
    clean = item("clean", runs=10)
    flaky = replace(clean, test_id="flaky", flakes=6)
    real = replace(clean, test_id="real", defects=6)
    out = prioritize([clean, flaky, real], None)
    assert out.selected == ("real", "clean", "flaky")
    assert out.scores["flaky"] < out.scores["clean"] < out.scores["real"]


def test_exact_packing_matches_exhaustive_search_and_stable_ties():
    tests = [item("a", 9000, .9), item("b", 5000, .7), item("c", 5000, .7)]
    plan = prioritize(tests, {}, budget_ms=10000)
    assert plan.selected == ("b", "c")
    assert plan == prioritize(reversed(tests), {}, budget_ms=10000)
    best = max(sum(plan.scores[t.test_id] for t in group) for n in range(4)
               for group in combinations(tests, n) if sum(t.duration_ms for t in group) <= 10000)
    assert best == sum(plan.scores[k] for k in plan.selected)


def test_invalid_inputs_and_calibration_boundary():
    with pytest.raises(ValueError):
        prioritize([item("a"), item("a")], {})
    with pytest.raises(ValueError):
        prioritize([], {}, max_tests=-1)
    with pytest.raises(ValueError):
        ev.tune([({"split":"validation","index":450}, [], {})], {})
    with pytest.raises(ValueError):
        ev.tune([({"split":"test","index":500}, [], {})], {})


def test_current_execution_cannot_change_plan():
    from collections import Counter
    from copy import deepcopy

    class Constant:
        def predict_proba(self, x):
            import numpy as np
            return np.tile([.2, .8], (len(x), 1))

    prefix, assessment = ev.windows(ev.SEEDS[0])
    assert max(c["index"] for c in prefix["commits"]) == 449
    assert [c["index"] for c in assessment] == list(range(450, 500))
    modified = deepcopy(assessment[0])
    for r in modified["runs"]:
        r.update(outcome="error", duration_ms=1, cause="flake", defect_history=100,
                 regression_relevant=not r["regression_relevant"])
    modified.update(component="hidden", impacted_services=[], previous_open_defects=100)
    plans = [ev.policy(items, values, {"budget_ms":15000}, (.1, .05))
             for _, items, values in ev.prepare(prefix, [assessment[0], modified],
             {"phase2":Constant()}, ev.p2.HistoryIndex(), Counter())]
    assert plans[0] == plans[1]
