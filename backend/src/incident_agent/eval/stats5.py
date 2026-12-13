"""Paired seed-level analysis, plus independent descriptive CI-cycle analysis."""
import csv
import gzip
import json
from collections import Counter
from itertools import product

import numpy as np
from scipy.stats import t

from .eval5 import OUT, SEEDS, metrics


def paired(values):
    a = np.asarray(values, dtype=float)
    delta = a.mean()
    se = a.std(ddof=1)/np.sqrt(len(a))
    margin = t.ppf(.975, len(a)-1)*se
    permutations = np.array(list(product((-1, 1), repeat=len(a))))
    p = np.mean(abs((permutations*a).mean(axis=1)) >= abs(delta)-1e-14)
    return dict(delta=float(delta), ci95=[delta-margin, delta+margin], p=float(p))


def holm(tests):
    floor = 0
    for i, r in enumerate(sorted(tests.values(), key=lambda r: r["p"])):
        floor = min(1., max(floor, r["p"]*(len(tests)-i)))
        r["holm"] = floor
    return tests


def ci_stats(real):
    # Paired circular moving blocks preserve local cycle dependence.
    rows = []
    for cycle in real["ledger"]:
        failed = set(cycle["observed_failures"])
        rows.append([len(failed)] + [len(failed.intersection(cycle["plans"][k]))
                                    for k in ("adaptive", "history", "shortest")])
    x = np.asarray(rows)
    rng = np.random.default_rng(182)
    starts = rng.integers(0, len(x), (5000, 8, 1))
    draws = x[(starts+np.arange(8)) % len(x)].sum(axis=(1, 2))
    out = {}
    for k, i in (("history", 2), ("shortest", 3)):
        diffs = (draws[:, 1]-draws[:, i])/draws[:, 0]
        out[k] = dict(delta=float((x[:, 1]-x[:, i]).sum()/x[:, 0].sum()),
                      ci95=np.quantile(diffs, [.025, .975]).tolist())
    return out


def verify(seed, data):
    checks = Counter()
    with gzip.open(OUT/f"{seed}.jsonl.gz", "rt") as f:
        rows = [json.loads(line) for line in f]
    assert [r["index"] for r in rows] == list(range(500, 700))
    for r in rows:
        assert r["seed"] == seed
        for b, choices in r["decisions"].items():
            lim = choices["limits"]
            for m, plan in choices["plans"].items():
                ids = set(plan["selected"])
                assert len(ids) == len(plan["selected"])
                assert set(plan["deferred"]) == set(r["protected"])-ids
                assert sum(r["costs"][k] for k in ids) == plan["ms"]
                exceeded = (len(ids) > lim.get("max_tests", len(ids)) or
                            plan["ms"] > lim.get("budget_ms", plan["ms"]))
                assert exceeded == plan["violation"]
                for k, v in dict(selected=len(ids), tp=len(ids.intersection(r["relevant"])),
                                 deferred=len(plan["deferred"]), estimated_ms=plan["ms"],
                                 violations=int(exceeded), defect_hits=len(ids.intersection(r["defects"])),
                                 critical_misses=len(set(r["relevant"])-ids)*r["critical"]).items():
                    checks[b, m, k] += v
    for (b, m, k), value in checks.items():
        assert data["totals"][b][m][k] == value


def analyze():
    runs = [json.loads((OUT/f"{s}.json").read_text()) for s in SEEDS]
    for seed, run in zip(SEEDS, runs, strict=False):
        verify(seed, run)
    comparisons = {}
    for k in ("recall", "critical_recall"):
        rows = [r["totals"]["30s"] for r in runs]
        comparisons[k] = paired([r["cal5"][k]-r["p4"][k] for r in rows])
    comparisons["brier"] = paired([r["curves"][r["config"]["choice"]]["brier"] -
                                    r["curves"]["raw"]["brier"] for r in runs])
    (OUT/"inference.json").write_text(json.dumps(holm(comparisons), indent=2))
    pooled = {}
    for b, methods in runs[0]["totals"].items():
        pooled[b] = {}
        for m in methods:
            counts = Counter()
            for r in runs:
                for k, v in r["totals"][b][m].items():
                    if k in ("commits", "candidates", "selected", "tp", "fp", "fn", "relevant",
                             "critical_relevant", "critical_misses", "defect_hits", "defect_total",
                             "critical_defect_misses", "protected", "deferred", "estimated_ms",
                             "full_ms", "ns", "violations"):
                        counts[k] += v
            pooled[b][m] = metrics(counts)
    with (OUT/"comparison.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["budget", "method", *pooled["30s"]["cal5"]])
        writer.writeheader()
        for b, group in pooled.items():
            for m, r in group.items():
                writer.writerow(dict(budget=b, method=m, **r))
    return pooled, runs
