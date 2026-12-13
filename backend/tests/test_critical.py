from collections import Counter
from copy import deepcopy

import numpy as np
import pytest

from incident_agent.eval import eval_critical as ec
from incident_agent.eval.critical import Planner
from incident_agent.eval.priority import Signal


@pytest.mark.parametrize("objective", ["expected", "risk", "balanced", "min_cost"])
def test_safety_first(objective):
    items = [Signal("a", 500, .1, protected=True), Signal("b", 100, .9)]
    p = Planner(items, {"a": 0, "b": 1})
    assert p.select(max_tests=1, objective=objective).selected == ("a",)
    d = p.select(budget_ms=499, objective=objective)
    assert d.selected == ("b",)
    assert d.deferred_protected == ("a",) and d.review_required


@pytest.mark.parametrize("pred", [None, {}, {"a": 1}, {"a": float("nan"), "b": 0}])
def test_fallback_stability_and_infeasible_count(pred):
    items = [Signal(k, 100, .7, protected=True) for k in "ba"]
    d = Planner(items, pred).select(max_tests=1)
    assert d.used_fallback and d.selected == ("a",) and d.deferred_protected == ("b",)
    assert d == Planner(reversed(items), pred).select(max_tests=1)


def test_missing_metadata():
    d = Planner([Signal("x", None, .7, protected=True), Signal("y", 0, .4)],
                {}, files=None).select(budget_ms=100, objective="min_cost")
    assert d.unknown_duration == ("x", "y") and d.deferred_protected == ("x",)
    assert not d.selected and d.target_met is False and d.review_required
    assert not Planner([], {}).select().selected


def test_minimum_cost_and_unreachable_target():
    p = Planner([Signal("a", 2000, .6), Signal("b", 1000, .3), Signal("c", 20000, .1)], {})
    d = p.select(objective="min_cost")
    assert d.target_met and d.estimated_ms == 3000
    d = p.select(objective="min_cost", budget_ms=2500)
    assert d.selected == ("a",) and d.target_met is False
    assert Planner([Signal("x", 1, 0)], {}).select(objective="min_cost").target_met is False


def test_risk_and_critical_count_penalty():
    p = Planner([Signal("a", 100, .65), Signal("b", 15500, .6)], {},
                files=["src/store.py"], coverage={"b": ["store"]}, critical=True)
    assert p.select(max_tests=1, objective="expected").selected == ("a",)
    assert p.select(max_tests=1, penalty=1).selected == ("b",)
    assert p.select(max_tests=1, budget_ms=15000).selected == ("a",)


def test_boundaries():
    with pytest.raises(ValueError):
        ec.tune([({"split":"test", "index":i}, [], {}) for i in range(450, 500)], {})
    with pytest.raises(ValueError):
        Planner([], {}).select(budget_ms=-1)
    with pytest.raises(ValueError):
        Planner([Signal(str(i), 1, .2) for i in range(19)], {})


def test_no_current_run_leakage():
    class Constant:
        def predict_proba(self, x):
            return np.tile([.2, .8], (len(x), 1))

    prev = ec.prev
    prefix, rows = prev.windows(prev.SEEDS[0])
    changed = deepcopy(rows[0])
    for r in changed["runs"]:
        r.update(outcome="error", duration_ms=1, cause="flake", defect_history=100,
                 regression_relevant=not r["regression_relevant"])
    changed.update(component="hidden", impacted_services=[], previous_open_defects=100)
    plans = [ec.planner(c, items, values, prefix["tests"]).select(budget_ms=15000)
             for c, items, values in prev.prepare(prefix, [rows[0], changed],
             {"phase2":Constant()}, prev.p2.HistoryIndex(), Counter())]
    assert plans[0] == plans[1]
