from dataclasses import replace

import numpy as np
import pytest

from incident_agent.eval.bench5 import fixture, measure
from incident_agent.eval.cal5 import calibrators, reliability, windows
from incident_agent.eval.ci5 import ingest, replay
from incident_agent.eval.priority import Signal
from incident_agent.eval.scale5 import solve


@pytest.mark.parametrize("mode", ["auto", "exact", "dp", "greedy", "hybrid"])
def test_hard_constraints(mode):
    items = [Signal("a", 100, 0, protected=True), Signal("b", 200, 0, protected=True),
             Signal("c", 300, 1, protected=True), Signal("x", None, 1, protected=True)]
    plan = solve(items, {}, budget_ms=300, algorithm=mode)
    assert plan.selected == ("a", "b") and plan.deferred == ("c", "x")
    assert plan.fallback and plan.review_required and plan.ms == 300
    assert plan == solve(reversed(items), {}, budget_ms=300, algorithm=mode)


def test_scale_and_resource_limits():
    items, scores, _ = fixture(10000)
    r, ms, peak = measure(lambda: solve(items, scores, max_tests=100))
    assert ms > 0 and peak > 0 and r.algorithm == "hybrid"
    assert len(r.selected) == 100
    assert solve(items, scores, memory_mb=1).algorithm == "greedy"
    assert solve(items[:10], scores).algorithm == "exact"
    assert solve(items[:50], scores, budget_ms=5000).algorithm == "dp"


def test_exact_bound():
    items, scores, _ = fixture(15)
    ref = solve(items, scores, algorithm="exact", budget_ms=30000)
    for mode in ("dp", "greedy", "hybrid"):
        r = solve(items, scores, algorithm=mode, budget_ms=30000)
        assert len(ref.deferred) == len(r.deferred)
        assert r.score <= ref.score + 1e-9 and r.ms <= 30000


def test_invalid():
    with pytest.raises(ValueError):
        solve([], {}, budget_ms=-1)
    with pytest.raises(ValueError):
        solve([Signal("a", 1, .4)]*2, {})


def test_calibration():
    x = np.array([0, .1, .4, .6, 1])
    y = np.array([0, 0, 1, 0, 1])
    for f in calibrators(y, x).values():
        assert np.all(np.diff(f(x)) >= 0)
        assert np.all((0 <= f(x)) & (f(x) <= 1))
    assert reliability(y, y.astype(float))["brier"] == 0
    assert list(calibrators(y[:2], x[:2])) == ["raw"]


def test_temporal():
    data = dict(commits=[dict(index=i, split="train" if i < 400 else
                              "validation" if i < 500 else "test") for i in range(700)])
    assert list(map(len, windows(data))) == [425, 25, 50, 200]
    data["commits"][449]["split"] = "test"
    with pytest.raises(ValueError):
        windows(data)


ROW = dict(timestamp="2025-10-01T00:00:00Z", commit_id="1", test_id="test", outcome="failed")


def test_commit_history():
    a, b, c = ingest([ROW, ROW, dict(ROW, commit_id="2")])
    assert a["previous_failures"] == b["previous_failures"] == 0
    assert c["previous_failures"] == 2 and c.get("regression_relevant") is None


@pytest.mark.parametrize("bad", [dict(duration_ms=0), dict(timestamp="bad"), dict(test_id=""),
                                 dict(confirmed_regression=True, flaky_failure=True)])
def test_bad_record(bad):
    with pytest.raises(ValueError):
        list(ingest([dict(ROW, **bad)]))


def test_commit_history_utc_offsets():
    same_instant = dict(ROW, timestamp="2025-10-01T05:30:00+05:30")
    assert len(list(ingest([ROW, same_instant, ROW]))) == 3
    with pytest.raises(ValueError, match="timezone-aware"):
        list(ingest([dict(ROW, timestamp="2025-10-01T00:00:00")]))


def test_prior_only():
    rows = {1: {k: [(10, 0)] for k in "abcd"}, 257: {k: [(2, 1)] for k in "abcde"}}
    a = replay(rows)["ledger"][0]
    rows[257]["a"] = [(10000, 0)]
    b = replay(rows)["ledger"][0]
    assert a["plans"] == b["plans"] and a["unknown"] == ("e",)


def test_missing_scores_and_cold_start():
    items = [Signal("new", 12, .7, protected=True), Signal("old", 1, .8)]
    r = solve(items, {"old": .9}, max_tests=1)
    assert r.fallback and r.selected == ("new",)
    assert solve([replace(items[0], duration_ms=None)], {}).review_required
