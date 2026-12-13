"""Render the experiment tables from saved metrics without refitting."""
import json
from pathlib import Path

ROOT = Path("docs/selector/v2/experiment")
LABELS = {"fallback": "Deterministic", "legacy": "Outcome LR",
          "v2_logistic": "V2 LR (0.35)", "winner": "Validation choice"}
COUNTS = {"candidates", "selected", "relevant", "tp", "fp", "fn", "critical_misses",
          "critical_relevant", "defect_misses"}


def table(block, keys):
    lines = ["| Method | " + " | ".join(keys) + " |", "|---|" + "---:|" * len(keys)]
    for key, row in block.items():
        cells = [str(int(row[k])) if k in COUNTS else f"{row[k]:.2%}" for k in keys]
        lines.append("| " + LABELS[key] + " | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render(data):
    core = ["precision", "recall", "f1", "f2", "fp", "fn", "critical_misses", "selected"]
    budget = ["recall_3", "recall_5", "recall_15s", "recall_30s"]
    overall = data["overall"]
    summary = overall["fallback"]
    sections = ["# Phase 2 • V2 synthetic replay", "## Locked test results",
        f"Three runs, 600 commits, {summary['candidates']:,.0f} candidate executions, "
        f"{summary['relevant']:,.0f} relevant and {summary['critical_relevant']:,.0f} critical relevant. "
        "All file/service signatures are unseen within their own run. "
        "LR means logistic regression. Validation choice is a selection procedure, "
        "not a model selected by pooled test performance.",
        table(overall, core),
        table(overall, ["tp", "defect_misses", "count_reduction", "duration_reduction"]),
        "## Ranking at fixed budgets",
        "Recall among all relevant tests at 3 tests, 5 tests, 15 seconds and 30 seconds "
        "per commit. Simulated costs are catalog estimates here. These diagnostics do "
        "not replace runtime safeguards.", table(overall, budget),
        "## At least one previously unseen path",
        f"{data['novel_file_commits']} commits with at least one path absent from training.",
        table(data["novel_files"], ["candidates", "relevant", *core]),
        "## Paired uncertainty",
        "95% percentile intervals, two-stage bootstrap over seed runs and whole commits. "
        "Differences are validation choice minus deterministic. Rate differences use "
        "percentage points. Negative count differences mean fewer events.",
        "| Metric | Deterministic | Outcome LR | V2 LR | Validation choice | Paired difference |\n"
        "|---|---:|---:|---:|---:|---:|"]
    for k in [*core, "count_reduction", "duration_reduction", "defect_misses", *budget]:
        factor = 1 if k in COUNTS else 100
        cells = []
        for name in [*LABELS, "winner_minus_fallback"]:
            lo, hi = data["intervals"][name][k]
            cells.append(f"{lo*factor:.2f} to {hi*factor:.2f}")
        sections[-1] += "\n| " + k + " | " + " | ".join(cells) + " |"
    for seed, run in data["seeds"].items():
        choice = run["selected"]
        sections.extend([f"## Seed {seed}",
                         f"Validation selected {choice} with F2 {run['validation'][choice]['f2']:.4f}.",
                         table(run["test"], core), table(run["test"], budget)])
    sections.append("See [protocol](protocol.md) for the predeclared comparison and "
                    "[results](results.json) for all validation settings, hashes and paired intervals. "
                    "The simulation shares a topology across runs and has correlated defect episodes. "
                    "These intervals do not establish real CI performance.")
    return "\n\n".join(sections) + "\n"


if __name__ == "__main__":
    (ROOT / "comparison.md").write_text(
        render(json.loads((ROOT / "results.json").read_bytes())), encoding="utf-8")
