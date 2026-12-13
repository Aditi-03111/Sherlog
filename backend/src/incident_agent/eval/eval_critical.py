"""Calibration and locked replay of the experimental critical-risk planner."""
import json
from collections import Counter
from itertools import product
from pathlib import Path

from . import eval_priority as prev
from .critical import Planner

SEEDS = (260813, 260913, 261013)
OUT = Path("docs/selector/phase4")
METHODS = ("phase2", "phase3", "expected", "risk", "min_cost", "balanced")


def planner(c, items, values, catalog):
    return Planner(items, values["phase2"], files=c["changed_files"],
                   coverage={k: t["coverage"] for k, t in catalog.items()},
                   critical=c["incident_severity"] == "critical")


def tune(rows, catalog):
    if len(rows) != 50 or any(c["split"] != "validation" or c["index"] != i
                              for i, (c, _, _) in enumerate(rows, 450)):
        raise ValueError("Expected the second chronological calibration window")
    grid = {(a, b): {k: Counter() for k in prev.LIMITS}
            for a, b in product((.5, 1.), (.02, .08))}
    for c, items, values in rows:
        model = planner(c, items, values, catalog)
        for (risk, penalty), totals in grid.items():
            for budget, limits in prev.LIMITS.items():
                plan = model.select(**limits, risk_weight=risk, penalty=penalty)
                totals[budget].update(prev.measure(c, items, set(plan.selected), catalog))
    scores = []
    for pair, totals in grid.items():
        vals = [prev.metrics(t) for t in totals.values()]
        scores.append(dict(weights=pair, misses=sum(t["critical_misses"] for t in vals),
                           f2=sum(t["f2"] for t in vals)/len(vals),
                           cost=sum(t["estimated_ms"] for t in vals)))
    return min(scores, key=lambda r: (r["misses"], -r["f2"], r["cost"]))["weights"], scores


def calibrate(seed):
    data = prev.v2.generate(seed)
    # Only the first 500 commits are passed to training and calibration.
    early = dict(tests=data["tests"], commits=data["commits"][:450])
    if any(c["index"] != i or c["split"] != ("train" if i < 400 else "validation")
           for i, c in enumerate(early["commits"])):
        raise ValueError("Invalid training window")
    choice, models, hist, prior = prev.fit(early)
    first = list(prev.prepare(early, early["commits"][400:], models, hist, prior))
    phase3, grid3 = prev.tune(first, early["tests"])
    second = list(prev.prepare(early, data["commits"][450:500], models, hist, prior))
    phase4, grid4 = tune(second, early["tests"])
    return dict(phase2=choice, phase3=phase3, phase4=phase4,
                phase3_grid=grid3, phase4_grid=grid4), models, hist, prior


def empty():
    return {b: {m: Counter() for m in METHODS} for b in prev.LIMITS}


def audit(c, items, selected, limits, catalog, decision=None):
    row = prev.measure(c, items, selected, catalog)
    protected = {t.test_id for t in items if t.protected}
    eligible = {t.test_id for t in items}
    critical = {r["test_id"] for r in c["runs"] if r["regression_relevant"]
                and c["incident_severity"] == "critical"}
    deferred = protected - selected
    cap = limits.get("max_tests", len(items))
    ms = limits.get("budget_ms", float("inf"))
    infeasible = len(protected) > cap or sum(
        t.duration_ms for t in items if t.protected) > ms
    violation = len(selected) > cap or row["estimated_ms"] > ms
    ordinary = {r["test_id"] for r in c["runs"] if r["regression_relevant"]} - critical
    row.update(ordinary_relevant=len(ordinary), ordinary_misses=len(ordinary-selected),
               protected_critical=len(critical & protected),
               missed_protected_critical=len(deferred & critical),
               eligibility_misses=len(critical - eligible),
               protection_infeasible=int(infeasible), commits_with_deferrals=int(bool(deferred)),
               target_infeasible=int(decision is not None and decision.target_met is False),
               budget_violations=int(violation))
    if decision is not None:
        assert set(decision.deferred_protected) == deferred
        assert not deferred or infeasible
    trace = dict(selected=sorted(selected), deferred=sorted(deferred),
                 critical_missed=sorted(critical-selected), estimated_ms=row["estimated_ms"],
                 infeasible=bool(infeasible), violation=bool(violation))
    if decision is not None:
        trace.update(mass_fraction=decision.mass_fraction, target_met=decision.target_met,
                     unknown=decision.unknown_duration, fallback=decision.used_fallback,
                     optional_omitted=decision.omitted_optional)
    return row, trace


def run():
    # Finish every seed's calibration before computing ANY assessment labels or metrics.
    fitted = {seed: calibrate(seed) for seed in SEEDS}
    pooled, results, traces = empty(), {}, []
    for seed, (config, models, hist, prior) in fitted.items():
        data = prev.v2.generate(seed)
        prev.v2.validate(data)
        held = data["commits"][500:]
        if len(held) != 200 or any(c["split"] != "test" for c in held):
            raise ValueError("Invalid assessment")
        totals = empty()
        risk, penalty = config["phase4"]
        for c, items, values in prev.prepare(data, held, models, hist, prior):
            model = planner(c, items, values, data["tests"])
            record = dict(seed=seed, commit=c["commit_sha"], index=c["index"],
                          protected=sorted(model.protected), budgets={},
                          critical=[], ordinary=[], excluded=sorted(
                              {r["test_id"] for r in c["runs"]} - model.ids))
            for r in c["runs"]:
                if r["regression_relevant"]:
                    group = "critical" if c["incident_severity"] == "critical" else "ordinary"
                    record[group].append(r["test_id"])
            for budget, limits in prev.LIMITS.items():
                record["budgets"][budget] = {}
                for method in METHODS:
                    decision = None
                    if method == "phase2":
                        selected = prev.reference(items, values["phase2"], **limits)
                    elif method == "phase3":
                        selected = set(prev.policy(items, values, limits, config["phase3"]).selected)
                    else:
                        decision = model.select(**limits, objective=method,
                                                risk_weight=risk, penalty=penalty)
                        selected = set(decision.selected)
                    row, detail = audit(c, items, selected, limits, data["tests"], decision)
                    record["budgets"][budget][method] = detail
                    totals[budget][method].update(row)
                    pooled[budget][method].update(row)
            traces.append(record)
        results[seed] = dict(config=config, assessment=prev.finish(totals))
    return dict(overall=prev.finish(pooled), seeds=results), traces


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    results, records = run()
    (OUT/"results.json").write_bytes((json.dumps(results, indent=2, allow_nan=False)+"\n").encode())
    with (OUT/"decisions.jsonl").open("wb") as f:
        for row in records:
            f.write((json.dumps(row, separators=(",", ":"), allow_nan=False)+"\n").encode())
