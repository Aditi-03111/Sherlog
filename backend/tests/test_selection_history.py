"""Regression checks for the offline selector experiment."""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from incident_agent.eval import selection_history as replay
from incident_agent.validate.catalog import load_persisted_test_history

DATA = Path(__file__).resolve().parents[2] / "docs" / "selector"


def test_seeded_schema_and_compatibility():
    rows = replay.generate()
    replay.validate(rows)
    assert rows == replay.generate()
    assert rows != replay.generate(replay.SEED + 1)
    assert len(rows) == 990
    assert 0.05 < sum(r.regression_relevant for r in rows) / len(rows) < 0.3
    saved = DATA / "synthetic.json"
    assert json.loads(saved.read_bytes()) == [r.model_dump(mode="json") for r in rows]
    loaded = load_persisted_test_history(history_path=saved)
    assert len(loaded) == len(rows)
    assert [r.outcome for r in loaded] == [r.outcome for r in rows]
    with pytest.raises(ValidationError):
        replay.ReplayRow.model_validate(dict(rows[0].model_dump(), duration_ms=-1))


@pytest.mark.parametrize("field", ["split", "previous_failures", "regression_relevant", "commit_sha"])
def test_detect_corrupt_history(field):
    rows = replay.generate()
    values = dict(split="test", previous_failures=99,
                  regression_relevant=not rows[0].regression_relevant,
                  commit_sha=rows[-1].commit_sha)
    rows[0] = rows[0].model_copy(update={field: values[field]})
    with pytest.raises(ValueError):
        replay.validate(rows)


def test_only_train_commits_reach_fit(monkeypatch):
    rows = replay.generate()
    groups = {s: {r.commit_sha for r in rows if r.split == s} for s in replay.SPLITS}
    assert sum(map(len, groups.values())) == len(set.union(*groups.values())) == 90
    original = replay.TestSelectionService
    fitted = []

    def checked_service(historical_records):
        fitted.append({r.commit_sha for r in historical_records})
        assert len(historical_records) == 660
        return original(historical_records=historical_records)

    monkeypatch.setattr(replay, "TestSelectionService", checked_service)
    report = replay.evaluate(rows)
    assert fitted == [groups["train"]]
    assert report == replay.evaluate(rows)
    for split, methods in report.items():
        assert set(methods) == {"fallback", "ml"}
        positives = sum(r.regression_relevant for r in rows if r.split == split)
        for result in methods.values():
            assert result["candidates"] == 165
            assert result["true_positives"] + result["false_negatives"] == positives


def test_metrics_count_misses_and_duration():
    rows = replay.generate()[:3]
    for i, row in enumerate(rows):
        row.regression_relevant = i != 1
        row.duration_ms = [10, 20, 70][i]
    result = replay.metrics(rows, {(r.commit_sha, r.test_id) for r in rows[:2]})
    assert result["precision"] == result["recall"] == result["f1"] == 0.5
    assert result["false_negatives"] == 1
    assert result["duration_reduction"] == 0.7
    assert result["count_reduction"] == 0.3333


def test_fresh_replay_disjoint_and_tuning_refuses_test_rows():
    from incident_agent.eval.tune_selector import COMMITS, FRESH_SEED, tune

    rows = replay.generate(holdout_seed=FRESH_SEED, holdout_commits=COMMITS)
    replay.validate(rows, holdout_commits=COMMITS)
    original = replay.generate()
    assert rows[:825] == original[:825]
    assert not {r.commit_sha for r in original} & {r.commit_sha for r in rows[825:]}
    with pytest.raises(ValueError):
        tune(rows[:660], rows[825:])
    with pytest.raises(ValueError):
        tune(rows[825:], rows[660:825])


def test_tuning_uses_declared_validation_rule():
    from incident_agent.eval.tune_selector import tune

    rows = replay.generate()
    models, grid, best = tune(rows[:660], rows[660:825])
    assert len(grid) == 15
    for model in models.values():
        assert len(model.historical_records) == 660
    assert best == max(grid, key=lambda x: (x["recall"] >= .9, x["f2"], -x["selected"]))
    assert all(r["candidates"] == 165 for r in grid)


def test_selector_options_preserve_defaults_and_reject_invalid_parameters():
    with pytest.raises(ValueError):
        replay.TestSelectionService(regularization_c=0)
    model = replay.TestSelectionService()
    request = replay.TestSelectionRequest(affected_services=["api"])
    with pytest.raises(ValueError):
        model.select_tests(request, ml_threshold=1.1)
    assert model.select_tests(request).selection_mode == "deterministic_fallback"
    assert model.regularization_c == 1.0
