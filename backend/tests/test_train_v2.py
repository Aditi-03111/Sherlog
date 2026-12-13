"""Offline tests for the Phase 2 adapter, with no final-test performance queries."""
from copy import deepcopy

import numpy as np
import pytest

from incident_agent.eval import train_v2 as exp


@pytest.fixture(scope="module")
def dataset():
    return exp.read_data(exp.SEEDS[0])


@pytest.fixture(scope="module")
def fitted(dataset):
    return exp.fit(dataset)


def test_target_is_independent_and_training_only(dataset):
    records, x, y = exp.training_inputs(dataset)
    assert x.shape == (4870, len(exp.FEATURE_NAMES))
    assert y.sum() == 986
    assert {r.commit_sha for r in records} == {
        c["commit_sha"] for c in dataset["commits"] if c["split"] == "train"
    }
    assert any(target and record.outcome == "passed" for target, record in zip(y, records, strict=False))
    assert any(not target and record.outcome != "passed" for target, record in zip(y, records, strict=False))
    bad = deepcopy(dataset)
    bad["commits"][0]["runs"][0]["regression_relevant"] = "false"
    with pytest.raises(ValueError):
        exp.training_inputs(bad)


def test_current_outcomes_never_enter_features(dataset):
    changed = deepcopy(dataset)
    batch = changed["commits"][2]
    for r in batch["runs"]:
        r["outcome"] = "failed" if r["outcome"] == "passed" else "passed"
        r["duration_ms"] *= 25
        r["regression_relevant"] = not r["regression_relevant"]
    batches = [list(exp.v2.batches(dict(d, commits=d["commits"][:4])))
               for d in (dataset, changed)]
    assert batches[0][2][1] == batches[1][2][1]
    assert batches[0][2][2] != batches[1][2][2]
    assert batches[0][3][1] != batches[1][3][1]


def test_adapter_matches_inference_and_real_selector(dataset, fitted):
    legacy, models, history = fitted
    # First validation batch is strictly later than every training record.
    c, vectors, _, picked = next(b for b in exp.v2.batches(dataset)
                                 if b[0]["split"] == "validation")
    req, tests, x = exp.context(dataset, c, history)
    by_id = dict(zip([r["test_id"] for r in c["runs"]], vectors, strict=False))
    np.testing.assert_allclose(x, [by_id[t.test_id] for t in tests])
    assert picked == {t.test_id for t in exp.RULE.select(tests, req, history).selected_tests}
    for estimator in (legacy._pipeline, models["logistic"]):
        service = exp.TestSelectionService(test_catalog=tests)
        service.historical_records = legacy.historical_records
        service._pipeline = estimator
        service._feature_coefs = estimator.named_steps["clf"].coef_[0].tolist()
        expected = service.select_tests(req)
        assert expected.selection_mode == "sklearn_logistic"
        scores = estimator.predict_proba(x)[:, 1]
        assert exp.choose(req, tests, scores, .35, len(tests)) == {
            t.test_id for t in expected.selected_tests
        }


def test_test_partition_cannot_change_calibration(dataset, fitted):
    _, models, history = fitted
    reduced = dict(dataset, commits=dataset["commits"][:500])
    original = exp.calibrate(dataset, history, models)
    truncated = exp.calibrate(reduced, history, models)
    assert original[0] == truncated[0] and original[2] == truncated[2]


@pytest.mark.parametrize("family", ["logistic", "forest"])
def test_model_round_trip_and_schema_guard(tmp_path, dataset, fitted, family):
    _, models, history = fitted
    _, _, x = exp.context(dataset, dataset["commits"][400], history)
    model = exp.ExperimentalModel(models[family], .45)
    path = tmp_path / "offline.joblib"
    model.save(path)
    restored = exp.ExperimentalModel.load(path)
    assert restored.threshold == .45
    np.testing.assert_allclose(restored.predict(x), model.predict(x))
    restored.names = ("invalid",)
    restored.save(path)
    with pytest.raises(ValueError):
        exp.ExperimentalModel.load(path)


def test_budget_and_miss_accounting():
    tests = [exp.CandidateTest(test_id=str(i), target=str(i), estimated_duration_ms=ms)
             for i, ms in enumerate((20000, 5000, 10000))]
    assert exp.budget_hits(tests, {"0", "1", "2"}, 15000) == 2
    c = dict(incident_severity="critical", runs=[
        dict(test_id=t.test_id, regression_relevant=i != 1, cause="defect" if i == 2 else "clean",
             duration_ms=10) for i, t in enumerate(tests)])
    result = exp.summarize(exp.counts(c, tests, [.9, .7, .3], {"0", "1"}, True))
    assert result["fp"] == result["fn"] == result["critical_misses"] == 1
    assert result["f1"] == result["f2"] == .5
    assert result["defect_misses"] == 1
    assert result["duration_reduction"] == pytest.approx(1/3)


def test_bootstrap_preserves_method_pairing():
    a = np.ones((3, 4, 14), dtype=int)
    a[:, :, 3] = 4
    a[1, 0, 0] = 2
    result = exp.bootstrap({k: a for k in exp.METHODS})
    assert result["winner_minus_fallback"]["f2"] == [0, 0]
