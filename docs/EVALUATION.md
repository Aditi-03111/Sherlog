# Reproducible Evaluation — AEGIS vs. Naive Single-Prompt Baseline

**Date:** 2026-12-13
**Command:** `PYTHONPATH=backend/src python -m incident_agent.eval.fault_injection --benchmark --provider mock --json`

---

## 1. Benchmark Scope & Honest Methodology Notes

All 10 required cloud-native fault scenarios run with `MOCK_MODE=false` against `FaultTelemetryServer`. Configured collectors use their live HTTP/SDK paths (Prometheus, Alertmanager, Loki, Jaeger, Kubernetes, GitHub, Jenkins); the missing-log and missing-trace scenarios deliberately leave Loki or Jaeger unconfigured.

- **Important qualification:** The telemetry was collected live from the local fault-injection server, but the root-cause reasoning comparison below used the offline `MockProvider` (`--provider mock`) after live Gemini verification returned `403 PERMISSION_DENIED`. Therefore, these accuracy and citation figures measure the reproducible mock-reasoning path, not live Gemini performance. The run used 0 Gemini tokens / `\$0.00`. Gemini timeout, rate-limit (429), retry, usage-metadata extraction, and `google-genai 0.3.x` `$ref` schema fallback are separately verified in unit and fault-injection tests.
- **No Fabricated Numbers:** Every value below comes directly from running the reproducible `--benchmark` command above and `TestSelectionService.evaluate_against_baseline(...)`, including scenarios where Naive baseline achieved higher test-selection recall (`1.0` via running all 10 backend tests) at the expense of precision (`0.22`) and execution duration (`40,950 ms`).

---

## 2. Aggregate Comparison (10 Scenarios)

| Metric | AEGIS | Baseline (Naive Single-Prompt) |
| --- | --- | --- |
| **Scenarios Evaluated** | 10 | 10 |
| **Top-1 Root-Cause Accuracy** | **100.0%** (`10/10`) | 80.0% (`8/10`) |
| **Top-3 Root-Cause Accuracy** | **100.0%** (`10/10`) | 80.0% (`8/10`) |
| **False Change Attributions** | **0** | 2 (`innocent-frontend-deploy`, `post-onset-deployment`) |
| **Evidence Citation Validity** | **100.0%** (`1.0`) | 20.0% (`0.2`) |
| **Correct Abstention Accuracy** | **100.0%** (`1.0`) | 100.0% (`1.0`) |
| **Avg Test-Selection Precision** | **0.5167** | 0.2200 |
| **Avg Test-Selection Recall** | 0.4333 *(top-3 pruned)* | **1.0000** *(full suite)* |
| **Avg Estimated Test Execution Time** | **28,475 ms** | 40,950 ms |
| **Avg Diagnosis Time (incl. K8s/HTTP)** | **4,420.8 ms** *(observed local run; timing varies)* | 0 ms *(in-process raw JSON)* |
| **Token Usage / Estimated Cost** | 0 / \$0.00 *(offline `--provider mock`)* | 0 / \$0.00 *(offline `--provider mock`)* |

---

## 3. Per-Scenario Results (AEGIS)

| Scenario | Top-1 | False Change Attr. | Citation Validity | Abstention Correct | Test Prec. / Recall | Est. Test Time | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `oomkill-checkout` | Pass | No | 1.0 | Yes | 1.00 / 0.33 | 15,500 ms | Correlated `checkout-worker` OOMKilled + cache change |
| `db-pool-latency` | Pass | No | 1.0 | Yes | 1.00 / 1.00 | 31,850 ms | Correlated `SQLALCHEMY_POOL_SIZE` 20→5 + DB trace |
| `payment-latency-regression` | Pass | No | 1.0 | Yes | 1.00 / 1.00 | 31,850 ms | Correlated `payment-service` pool regression |
| `faulty-deployment` | Pass | No | 1.0 | Yes | 0.00 / 0.00 | 31,500 ms | Correlated `orders` config + failed Jenkins deploy |
| `innocent-frontend-deploy` | Pass | **No** | 1.0 | Yes | 0.00 / 0.00 | 31,500 ms | Excluded `frontend` CSS deploy; attributed DB pool saturation |
| `post-onset-deployment` | Pass | **No** | 1.0 | Yes | 0.50 / 0.50 | 31,500 ms | Excluded `+6m` post-onset deploy; attributed DB pool saturation |
| `missing-logs` | Pass | No | 1.0 | Yes | 0.67 / 1.00 | 31,850 ms | Surfaced `loki (unconfigured)` uncertainty note; no fabrication |
| `missing-traces` | Pass | No | 1.0 | Yes | 1.00 / 0.50 | 15,500 ms | Surfaced `jaeger (unconfigured)` uncertainty note; 0 fabricated spans |
| `gemini-timeout` | Pass | No | 1.0 | **Yes** | 0.00 / 0.00 | 31,850 ms | Explicit `timeout` error; abstained & preserved telemetry |
| `gemini-rate-limit` | Pass | No | 1.0 | **Yes** | 0.00 / 0.00 | 31,850 ms | Explicit `rate_limit` (429) error; abstained & preserved telemetry |

---

## 4. ML vs. Deterministic Test Selection (Chronological Holdout)

Executed via `TestSelectionService.evaluate_against_baseline(build_synthetic_training_history())` (`21` records split strictly chronologically into `15` train / `6` holdout evaluation records):

| Metric | Scikit-learn `LogisticRegression` | Deterministic Heuristic Baseline |
| --- | --- | --- |
| **ML Active** | `true` | N/A |
| **Precision** | **0.2000** | 0.1429 |
| **Recall** | **1.0000** | **1.0000** |
| **F1 Score** | **0.3333** | 0.2500 |
| **Avg Selected Duration** | **26,883.33 ms** | 28,366.67 ms |

> **Honest Trade-Off Note:** On small service-specific catalogs where multiple backend integration tests are broad (`15.5s–16.0s` each), top-3 pruning trades recall on unmapped services (such as `orders`) for lower runtime unless file/service mappings are enriched or high-risk rules trigger full coverage.

---

## 5. Docker Demo Validation Setup & Dependencies

- **Dockerfile targets:** `Dockerfile` builds a shared `app-base`, a slim `runtime` target without test tooling, and a `demo` target (`image: aegis:demo`, selected by `docker-compose.yml`).
- **Validation dependencies (`demo` target):** Installs `backend/requirements-dev.txt` (`pytest`, `playwright`, `pytest-asyncio`, `scikit-learn`, `joblib`), Debian package `libatomic1`, Chromium via `python -m playwright install --with-deps chromium`, and shared browser cache `PLAYWRIGHT_BROWSERS_PATH=/opt/playwright` readable by the non-root `appuser`.
- **Isolated subprocess runtime:** `IsolatedTestRunner` preserves `PLAYWRIGHT_BROWSERS_PATH` and sets `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, and `MKL_NUM_THREADS=1` inside `_build_isolated_env` so numerical libraries stay under POSIX `RLIMIT_AS` in multi-core Linux containers while still forcing `MOCK_MODE=true` and stripping server secrets (`API_AUTH_TOKEN`, `GEMINI_API_KEY`, `DATABASE_URL`, `REDIS_URL`, etc.).
- **CI coverage (`.github/workflows/docker.yml`):** Builds and tests both `target: runtime` (`/health` smoke check) and `target: demo` (live `ops/verification/docker_validation.py` checking `409` pre-validation approval gates, real in-container `pytest` + Chromium Playwright `workbench_smoke`, persisted PostgreSQL/Redis reports, allowlisted execution, and duplicate-execution idempotency).

---

## 6. Approval Prerequisites, Remediation Safety & Verified Runs

- **Backend-enforced approval gate (`backend/src/incident_agent/remediate/service.py`):** Both `POST /reports/{id}/approval` and `POST /reports/{id}/remediation/decision` enforce `_has_passing_validation(report)` at the service layer (`HTTP 409`):
  - `not_run` (no validation run): rejected (`409`).
  - `incomplete`: rejected (`409`).
  - `fail`: rejected (`409`), even when `acknowledge_validation_failure=true` is passed directly to the API.
  - `pass`: approval may proceed, binding `approved_validation_id` to the current `validation_id`; re-running validation invalidates prior approvals (`approval_invalidated` audit event).
- **Execution safety & idempotency:** `execute_remediation` rejects `pending` (`blocked_not_approved`, `409`), `rejected` (`blocked_rejected`, `409`), missing/invalid validation (`409`), and non-allowlisted actions (`blocked_not_allowlisted`, `409`). Repeated `POST /reports/{id}/remediation/execute` calls return the existing execution result without repeating the action (`audit_records` keeps a single `executed` entry). All auth (`X-API-Key`), redaction, and operator audit logging (`approver` / `actor`) remain active.
- **Latest verified checks (run with `aegis:demo` Compose stack running):**
  - `AEGIS_RUN_DOCKER_TESTS=1 AEGIS_STAGE4_TEST_DATABASE_URL='postgresql+psycopg2://incident:incident@127.0.0.1:5432/incidents' AEGIS_STAGE4_TEST_REDIS_URL='redis://127.0.0.1:6379/0' .venv/bin/pytest -q`: **170 passed** (including `backend/tests/test_docker_validation.py` against `aegis:demo` and `backend/tests/test_stage4_integration.py` against PostgreSQL 16 + Redis 7, 0 skipped).
  - `docker build --target runtime -t aegis:runtime-check .`: built cleanly.
  - `.venv/bin/ruff check . ops/`: **All checks passed**.

---

## 7. Remaining Limitations

- **Single-tenant API key & self-reported operator identity:** `X-API-Key` is a shared secret rather than per-user OIDC/SSO RBAC, so `approver` and `actor` strings are recorded verbatim from operator input / defaults rather than cryptographic SSO claims.
- **Cross-worker update locking:** Concurrency protection uses per-process locks alongside database state transitions rather than a distributed lock across multiple uvicorn workers.
- **Isolated remediation target:** `Remediate` executes allowlisted actions only against `IsolatedDemoTarget` rather than mutating a live Kubernetes cluster.
- **UI Playwright selection heuristic:** Under synthetic demo benchmark history without UI file paths in `changed_files`, the ML selector can rank broad pytest targets above `playwright::workbench-ui`; deterministic fallback or frontend file/service signals prioritize `workbench_smoke` first.
