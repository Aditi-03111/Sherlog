"""Chronological model fitting and probability calibration."""
import numpy as np
from scipy.special import logit
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    log_loss,
    precision_recall_curve,
    roc_auc_score,
)

from . import eval_critical as p4
from .eval_critical import prev


def windows(data):
    rows = data["commits"]
    if len(rows) != 700 or any(c["index"] != i or c["split"] !=
            ("train" if i < 400 else "validation" if i < 500 else "test")
            for i, c in enumerate(rows)):
        raise ValueError("Invalid timeline")
    return rows[:425], rows[425:450], rows[450:500], rows[500:]


def pairs(rows):
    y, x = [], []
    for c, items, values in rows:
        truth = {r["test_id"] for r in c["runs"] if r["regression_relevant"]}
        for t in items:
            y.append(int(t.test_id in truth))
            x.append(values["phase2"][t.test_id])
    return np.array(y), np.array(x)


def logits(x):
    return logit(np.clip(x, 1e-6, 1-1e-6)).reshape(-1, 1)


def calibrators(y, x):
    if len(set(y)) < 2:
        return {"raw": np.asarray}
    lr = LogisticRegression(C=1e4).fit(logits(x), y)
    iso = IsotonicRegression(out_of_bounds="clip").fit(x, y)
    return {"raw": np.asarray, "platt": lambda p: lr.predict_proba(logits(p))[:, 1],
            "isotonic": iso.predict}


def fit(data):
    prefix, calibration, validation, _ = windows(data)
    early = dict(tests=data["tests"], commits=prefix)
    name, models, history, prior = prev.fit(early)

    def prepare(part):
        return list(prev.prepare(early, part, models, history, prior))

    w3, _ = prev.tune(prepare(prefix[400:]), early["tests"])
    maps = calibrators(*pairs(prepare(calibration)))
    val = prepare(validation)
    w4, _ = p4.tune(val, early["tests"])
    y, x = pairs(val)
    scores = {k: float(brier_score_loss(y, f(x))) for k, f in maps.items() if k != "raw"}
    choice = min(scores, key=scores.get) if scores else "raw"
    config = dict(family=name, w3=w3, w4=w4, choice=choice, validation=scores)
    return config, maps, prepare


def reliability(y, x):
    idx = np.minimum((x*10).astype(int), 9)
    bins = [(int(sum(idx == j)), float(x[idx == j].mean()), float(y[idx == j].mean()))
            for j in range(10) if (idx == j).any()]
    errors = [(n, abs(p-q)) for n, p, q in bins]
    precision, recall, _ = precision_recall_curve(y, x)
    return dict(brier=float(brier_score_loss(y, x)), logloss=float(log_loss(y, x)),
                ece=sum(n*d for n, d in errors)/len(y), mce=max(d for _, d in errors),
                auc=float(roc_auc_score(y, x)), ap=float(average_precision_score(y, x)),
                bins=bins, pr=list(zip(recall.tolist(), precision.tolist(), strict=False)))
