"""Reproduce Phase 3 entirely within new training and validation windows."""
import json
from collections import Counter
from itertools import product
from pathlib import Path

from sklearn.base import clone
from sklearn.ensemble import RandomForestClassifier

from . import history_v2 as v2
from . import train_v2 as p2
from .priority import prioritize, signal

SEEDS = (260513, 260613, 260713)
OUT = Path("docs/selector/phase3")
LIMITS = {"top3": {"max_tests": 3}, "top5": {"max_tests": 5},
          "15s": {"budget_ms": 15000}, "30s": {"budget_ms": 30000}}
METHODS = ("fallback", "legacy", "v2_lr", "phase2", "phase3")


def windows(seed):
    generated = v2.generate(seed)
    # Never pass the final partition, future defect resolutions or targets to fitting.
    prefix = generated["commits"][:500]
    assert all(c["index"] == i and c["split"] == ("train" if i < 400 else "validation")
               for i, c in enumerate(prefix))
    assert len({c["commit_sha"] for c in prefix}) == 500
    assert all(a["timestamp"] < b["timestamp"] for a, b in zip(prefix, prefix[1:], strict=False))
    return dict(tests=generated["tests"], commits=prefix[:450]), prefix[450:]


def fit(prefix):
    records, x, y = p2.training_inputs(prefix)
    catalog = [p2.CandidateTest.model_validate(s["candidate"]) for s in prefix["tests"].values()
               if s["introduced"] < 400]
    legacy = p2.TestSelectionService(test_catalog=catalog, historical_records=records)
    if legacy._pipeline is None:
        raise RuntimeError(legacy.training_error)
    candidates = {
        "logistic": clone(legacy._pipeline).fit(x, y),
        "forest": RandomForestClassifier(n_estimators=150, min_samples_leaf=8,
                                         class_weight="balanced", random_state=42,
                                         n_jobs=1).fit(x, y),
    }
    history = p2.HistoryIndex.from_records(records)
    key, winner, _ = p2.calibrate(prefix, history, candidates)
    classifiers = dict(legacy=legacy._pipeline, v2_lr=candidates["logistic"],
                       phase2=winner.estimator)
    previous = Counter()
    for c in prefix["commits"][:400]:
        for r in c["runs"]:
            tid = r["test_id"]
            previous[tid, "runs"] += 1
            previous[tid, r["cause"]] += 1
    return key, classifiers, history, previous


def prepare(prefix, commits, classifiers, history, previous):
    # Compute predictions in batches on observable inputs. Actual outcomes are
    # attached separately only for metric accounting.
    contexts = [p2.context(prefix, c, history) for c in commits]
    x = [v for _, _, vectors in contexts for v in vectors]
    predictions = {k: m.predict_proba(x)[:, 1] for k, m in classifiers.items()}
    offset = 0
    for c, (req, tests, _) in zip(commits, contexts, strict=True):
        items = []
        for test in tests:
            tid = test.test_id
            prior = tuple(previous[tid, k] for k in ("runs", "defect", "flake"))
            rule = p2.RULE.score_candidate(test, req, history)[0]
            items.append(signal(test, req, prefix["tests"][tid]["coverage"], prior, rule))
        values = {k: {t.test_id: float(p[offset+i]) for i, t in enumerate(items)}
                  for k, p in predictions.items()}
        values["fallback"] = {t.test_id: t.fallback for t in items}
        offset += len(items)
        yield c, items, values


def reference(items, values, max_tests=None, budget_ms=None):
    # Match Phase 2's eligible ranking, stable catalog tie order and skip-to-fit.
    ranked = sorted(items, key=lambda t: (values[t.test_id], values[t.test_id]/t.duration_ms),
                    reverse=True)
    selected, cost = set(), 0
    for t in ranked:
        if max_tests is not None and len(selected) >= max_tests:
            break
        if budget_ms is None or cost + t.duration_ms <= budget_ms:
            selected.add(t.test_id)
            cost += t.duration_ms
    return selected


def measure(c, items, selected, catalog):
    truth = {r["test_id"] for r in c["runs"] if r["regression_relevant"]}
    defects = {r["test_id"] for r in c["runs"] if r["cause"] == "defect"}
    mandatory = {t.test_id for t in items if t.protected}
    critical = c["incident_severity"] == "critical"
    return Counter(commits=1, candidates=len(c["runs"]), relevant=len(truth),
                   selected=len(selected), tp=len(truth & selected),
                   fp=len(selected - truth), fn=len(truth - selected),
                   critical_relevant=len(truth)*critical,
                   critical_misses=len(truth-selected)*critical,
                   critical_defect_misses=len(defects-selected)*critical,
                   defect_hits=len(defects & selected), defect_total=len(defects),
                   protected=len(mandatory), deferred=len(mandatory-selected),
                   estimated_ms=sum(t.duration_ms for t in items if t.test_id in selected),
                   full_ms=sum(catalog[r["test_id"]]["candidate"]["estimated_duration_ms"]
                               for r in c["runs"]))


def metrics(c):
    tp, n, pos = c["tp"], c["selected"], c["relevant"]
    return dict(c, precision=tp/max(1, n), recall=tp/max(1, pos),
                f1=2*tp/max(1, n+pos), f2=5*tp/max(1, n+4*pos),
                count_saved=1-n/c["candidates"], time_saved=1-c["estimated_ms"]/c["full_ms"],
                seconds_per_hit=c["estimated_ms"]/1000/tp if tp else None,
                mean_seconds=c["estimated_ms"]/1000/c["commits"])


def policy(items, values, limits, weights):
    return prioritize(items, values["phase2"], **limits, risk_weight=weights[0],
                      cost_weight=weights[1])


def tune(rows, catalog):
    if any(c["split"] != "validation" or not 400 <= c["index"] < 450 for c, _, _ in rows):
        raise ValueError("Outside calibration window")
    grid = []
    for weights in product((.1, .25), (.05, .2, .4)):
        totals = []
        for limits in LIMITS.values():
            total = Counter()
            for c, items, values in rows:
                plan = policy(items, values, limits, weights)
                total.update(measure(c, items, set(plan.selected), catalog))
            totals.append(metrics(total))
        grid.append(dict(weights=weights, f2=sum(t["f2"] for t in totals)/len(totals),
                         critical_misses=sum(t["critical_misses"] for t in totals),
                         ms=sum(t["estimated_ms"] for t in totals)))
    return max(grid, key=lambda r: (r["f2"], -r["critical_misses"], -r["ms"]))["weights"], grid


def empty():
    return {b: {m: Counter() for m in METHODS} for b in LIMITS}


def finish(block):
    return {b: {m: metrics(c) for m, c in group.items()} for b, group in block.items()}


def run():
    totals, novel, seeds = empty(), empty(), {}
    for seed in SEEDS:
        prefix, assessment = windows(seed)
        key, models, history, prior = fit(prefix)
        calibration = list(prepare(prefix, prefix["commits"][400:], models, history, prior))
        weights, grid = tune(calibration, prefix["tests"])
        known = {v2.signature(c) for c in prefix["commits"]}
        current = empty()
        for c, items, values in prepare(prefix, assessment, models, history, prior):
            for budget, limits in LIMITS.items():
                for method in METHODS:
                    if method == "phase3":
                        plan = policy(items, values, limits, weights)
                        selected = set(plan.selected)
                    else:
                        selected = reference(items, values[method], **limits)
                    result = measure(c, items, selected, prefix["tests"])
                    assert result["estimated_ms"] <= limits.get("budget_ms", float("inf"))
                    assert result["selected"] <= limits.get("max_tests", float("inf"))
                    totals[budget][method].update(result)
                    current[budget][method].update(result)
                    if v2.signature(c) not in known:
                        novel[budget][method].update(result)
        seeds[seed] = dict(phase2=key, weights=weights, calibration=grid, scores=finish(current))
        print(seed, key, weights, flush=True)
    return dict(overall=finish(totals), unseen=finish(novel), seeds=seeds)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(run(), indent=2, allow_nan=False)+"\n",
                                       encoding="utf-8")
