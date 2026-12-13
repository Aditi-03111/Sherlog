"""Separate validation probes. Never use these measurements for policy fitting."""
import json
import random
import tracemalloc
from collections import Counter
from copy import deepcopy

from .bench5 import OUT
from .cal5 import fit, p4, prev
from .scale5 import solve


def probe():
    data = prev.v2.generate(280111)
    prefix = dict(tests=data["tests"], commits=data["commits"][:425])
    config, maps, prepare = fit(data)
    _, models, history, prior = prev.fit(prefix)
    records, _, _ = prev.p2.training_inputs(prefix)
    rows = data["commits"][450:500]
    coverage = {k:t["coverage"] for k,t in data["tests"].items()}
    results, memory = {}, Counter()
    baseline = {}
    for case in ("reference","unseen_service","new_edge","no_history","sparse_history",
                 "missing_service","high_flakiness","unseen_test","class_imbalance"):
        group, h, past = deepcopy(rows), history, prior.copy()
        if case in ("no_history","sparse_history"):
            subset = records[-30:] if case == "sparse_history" else []
            h = prev.p2.HistoryIndex.from_records(subset)
            past.clear()
        if case == "class_imbalance":
            group = [c for c in group if sum(r["regression_relevant"] for r in c["runs"]) <= 1]
        for c in group:
            if case == "unseen_service":
                c["affected_services"] = ["novel-service"]
            if case == "missing_service":
                c["affected_services"] = []
            if case == "new_edge":
                c["dependencies"] = [*c["dependencies"], ("novel-service", "payments")]
        if case == "high_flakiness":
            for k in coverage:
                past[k,"flake"] = (past[k,"runs"]-past[k,"defect"])//2
        total = Counter()
        for c, items, values in prev.prepare(prefix, group, models, h, past):
            raw = values["phase2"]
            scores = dict(zip(raw, map(float, maps[config["choice"]](list(raw.values()))), strict=False))
            kw = dict(files=c["changed_files"], coverage=coverage,
                      critical=c["incident_severity"]=="critical",
                      risk_weight=config["w4"][0], penalty=config["w4"][1])
            def plan(p, items=items, kw=kw):
                return solve(items, p, **kw, budget_ms=30000, work=4096, memory_mb=2)
            selected = set(plan(scores).selected)
            if case == "reference":
                baseline[c["index"]] = selected
                rng = random.Random(c["index"])
                refs = dict(random={k:rng.random() for k in raw}, rule=values["fallback"],
                            history={r["test_id"]:r["historical_failure_rate"] for r in c["runs"]},
                            short={t.test_id:1/t.duration_ms for t in items}, p2=raw)
                jobs = {k:lambda p=p, items=items:prev.reference(items,p,budget_ms=30000) for k,p in refs.items()}
                jobs.update(p3=lambda items=items, values=values:prev.policy(items,values,dict(budget_ms=30000),config["w3"]),
                            p4=lambda c=c, items=items, kw=kw, values=values:p4.planner(c,items,values,data["tests"]).select(
                                budget_ms=30000,risk_weight=kw["risk_weight"],penalty=kw["penalty"]),
                            raw5=lambda raw=raw:plan(raw), cal5=lambda scores=scores:plan(scores))
                for k, fn in jobs.items():
                    tracemalloc.start()
                    fn()
                    memory[k] = max(memory[k],tracemalloc.get_traced_memory()[1])
                    tracemalloc.stop()
            truth = {r["test_id"] for r in c["runs"] if r["regression_relevant"]}
            roster = {r["test_id"] for r in c["runs"]}
            if case == "unseen_test":
                roster = {k for k in roster if data["tests"][k]["introduced"] >= 400}
                truth &= roster
            total.update(commits=1, candidates=len(roster), positive=len(truth),
                         hits=len(selected & truth), changed=int(selected!=baseline[c["index"]]),
                         selected=len(selected & roster))
        results[case] = total
    return dict(probes=results, peak_bytes=memory, config=config)


if __name__ == "__main__":
    (OUT/"probes.json").write_text(json.dumps(probe(),indent=2))
