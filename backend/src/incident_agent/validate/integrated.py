"""Budget-aware Validate adapter. No fitting, external model URLs or client targets."""
import hashlib
import io
import json
from functools import lru_cache
from math import ceil, isfinite
from pathlib import Path

from ..models import SelectedTest, TestSelectionResult
from .catalog import default_test_catalog, load_persisted_test_history
from .features import (
    FEATURE_NAMES,
    HistoryIndex,
    extract_feature_vector,
    is_high_risk_change,
    is_ui_relevant_change,
)
from .selector import DeterministicTestSelector

ROOT = Path(__file__).resolve().parents[3] / "ml_artifacts"


@lru_cache(maxsize=4)
def _load(path, digest, modified):
    import joblib
    import sklearn

    raw = Path(path).read_bytes()
    if not digest or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Untrusted digest")
    # Deserialize the very bytes verified against deployment configuration.
    model = joblib.load(io.BytesIO(raw))
    if (model["format"] != 1 or model["sklearn"] != sklearn.__version__
            or tuple(model["features"]) != FEATURE_NAMES
            or model["estimator"].n_features_in_ != len(FEATURE_NAMES)
            or list(model["estimator"].classes_) != [0, 1]
            or model["calibration"].n_features_in_ != 1
            or not isinstance(model["history"], HistoryIndex)):
        raise ValueError("Incompatible model")
    return model


def bundle(settings):
    if not settings.aegis_ml_enabled:
        return None, "ML disabled"
    try:
        path = (ROOT/settings.aegis_ml_model_path).resolve()
        if path.parent != ROOT.resolve() or path.suffix != ".joblib":
            return None, "Invalid artifact location"
        if not path.is_file():
            return None, "Missing model artifact"
        return _load(path, settings.aegis_ml_sha256, path.stat().st_mtime_ns), None
    except Exception:
        return None, "Model failed integrity, schema or dependency checks"


def health(settings):
    model, warning = bundle(settings)
    return dict(enabled=settings.aegis_ml_enabled, available=model is not None, reason=warning,
                version=settings.aegis_ml_sha256[:12] if model else None,
                family=model["family"] if model else None,
                calibration=settings.aegis_ml_calibration_enabled,
                budget_seconds=settings.aegis_ml_default_budget_seconds)


def _rule_plan(signals, cap, budget):
    """Independent emergency path if either optimization engine fails."""
    from ..eval.scale5 import Result

    unknown = {x.test_id for x in signals if not x.duration_ms
               or not isfinite(x.duration_ms) or x.duration_ms < 0}
    mandatory = {x.test_id for x in signals if x.protected}
    valid = [x for x in signals if x.test_id not in unknown]
    # Shortest mandatory prefix maximizes feasible protected cardinality.
    valid.sort(key=lambda x: (not x.protected, ceil(x.duration_ms) if x.protected else 0,
                              -x.fallback, x.test_id))
    used, ids = 0, []
    for x in valid:
        if cap is not None and len(ids) >= cap:
            break
        if used + ceil(x.duration_ms) <= budget:
            used += ceil(x.duration_ms)
            ids.append(x.test_id)
    return Result(tuple(ids), tuple(sorted(mandatory.difference(ids))), tuple(sorted(unknown)),
                  used, 0., "emergency_rule", True)


def select(req, settings, *, demo=False, catalog=None):
    from ..eval.critical import risk_signal
    from ..eval.history_v2 import COVERAGE
    from ..eval.priority import signal
    from ..eval.scale5 import solve

    roster = default_test_catalog() if catalog is None else catalog
    model, reason = bundle(settings)
    mode = req.selection_strategy or settings.aegis_ml_strategy
    if mode == "deterministic":
        model, reason = None, "Deterministic ranking requested"
    budget = int(req.budget_ms if req.budget_ms is not None else
                 settings.aegis_ml_default_budget_seconds*1000)
    critical = req.incident_severity == "critical"
    rule = DeterministicTestSelector()
    history_warning = None
    try:
        history = HistoryIndex.from_records(load_persisted_test_history(
            history_path=settings.test_history_path, junit_dir=settings.junit_reports_dir))
    except Exception:
        history = HistoryIndex()
        model, reason = None, "Unavailable history"
        history_warning = reason
    prior = {}
    if model and demo:
        history, prior = model["history"], model["prior"]
    signals, vectors, tests, coverage, blocked, missing = [], [], {}, {}, [], []
    for t in roster:
        k = t.test_id
        if t.runner == "playwright" and not (req.include_playwright and is_ui_relevant_change(req)):
            blocked.append(k)
            continue
        cov = COVERAGE.get(t.tags[0], ()) if t.tags else ()
        coverage[k] = cov
        try:
            vector, _, _ = extract_feature_vector(t, req, history)
            fallback, _, why = rule.score_candidate(t, req, history)
            if not all(isfinite(v) for v in vector):
                raise ValueError("Non-finite feature")
        except (ValueError, TypeError, ArithmeticError, KeyError):
            model, reason = None, "Feature extraction unavailable"
            vector, fallback, why = [], 0., ["Insufficient features"]
            missing.append(k)
        counts = tuple(prior.get((k, field), 0) for field in ("runs", "defect", "flake"))
        item = signal(t, req, cov, counts, fallback)
        if not t.services or not cov:
            missing.append(k)
        signals.append(item)
        vectors.append(vector)
        tests[k] = (t, why)
    predictions = {}
    calibrated = False
    if model and vectors:
        try:
            raw = model["estimator"].predict_proba(vectors)[:, 1]
            if settings.aegis_ml_calibration_enabled:
                from ..eval.cal5 import logits
                raw = model["calibration"].predict_proba(logits(raw))[:, 1]
                calibrated = True
            predictions = dict(zip(tests, map(float, raw), strict=True))
            if any(not 0 <= v <= 1 for v in predictions.values()):
                raise ValueError("Invalid scores")
        except Exception:
            model, reason, calibrated, predictions = None, "Prediction unavailable", False, {}
    kwargs = dict(max_tests=req.max_tests, budget_ms=budget, files=req.changed_files,
                  coverage=coverage, critical=critical)
    # Phase 4's supported exact bound, shared with the Phase 5 solver.
    from ..eval.critical import MAX_EXACT
    try:
        plan = solve(signals, predictions, algorithm="exact" if len(signals)<=MAX_EXACT else "auto", **kwargs)
        ids = set(plan.selected)
        costs = {x.test_id: ceil(x.duration_ms) for x in signals
                 if x.duration_ms and isfinite(x.duration_ms) and x.duration_ms > 0}
        if (len(ids) != len(plan.selected) or not ids.issubset(costs)
                or sum(costs[k] for k in ids) != plan.ms or plan.ms > budget
                or (req.max_tests is not None and len(ids) > req.max_tests)):
            raise ValueError("Unsafe schedule")
    except Exception:
        model, reason, calibrated, predictions = None, "Optimizer unavailable", False, {}
        plan = _rule_plan(signals, req.max_tests, budget)
    protected = [x.test_id for x in signals if x.protected]
    refused = not model and settings.aegis_ml_enabled and not settings.aegis_ml_fallback_enabled and mode != "deterministic"
    chosen = set() if refused else set(plan.selected)
    deferred = sorted(set(protected)-chosen)
    rows = []
    for item in signals:
        k = item.test_id
        t, why = tests[k]
        risk = risk_signal(item, req.changed_files, coverage[k], critical)
        if item.protected:
            why.append("Policy protected")
        if item.dependency:
            why.append("Downstream dependency")
        if item.defects:
            why.append(f"{item.defects} prior synthetic defect hits")
        why.append("Included within budget" if k in chosen else
                   "Missing duration" if k in plan.unknown else "Deferred by policy or constraints")
        rows.append(SelectedTest(test_id=k, runner=t.runner, target=t.target, services=t.services,
                    relevance_score=predictions.get(k,item.fallback), reasons=why, protected=item.protected,
                    risk_score=risk, dependency_impact=item.dependency,
                    historical_defect_rate=item.defects/item.runs if item.runs else None,
                    estimated_duration_ms=0 if k in plan.unknown else t.estimated_duration_ms))
    rows.sort(key=lambda t: (not t.protected,-t.relevance_score,t.test_id))
    selected = [t for t in rows if t.test_id in chosen]
    for rank, t in enumerate(selected,1):
        t.priority_rank = rank
    full = sum(t.estimated_duration_ms for t in roster if t.estimated_duration_ms and
               isfinite(t.estimated_duration_ms) and t.estimated_duration_ms > 0)
    result = TestSelectionResult(
        selection_mode="v2_relevance" if model else "deterministic_fallback",
        model_name=model["family"] if model else rule.model_name, fallback_reason=reason,
        model_version=settings.aegis_ml_sha256[:12] if model else None, calibrated=calibrated,
        selection_strategy=plan.algorithm, budget_ms=budget, protected_tests=protected,
        selected_tests=selected, total_candidates=len(roster), estimated_full_duration_ms=full,
        estimated_total_duration_ms=plan.ms if chosen else 0, affected_services=req.affected_services,
        high_risk_change=is_high_risk_change(req.changed_files,req.code_change_metadata),
        deferred_protected_tests=deferred, deferred_tests=sorted(set(t.test_id for t in roster)-chosen),
        excluded_tests=blocked, unknown_duration=list(plan.unknown), missing_metadata=sorted(set(missing)),
        deferred_details=[t for t in rows if t.test_id not in chosen],
        review_required=bool(deferred or plan.unknown or missing or not chosen or history_warning),
        history_source="synthetic V2 demo" if demo and model else "local history only")
    result.plan_id = hashlib.sha256(json.dumps([req.model_dump(mode="json"), result.model_dump(mode="json")],
                                              sort_keys=True).encode()).hexdigest()
    return result
