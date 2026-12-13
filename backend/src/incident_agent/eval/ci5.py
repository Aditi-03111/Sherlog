"""Neutral JSONL adapter and separate IOF/ROL observed-verdict replay."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime
from math import isfinite
from pathlib import Path

from .bench5 import OUT
from .priority import Signal
from .scale5 import solve

SHA = "70e18e1525445f2b1193a9e2ec793365c13e61e7e44a67ce54d8fa03ea3d7022"


def ingest(records):
    """Commit-ordered JSON objects with optional evidence and strict pre-group counts."""
    seen, prior = set(), Counter()
    group, batch, last = None, [], None
    for row in records:
        cid, tid = row.get("commit_id"), row.get("test_id")
        if not all(isinstance(x, str) and x.strip() for x in (cid, tid)):
            raise ValueError("Missing IDs")
        timestamp = row.get("timestamp") or ""
        # Python 3.10 requires an explicit offset for UTC.
        if timestamp.endswith("Z"):
            timestamp = timestamp[:-1] + "+00:00"
        stamp = datetime.fromisoformat(timestamp)
        if stamp.tzinfo is None or (last and stamp < last):
            raise ValueError("Expected chronological timezone-aware timestamps")
        last = stamp
        if cid != group:
            if cid in seen:
                raise ValueError("Non-contiguous commit")
            for r in batch:
                prior[r["test_id"], "runs"] += 1
                prior[r["test_id"], "fails"] += r["outcome"] == "failed"
            seen.add(cid)
            group, batch = cid, []
        duration = row.get("duration_ms")
        if duration is not None and (type(duration) not in (int, float) or
                                     not isfinite(duration) or duration <= 0):
            raise ValueError("Bad duration")
        if row.get("outcome") not in ("passed", "failed", "error", "skipped"):
            raise ValueError("Invalid outcome")
        for field in ("regression_relevant", "confirmed_regression", "flaky_failure", "critical"):
            if row.get(field) is not None and type(row[field]) is not bool:
                raise ValueError(field)
        if (row.get("confirmed_regression") or row.get("flaky_failure")) and (
                row["outcome"] != "failed" or
                (row.get("confirmed_regression") and row.get("flaky_failure"))):
            raise ValueError("Conflicting attribution")
        for field in ("changed_files", "dependencies", "defect_ids"):
            if row.get(field) is not None and not isinstance(row[field], list):
                raise ValueError(field)
        batch.append(row)
        yield dict(row, previous_runs=prior[tid, "runs"], previous_failures=prior[tid, "fails"])


def load(path):
    if hashlib.sha256(path.read_bytes()).hexdigest() != SHA:
        raise ValueError("Unreviewed source revision")
    groups, ids = defaultdict(lambda: defaultdict(list)), set()
    with path.open() as f:
        for r in csv.DictReader(f, delimiter=";"):
            if r["Id"] in ids or r["Verdict"] not in ("0", "1") or not r["Name"]:
                raise ValueError("Invalid IOF/ROL execution")
            ids.add(r["Id"])
            groups[int(r["Cycle"])][r["Name"]].append((int(r["Duration"]), int(r["Verdict"])))
    return groups


def replay(groups):
    # Only known cycle roster and past observations available to scheduling.
    history, costs, totals = Counter(), {}, defaultdict(Counter)
    ledger = []
    for cycle, runs in sorted(groups.items()):
        if cycle > 256:
            p = {k: (history[k, "fail"]+1)/(history[k, "n"]+2) for k in runs}
            items = [Signal(k, costs.get(k), p[k]) for k in runs]
            cap = len(items)//4
            plan = solve(items, p, max_tests=cap, penalty=0, risk_weight=0)
            known = [k for k in runs if k in costs]
            strategies = dict(adaptive=plan.selected,
                              shortest=sorted(known, key=lambda k: (costs[k], k))[:cap],
                              history=sorted(known, key=lambda k: (-p[k], k))[:cap])
            truth = {k for k, verdicts in runs.items() if any(v for _, v in verdicts)}
            for name, selection in strategies.items():
                totals[name].update(cycles=1, observed=len(runs), failed=len(truth),
                                    detected=len(truth.intersection(selection)), selected=len(selection),
                                    unknown=len(plan.unknown), violations=int(len(selection)>cap))
            ledger.append(dict(cycle=cycle, cap=cap, unknown=plan.unknown, plans=strategies,
                               observed_failures=sorted(truth)))
        for k, verdicts in runs.items():
            costs[k] = max(t for t, _ in verdicts)
            history[k, "fail"] += any(v for _, v in verdicts)
            history[k, "n"] += 1
    return dict(summary=totals, ledger=ledger)


if __name__ == "__main__":
    import sys
    result = replay(load(Path(sys.argv[1])))
    (OUT/"iofrol.json").write_text(json.dumps(result))
    print(result["summary"])
