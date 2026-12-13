"""Offline only. Train a V2 bundle and print the digest to pin at deployment."""
import hashlib
from pathlib import Path

import joblib
import sklearn
from sklearn.linear_model import LogisticRegression

from ..eval.cal5 import logits, pairs
from ..eval.eval_priority import fit, prepare, v2
from .features import FEATURE_NAMES

ROOT = Path(__file__).resolve().parents[3] / "ml_artifacts"


def train():
    data = v2.generate(v2.SEED)
    v2.validate(data)
    prefix = dict(tests=data["tests"], commits=data["commits"][:450])
    family, models, history, prior = fit(prefix)
    y, x = pairs(prepare(prefix, data["commits"][450:500], models, history, prior))
    sigmoid = LogisticRegression(C=1e4).fit(logits(x), y)
    bundle = dict(format=1, sklearn=sklearn.__version__, features=FEATURE_NAMES,
                  family=family, estimator=models["phase2"], calibration=sigmoid,
                  history=history, prior=prior)
    ROOT.mkdir(exist_ok=True)
    path = ROOT/"validate.joblib"
    tmp = path.with_suffix(".tmp")
    joblib.dump(bundle, tmp, compress=3)
    tmp.replace(path)
    print("Trained V2", family)
    print("AEGIS_ML_SHA256=" + hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == "__main__":
    train()
