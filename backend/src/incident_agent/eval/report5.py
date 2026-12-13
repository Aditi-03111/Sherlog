"""Render charts only from completed runs."""
import json
import os

os.environ.setdefault("MPLBACKEND", "Agg")
import matplotlib.pyplot as plt
import numpy as np

from .stats5 import OUT, SEEDS, analyze, ci_stats

plt.rcParams.update({"axes.spines.right": False, "axes.spines.top": False,
                     "axes.grid": True, "axes.axisbelow": True, "grid.alpha": .17,
                     "axes.titleweight": "bold", "font.size": 10,
                     "axes.prop_cycle": plt.cycler(color=["#235785","#df7634","#008672",
                                                         "#894090","#273449","#aa3848"])})
LABEL = {"p2":"Phase 2", "p3":"Phase 3", "p4":"Phase 4",
         "raw5":"Phase 5 raw", "cal5":"Phase 5 calibrated"}


def save(fig, name):
    fig.tight_layout(pad=1.7)
    fig.savefig(OUT/f"{name}.png", dpi=180, bbox_inches="tight")
    plt.close(fig)


def reference():
    data = json.loads((OUT/"scale.json").read_text())
    fig, axes = plt.subplots(1, 2, figsize=(12, 5))
    for ax, key, label in zip(axes, ("latency_ms", "peak_bytes"),
                              ("Median planner time (ms)", "Peak traced allocations (MiB)"), strict=False):
        for mode in ("greedy", "dp", "hybrid", "auto", "exact"):
            rows = [r for r in data if r["method"] == mode]
            ax.loglog([r["n"] for r in rows], [r[key]/(1 if key=="latency_ms" else 2**20)
                      for r in rows], marker="o", label=mode, ls="--" if mode=="auto" else "-")
        ax.set(xlabel="Candidate tests", ylabel=label)
        ax.legend(frameon=False)
    fig.suptitle("Synthetic stress benchmark  |  25% time limit", fontsize=15)
    save(fig, "scale")
    real = json.loads((OUT/"iofrol.json").read_text())
    (OUT/"cycle_intervals.json").write_text(json.dumps(ci_stats(real), indent=2))
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.6))
    for name in real["summary"]:
        running = np.cumsum([len(set(c["observed_failures"]).intersection(c["plans"][name]))
                             for c in real["ledger"]])
        axes[0].plot([c["cycle"] for c in real["ledger"]], running,
                     label=f"{name} ({running[-1]})", ls="--" if name=="history" else "-")
    axes[0].set(title="ABB IOF/ROL  |  observed failures", xlabel="CI cycle",
                ylabel="Cumulative failed test-cycle pairs selected")
    axes[0].legend(frameon=False)
    old = json.loads((OUT.parent/"phase4/results.json").read_text())["overall"]
    for name in ("phase2","phase3","balanced"):
        rows = [old[b][name] for b in ("top3","top5","15s","30s")]
        axes[1].scatter([r["mean_seconds"] for r in rows], [100*r["recall"] for r in rows],
                        label=name, s=60, alpha=.8)
    axes[1].set(title="Earlier synthetic assessment  |  relevance",
                ylabel="Relevant tests covered (%)", xlabel="Estimated seconds per commit")
    axes[1].legend(frameon=False)
    fig.suptitle("Separate endpoints and budgets  |  no cross-dataset effect estimate")
    save(fig, "tracks")


def charts(pool, runs):
    fig, axes = plt.subplots(2, 2, figsize=(12, 9))
    for name, label in LABEL.items():
        for ax, key in zip(axes[0], ("recall","critical_recall"), strict=False):
            times = [15,30,60,120]
            ax.plot(times, [pool[f"{s}s"][name][key]*100 for s in times], marker="o", label=label)
            ax.set(title=key.replace("_"," ").title()+" (%)", xlabel="Budget (seconds)", xticks=times)
        points = sorted((r[name]["mean_seconds"], r[name]["recall"]*100) for r in pool.values())
        axes[1,0].scatter(*zip(*points, strict=False), label=label, s=26)
    axes[0,0].legend(frameon=False, fontsize=8)
    frontier = []
    for cost, recall in sorted((d["mean_seconds"], d["recall"]*100) for g in pool.values()
                               for k,d in g.items() if not k.startswith("no_")):
        if not frontier or recall > frontier[-1][1]:
            frontier.append((cost,recall))
    axes[1,0].plot(*zip(*frontier, strict=False), color="#333333", ls=":", label="Pareto frontier (9 methods)")
    axes[1,0].set(xlabel="Estimated seconds per commit", ylabel="Recall (%)", title="Cost and coverage")
    axes[1,0].legend(frameon=False, fontsize=8)
    base = pool["30s"]
    names = ["raw5"]+[k for k in base if k.startswith("no_")]
    axes[1,1].barh(["calibration" if k=="raw5" else k[3:] for k in names],
                   [100*(base[k]["recall"]-base["cal5"]["recall"]) for k in names])
    axes[1,1].set(title="30 s ablation", xlabel="Recall change after removal (percentage points)")
    fig.suptitle("Synthetic V2  |  1,000 assessment commits", fontsize=15)
    save(fig, "coverage")
    fig, axes = plt.subplots(1, 3, figsize=(15, 5))
    axes[0].plot([0,1],[0,1], color="gray", ls=":")
    for i, name in enumerate(("raw","platt","isotonic")):
        curves = [r["curves"][name] for r in runs]
        groups = {}
        for c in curves:
            for n, p, y in c["bins"]:
                groups.setdefault(min(int(p*10),9), []).append([n,n*p,n*y])
        points = []
        for _, rows in sorted(groups.items()):
            n, p, y = np.sum(rows,axis=0)
            points.append((p/n,y/n))
        axes[0].plot(*zip(*points, strict=False), marker="o",label=name)
        axes[1].bar(np.arange(len(runs))+.25*i,[r["brier"] for r in curves],width=.24,label=name)
        for j,c in enumerate(curves):
            axes[2].plot(*zip(*reversed(c["pr"]), strict=False), color=f"C{i}", alpha=.55, lw=1,
                         label=name if j==0 else None)
    axes[0].set(title="Reliability", xlabel="Mean prediction", ylabel="Observed relevance")
    axes[1].set(title="Brier score", xlabel="Seed index", xticks=np.arange(len(runs))+.25,
                xticklabels=range(1,len(runs)+1))
    axes[2].set(title="Precision–recall by seed", xlabel="Recall", ylabel="Precision")
    for ax in axes:
        ax.legend(frameon=False)
    fig.suptitle("Synthetic V2  |  eligible tests only", fontsize=15)
    save(fig, "calibration")
    fields = ("brier","logloss","ece","mce","auc","ap")
    table = {k:{f:float(np.mean([r["curves"][r["config"]["choice"] if k=="chosen" else k][f]
                                 for r in runs])) for f in fields}
             for k in ("raw","platt","isotonic","chosen")}
    (OUT/"calibration.json").write_text(json.dumps(table,indent=2))


if __name__ == "__main__":
    reference()
    if all((OUT/f"{s}.json").exists() for s in SEEDS):
        charts(*analyze())
