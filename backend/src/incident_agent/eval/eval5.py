"""Phase 5 paired, offline assessment. Run at repository root."""
import gzip
import json
import random
from collections import Counter, defaultdict
from time import perf_counter_ns

from .bench5 import OUT
from .cal5 import fit, p4, pairs, prev, reliability, windows
from .scale5 import solve

SEEDS = (270101, 270201, 270301, 270401, 270501)
ABLATE = ("service_risk", "component_risk", "dependency", "defects", "flakes",
          "duration", "protection", "ml", "optimizer")


def limits(n, cost):
    result = {f"top{k}": dict(max_tests=k) for k in (3, 5, 10, 20)}
    result.update({f"{k}s": dict(budget_ms=1000*k) for k in (15, 30, 60, 120)})
    for k in (10, 25, 50):
        result[f"count{k}%"] = dict(max_tests=n*k//100)
        result[f"time{k}%"] = dict(budget_ms=int(cost*k//100))
    return result


def metrics(row):
    out = prev.metrics(row)
    for name, num, den in (("critical_recall", "critical_misses", "critical_relevant"),
                           ("defect_rate", "defect_hits", "defect_total")):
        x = row[num]/row[den] if row[den] else None
        out[name] = 1-x if name == "critical_recall" and x is not None else x
    out["latency_ms"] = row["ns"]/row["commits"]/1e6
    return out


def evaluate(seed, data, fitted, ledger):
    config, maps, prepare = fitted
    rows = prepare(windows(data)[-1])
    y, x = pairs(rows)
    curves = {k: reliability(y, f(x)) for k, f in maps.items()}
    totals = defaultdict(lambda: defaultdict(Counter))
    catalog = data["tests"]
    coverage = {k: t["coverage"] for k, t in catalog.items()}
    rng = random.Random(seed)
    for c, items, v in rows:
        raw = v["phase2"]
        cal = dict(zip(raw, map(float, maps[config["choice"]](list(raw.values()))), strict=False))
        kw = dict(files=c["changed_files"], coverage=coverage,
                  critical=c["incident_severity"] == "critical",
                  risk_weight=config["w4"][0], penalty=config["w4"][1])
        random_scores = {k: rng.random() for k in raw}
        history = {r["test_id"]: r["historical_failure_rate"] for r in c["runs"]}
        short = {t.test_id: 1/t.duration_ms for t in items}
        base = prev.measure(c, items, set(), catalog)
        protected = {t.test_id for t in items if t.protected}
        record = dict(seed=seed, index=c["index"], sha=c["commit_sha"], protected=sorted(protected),
                      relevant=[r["test_id"] for r in c["runs"] if r["regression_relevant"]],
                      defects=[r["test_id"] for r in c["runs"] if r["cause"] == "defect"],
                      critical=kw["critical"], raw=raw, calibrated=cal,
                      costs={t.test_id:t.duration_ms for t in items}, decisions={})
        for budget, lim in limits(len(c["runs"]), base["full_ms"]).items():
            decisions = {}
            record["decisions"][budget] = dict(limits=lim, plans=decisions)

            def add(name, fn, base=base, budget=budget, c=c, decisions=decisions, items=items, lim=lim, protected=protected):
                start = perf_counter_ns()
                selected = set(fn())
                elapsed = perf_counter_ns()-start
                row = prev.measure(c, items, selected, catalog)
                violation = (len(selected) > lim.get("max_tests", len(items)) or
                             row["estimated_ms"] > lim.get("budget_ms", base["full_ms"]))
                row.update(ns=elapsed, violations=int(violation))
                decisions[name] = dict(selected=sorted(selected), deferred=sorted(protected-selected),
                                       ms=row["estimated_ms"], violation=violation)
                totals[budget][name].update(row)

            for name, values in (("random", random_scores), ("rule", v["fallback"]),
                                 ("history", history), ("short", short), ("p2", raw)):
                add(name, lambda items=items, lim=lim, values=values: prev.reference(items, values, **lim))
            add("p3", lambda items=items, lim=lim, v=v: prev.policy(items, v, lim, config["w3"]).selected)
            add("p4", lambda c=c, items=items, lim=lim, v=v: p4.planner(c, items, v, catalog).select(
                risk_weight=config["w4"][0], penalty=config["w4"][1], **lim).selected)

            def choose(values, omit=None, items=items, kw=kw, lim=lim):
                return solve(items, values, **kw, **lim, work=4096, memory_mb=2,
                             omit=omit, algorithm="greedy" if omit == "optimizer" else "auto").selected

            add("raw5", lambda raw=raw: choose(raw))
            add("cal5", lambda cal=cal: choose(cal))
            if budget == "30s":
                for part in ABLATE:
                    add("no_"+part, lambda cal=cal, part=part: choose(None if part == "ml" else cal, part))
        ledger.write(json.dumps(record, separators=(",", ":"))+"\n")
    return dict(config=config, curves=curves, totals={b: {k: metrics(t) for k, t in methods.items()}
                                                    for b, methods in totals.items()})


if __name__ == "__main__":
    experiments = {}
    for seed in SEEDS:
        data = prev.v2.generate(seed)
        prev.v2.validate(data)
        experiments[seed] = (data, fit(data))
        print("locked", seed, flush=True)
    for seed, (data, fitted) in experiments.items():
        with gzip.open(OUT/f"{seed}.jsonl.gz", "wt") as ledger:
            result = evaluate(seed, data, fitted, ledger)
        (OUT/f"{seed}.json").write_text(json.dumps(result, allow_nan=False))
        print("assessed", seed, flush=True)
