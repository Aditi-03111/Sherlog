"""Offline dataset contracts. No model scoring or runtime state changes."""
import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest
from sklearn.base import clone

from incident_agent.eval import history_v2 as v2
from incident_agent.validate.selector import TestSelectionService as Selector

ROOT = Path(__file__).resolve().parents[2] / v2.ROOT


@pytest.fixture(scope="module")
def data():
    return json.loads((ROOT / "history.json").read_bytes())


def test_reproducible(data):
    raw = v2.encode(v2.generate())
    assert raw == (ROOT / "history.json").read_bytes()
    assert raw != v2.encode(v2.generate(v2.SEED + 10))
    meta = json.loads((ROOT / "metadata.json").read_bytes())
    assert hashlib.sha256(raw).hexdigest() == meta["sha256"]
    assert meta["splits"] == v2.summarize(data)


def test_real_variation_and_distinct_targets(data):
    meta = v2.summarize(data)
    for stats in meta.values():
        assert all(value > 0 for value in stats["feature_variance"].values())
        counts = stats["counts"]
        assert 0 < counts["relevant_pass"] < counts["relevant"]
        assert counts["irrelevant_nonpass"] > 0
        assert counts["irrelevant_selected"] and counts["relevant_unselected"]
        assert stats["history"]["previous_failures"]["max"] > 4
        assert stats["history"]["defect_history"]["distinct"] > 4
    assert meta["test"]["files_not_in_training"] > 0


def test_scenarios_and_lifecycle(data):
    commits = data["commits"]
    assert any(c["previous_open_defects"] > 1 and c["resolved"] for c in commits)
    for c in commits:
        if c["scenario"] == "multi":
            assert len(c["affected_services"]) > 1
        if c["scenario"] == "infrastructure":
            assert all(f.startswith("infra/") for f in c["changed_files"])
        if c["scenario"] == "downstream":
            assert c["injected"] and c["dependencies"]
        if c["scenario"] == "refactor":
            assert not c["injected"] and not any(r["cause"] == "defect" for r in c["runs"])
    for tid, spec in data["tests"].items():
        first = commits[spec["introduced"]]
        assert next(r for r in first["runs"] if r["test_id"] == tid)["previous_runs"] == 0


@pytest.mark.parametrize("case", ["history", "split", "duplicate", "time", "defect", "combination"])
def test_validation_rejects_corruption(data, case):
    bad = deepcopy(data)
    commits = bad["commits"]
    target = commits[500]
    if case == "history":
        target["runs"][0]["previous_failures"] += 1
    elif case == "split":
        target["split"] = "train"
    elif case == "duplicate":
        target["commit_sha"] = commits[0]["commit_sha"]
    elif case == "time":
        target["timestamp"] = commits[0]["timestamp"]
    elif case == "defect":
        target["runs"][0]["associated_defects"] = ["unknown"]
    else:
        for key in ("changed_files", "affected_services"):
            target[key] = commits[0][key]
    with pytest.raises(ValueError):
        v2.validate(bad)


def test_holdout_history_is_frozen(data):
    iterator = v2.batches(data)
    prior = []
    for c, x, _, _ in iterator:
        if c["split"] == "train":
            prior.extend(v2.records(c))
        elif c["index"] in (400, 500, 699):
            history = v2.HistoryIndex.from_records(prior)
            for r, vector in zip(c["runs"], x, strict=True):
                test = v2.CandidateTest.model_validate(data["tests"][r["test_id"]]["candidate"])
                assert vector == v2.extract_feature_vector(test, v2.request(c), history)[0]


def test_training_only_compatibility(data):
    # Use an actual catalog for new tests so unknown IDs never fall back to outcome duration.
    tests = [v2.CandidateTest.model_validate(s["candidate"]) for s in data["tests"].values()
             if s["introduced"] < v2.SIZES["train"]]
    train, vectors, relevance = [], [], []
    for c, x, y, _ in v2.batches(data):
        if c["split"] != "train":
            break
        train.extend(v2.records(c))
        vectors.extend(x)
        relevance.extend(y)
    legacy = Selector(test_catalog=tests, historical_records=train)
    assert legacy._pipeline is not None
    assert len(vectors) == len(train)
    assert relevance != [int(r.outcome != "passed") for r in train]
    # Transient schema smoke fit only. No validation/test data, predictions or persistence.
    probe = clone(legacy._pipeline).fit(vectors, relevance)
    assert probe.n_features_in_ == len(v2.FEATURE_NAMES)
    assert probe.named_steps["scaler"].var_[v2.FEATURE_NAMES.index("dependency_match")] > 0
    assert probe.named_steps["scaler"].var_[v2.FEATURE_NAMES.index("incident_risk_score")] > 0
