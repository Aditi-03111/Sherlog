"""Validation-only model selection followed by one fixed, independent synthetic replay."""
import json
from itertools import groupby
from pathlib import Path

from ..models import TestHistoryRecord, TestSelectionRequest
from ..validate.features import HistoryIndex
from ..validate.selector import TestSelectionService
from .selection_history import generate, metrics, validate

FRESH_SEED = 20261214
COMMITS = 150
DEFAULT = (1.0, 0.35)


def score(model, held, threshold):
    selected = set()
    history = HistoryIndex.from_records(model.historical_records)
    for commit, batch in groupby(held, lambda r: r.commit_sha):
        row = next(batch)
        request = TestSelectionRequest(
            changed_files=row.changed_files, affected_services=row.affected_services
        )
        if threshold is None:
            result = model.deterministic.select(model.catalog, request, history)
        else:
            result = model.select_tests(request, ml_threshold=threshold)
            if result.selection_mode != "sklearn_logistic":
                raise RuntimeError(result.fallback_reason or "ML unavailable")
        selected.update((commit, t.test_id) for t in result.selected_tests)
    result = metrics(held, selected)
    result["f2"] = round(5 * result["true_positives"] /
                         max(1, 4 * result["positives"] + result["selected"]), 5)
    return result


def tune(train, validation):
    if not train or not validation or any(r.split != "train" for r in train) or any(
        r.split != "validation" for r in validation
    ):
        raise ValueError("Only training and validation commits may enter tuning")
    if max(r.timestamp for r in train) >= min(r.timestamp for r in validation) or (
        {r.commit_sha for r in train} & {r.commit_sha for r in validation}
    ):
        raise ValueError("Overlapping commits or timestamps")
    history = [TestHistoryRecord.model_validate(r.model_dump()) for r in train]
    models, grid = {}, []
    for c in (1.0, 0.1, 0.01):
        model = TestSelectionService(historical_records=history, regularization_c=c)
        models[c] = model
        for threshold in (0.35, 0.30, 0.25, 0.20, 0.15):
            grid.append(dict(c=c, threshold=threshold, **score(model, validation, threshold)))
    # Prefer >=90% recall, then F2, then fewer executions. No test data involved.
    best = max(grid, key=lambda x: (x["recall"] >= 0.9, x["f2"], -x["selected"]))
    return models, grid, best


def run():
    rows = generate(holdout_seed=FRESH_SEED, holdout_commits=COMMITS)
    validate(rows, holdout_commits=COMMITS)
    models, grid, best = tune([r for r in rows if r.split == "train"],
                              [r for r in rows if r.split == "validation"])
    held = [r for r in rows if r.split == "test"]
    original = models[DEFAULT[0]]
    return dict(seed=FRESH_SEED, commits=COMMITS, validation_grid=grid, chosen=best,
                holdout=dict(fallback=score(original, held, None),
                             original=score(original, held, DEFAULT[1]),
                             candidate=score(models[best["c"]], held, best["threshold"])))


if __name__ == "__main__":
    report = run()
    Path("docs/selector/tuning.json").write_bytes((json.dumps(report, indent=2) + "\n").encode())
    print(report["chosen"], report["holdout"])
