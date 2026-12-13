"""Offline only. Relevance models never enter the application model store."""
import hashlib
import json
from dataclasses import dataclass

import joblib
import numpy as np
import sklearn
from sklearn.base import clone
from sklearn.ensemble import RandomForestClassifier

from ..models import CandidateTest
from ..validate.features import (
    FEATURE_NAMES,
    HistoryIndex,
    extract_feature_vector,
    is_high_risk_change,
    is_ui_relevant_change,
)
from ..validate.selector import DeterministicTestSelector, _finalize_selection
from ..validate.selector import TestSelectionService as LegacySelector
from . import history_v2 as v2


class TestSelectionService(LegacySelector):
    """Reproduce the archived V2 comparator without changing the team default."""
    default_threshold = .35
    include_duration_feature = True


SEEDS = (260213, 260313, 260413)
THRESHOLDS = (.15, .25, .35, .45, .55)
OUTPUT = v2.ROOT / "experiment"
RULE = DeterministicTestSelector()
METHODS = ("fallback", "legacy", "v2_logistic", "winner")


@dataclass
class ExperimentalModel:
    estimator: object
    threshold: float
    names: tuple = FEATURE_NAMES

    def predict(self, features):
        if self.names != tuple(FEATURE_NAMES):
            raise ValueError("Feature schema mismatch")
        return self.estimator.predict_proba(features)[:, 1]

    def save(self, path):
        joblib.dump({"experimental_v2": self}, path)

    @classmethod
    def load(cls, path):
        """Load only trusted, locally generated artifacts."""
        item = joblib.load(path)["experimental_v2"]
        if not isinstance(item, cls) or item.names != tuple(FEATURE_NAMES):
            raise ValueError("Invalid experimental artifact")
        return item


def read_data(seed):
    if seed == SEEDS[0]:
        raw = (v2.ROOT / "history.json").read_bytes()
        meta = json.loads((v2.ROOT / "metadata.json").read_bytes())
        if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise ValueError("V2 checksum mismatch")
        data = json.loads(raw)
    else:
        data = v2.generate(seed)
    v2.validate(data)
    return data


def training_inputs(data):
    """Only training commits enter the adapter and legacy history."""
    train = [c for c in data["commits"] if c["split"] == "train"]
    if not train or len(train) != v2.SIZES["train"]:
        raise ValueError("Incomplete training partition")
    prefix = dict(data, commits=train)
    records, features, labels = [], [], []
    for c, vectors, targets, _ in v2.batches(prefix):
        if any(type(r["regression_relevant"]) is not bool for r in c["runs"]):
            raise ValueError("Expected independent Boolean relevance")
        records.extend(v2.records(c))
        features.extend(vectors)
        labels.extend(targets)
    return records, np.asarray(features), np.asarray(labels)


def fit(data):
    v2.validate(data)
    history, x, y = training_inputs(data)
    catalog = [CandidateTest.model_validate(t["candidate"]) for t in data["tests"].values()
               if t["introduced"] < v2.SIZES["train"]]
    legacy = TestSelectionService(test_catalog=catalog, historical_records=history)
    if legacy._pipeline is None:
        raise RuntimeError(legacy.training_error)
    candidates = {
        "logistic": clone(legacy._pipeline).fit(x, y),
        "forest": RandomForestClassifier(n_estimators=150, min_samples_leaf=8,
                                         class_weight="balanced", random_state=42,
                                         n_jobs=1).fit(x, y),
    }
    return legacy, candidates, HistoryIndex.from_records(history)


def context(data, commit, history):
    """Only observable pre-run fields. Catalog order follows the commit's test roster."""
    req = v2.request(commit)
    catalog = [CandidateTest.model_validate(data["tests"][r["test_id"]]["candidate"])
               for r in commit["runs"]]
    eligible = [t for t in catalog if t.runner != "playwright" or
                (req.include_playwright and is_ui_relevant_change(req))]
    x = [extract_feature_vector(t, req, history)[0] for t in eligible]
    return req, eligible, x


def choose(req, eligible, scores, threshold, total):
    rows = [(test, float(p), {}, []) for test, p in zip(eligible, scores, strict=True)]
    result = _finalize_selection(
        scored_rows=rows, total_candidates=total, request=req,
        high_risk=is_high_risk_change(req.changed_files, req.code_change_metadata),
        selection_mode="sklearn_logistic", model_name="offline-only",
        fallback_reason=None, threshold=threshold,
    )
    return {t.test_id for t in result.selected_tests}


def budget_hits(ranked, positive, limit):
    hits = 0
    for t in ranked:
        if t.estimated_duration_ms <= limit:
            limit -= t.estimated_duration_ms
            hits += int(t.test_id in positive)
    return hits


def counts(c, eligible, scores, selected, unseen):
    runs = c["runs"]
    positives = {r["test_id"] for r in runs if r["regression_relevant"]}
    ranked = [t for t, _ in sorted(zip(eligible, scores, strict=True),
              key=lambda pair: (pair[1], pair[1] / max(1, pair[0].estimated_duration_ms)),
              reverse=True)]
    tp = len(selected & positives)
    fn = len(positives) - tp
    critical = c["incident_severity"] == "critical"
    return [tp, len(selected)-tp, fn, len(runs), fn * critical, len(positives) * critical,
            sum(r["duration_ms"] for r in runs if r["test_id"] in selected),
            sum(r["duration_ms"] for r in runs),
            sum(r["cause"] == "defect" and r["test_id"] not in selected for r in runs),
            *(sum(t.test_id in positives for t in ranked[:n]) for n in (3, 5)),
            *(budget_hits(ranked, positives, ms) for ms in (15000, 30000)),
            int(unseen)]


def summarize(totals):
    tp, fp, fn, total, missed, critical, cost, full, defects, k3, k5, b15, b30, _ = (
        np.moveaxis(np.asarray(totals, dtype=float), -1, 0)
    )
    positive = tp + fn
    return dict(candidates=total, relevant=positive, tp=tp, fp=fp, fn=fn,
                critical_misses=missed, critical_relevant=critical, defect_misses=defects,
                selected=tp+fp, precision=tp/np.maximum(tp+fp, 1),
                recall=tp/np.maximum(positive, 1), f1=2*tp/np.maximum(2*tp+fp+fn, 1),
                f2=5*tp/np.maximum(5*tp+fp+4*fn, 1),
                count_reduction=1-(tp+fp)/total, duration_reduction=1-cost/full,
                recall_3=k3/np.maximum(positive, 1), recall_5=k5/np.maximum(positive, 1),
                recall_15s=b15/np.maximum(positive, 1), recall_30s=b30/np.maximum(positive, 1))


def replay(data, history, split, models):
    commits = [c for c in data["commits"] if c["split"] == split]
    contexts = [context(data, c, history) for c in commits]
    features = [x for _, _, rows in contexts for x in rows]
    known = {p for c in data["commits"] if c["split"] == "train" for p in c["changed_files"]}
    decisions = {}
    for name, model in models.items():
        probabilities = model.predict(features) if model is not None else None
        rows, offset = [], 0
        for c, (req, eligible, _) in zip(commits, contexts, strict=True):
            if model is None:
                scores = [RULE.score_candidate(t, req, history)[0] for t in eligible]
                result = RULE.select(eligible, req, history)
                selected = {t.test_id for t in result.selected_tests}
            else:
                scores = probabilities[offset:offset+len(eligible)]
                selected = choose(req, eligible, scores, model.threshold, len(c["runs"]))
            offset += len(eligible)
            rows.append(counts(c, eligible, scores, selected, bool(set(c["changed_files"])-known)))
        decisions[name] = np.asarray(rows)
    return decisions


def calibrate(data, history, candidates):
    options = {f"{family}_{cut}": ExperimentalModel(est, cut)
               for family, est in candidates.items() for cut in THRESHOLDS}
    rows = replay(data, history, "validation", options)
    scores = {name: summarize(x.sum(axis=0)) for name, x in rows.items()}
    best = max(scores, key=lambda name: (scores[name]["f2"], -scores[name]["critical_misses"],
                                         -scores[name]["selected"], name.startswith("logistic")))
    return best, options[best], scores


def bootstrap(arrays):
    """One paired resampling plan for all methods, preserving complete commits."""
    rng = np.random.default_rng(71423)
    n, size = arrays["fallback"].shape[:2]
    seeds = rng.integers(n, size=(2000, n, 1))
    commits = rng.integers(size, size=(2000, n, size))
    # Block processing bounds peak memory on small laptops.
    draws = {}
    for name, values in arrays.items():
        totals = np.concatenate([
            values[seeds[i:i+100], commits[i:i+100]].sum(axis=(1, 2))
            for i in range(0, 2000, 100)
        ])
        draws[name] = summarize(totals)
    for name in ("winner", "v2_logistic", "legacy"):
        draws[name+"_minus_fallback"] = {
            k: v - draws["fallback"][k] for k, v in draws[name].items()
        }
    return {name: {k: np.quantile(v, [.025, .975]).tolist() for k, v in values.items()}
            for name, values in draws.items()}


def run():
    report = dict(sklearn=sklearn.__version__, seeds={}, bootstrap_seed=71423)
    arrays = {key: [] for key in METHODS}
    for seed in SEEDS:
        data = read_data(seed)
        legacy, candidates, history = fit(data)
        best, winner, validation = calibrate(data, history, candidates)
        models = dict(fallback=None, legacy=ExperimentalModel(legacy._pipeline, .35),
                      v2_logistic=ExperimentalModel(candidates["logistic"], .35), winner=winner)
        results = replay(data, history, "test", models)
        report["seeds"][seed] = dict(
            sha256=hashlib.sha256(v2.encode(data)).hexdigest(), selected=best,
            validation=validation, test={k: summarize(a.sum(axis=0)) for k, a in results.items()})
        for key in arrays:
            arrays[key].append(results[key])
    arrays = {key: np.stack(value) for key, value in arrays.items()}
    report["overall"] = {k: summarize(a.sum(axis=(0, 1))) for k, a in arrays.items()}
    report["novel_files"] = {k: summarize(a[a[:, :, -1] == 1].sum(axis=0))
                             for k, a in arrays.items()}
    report["novel_file_commits"] = int(arrays["fallback"][:, :, -1].sum())
    report["intervals"] = bootstrap(arrays)
    return report


if __name__ == "__main__":
    OUTPUT.mkdir(exist_ok=True, parents=True)
    results = run()
    (OUTPUT / "results.json").write_text(json.dumps(results, indent=2, allow_nan=False)+"\n",
                                         encoding="utf-8")
    print(json.dumps(results["overall"], indent=2))
