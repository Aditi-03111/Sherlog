"""Offline integration of the real, pinned V2 artifact with the team catalog."""
import hashlib

import joblib
import pytest
from fastapi.testclient import TestClient

from incident_agent.config import Settings, get_settings
from incident_agent.main import create_app
from incident_agent.models import TestSelectionRequest as Request
from incident_agent.validate import integrated as ml
from incident_agent.validate import train_demo
from incident_agent.validate.catalog import default_test_catalog


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    folder = tmp_path_factory.mktemp("artifact")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(train_demo, "ROOT", folder)
        m.setattr(ml, "ROOT", folder)
        train_demo.train()
        digest = hashlib.sha256((folder/"validate.joblib").read_bytes()).hexdigest()
        yield Settings(aegis_ml_enabled=True, aegis_ml_sha256=digest, mock_mode=True, llm_provider="mock")
    ml._load.cache_clear()


def test_health_cache_and_calibration(trained):
    assert ml.health(trained)["available"]
    assert ml.bundle(trained)[0] is ml.bundle(trained)[0]
    req = Request(affected_services=["api"], budget_ms=10000, max_tests=3)
    raw = ml.select(req, trained)
    assert raw.selection_strategy == "exact" and raw.model_version
    assert raw.plan_id == ml.select(req, trained).plan_id
    assert len(raw.selected_tests) <= 3 and raw.estimated_total_duration_ms <= 10000
    assert not raw.calibrated
    cal = ml.select(req, trained.model_copy(update={"aegis_ml_calibration_enabled":True}))
    assert cal.calibrated and cal.plan_id != raw.plan_id


@pytest.mark.parametrize("option", [
    {"aegis_ml_model_path":"missing.joblib"}, {"aegis_ml_enabled":False},
    {"aegis_ml_sha256":"0"*64}, {"aegis_ml_model_path":"../model.joblib"}])
def test_rule_fallback(trained, option):
    plan = ml.select(Request(budget_ms=0, affected_services=["api"], incident_severity="critical"),
                     trained.model_copy(update=option))
    assert plan.selection_mode == "deterministic_fallback" and plan.fallback_reason
    assert plan.deferred_protected_tests and not plan.selected_tests and plan.review_required


def test_schema_and_integrity(trained, monkeypatch):
    data = dict(ml.bundle(trained)[0], features=["wrong"])
    path = ml.ROOT/"invalid.joblib"
    joblib.dump(data,path)
    cfg = trained.model_copy(update={"aegis_ml_model_path":path.name,
                                     "aegis_ml_sha256":hashlib.sha256(path.read_bytes()).hexdigest()})
    assert not ml.health(cfg)["available"]
    monkeypatch.setattr(joblib,"load",lambda *_:pytest.fail("Unpinned deserialization"))
    assert not ml.health(cfg.model_copy(update={"aegis_ml_sha256":"f"*64}))["available"]


def test_prediction_failure(trained, monkeypatch):
    def fail(*args):
        raise RuntimeError("private detail")
    monkeypatch.setattr(ml.bundle(trained)[0]["estimator"],"predict_proba",fail)
    result = ml.select(Request(max_tests=1),trained)
    assert result.fallback_reason == "Prediction unavailable"
    assert len(result.selected_tests) <= 1


def test_empty_missing_cost_and_adaptive(trained):
    assert ml.select(Request(),trained,catalog=[]).review_required
    item = default_test_catalog()[0]
    req = Request(affected_services=["api"], incident_severity="critical",budget_ms=9999)
    missing = item.model_copy(update={"estimated_duration_ms":None})
    plan = ml.select(req,trained,catalog=[missing])
    assert plan.review_required and plan.deferred_protected_tests == [item.test_id]
    many = [item.model_copy(update={"test_id":str(i)}) for i in range(25)]
    plan = ml.select(req,trained,catalog=many)
    assert plan.selection_strategy == "dp" and len(plan.selected_tests)==2
    assert len(plan.deferred_protected_tests)==23


def test_api_preview_stale_and_baseline(trained, monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_ML_ENABLED","true")
    monkeypatch.setenv("AEGIS_ML_SHA256",trained.aegis_ml_sha256)
    monkeypatch.setenv("DATABASE_URL","sqlite:///"+str(tmp_path/"case.db"))
    get_settings.cache_clear()
    from incident_agent import store
    monkeypatch.setattr(store, "_store", None)
    try:
        with TestClient(create_app()) as c:
            assert c.get("/validate/model").json()["available"]
            r = c.post("/investigate",json={"title":"Checkout API latency spike","service":"api"}).json()
            url = "/reports/"+r["id"]
            assert c.post(url+"/validate/preview",json={"budget_ms":-1}).status_code == 422
            opts = {"selection_strategy":"auto","budget_ms":0}
            plan = c.post(url+"/validate/preview",json=opts).json()
            assert plan["review_required"]
            assert not c.get(url+"/validation/history").json()
            assert c.post(url+"/validate",json=dict(opts,plan_id="0"*64)).status_code == 409
            result = c.post(url+"/validate",json=dict(opts,plan_id=plan["plan_id"])).json()
            assert result["status"]=="incomplete" and result["validation_scope"]=="baseline"
            summary = c.get(url+"/remediation").json()["validation_summary"]
            assert summary["review_required"] and summary["validation_id"]==result["validation_id"]
            assert c.post(url+"/remediation/decision",json={"approved":True,"approver":"tester"}).status_code==409
            assert c.get(url+"/validation/history").json()[0]["validation_id"]==result["validation_id"]
    finally:
        get_settings.cache_clear()



def test_independent_optimizer_fallback(trained, monkeypatch):
    from incident_agent.eval import scale5

    def crash(*args, **kwargs):
        raise RuntimeError("planner error")

    monkeypatch.setattr(scale5, "solve", crash)
    req = Request(affected_services=["api"], incident_severity="critical", budget_ms=1000, max_tests=2)
    result = ml.select(req, trained)
    assert result.selection_strategy == "emergency_rule"
    assert result.review_required and result.estimated_total_duration_ms <= 1000
    assert len(result.selected_tests) == 2 and all(t.protected for t in result.selected_tests)
    assert result.deferred_protected_tests
    refused = ml.select(req, trained.model_copy(update={"aegis_ml_fallback_enabled":False}))
    assert refused.review_required and not refused.selected_tests
    assert refused.estimated_total_duration_ms == 0
