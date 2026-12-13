"""ML-based regression test selection with explainable features and deterministic fallback."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..models import (
    CandidateTest,
    SelectedTest,
    SelectionBaselineComparison,
    Severity,
    TestHistoryRecord,
    TestSelectionRequest,
    TestSelectionResult,
    ValidationRetrainResponse,
)
from .catalog import (
    default_test_catalog,
    load_persisted_test_history,
)
from .features import (
    FEATURE_NAMES,
    HistoryIndex,
    extract_feature_vector,
    is_high_risk_change,
    is_ui_relevant_change,
)


class DeterministicTestSelector:
    """Transparent rule-based baseline selector used as fallback and baseline comparator."""

    model_name = "deterministic-heuristic-v1"

    def score_candidate(
        self,
        candidate: CandidateTest,
        request: TestSelectionRequest,
        history: HistoryIndex,
    ) -> tuple[float, dict[str, float], list[str]]:
        _, feat, reasons = extract_feature_vector(candidate, request, history)
        contributions = {
            "file_overlap_score": round(0.42 * feat["file_overlap_score"], 4),
            "service_match": round(0.28 * feat["service_match"], 4),
            "dependency_match": round(0.16 * feat["dependency_match"], 4),
            "co_failure_rate": round(0.14 * feat["co_failure_rate"], 4),
            "recent_failure_flag": round(0.06 * feat["recent_failure_flag"], 4),
            "historical_fail_rate": round(0.04 * feat["historical_fail_rate"], 4),
            "component_token_jaccard": round(0.12 * feat["component_token_jaccard"], 4),
            "incident_risk_score": round(0.08 * feat["incident_risk_score"], 4),
            "ui_relevance": round(0.35 * feat["ui_relevance"], 4),
        }
        raw_score = sum(contributions.values())
        score = round(min(1.0, max(0.02, raw_score)), 4)
        if not reasons:
            reasons = ["Baseline regression coverage prior"]
        return score, contributions, reasons

    def select(
        self,
        candidates: list[CandidateTest],
        request: TestSelectionRequest,
        history: HistoryIndex,
        *,
        fallback_reason: Optional[str] = None,
    ) -> TestSelectionResult:
        ui_relevant = is_ui_relevant_change(request)
        high_risk = is_high_risk_change(
            request.changed_files, request.code_change_metadata
        )
        eligible = [
            c
            for c in candidates
            if c.runner != "playwright" or (request.include_playwright and ui_relevant)
        ]
        scored_rows: list[tuple[CandidateTest, float, dict[str, float], list[str]]] = []
        for cand in eligible:
            score, contrib, reasons = self.score_candidate(cand, request, history)
            scored_rows.append((cand, score, contrib, reasons))

        return _finalize_selection(
            scored_rows=scored_rows,
            total_candidates=len(candidates),
            request=request,
            high_risk=high_risk,
            selection_mode="deterministic_fallback",
            model_name=self.model_name,
            fallback_reason=fallback_reason,
        )


def _finalize_selection(
    *,
    scored_rows: list[tuple[CandidateTest, float, dict[str, float], list[str]]],
    total_candidates: int,
    request: TestSelectionRequest,
    high_risk: bool,
    selection_mode: str,
    model_name: str,
    fallback_reason: Optional[str],
    threshold: float = 0.25,
) -> TestSelectionResult:
    # Sort descending by relevance_score, breaking ties by value density (score / duration_ms).
    scored_rows.sort(
        key=lambda row: (
            row[1],
            row[1] / max(row[0].estimated_duration_ms, 1.0),
        ),
        reverse=True,
    )

    chosen: list[tuple[CandidateTest, float, dict[str, float], list[str]]] = []
    if high_risk:
        chosen = list(scored_rows)
    else:
        for row in scored_rows:
            if row[1] >= threshold:
                chosen.append(row)
        if not chosen and scored_rows:
            # Always keep top 2 highest-prioritized tests when no threshold match occurs.
            chosen = scored_rows[: min(2, len(scored_rows))]

    # Apply budget / max_tests constraints while keeping at least the top-1 test.
    if request.max_tests is not None and request.max_tests > 0:
        chosen = chosen[: request.max_tests]

    if request.budget_ms is not None and request.budget_ms > 0 and not high_risk:
        budgeted: list[tuple[CandidateTest, float, dict[str, float], list[str]]] = []
        acc = 0.0
        for row in chosen:
            dur = row[0].estimated_duration_ms
            if acc + dur <= request.budget_ms or not budgeted:
                budgeted.append(row)
                acc += dur
        chosen = budgeted

    selected_tests = [
        SelectedTest(
            test_id=cand.test_id,
            runner=cand.runner,
            target=cand.target,
            services=cand.services,
            relevance_score=round(score, 4),
            priority_rank=idx,
            estimated_duration_ms=cand.estimated_duration_ms,
            reasons=reasons or ["Selected by prioritization rank"],
            feature_contributions=contrib,
        )
        for idx, (cand, score, contrib, reasons) in enumerate(chosen, start=1)
    ]

    return TestSelectionResult(
        selection_mode=selection_mode,  # type: ignore[arg-type]
        model_name=model_name,
        fallback_reason=fallback_reason,
        high_risk_change=high_risk,
        affected_services=list(request.affected_services),
        selected_tests=selected_tests,
        total_candidates=total_candidates,
        estimated_total_duration_ms=round(
            sum(t.estimated_duration_ms for t in selected_tests), 2
        ),
    )


class TestSelectionService:
    """Scikit-learn test relevance predictor with explainable contributions and fallback."""

    __test__ = False
    default_threshold = 0.45
    include_duration_feature = False

    def __init__(
        self,
        *,
        test_catalog: list[CandidateTest] | None = None,
        historical_records: list[TestHistoryRecord] | None = None,
        min_training_samples: int = 12,
        regularization_c: float = 1.0,
        model_path: str | Path | None = None,
    ) -> None:
        if not 0 < regularization_c < float('inf'):
            raise ValueError('Invalid regularization')
        self.regularization_c = regularization_c
        self.catalog = list(test_catalog or default_test_catalog())
        self.catalog_by_id = {c.test_id: c for c in self.catalog}
        self.historical_records = list(historical_records or [])
        self.min_training_samples = max(4, int(min_training_samples))
        self.model_path = Path(model_path) if model_path else None
        self.deterministic = DeterministicTestSelector()
        self._pipeline = None
        self._feature_coefs: list[float] = []
        self.training_error: Optional[str] = None
        self._fit_if_possible()
        if self._pipeline is None and self.model_path and self.model_path.is_file():
            self.load_model(self.model_path)

    def save_model(self, model_path: str | Path) -> Path:
        """Persist trained Scikit-learn pipeline and metadata with Joblib."""
        import joblib

        if self._pipeline is None:
            raise RuntimeError("Cannot save ML model before a valid pipeline is trained.")
        dest = Path(model_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pipeline": self._pipeline,
            "feature_names": list(FEATURE_NAMES),
            "sample_count": len(self.historical_records),
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "model_name": "sklearn-logistic-regression-v1",
        }
        joblib.dump(payload, dest)
        self.model_path = dest
        return dest

    def load_model(self, model_path: str | Path) -> bool:
        """Load a persisted Joblib ML pipeline if its feature schema matches cleanly."""
        import joblib

        src = Path(model_path)
        if not src.is_file():
            return False
        try:
            payload = joblib.load(src)
        except Exception as exc:  # noqa: BLE001
            self.training_error = f"Failed to load persisted model '{src}': {exc}"
            return False
        if not isinstance(payload, dict) or tuple(payload.get("feature_names") or ()) != FEATURE_NAMES:
            self.training_error = (
                f"Persisted model '{src}' feature schema mismatch; using deterministic selector."
            )
            return False
        pipe = payload.get("pipeline")
        if pipe is None or "clf" not in getattr(pipe, "named_steps", {}):
            return False
        self._pipeline = pipe
        self._feature_coefs = [float(c) for c in pipe.named_steps["clf"].coef_[0]]
        self.training_error = None
        self.model_path = src
        return True

    def _build_training_matrix(
        self, records: list[TestHistoryRecord]
    ) -> tuple[list[list[float]], list[int]]:
        """Build strictly chronological training pairs (zero target leakage)."""
        ordered = sorted(records, key=lambda r: r.timestamp)
        prior_records: list[TestHistoryRecord] = []
        X: list[list[float]] = []
        y: list[int] = []

        # Group by timestamp/commit batch so records in the same run don't leak to each other.
        idx = 0
        while idx < len(ordered):
            batch_ts = ordered[idx].timestamp
            batch_sha = ordered[idx].commit_sha
            batch: list[TestHistoryRecord] = []
            while (
                idx < len(ordered)
                and ordered[idx].timestamp == batch_ts
                and ordered[idx].commit_sha == batch_sha
            ):
                batch.append(ordered[idx])
                idx += 1

            history_idx = HistoryIndex.from_records(prior_records)
            for rec in batch:
                if rec.outcome == "skipped":
                    continue
                cand = self.catalog_by_id.get(rec.test_id) or CandidateTest(
                    test_id=rec.test_id,
                    target=rec.test_id,
                    services=rec.affected_services,
                    estimated_duration_ms=rec.duration_ms or 150.0,
                )
                req = TestSelectionRequest(
                    changed_files=rec.changed_files,
                    affected_services=rec.affected_services,
                )
                vec, _, _ = extract_feature_vector(cand, req, history_idx)
                # Keep duration out of failure-probability fitting so slow tests are
                # not falsely assumed more likely to fail; duration still governs cost
                # budgeting and value-density tie-breaking in `_finalize_selection`.
                model_vec = vec if self.include_duration_feature else [*vec[:-1], 0.0]
                X.append(model_vec)
                y.append(1 if rec.outcome in ("failed", "error") else 0)

            prior_records.extend(batch)
        return X, y

    def _fit_if_possible(self) -> None:
        self._pipeline = None
        self._feature_coefs = []
        self.training_error = None

        X, y = self._build_training_matrix(self.historical_records)
        if len(X) < self.min_training_samples:
            self.training_error = (
                f"Insufficient historical test records ({len(X)} < {self.min_training_samples}); "
                "using deterministic rule-based selector."
            )
            return
        pos = sum(y)
        neg = len(y) - pos
        if pos < 2 or neg < 2:
            self.training_error = (
                f"Insufficient label diversity in historical records (positives={pos}, negatives={neg}); "
                "using deterministic rule-based selector."
            )
            return

        from sklearn.linear_model import LogisticRegression
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import StandardScaler

        pipe = Pipeline(
            [
                ("scaler", StandardScaler()),
                (
                    "clf",
                    LogisticRegression(
                        max_iter=500,
                        C=self.regularization_c,
                        class_weight="balanced",
                        random_state=42,
                    ),
                ),
            ]
        )
        pipe.fit(X, y)
        self._pipeline = pipe
        self._feature_coefs = [float(c) for c in pipe.named_steps["clf"].coef_[0]]

    def select_tests(
        self,
        request: TestSelectionRequest,
        *,
        include_baseline_eval: bool = False,
        ml_threshold: float | None = None,
    ) -> TestSelectionResult:
        if ml_threshold is None:
            ml_threshold = self.default_threshold
        if not 0 <= ml_threshold <= 1:
            raise ValueError("Invalid ML threshold")
        history = HistoryIndex.from_records(self.historical_records)
        if self._pipeline is None:
            result = self.deterministic.select(
                self.catalog,
                request,
                history,
                fallback_reason=self.training_error,
            )
        else:
            ui_relevant = is_ui_relevant_change(request)
            high_risk = is_high_risk_change(
                request.changed_files, request.code_change_metadata
            )
            eligible = [
                c
                for c in self.catalog
                if c.runner != "playwright" or (request.include_playwright and ui_relevant)
            ]
            scaler = self._pipeline.named_steps["scaler"]
            scored_rows: list[tuple[CandidateTest, float, dict[str, float], list[str]]] = []

            if eligible:
                vecs: list[list[float]] = []
                meta: list[tuple[CandidateTest, list[str]]] = []
                for cand in eligible:
                    vec, _, reasons = extract_feature_vector(cand, request, history)
                    vecs.append(vec if self.include_duration_feature else [*vec[:-1], 0.0])
                    meta.append((cand, reasons))

                probs = self._pipeline.predict_proba(vecs)[:, 1]
                scaled = scaler.transform(vecs)

                for (cand, reasons), prob, s_row in zip(meta, probs, scaled, strict=True):
                    contrib = {
                        name: round(float(coef) * float(val), 4)
                        for name, coef, val in zip(
                            FEATURE_NAMES, self._feature_coefs, s_row, strict=True
                        )
                    }
                    top_drivers = sorted(
                        ((k, v) for k, v in contrib.items() if v > 0.05),
                        key=lambda kv: kv[1],
                        reverse=True,
                    )[:2]
                    full_reasons = list(reasons)
                    if top_drivers:
                        driver_str = ", ".join(f"{k} (+{v:.2f})" for k, v in top_drivers)
                        full_reasons.append(f"ML model relevance {float(prob):.2f} driven by {driver_str}")
                    elif not full_reasons:
                        full_reasons.append(f"ML model predicted relevance {float(prob):.2f}")
                    scored_rows.append((cand, float(prob), contrib, full_reasons))

            result = _finalize_selection(
                scored_rows=scored_rows,
                total_candidates=len(self.catalog),
                request=request,
                high_risk=high_risk,
                selection_mode="sklearn_logistic",
                model_name="sklearn-logistic-regression-v1",
                fallback_reason=None,
                threshold=ml_threshold,
            )

        if include_baseline_eval and self.historical_records:
            result.baseline_comparison = self.evaluate_against_baseline(
                self.historical_records
            )
        return result

    def evaluate_against_baseline(
        self,
        records: list[TestHistoryRecord],
        train_ratio: float = 0.7,
    ) -> SelectionBaselineComparison:
        """Chronologically evaluate ML selector vs deterministic baseline without data leakage."""
        ordered = sorted(records, key=lambda r: r.timestamp)
        if len(ordered) < 6:
            return SelectionBaselineComparison(
                sample_count=len(ordered),
                notes="Insufficient historical records (<6) for chronological split evaluation.",
            )

        # Group into commit/timestamp batches so a single run isn't split across train/eval.
        batches: list[list[TestHistoryRecord]] = []
        for rec in ordered:
            if (
                batches
                and batches[-1][0].timestamp == rec.timestamp
                and batches[-1][0].commit_sha == rec.commit_sha
            ):
                batches[-1].append(rec)
            else:
                batches.append([rec])

        if len(batches) < 2:
            return SelectionBaselineComparison(
                sample_count=len(ordered),
                notes="Need at least 2 chronological execution batches for train/eval split.",
            )

        split_idx = max(1, min(len(batches) - 1, int(len(batches) * train_ratio)))
        train_records = [r for b in batches[:split_idx] for r in b]
        eval_batches = batches[split_idx:]
        eval_records = [r for b in eval_batches for r in b]

        ml_svc = TestSelectionService(
            test_catalog=self.catalog,
            historical_records=train_records,
            min_training_samples=self.min_training_samples,
        )
        base_svc = DeterministicTestSelector()
        train_history = HistoryIndex.from_records(train_records)

        ml_tp = ml_fp = ml_fn = 0
        base_tp = base_fp = base_fn = 0
        ml_durs: list[float] = []
        base_durs: list[float] = []

        for batch in eval_batches:
            actual_failed = {
                r.test_id for r in batch if r.outcome in ("failed", "error")
            }
            req = TestSelectionRequest(
                changed_files=batch[0].changed_files,
                affected_services=batch[0].affected_services,
                max_tests=3,
                include_playwright=True,
            )
            ml_res = ml_svc.select_tests(req)
            base_res = base_svc.select(self.catalog, req, train_history)

            ml_sel = {t.test_id for t in ml_res.selected_tests}
            base_sel = {t.test_id for t in base_res.selected_tests}

            ml_tp += len(ml_sel & actual_failed)
            ml_fp += len(ml_sel - actual_failed)
            ml_fn += len(actual_failed - ml_sel)
            ml_durs.append(ml_res.estimated_total_duration_ms)

            base_tp += len(base_sel & actual_failed)
            base_fp += len(base_sel - actual_failed)
            base_fn += len(actual_failed - base_sel)
            base_durs.append(base_res.estimated_total_duration_ms)

        def _prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
            p = tp / (tp + fp) if (tp + fp) else 0.0
            r = tp / (tp + fn) if (tp + fn) else 0.0
            f1 = (2 * p * r / (p + r)) if (p + r) else 0.0
            return round(p, 4), round(r, 4), round(f1, 4)

        ml_p, ml_r, ml_f1 = _prf(ml_tp, ml_fp, ml_fn)
        b_p, b_r, b_f1 = _prf(base_tp, base_fp, base_fn)

        return SelectionBaselineComparison(
            sample_count=len(ordered),
            train_count=len(train_records),
            eval_count=len(eval_records),
            ml_active=ml_svc._pipeline is not None,
            ml_precision=ml_p,
            ml_recall=ml_r,
            ml_f1=ml_f1,
            ml_avg_selected_duration_ms=round(sum(ml_durs) / len(ml_durs), 2) if ml_durs else 0.0,
            baseline_precision=b_p,
            baseline_recall=b_r,
            baseline_f1=b_f1,
            baseline_avg_selected_duration_ms=round(sum(base_durs) / len(base_durs), 2) if base_durs else 0.0,
            notes=(
                "Chronological holdout evaluation comparing ML LogisticRegression vs deterministic heuristic baseline."
                if ml_svc._pipeline is not None
                else f"ML inactive on train split ({ml_svc.training_error}); both reflect deterministic baseline."
            ),
        )


def build_selection_request_from_report(
    affected_services: list[str],
    changed_files: list[str],
    code_change_metadata: dict | None = None,
    previous_failures: list[str] | None = None,
    budget_ms: float | None = None,
    *,
    dependent_services: list[str] | None = None,
    root_cause_keywords: list[str] | None = None,
    incident_severity: Severity | None = None,
    incident_report_id: str | None = None,
    linked_evidence_refs: list[str] | None = None,
) -> TestSelectionRequest:
    """Helper converting investigation change attribution & RCA context into a test selection request."""
    components: list[str] = []
    for path in changed_files:
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        if len(parts) >= 2:
            components.append(parts[-2])
    return TestSelectionRequest(
        changed_files=changed_files,
        changed_components=list(dict.fromkeys(components)),
        affected_services=affected_services,
        dependent_services=list(dependent_services or []),
        root_cause_keywords=list(root_cause_keywords or []),
        incident_severity=incident_severity,
        incident_report_id=incident_report_id,
        linked_evidence_refs=list(linked_evidence_refs or []),
        code_change_metadata=code_change_metadata or {},
        previous_failures=list(previous_failures or []),
        budget_ms=budget_ms,
        include_playwright=True,
    )


def retrain_selection_model(
    *,
    history_path: str | Path | None = None,
    junit_dir: str | Path | None = None,
    model_path: str | Path | None = None,
    use_benchmark_history: bool = False,
    min_training_samples: int = 12,
    extra_records: list[TestHistoryRecord] | None = None,
) -> ValidationRetrainResponse:
    """Retrain the Scikit-learn selection model from feedback history and optionally save via Joblib."""
    records = load_persisted_test_history(history_path=history_path, junit_dir=junit_dir)
    records.extend(extra_records or [])
    if use_benchmark_history and len(records) < min_training_samples:
        records = [*records, *build_synthetic_training_history()]

    svc = TestSelectionService(
        historical_records=records,
        min_training_samples=min_training_samples,
    )
    ml_active = svc._pipeline is not None
    saved_path: Optional[str] = None
    if ml_active and model_path:
        saved_path = str(svc.save_model(model_path))

    comparison = svc.evaluate_against_baseline(records) if len(records) >= 6 else None
    return ValidationRetrainResponse(
        model_path=saved_path,
        sample_count=len(records),
        ml_active=ml_active,
        model_name=(
            "sklearn-logistic-regression-v1"
            if ml_active
            else DeterministicTestSelector.model_name
        ),
        training_error=svc.training_error,
        baseline_comparison=comparison,
    )


def build_synthetic_training_history() -> list[TestHistoryRecord]:
    """Return a clean benchmark history dataset (used only by explicit evals/tests)."""
    base = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    samples = [
        ("c01", ["backend/src/incident_agent/collectors/prometheus.py"], ["api"], "backend/tests/test_collectors.py", "failed", 4100.0),
        ("c01", ["backend/src/incident_agent/collectors/prometheus.py"], ["api"], "backend/tests/test_reporting.py", "passed", 180.0),
        ("c02", ["backend/src/incident_agent/llm/gemini.py"], ["gemini"], "backend/tests/test_llm.py", "failed", 420.0),
        ("c02", ["backend/src/incident_agent/llm/gemini.py"], ["gemini"], "backend/tests/test_store.py", "passed", 340.0),
        ("c03", ["services/checkout/db.py"], ["checkout", "postgres"], "backend/tests/test_store.py", "failed", 350.0),
        ("c03", ["services/checkout/db.py"], ["checkout", "postgres"], "backend/tests/test_fault_injection.py", "failed", 8000.0),
        ("c03", ["services/checkout/db.py"], ["checkout", "postgres"], "backend/tests/test_memory.py", "passed", 210.0),
        ("c04", ["frontend/app.js"], ["frontend"], "playwright::workbench-ui", "failed", 3100.0),
        ("c04", ["frontend/app.js"], ["frontend"], "backend/tests/test_store.py", "passed", 330.0),
        ("c05", ["backend/src/incident_agent/agent/correlation.py"], ["api", "jaeger"], "backend/tests/test_phase2_change_and_traces.py", "failed", 790.0),
        ("c05", ["backend/src/incident_agent/agent/correlation.py"], ["api", "jaeger"], "backend/tests/test_reporting.py", "passed", 180.0),
        ("c06", ["backend/src/incident_agent/agent/graph.py"], ["api"], "backend/tests/test_agent.py", "failed", 2500.0),
        ("c06", ["backend/src/incident_agent/agent/graph.py"], ["api"], "backend/tests/test_memory.py", "passed", 220.0),
        ("c07", ["services/payments/config.py"], ["payments", "postgres"], "backend/tests/test_store.py", "failed", 340.0),
        ("c07", ["services/payments/config.py"], ["payments", "postgres"], "backend/tests/test_fault_injection.py", "passed", 7800.0),
        ("c08", ["frontend/styles.css"], ["frontend"], "playwright::workbench-ui", "failed", 3000.0),
        ("c08", ["frontend/styles.css"], ["frontend"], "backend/tests/test_llm.py", "passed", 430.0),
        ("c09", ["backend/src/incident_agent/security.py"], ["api"], "backend/tests/test_phase1_grounding.py", "failed", 640.0),
        ("c09", ["backend/src/incident_agent/security.py"], ["api"], "backend/tests/test_reporting.py", "passed", 170.0),
        ("c10", ["backend/src/incident_agent/collectors/jaeger.py"], ["jaeger", "api"], "backend/tests/test_phase2_change_and_traces.py", "failed", 810.0),
        ("c10", ["backend/src/incident_agent/collectors/jaeger.py"], ["jaeger", "api"], "backend/tests/test_store.py", "passed", 350.0),
    ]
    from datetime import timedelta

    records: list[TestHistoryRecord] = []
    for sha, files, svcs, tid, outcome, dur in samples:
        records.append(
            TestHistoryRecord(
                test_id=tid,
                commit_sha=sha,
                changed_files=files,
                affected_services=svcs,
                outcome=outcome,  # type: ignore[arg-type]
                duration_ms=dur,
                timestamp=base + timedelta(hours=int(sha[1:])),
            )
        )
    return records
