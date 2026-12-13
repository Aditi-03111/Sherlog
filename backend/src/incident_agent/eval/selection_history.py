"""Offline, seeded full-catalog replay. Never loads or writes runtime history."""
import json
import random
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha1, sha256
from itertools import groupby
from pathlib import Path

import sklearn
from pydantic import Field

from ..models import TestHistoryRecord, TestSelectionRequest
from ..validate.features import HistoryIndex
from ..validate.selector import TestSelectionService
from .frozen_catalog import default_test_catalog

SEED = 20261213
SPLITS = {"train": 60, "validation": 15, "test": 15}


class ReplayRow(TestHistoryRecord):
    commit_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    duration_ms: int = Field(gt=0)
    test_category: str
    previous_failures: int = Field(ge=0)
    defect_history: int = Field(ge=0)
    regression_relevant: bool
    split: str


def generate(seed=SEED, *, holdout_seed=None, holdout_commits=None):
    rng = random.Random(seed)
    catalog = default_test_catalog()
    failures, defects = Counter(), Counter()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    index = 0
    for split, count in SPLITS.items():
        if split == "test" and holdout_seed is not None:
            rng.seed(holdout_seed)
            seed = holdout_seed
            count = holdout_commits or count
        for _ in range(count):
            owner = rng.choice(catalog)
            service = rng.choice(owner.services)
            files = [rng.choice(owner.source_files)]
            if rng.random() < 0.35:
                extra = rng.choice(rng.choice(catalog).source_files)
                if extra not in files:
                    files.append(extra)
            commit = sha1(f"synthetic-{seed}-{index}".encode()).hexdigest()
            incident = rng.random() < 0.18
            any_failure = False
            for test in catalog:
                direct = bool(set(files).intersection(test.source_files))
                related = service in test.services
                probability = (
                    0.012 + 0.35 * direct + 0.055 * related
                    + 0.17 * (incident and related)
                    + 0.012 * min(failures[test.test_id], 4)
                    + 0.008 * min(defects[service], 4) * related
                )
                failed = rng.random() < probability
                rows.append(ReplayRow(
                    timestamp=start + timedelta(hours=6 * index),
                    commit_sha=commit, split=split, test_id=test.test_id,
                    changed_files=files, affected_services=[service],
                    test_category=test.tags[0], previous_failures=failures[test.test_id],
                    defect_history=defects[service], regression_relevant=failed,
                    outcome="failed" if failed else "passed",
                    duration_ms=max(1, round(test.estimated_duration_ms * rng.lognormvariate(0, .22))),
                ))
                if split == "train" and failed:
                    failures[test.test_id] += 1
                    any_failure = True
            defects[service] += int(any_failure)
            index += 1
    return rows


def validate(rows, *, holdout_commits=None):
    catalog = {test.test_id: test for test in default_test_catalog()}
    sizes = dict(SPLITS, test=holdout_commits or SPLITS["test"])
    expected = [s for s, n in sizes.items() for _ in range(n)]
    groups = [(key, list(batch)) for key, batch in groupby(rows, lambda r: r.commit_sha)]
    if len(groups) != len(expected) or len(set(k for k, _ in groups)) != len(groups):
        raise ValueError("Incomplete or repeated commit groups")
    failures, defects = Counter(), Counter()
    last = None
    for split, (_, batch) in zip(expected, groups, strict=True):
        first = batch[0]
        if len(batch) != len(catalog) or {r.test_id for r in batch} != set(catalog):
            raise ValueError("Expected each catalog test once per commit")
        if not first.changed_files or len(first.affected_services) != 1 or (
            last is not None and first.timestamp <= last
        ):
            raise ValueError("Invalid change or commit chronology")
        last = first.timestamp
        service = first.affected_services[0]
        for row in batch:
            if (row.split != split or row.timestamp != last
                    or row.changed_files != first.changed_files
                    or row.affected_services != first.affected_services
                    or row.test_category != catalog[row.test_id].tags[0]
                    or row.previous_failures != failures[row.test_id]
                    or row.defect_history != defects[service]
                    or row.outcome != ("failed" if row.regression_relevant else "passed")):
                raise ValueError("Inconsistent history, split or label")
        if split == "train":
            failures.update(r.test_id for r in batch if r.regression_relevant)
            defects[service] += int(any(r.regression_relevant for r in batch))


def metrics(rows, selected):
    hits = [r for r in rows if (r.commit_sha, r.test_id) in selected]
    tp = sum(r.regression_relevant for r in hits)
    positives = sum(r.regression_relevant for r in rows)
    return dict(
        candidates=len(rows), selected=len(hits), positives=positives,
        false_negatives=positives - tp, true_positives=tp,
        precision=round(tp / max(1, len(hits)), 4),
        recall=round(tp / max(1, positives), 4),
        f1=round(2 * tp / max(1, len(hits) + positives), 4),
        count_reduction=round(1 - len(hits) / len(rows), 4),
        duration_reduction=round(1 - sum(r.duration_ms for r in hits)
                                 / sum(r.duration_ms for r in rows), 4),
    )


def evaluate(rows):
    validate(rows)
    train = [TestHistoryRecord.model_validate(r.model_dump()) for r in rows if r.split == "train"]
    selector = TestSelectionService(historical_records=train)
    history = HistoryIndex.from_records(train)
    report = {}
    for split in ("validation", "test"):
        held = [r for r in rows if r.split == split]
        selected = {"fallback": set(), "ml": set()}
        for commit, batch in groupby(held, lambda r: r.commit_sha):
            row = next(batch)
            request = TestSelectionRequest(changed_files=row.changed_files,
                                           affected_services=row.affected_services)
            baseline = selector.deterministic.select(selector.catalog, request, history)
            ml = selector.select_tests(request)
            if ml.selection_mode != "sklearn_logistic":
                raise RuntimeError(ml.fallback_reason or "Model unavailable")
            for name, result in (("fallback", baseline), ("ml", ml)):
                selected[name].update((commit, t.test_id) for t in result.selected_tests)
        report[split] = {name: metrics(held, ids) for name, ids in selected.items()}
    return report


def main():
    dest = Path("docs/selector")
    dest.mkdir(parents=True, exist_ok=True)
    data = dest / "synthetic.json"
    data.write_bytes(("[" + ",\n".join(r.model_dump_json() for r in generate()) + "]\n").encode())
    rows = [ReplayRow.model_validate(r, strict=False) for r in json.loads(data.read_bytes())]
    report = dict(seed=SEED, sklearn=sklearn.__version__, rows=len(rows),
                  positives=sum(r.regression_relevant for r in rows),
                  sha256=sha256(data.read_bytes()).hexdigest(), results=evaluate(rows))
    output = json.dumps(report, indent=2)
    (dest / "results.json").write_bytes((output + "\n").encode())
    print(output)


if __name__ == "__main__":
    main()
