"""Check the assessment ledger and render the offline comparison."""
import json
from collections import Counter

from .eval_critical import METHODS, OUT, SEEDS, prev


def check(data):
    rows = [json.loads(line) for line in (OUT/"decisions.jsonl").read_text().splitlines()]
    assert [(r["seed"], r["index"]) for r in rows] == [
        (s, i) for s in SEEDS for i in range(500, 700)]
    for budget, limits in prev.LIMITS.items():
        for method in METHODS:
            totals = Counter()
            for row in rows:
                d = row["budgets"][budget][method]
                chosen = set(d["selected"])
                critical = set(row["critical"])
                ordinary = set(row["ordinary"])
                deferred = set(row["protected"]) - chosen
                assert deferred == set(d["deferred"])
                assert critical - chosen == set(d["critical_missed"])
                assert not chosen.intersection(row["excluded"])
                assert not critical.intersection(ordinary)
                if method not in ("phase2", "phase3"):
                    assert not deferred or d["infeasible"]
                exceeded = (len(chosen) > limits.get("max_tests", float("inf")) or
                            d["estimated_ms"] > limits.get("budget_ms", float("inf")))
                assert exceeded == d["violation"]
                totals.update(selected=len(chosen), estimated_ms=d["estimated_ms"],
                              deferred=len(deferred), critical_misses=len(critical-chosen),
                              ordinary_misses=len(ordinary-chosen), budget_violations=int(exceeded),
                              tp=len((critical | ordinary) & chosen))
            for k, v in totals.items():
                assert data["overall"][budget][method][k] == v


def render(data):
    t = data["overall"]["top3"]["balanced"]
    lines = ["# Phase 4 assessment", "",
             f"{t['commits']} synthetic commits across three seeds. Pooled test-level metrics. "
             "Seconds are estimated per commit. Balanced is the predeclared Phase 4 policy.",
             "", f"The same {t['relevant']:,} relevant instances include {t['critical_relevant']} on critical incidents and "
             f"{t['ordinary_relevant']:,} on other incidents. Of {t['protected']} protected instances, "
             f"{t['protected_critical']} are critical-relevant. "
             f"{t['eligibility_misses']} critical instances are outside eligibility and still count as misses. "
             f"Defect hits count simulated defect-caused failing test runs out of {t['defect_total']}, "
             "including repeated observations of the same bug.", "",
             "Deferred counts protected tests left out. Impossible counts commits where all "
             "protected tests cannot fit. Target failures apply only to minimum cost at "
             "90% predicted mass. A failed target returns the highest feasible mass. "
             "Violations count estimated budget overruns.", ""]
    for budget, methods in data["overall"].items():
        lines += [f"## {budget}", "",
                  "|Method|Precision|Recall|F1|F2|Selected|Seconds|Defect hits|",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for name, r in methods.items():
            lines.append(f"|{name}|{r['precision']:.2%}|{r['recall']:.2%}|{r['f1']:.4f}|"
                         f"{r['f2']:.4f}|{r['selected']}|{r['mean_seconds']:.2f}|{r['defect_hits']}|")
        lines += ["", "|Method|Critical misses|Critical defect misses|Ordinary misses|Deferred|"
                  "Impossible|Target failures|Violations|", "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for name, r in methods.items():
            target = r["target_infeasible"] if name == "min_cost" else "-"
            lines.append(f"|{name}|{r['critical_misses']}|{r['critical_defect_misses']}|"
                         f"{r['ordinary_misses']}|{r['deferred']}|{r['protection_infeasible']}|"
                         f"{target}|{r['budget_violations']}|")
        lines += [""]
    return "\n".join(lines)


if __name__ == "__main__":
    results = json.loads((OUT/"results.json").read_text())
    check(results)
    (OUT/"comparison.md").write_bytes(render(results).encode())
