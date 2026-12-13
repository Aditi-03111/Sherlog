"""Secondary ranking diagnostics on the locked synthetic comparison set."""
from itertools import groupby

from sklearn.metrics import average_precision_score, roc_auc_score

from ..models import TestHistoryRecord, TestSelectionRequest
from ..validate.features import HistoryIndex, extract_feature_vector
from .selection_history import generate, validate
from .tune_selector import COMMITS, FRESH_SEED, tune


def diagnostics():
    rows = generate(holdout_seed=FRESH_SEED, holdout_commits=COMMITS)
    validate(rows, holdout_commits=COMMITS)
    train = [r for r in rows if r.split == "train"]
    models, _, chosen = tune(train, [r for r in rows if r.split == "validation"])
    history = HistoryIndex.from_records([TestHistoryRecord.model_validate(r.model_dump())
                                         for r in train])
    held = [r for r in rows if r.split == "test"]
    candidate = models[chosen["c"]]
    features, labels = [], []
    differences = 0
    for _, batch in groupby(held, lambda r: r.commit_sha):
        tests = list(batch)
        request = TestSelectionRequest(changed_files=tests[0].changed_files,
                                       affected_services=tests[0].affected_services)
        for row in tests:
            test = candidate.catalog_by_id[row.test_id]
            features.append(extract_feature_vector(test, request, history)[0])
            labels.append(row.regression_relevant)
        ml = candidate.select_tests(request, ml_threshold=chosen["threshold"])
        base = candidate.deterministic.select(candidate.catalog, request, history)
        differences += len({t.test_id for t in ml.selected_tests} ^
                           {t.test_id for t in base.selected_tests})
    print("Candidate vs fallback decision differences:", differences)
    for label, model in (("original", models[1.0]), ("candidate", candidate)):
        # Raw scores across the full catalog, before UI filtering and high-risk overrides.
        scores = model._pipeline.predict_proba(features)[:, 1]
        print(label, "AP", average_precision_score(labels, scores),
              "ROC AUC", roc_auc_score(labels, scores))


if __name__ == "__main__":
    diagnostics()
