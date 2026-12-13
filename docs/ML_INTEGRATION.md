# Validate integration

## What runs

The existing FastAPI application serves the Workbench and all Validate routes. No additional service or npm project is required. The opt-in adapter in backend/src/incident_agent/validate/integrated.py reuses TestSelectionRequest, CandidateTest, SelectedTest, TestSelectionResult, Report and ValidationReport. The original selector remains available with its team default of 0.45 and the original duration masking. Its offline Phase 2 comparison subclass restores the older 0.35 setting and full vectors. The frozen JSON catalog preserves the old dataset generator. Execution always resolves the team catalog, never synthetic IDs or targets supplied by a browser.

## Artifact trust and provenance

The offline command python -m incident_agent.validate.train_demo runs the V2 generator with seed 260213. It uses only training commits 0–399, selects the Phase 2 estimator family on 400–449 and fits an optional sigmoid on held-out logits on 450–499. Commits 500–699 are excluded from training and configuration. The selected logistic pipeline contains its fitted scaler. The displayed family suffix identifies the validation cutoff, not a separate runtime exclusion rule. Scores go into budget optimization directly. There was no universal serialized winning model across earlier seeds. The demo is a reproducible local fit with the existing candidate families. Do not cite five-seed metrics as accuracy for this particular artifact.

The trainer writes backend/ml_artifacts/validate.joblib atomically. The loader requires an operator-supplied SHA-256 pin and a path immediately under that directory. It checks the exact bytes before Joblib deserialization, then checks the bundle version, sklearn version, class order, vector width, preprocessing schema and calibration shape. The cache key includes modification time and digest. Never accept a model or its digest from a request. Joblib can execute code. Trust only artifacts and pins from your own build. Git includes the pinned demo model. The Docker image excludes it and Compose mounts it read-only. Restart after changing settings. The legacy retrain endpoint is separate from this artifact.

## Selection and safety

The feature order comes from FEATURE_NAMES. The vector contains file overlap, service and dependency matches, token similarity, historical and recent failures, co-failures, high-risk change, incident risk, UI relevance and log duration. A report supplies linked changes, evidence, observed facts, proposed action, incident description, service, severity and downstream metadata. Hypotheses contribute terms, not confirmed diagnoses. Generated paths are excluded from the integrated changed-file list. Only the payment fixture uses frozen synthetic defect, flake and execution history. Ordinary reports use configured local records or JUnit history. Unknown defect attribution remains unknown. Existing V2 component coverage is a heuristic keyed by catalog tags.

The optimizer maximizes feasible protection count first. Phase 4 uses exact subset enumeration through its shared 18-candidate limit. Above that, Phase 5 uses resource-aware conservative time discretization or hybrid ranking. Combined count and time caps are both hard. Durations are rounded upward and budgets down. Infeasible protection, missing duration, missing coverage and empty plans require review. The UI-only smoke test is excluded when irrelevant. View exclusions separately from protected deferrals. Estimates cannot guarantee wall time. The project runner enforces a separate bounded timeout per target.

Default mode is uncalibrated. Missing, incompatible or disabled models and failed prediction use the team deterministic scorer on explicit integrated requests. An independent emergency rule path packs shortest mandatory tests first if the optimizer fails. Disabling fallback refuses the plan on an enabled model error. Legacy callers omitting selection_strategy with ML disabled retain previous behavior, including existing optional legacy fitting. The integrated path never fits during preview or execution.

## API and persistence

Use the existing authorization header where required. All added endpoints enforce require_api_auth.

| Route | Purpose |
|---|---|
| GET /validate/model | Availability, version, family, default budget, calibration and warning |
| POST /validate/select | Existing direct selection contract extended with optional selection_strategy |
| POST /reports/{id}/validate/preview | Plan with no execution or saved validation |
| POST /reports/{id}/validate | Recompute and execute approved targets. A supplied stale plan_id returns HTTP 409 |
| GET /reports/{id}/validation | Latest completed run |
| GET /reports/{id}/validation/history | Latest plus up to ten preceding results |
| GET /reports/{id}/remediation | Validation handoff, review state and current human gate |

Report requests support selection_strategy auto or deterministic, budget_ms, max_tests and existing runner options. Preview and execution use the same selection input and candidate fingerprint. Omit max_tests for an uncapped count on integrated requests. A zero budget produces an empty review-required plan. Execution is synchronous. The Workbench indicates running until the response returns. No asynchronous job or resumable queue is implied.

The runner accepts catalog IDs only and maps to fixed pytest or browser targets. It uses temporary working directories, stripped service credentials, mock services, test timeouts and redacted details. A temporary subprocess is not an OS security boundary. All repository code must be trusted. The per-case JUnit total and total wall time are distinct. Missing targets, rejected tests, skipped cases, timeouts and no evidence cannot produce a successful integrated run. Outside the payment fixture this workflow provides baseline evidence only. The payment fixture independently measures the proposed pool in SQLite. It does not apply an arbitrary patch or change a deployed service.

The report JSON is persisted in the existing store. No migration, new table or Redis key scheme is needed. The handoff includes validation and candidate IDs, target list, failures, review flag, deferred protection and scope. A current passing validation, matching candidate configuration and separate human approval bound to its validation ID are required. No path automatically approves or executes remediation. The existing demo run and report history can contain sensitive incident information. Protect the database and restrict API access.

## Deployment controls

See .env.example for AEGIS_ML_ENABLED, AEGIS_ML_MODEL_PATH, AEGIS_ML_SHA256, AEGIS_ML_STRATEGY, AEGIS_ML_CALIBRATION_ENABLED, AEGIS_ML_DEFAULT_BUDGET_SECONDS and AEGIS_ML_FALLBACK_ENABLED. Use the Validate dependencies in backend/requirements-dev.txt for execution. The demo image includes pytest and browser binaries. The optional Compose override mounts the verified local artifact read-only and checks the active version via /validate/model. Windows and Linux use pathlib. Linux container startup is pending a functioning engine.
