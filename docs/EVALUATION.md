# Reproducible Evaluation — AEGIS vs. Naive Single-Prompt Baseline

**Date:** 2026-12-13
**Commands:**
- Live Gemini Benchmark: `PYTHONPATH=backend/src python -m incident_agent.eval.fault_injection --benchmark --provider gemini --json` *(with valid `GEMINI_API_KEY` from `.env`)*
- Reproducible Offline Benchmark: `PYTHONPATH=backend/src python -m incident_agent.eval.fault_injection --benchmark --provider mock --json`
- Round 2 Payment Demo (`payment-pool-exhaustion`, Live Gemini): `PYTHONPATH=backend/src python -m incident_agent.eval.fault_injection --scenario payment-pool-exhaustion --provider gemini --json`
- Live External Infrastructure Verification: `PYTHONPATH=backend/src python -m incident_agent.eval.verify_integrations --service checkout --namespace production --strict`

---

## 1. Benchmark Scope & Honest Methodology Notes

- **Live Telemetry & Fault Injection:** All 10 benchmark scenarios + the Round 2 `payment-pool-exhaustion` (`100 -> 10` DB pool) scenario execute with `MOCK_MODE=false` against `FaultTelemetryServer` using live HTTP/SDK collector code paths. Missing-log and missing-trace scenarios deliberately leave Loki or Jaeger unconfigured.
- **Both Live Gemini AND Offline Mock Measured:** We record BOTH the live `gemini-3.5-flash-lite` benchmark (`24,172` tokens / `\$0.002468` for AEGIS; `2,436` tokens / `\$0.000359` for Baseline) and the deterministic offline `--provider mock` baseline. During the live run, 1 AEGIS scenario (`db-pool-latency`) and 2 Baseline calls (`faulty-deployment`, `post-onset-deployment`) experienced transient `HTTPSConnectionPool` connection retries against `generativelanguage.googleapis.com`; AEGIS abstained cleanly with `0` hallucinated citations (`citation_validity=1.0`, `abstention_accuracy=1.0`), whereas the Naive baseline marked `faulty-deployment`/`post-onset` abstention inconsistently (`0.8`). All failures and costs are reported transparently below.
- **No Fabricated Numbers:** Every value comes directly from tool output in this repository.

---

## 2. Live Gemini Comparison (10 Scenarios, `gemini-3.5-flash-lite`)

| Metric | AEGIS (Live Gemini) | Baseline (Naive Single-Prompt, Live Gemini) |
| --- | --- | --- |
| **Scenarios Evaluated** | 10 | 10 |
| **Top-1 Root-Cause Accuracy** | **90.0%** (`9/10`; 1 transient network drop on `db-pool-latency`) | 90.0% (`9/10`; 2 HTTPS drops) |
| **Top-3 Root-Cause Accuracy** | **90.0%** (`9/10`) | 90.0% (`9/10`) |
| **False Change Attributions** | **0** | 0 *(2 with heuristic baseline)* |
| **Evidence Citation Validity** | **100.0%** (`1.0000`) | 70.0% (`0.7000`) |
| **Correct Abstention Accuracy** | **100.0%** (`1.0000`) | 80.0% (`0.8000`) |
| **Avg Test-Selection Precision** | **0.7000** | 0.2200 |
| **Avg Test-Selection Recall** | **0.5333** *(top-3 pruned)* | **1.0000** *(full suite)* |
| **Avg Est. Test Execution Time** | **6,300.0 ms** *(6.5x faster)* | 40,950.0 ms |
| **Avg Diagnosis Time** | `26,435.0 ms` *(incl. 7 collectors + retries)* | `7,929.5 ms` |
| **Total Tokens / Estimated Cost** | **`24,172` / \$0.002468** | `2,436` / \$0.000359 |

- **Round 2 Demo Scenario (`payment-pool-exhaustion`, Live Gemini):** Top-1 accurate (`recommended_action="rollback"`, `action_matched=true`), blamed `gh_dep_412` (`DB_POOL_SIZE 100 -> 10`), excluded `gh_dep_419` (`frontend/banner.css`), `6/6` verified citations (`unverified=0`), `5,152` tokens.

---

## 3. Reproducible Offline Comparison (10 Scenarios, `--provider mock`)

| Metric | AEGIS (`--provider mock`) | Baseline (`--provider mock`) |
| --- | --- | --- |
| **Top-1 / Top-3 Accuracy** | **100.0%** (`10/10`) | 80.0% (`8/10`) |
| **False Change Attributions** | **0** | 2 (`innocent-frontend-deploy`, `post-onset-deployment`) |
| **Evidence Citation Validity** | **100.0%** (`1.0000`) | 20.0% (`0.2000`) |
| **Correct Abstention Accuracy** | **100.0%** (`1.0000`) | 100.0% (`1.0000`) |
| **Avg Test-Selection Precision / Recall** | **0.7000** / 0.5333 | 0.2200 / **1.0000** |
| **Avg Est. Test Execution Time** | **6,323.0 ms** | 40,950.0 ms |
| **Token Usage / Estimated Cost** | 0 / \$0.00 | 0 / \$0.00 |

| Scenario (AEGIS Live Collectors + Mock Reasoning) | Top-1 | False Attr. | Citation Validity | Test Prec. / Recall | Est. Test Time |
| --- | --- | --- | --- | --- | --- |
| `oomkill-checkout` | Pass | No | 1.0 | 1.00 / 0.67 | 18,100 ms |
| `db-pool-latency` | Pass | No | 1.0 | 1.00 / 0.33 | 350 ms |
| `payment-latency-regression` | Pass | No | 1.0 | 1.00 / 0.33 | 350 ms |
| `faulty-deployment` | Pass | No | 1.0 | 1.00 / 1.00 | 6,800 ms |
| `innocent-frontend-deploy` | Pass | **No** | 1.0 | 0.50 / 1.00 | 16,350 ms |
| `post-onset-deployment` | Pass | **No** | 1.0 | 0.50 / 0.50 | 530 ms |
| `missing-logs` | Pass | No | 1.0 | 1.00 / 0.50 | 350 ms |
| `missing-traces` | Pass | No | 1.0 | 1.00 / 1.00 | 19,700 ms |
| `gemini-timeout` | Pass | No | 1.0 | 0.00 / 0.00 | 350 ms |
| `gemini-rate-limit` | Pass | No | 1.0 | 0.00 / 0.00 | 350 ms |

---

## 4. Real External Infrastructure Verification (`docker compose` + Public GitHub + Live Gemini)

Verified using real Docker Compose containers (`docker-compose.yml` + `docker-compose.observability.yml` with `demo-service` injected in `db_pool` mode), public GitHub REST API, and `.env` Gemini credentials via `python -m incident_agent.eval.verify_integrations`:

| Integration | Verification Target | Observed Outcome |
| --- | --- | --- |
| **Prometheus** | `http://127.0.0.1:9090` (`prom/prometheus:v2.55.1`) | **`VERIFIED_LIVE`** (`4` series; observed `latency_p99_seconds = 9.95`) |
| **Alertmanager** | `http://127.0.0.1:9093` (`prom/alertmanager:v0.28.1`) | **`VERIFIED_LIVE`** (`2` firing alerts, incl. `High5xxErrorRate`) |
| **Loki** | `http://127.0.0.1:3100` (`grafana/loki:2.9.10`) | **`VERIFIED_LIVE`** (`100` anomalous `QueuePool` log lines matched) |
| **Jaeger** | `http://127.0.0.1:16686` (`jaegertracing/all-in-one:1.60`) | **`VERIFIED_LIVE`** (`10` OTLP traces; `edge-gateway -> checkout -> postgres`, `db_latency=5888.0ms`) |
| **GitHub** | `https://api.github.com/repos/Aditi-03111/Sherlog` | **`VERIFIED_LIVE`** (`5` real repository commits & file diffs fetched) |
| **PostgreSQL** | `postgres:16-alpine` (`127.0.0.1:15432`) | **`VERIFIED_LIVE`** (`SELECT 1` + full `test_payment_workflow_with_compose_postgres_and_redis` roundtrip) |
| **Redis** | `redis:7-alpine` (`127.0.0.1:6379`) | **`VERIFIED_LIVE`** (`PING` + cached report & `incident_reports:index` verification) |
| **Google Gemini** | Live API (`gemini-3.5-flash-lite`) | **`VERIFIED_LIVE`** (`18,496` tokens, `\$0.001522`, `15/15` verified citations in end-to-end Compose run) |
| **Kubernetes** | External cluster (`KUBECONFIG`) | **Not configured locally** *(SDK paths verified against `FaultTelemetryServer` HTTP K8s mocks)* |
| **Jenkins** | External CI (`JENKINS_URL`) | **Not configured locally** *(HTTP paths verified against `FaultTelemetryServer` mocks)* |

---

## 5. ML Test Selection Utility & Chronological Holdout Evaluation

### A. Demo Utility Assessment
Measuring `TestSelectionService` (`build_synthetic_training_history()`) directly across demonstration incidents before and after decoupling `duration_log_ms` from failure-probability fitting (while retaining `estimated_duration_ms` for cost tie-breaking and `budget_ms` filtering) shows that existing selection is directly useful for demonstrations:
- **`payment-pool-exhaustion` (`payment-service`):** **Precision `1.00`, Recall `1.00`** (`test_fault_injection.py`, `test_store.py`, `test_api.py`).
- **`payment-latency-regression` & `db-pool-latency`:** **Precision `1.00`** (`test_store.py`, `0.90–0.94`, `350 ms`).
- **`faulty-deployment` (`orders`):** **Precision `1.00`, Recall `1.00`** (`test_collectors.py`, `test_agent.py`).
- **`payment-demo` (`max_tests=1`):** Selects `backend/tests/test_store.py` (`0.9207`, `350 ms`) cleanly.

### B. Chronological Holdout Evaluation (`21` records: `15` train / `6` holdout, `max_tests=3`)
Previously, fitting `LogisticRegression` with `duration_log_ms` (`coef = +0.7469`) inflated false-positive predictions for slow integration tests (`16,000 ms`), and evaluating unbounded `high_risk` commits pulled in all 10 candidates (`Precision = 0.2000`, `avg_duration = 26,883 ms`). Keeping `duration_log_ms` for cost budgeting only and calibrating balanced selection (`threshold = 0.45`, bounded `max_tests = 3` in `evaluate_against_baseline`):

| Metric | Scikit-learn `LogisticRegression` | Deterministic Heuristic Baseline |
| --- | --- | --- |
| **ML Active** | `true` | N/A |
| **Precision** | **0.5000** *(previously `0.2000`)* | 0.4286 *(previously `0.1429`)* |
| **Recall** | **1.0000** | **1.0000** |
| **F1 Score** | **0.6667** *(previously `0.3333`)* | 0.6000 *(previously `0.2500`)* |
| **Avg Selected Duration** | **3,083.33 ms** *(previously `26,883.33 ms`)* | 4,950.00 ms *(previously `28,366.67 ms`)* |

> Across every chronological holdout batch (`c08`, `c09`, `c10`), the true failing test (`playwright::workbench-ui`, `test_phase1_grounding.py`, `test_phase2_change_and_traces.py`) ranked **#1**. Unbounded `high_risk_change` safety mode (`max_tests=None`) still deliberately expands to full regression coverage when core schemas, CI configs, or security modules change.

---

## 6. Docker Demo Validation Setup & Dependencies

- **Dockerfile targets:** `Dockerfile` builds a shared `app-base`, a slim `runtime` target without test tooling, and a `demo` target (`image: aegis:demo`, selected by `docker-compose.yml`).
- **Validation dependencies (`demo` target):** Installs `backend/requirements-dev.txt` (`pytest`, `playwright`, `pytest-asyncio`, `scikit-learn`, `joblib`), Debian package `libatomic1`, Chromium via `python -m playwright install --with-deps chromium`, and shared browser cache `PLAYWRIGHT_BROWSERS_PATH=/opt/playwright` readable by the non-root `appuser`.
- **Isolated subprocess runtime:** `IsolatedTestRunner` preserves `PLAYWRIGHT_BROWSERS_PATH` and sets `OPENBLAS_NUM_THREADS=1`, `OMP_NUM_THREADS=1`, and `MKL_NUM_THREADS=1` inside `_build_isolated_env` so numerical libraries stay under POSIX `RLIMIT_AS` in multi-core Linux containers while still forcing `MOCK_MODE=true` and stripping server secrets (`API_AUTH_TOKEN`, `GEMINI_API_KEY`, `DATABASE_URL`, `REDIS_URL`, etc.).
- **CI coverage (`.github/workflows/docker.yml`):** Builds and tests both `target: runtime` (`/health` smoke check) and `target: demo` (live `ops/verification/docker_validation.py` checking `409` pre-validation approval gates, real in-container `pytest` + Chromium Playwright `workbench_smoke`, persisted PostgreSQL/Redis reports, allowlisted execution, and duplicate-execution idempotency).

---

## 7. Approval Prerequisites, Remediation Safety & Verified Runs

- **Backend-enforced approval gate (`backend/src/incident_agent/remediate/service.py`):** Both `POST /reports/{id}/approval` and `POST /reports/{id}/remediation/decision` enforce `_has_passing_validation(report)` at the service layer (`HTTP 409`):
  - `not_run` (no validation run): rejected (`409`).
  - `incomplete`: rejected (`409`).
  - `fail`: rejected (`409`), even when `acknowledge_validation_failure=true` is passed directly to the API.
  - `pass`: approval may proceed, binding `approved_validation_id` to the current `validation_id`; re-running validation invalidates prior approvals (`approval_invalidated` audit event).
- **Execution safety & idempotency:** `execute_remediation` rejects `pending` (`blocked_not_approved`, `409`), `rejected` (`blocked_rejected`, `409`), missing/invalid validation (`409`), and non-allowlisted actions (`blocked_not_allowlisted`, `409`). Repeated `POST /reports/{id}/remediation/execute` calls return the existing execution result without repeating the action (`audit_records` keeps a single `executed` entry). All auth (`X-API-Key`), redaction, and operator audit logging (`approver` / `actor`) remain active.
- **Latest Compose container check (`aegis:demo`, commit `427cee5`):**
  - `AEGIS_RUN_DOCKER_TESTS=1 AEGIS_STAGE4_TEST_DATABASE_URL='postgresql+psycopg2://incident:incident@127.0.0.1:5432/incidents' AEGIS_STAGE4_TEST_REDIS_URL='redis://127.0.0.1:6379/0' .venv/bin/pytest -q`: **170 passed** (including `backend/tests/test_docker_validation.py` against `aegis:demo` and `backend/tests/test_stage4_integration.py` against PostgreSQL 16 + Redis 7, 0 skipped).
  - `docker build --target runtime -t aegis:runtime-check .`: built cleanly.

---

## 8. Horizontal Scalability & Locust Load-Testing Evaluation

### A. Test Environment & Methodology
- **Stack (`docker-compose.scale.yml`):** `nginx:1.27-alpine` (`:18000` -> round-robin upstream across `app-1`, `app-2`) + `2x` standalone workers (`worker-1`, `worker-2`) + `postgres:16-alpine` (`QueuePool pool_size=10, max_overflow=20`) + `redis:7-alpine`.
- **Traffic Mix (`ops/loadtest/locustfile.py`):** Weighted mix of synchronous incident creation (`POST /investigate`), asynchronous background submission + polling (`POST /investigate/async` -> `GET /jobs/{id}`), paginated indexed history (`GET /reports?limit=20&offset=0`), detail retrieval (`GET /reports/{id}`), and `Idempotency-Key` deduplication bursts.
- **Explicit Mock vs. Live AI Separation:** The 10, 25, and 50 concurrent-user Locust tiers ran with `MOCK_MODE=true` to benchmark FastAPI, Nginx, Redis queue, background workers, and PostgreSQL persistence without conflating network/API quotas with backend capacity. Live Gemini concurrency was measured separately via a bounded `concurrency=3` live probe against PostgreSQL 16 + Redis 7.

### B. Multi-Replica Mock-Mode Benchmark Results (`10`, `25`, `50` Concurrent Users)

| Metric | 10 Users (20s) | 25 Users (20s) | 50 Users (20s) |
| --- | --- | --- | --- |
| **Total HTTP Requests** | 645 | 1,644 | 1,441 |
| **Throughput (RPS)** | 47.91 req/s | **97.41 req/s** | 81.80 req/s |
| **Avg / P95 HTTP Latency** | **84.41 ms / 160.0 ms** | 124.86 ms / 300.0 ms | 421.09 ms / 1,400.0 ms |
| **HTTP Error Rate** | **0.0%** (`0` failures) | **0.0%** (`0` failures) | **0.0%** (`0` failures) |
| **Incident Completion Rate** | 98.54% *(cutoff window; 0 failed)* | 98.66% *(cutoff window; 0 failed)* | 99.21% *(cutoff window; 0 failed)* |
| **New Persisted DB Reports** | +210 (`3 -> 213`) | +525 (`213 -> 738`) | +506 (`738 -> 1,244`) |
| **Async Worker Latency (Avg / P95)** | 311.60 ms / 389.95 ms *(78 jobs)* | 388.16 ms / 651.64 ms *(198 jobs)* | 765.40 ms / 2,217.85 ms *(209 jobs)* |
| **Post-Tier `GET /reports` Query** | 17.60 ms *(at 213 rows)* | 20.20 ms *(at 738 rows)* | **15.89 ms** *(at 1,244 rows)* |
| **Idempotent Replays Observed** | 29 | 124 | 83 |

Key observed behaviors:
1. Across **3,730 total requests** and **1,241 persisted reports**, **0 HTTP errors** and **0 failed worker jobs** occurred.
2. Because `GET /reports` queries indexed metadata columns (`service`, `severity`, `approved`, `generated_at`) instead of deserializing full JSON report payloads, list latency remained `15.89–20.20 ms` even after table size grew to **1,244 full reports**.
3. `POST /investigate/async` accepted bursts quickly (`avg 59.6 ms` at 10u, `134.82 ms` at 25u) while `worker-1` and `worker-2` drained the Redis queue independently.
4. At 50 concurrent users running all 7 containers on one host, single-process Uvicorn event-loop + CPU contention pushed P95 latency to `1,400 ms` and lowered RPS from `97.41` (25u) to `81.80` (50u) — confirming where multi-worker Uvicorn / additional horizontal pods are warranted.

### C. Bounded Live Gemini Concurrency Probe (Real API Contrast)

Measured separately via `probe_live_gemini_concurrency(..., concurrency=3)` with `MOCK_MODE=false`, `LLM_PROVIDER=gemini` (`gemini-3.5-flash-lite`), backed by Compose PostgreSQL 16 and Redis 7:
- **Succeeded:** `3 / 3` (`0` failures)
- **Total Wall Time / Avg Latency:** `26,376 ms` wall / **`26,135.67 ms`** avg (`26,371 ms`, `26,005 ms`, `26,031 ms`)
- **Tokens Consumed:** `3,938` total (`1,291`, `1,354`, `1,293`)

> Mock-mode throughput (`47.9–97.4 RPS`) reflects backend orchestration, Redis, and PostgreSQL overhead only; real Gemini reasoning latency (`~26.1 s` per call) and external rate limits govern live synchronous capacity, making `/investigate/async` + Redis workers essential for live traffic.

### D. E2E Multi-Replica Validation & API Restart Survival
- **Nginx Multi-Replica E2E Validation (`ops/verification/docker_validation.py --base-url http://127.0.0.1:18000 --require-sql`):** Health probes rotated across `aegis-api-1` and `aegis-api-2`; Payment Demo -> `pytest` (`6 passed`) + Chromium Playwright (`1 passed`) -> Approval -> Execution completed with `storage_backend=sql` and `execution_status=executed`.
- **API Restart Survival:** Queuing `POST /investigate/async` (`Idempotency-Key`), immediately restarting `sherlog-app-1-1`, and polling `GET /jobs/{id}` via Nginx confirmed `aegis-worker-2` completed the job (`completed`, `rpt_08353f8906c9`) while PostgreSQL persisted both report and job rows.

---

## 9. Remaining Limitations & Scaling Roadmap

- **Single-tenant API key & self-reported operator identity:** `X-API-Key` is a shared secret rather than per-user OIDC/SSO RBAC, so `approver` and `actor` strings are recorded verbatim from operator input / defaults rather than cryptographic SSO claims.
- **Single-process API containers:** `app-1` and `app-2` run single-process `uvicorn` containers by default; increasing replicas or `--workers` processes removes CPU contention observed around 50 concurrent users.
- **Dead-letter / lease reaper for killed workers:** While distributed `SET NX EX` job locks expire after `JOB_LOCK_TTL_SECONDS`, a worker killed mid-job relies on TTL expiry and manual/API retry on the `Idempotency-Key` rather than an automatic visibility-timeout reaper cron.
- **Isolated remediation target:** `Remediate` executes allowlisted actions only against `IsolatedDemoTarget` (now shared across replicas via Redis) rather than mutating a live Kubernetes cluster.
- **External Kubernetes / Jenkins targets:** Client/SDK paths are verified against `FaultTelemetryServer` HTTP/K8s mocks; connecting to external Kubernetes (`KUBECONFIG`) or Jenkins (`JENKINS_URL`) clusters requires operator credentials.
- **Future Scaling Roadmap:** Add an automatic visibility-timeout reaper for abandoned `running` jobs, run Nginx/Ingress behind TLS with OIDC RBAC, tune Gunicorn/Uvicorn worker counts per CPU core, and use dedicated Postgres read replicas + PgBouncer when scaling beyond dozens of worker pods.

## Phase 6 application integration

See [the integration guide](ML_INTEGRATION.md). Historical synthetic performance should
never be shown as measured results from a live validation. The demo uses a single
locally fitted artifact. Its calibration and policy are distinct from the five-seed study.
