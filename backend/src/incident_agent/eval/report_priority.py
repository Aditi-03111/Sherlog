"""Render budget results using only the saved Phase 3 JSON."""
import json
from pathlib import Path

OUT = Path("docs/selector/phase3")
NAMES = {"fallback":"Deterministic", "legacy":"Outcome LR", "v2_lr":"V2 LR",
         "phase2":"Phase 2", "phase3":"Phase 3"}
BUDGETS = {"top3":"Top 3", "top5":"Top 5", "15s":"15 seconds", "30s":"30 seconds"}


def render(data):
    sections = ["# Budget-aware prioritization | Phase 3",
        "## Recommendation",
        "Keep the existing runtime unchanged. At 15 estimated seconds, Phase 3 retained "
        "Phase 2 recall and defect hits with 41 fewer executions. At 30 seconds it missed "
        "two more relevant checks while catching the same number of simulated defects. "
        "Top-3 and top-5 recall both fell, with two additional critical misses at each "
        "count limit. The experiment does not establish overall superiority.",
        "Three fresh synthetic validation windows, 50 assessment commits per seed. "
        "No final test scores. Compare rankings within each budget only. LR denotes "
        "logistic regression. Costs use estimated serial duration, not measured savings.",
        "A hit is a selected relevant test. Critical misses count omitted relevant tests "
        "on critical-severity commits. Defect hits count selected executions attributed "
        "to a defect, excluding flakes and environment errors. A given defect may cause "
        "multiple executions to fail. Deferred counts include every unselected eligible "
        "test marked for protection, whether or not it was actually relevant."]
    for subset, label in (("overall", "All assessment commits"), ("unseen", "Unseen file/service combinations")):
        first = data[subset]["top3"]["phase3"]
        sections.extend(["## " + label,
            f"{first['commits']} commits, {first['candidates']} candidate executions, "
            f"{first['relevant']} relevant including {first['critical_relevant']} critical, "
            f"{first['defect_total']} simulated defect failures, {first['protected']} protected."])
        for budget, group in data[subset].items():
            lines = ["| Method | Precision | Recall | F1 | F2 | FP | FN | Critical misses | Defect hits | Deferred | Selected | Mean s/commit | s/hit | Time saved |",
                     "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
            for method, r in group.items():
                row = [NAMES[method], *(f"{r[k]:.2%}" for k in ("precision","recall","f1","f2")),
                       *(str(r[k]) for k in ("fp","fn","critical_misses","defect_hits","deferred","selected")),
                       f"{r['mean_seconds']:.2f}", f"{r['seconds_per_hit']:.2f}" if r["tp"] else "n/a",
                       f"{r['time_saved']:.2%}"]
                lines.append("| " + " | ".join(row) + " |")
            sections.extend(["### "+BUDGETS[budget], "\n".join(lines)])
    sections.append("## Calibration and assessment by seed")
    for seed, s in data["seeds"].items():
        sections.append(f"### {seed} | {s['phase2']} | risk {s['weights'][0]}, cost {s['weights'][1]}")
        lines = ["| Budget | Phase 2 recall | Phase 3 recall | Phase 2 critical misses | Phase 3 critical misses |",
                 "|---|---:|---:|---:|---:|"]
        for budget, group in s["scores"].items():
            a, b = group["phase2"], group["phase3"]
            lines.append(f"| {BUDGETS[budget]} | {a['recall']:.2%} | {b['recall']:.2%} | "
                         f"{a['critical_misses']} | {b['critical_misses']} |")
        sections.append("\n".join(lines))
    sections.append("See [architecture](architecture.md), [protocol](protocol.md) and "
                    "[raw counts and parameter search](results.json).")
    return "\n\n".join(sections)+"\n"


if __name__ == "__main__":
    report = render(json.loads((OUT/"results.json").read_bytes()))
    (OUT/"comparison.md").write_text(report, encoding="utf-8")
