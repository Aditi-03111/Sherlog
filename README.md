# AEGIS

> **AEGIS – Evidence-Grounded Root-Cause Intelligence for Cloud-Native Systems**  
> **Team:** Veronica Protocol · **Event:** CODERED '26 – Track 01 – PS 02  
> **Primary Direction:** Root-Cause Localization · **Differentiator:** Change-Aware Investigation

*(Preserving all core telemetry collectors, persistence layers, and CRT terminal styling alongside distributed tracing, temporal change attribution, ML-based fix validation, and human-controlled remediation.)*

---

## Phase 6 setup for teammates and coding agents

Use the trusted `feature/aegis-ml-integration` branch or a verified copy of this release.
Start in the repository root containing both Compose files. A fresh checkout needs
Docker Compose v2.24+ with Linux containers, internet access for the first build,
and ports 8000, 5432 and 6379 free. Use a private development machine. The demo
uses mock integrations and local database credentials. No API keys, .env file,
npm build, Git LFS or training step is needed.

The tracked `backend/ml_artifacts/validate.joblib` and `ops/phase6.pin` belong
together. Joblib can execute code. Use only a trusted checkout. If either file is
missing or the digest differs, stop and restore the pair from that release.
Never replace the pin with a hash from an unknown file.

### Docker on Windows

Start Docker Desktop, then run in PowerShell from the repository root.

```powershell
.\ops\phase6-docker.ps1
Invoke-RestMethod http://127.0.0.1:8000/validate/model
```

### Docker on Linux or macOS

```sh
set -e
test "$(openssl dgst -sha256 backend/ml_artifacts/validate.joblib | awk '{print $NF}')" = "$(tr -d '\r\n' < ops/phase6.pin | cut -d= -f2)"
docker compose -p aegisround2 -f docker-compose.yml -f docker-compose.ml.yml up --build -d --wait --wait-timeout 180
curl -fsS http://127.0.0.1:8000/validate/model
```

### Verify the release

1. Confirm the model response shows `enabled` and `available` both true, family
   `logistic_0.35` and version `24842731ff6c`. A healthy API alone is insufficient.
2. Open [Workbench](http://127.0.0.1:8000/ui), start the payment demo and select Validate.
   Preview and run with a 30-second budget. Expect review because one protected
   target is deferred. Repeat with 45 seconds and expect all ten protected targets
   and a passing checkout. Budgets cover estimates. Wall time can exceed them.
3. Leave remediation unapproved. Report any failing targets or model fallback.

For errors, run the following from the same directory. If installation fails,
capture the first pip error and check package index connectivity. The final
Compose exit code alone cannot identify a dependency failure.

```sh
docker compose -p aegisround2 -f docker-compose.yml -f docker-compose.ml.yml ps -a
docker compose -p aegisround2 -f docker-compose.yml -f docker-compose.ml.yml logs --tail 80 app
```

To stop while preserving data, run
`docker compose -p aegisround2 -f docker-compose.yml -f docker-compose.ml.yml stop`.
For a native Python 3.13 installation and browser smoke test, follow the
[local setup guide](docs/ROUND2_DEMO.md). The plain Compose file alone does
not enable the pinned model.

## Integrated Architecture (Three Modules)

```text
  Incident Intake (CLI: aegis | FastAPI | AEGIS Workbench /ui)
                                 │
                                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 1. AEGIS INVESTIGATE (LangGraph / Sequential Pipeline)              │
  │    plan -> memory -> collect (7 sources) -> correlate -> reason     │
  │    - Prometheus, Alertmanager, Loki, OpenTelemetry/Jaeger Traces    │
  │    - Kubernetes (Pods, OOMKill/137, Warning Events, AppsV1 Rollout) │
  │    - GitHub (Commits, Changed Files, Diffs, Configs, PRs, Deploys)  │
  │    - Jenkins CI/CD                                                  │
  │    - Temporal Correlation + Service Dependency Graph                │
  │    - Gemini Structured JSON (Pydantic + Backend Citation Verifier)  │
  └──────────────────────────────┬──────────────────────────────────────┘
                                 │
                                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 2. AEGIS VALIDATE                                                   │
  │    - Proposed Fix & Before/After Config Diff Generator              │
  │    - Scikit-learn Test Selection + Explainable Feature Attribution  │
  │      (with explicit Deterministic Fallback when history < threshold)│
  │    - Isolated Sandbox Execution (Allowlisted pytest + Playwright)   │
  └──────────────────────────────┬──────────────────────────────────────┘
                                 │
                                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 3. AEGIS REMEDIATE (Human-Controlled Recovery Gate)                 │
  │    - Validation Status Banner (warns/blocks on FAIL/INCOMPLETE)     │
  │    - Dry-Run Preview, Impact Assessment & Rollback Plan             │
  │    - Explicit Approve / Reject (Identity + Timestamp + Audit Log)   │
  │    - Allowlisted Demo-Only Execution (Zero Autonomous Mutations)    │
  └─────────────────────────────────────────────────────────────────────┘
```

---

## Core Capabilities

### Module 1 — Aegis Investigate
- **Strict `LIVE` vs. `MOCK` Separation:** When `MOCK_MODE=false`, unconfigured collectors report `unconfigured` and failures report `error`; synthetic data is never silently substituted. Failed Gemini calls surface explicit `error` states (`timeout`, `rate_limit`, `auth`, `schema`, `citation`) while preserving collected partial telemetry.
- **Backend Evidence & Claim-Level Verification:** Every finding receives an `ev_*` ID, deterministic SHA-256 `fingerprint`, `source`, `service`, and UTC `timestamp`. The backend separates `ObservedFact` items (constructed directly from verified `Evidence`) from AI-generated `Hypothesis` & `alternative_hypotheses`, verifies both citation ID existence (`CitationAudit`) AND **claim-level content support** (`ClaimEvidenceMapping`, never treating ID existence alone as proof of claim support), strips hallucinations, and flags `uncertainty_notes` / `insufficient_evidence`.
- **Change-Aware Investigation & Upstream/Downstream Topology:** Distinguishes `commit_created_at`, `commit_merged_at`, `deployed_at`, and `incident_onset_at` (never treating Git commit timestamps as proof of deployment). Builds a directed service dependency graph from **Jaeger OTel spans**, **Kubernetes Service/Pod env & annotation metadata**, and optional **`SERVICE_DEPENDENCIES_JSON` / `TOPOLOGY_FILE`**, classifying direct, downstream (1-hop & indirect multi-hop), upstream caller, and unrelated deployments without inferring causality from temporal proximity alone.
- **OpenTelemetry / Jaeger Integration:** `JaegerTraceCollector` retrieves `trace_id`, `span_id`, `parent_span_id`, `service_name`, `operation_name`, `duration_ms`, error flags, and `db_latency_ms`, never fabricating trace spans when unavailable.

### Module 2 — Aegis Validate
- **Git Diff & Incident-Aware ML Test Selection:** Combines local `git diff` / commit analysis (`validate/git_diff.py`) with `Aegis Investigate` root-cause hypotheses, severity, and downstream service dependencies across 11 explainable features. Uses Scikit-learn `Pipeline(StandardScaler, LogisticRegression)` with Joblib persistence (`TEST_MODEL_PATH`), persisted execution feedback (`TEST_HISTORY_PATH`, `JUNIT_REPORTS_DIR`, `POST /validate/retrain`), and explicit fallback to `DeterministicTestSelector`.
- **Isolated Regression Execution & CI Integration:** Executes strictly allowlisted `pytest` suites and browser-relevant `playwright` checks inside an isolated temporary sandbox with stripped production credentials, forced `MOCK_MODE=true`, bounded timeouts, POSIX rlimits, and CI workflow ([aegis-validate.yml](.github/workflows/aegis-validate.yml)).
- **Evidence-Linked Before/After Fix Validation:** Generates a structured `ProposedFix`, links incident evidence refs & suspected changes, compares pre-fix vs. post-fix test results (`BeforeAfterFixComparison`), and emits a `ValidationReport` (`pass` / `fail` / `incomplete`) with the mandatory caveat that passing sandbox tests do not automatically prove live production resolution.

### Module 3 — Aegis Remediate & Security
- **Human-Controlled Gate:** Builds structured `RemediationPlan` objects with before/after config diffs, dry-run previews, impact/rollback plans, validation banners, operator identity + timestamp tracking, and immutable `RemediationAuditRecord` entries.
- **Zero Autonomous Mutation:** Approval is strictly gated (`HTTP 409`) on a current passing validation run (`validation_status == "pass"`): missing (`not_run`), `incomplete`, and `fail` validations reject approval regardless of request flags, and re-running validation invalidates prior approvals. Pending or rejected remediations are blocked (`HTTP 409`) and logged, duplicate execution is idempotent, and only a small allowlisted set of demo actions can execute against `IsolatedDemoTarget`.
- **Security & Reliability:** Secret redaction (`redact_secrets`) across collectors/LLM errors/audit logs, optional `API_AUTH_TOKEN` enforcement (mandatory when `APP_ENV=production`), bounded HTTP retries/timeouts, Gemini 429 exponential backoff, and least-privilege read-only Kubernetes RBAC ([ops/k8s/aegis-readonly-rbac.yaml](ops/k8s/aegis-readonly-rbac.yaml)).

---

## Getting Started

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev,llm,integrations,orchestration,storage,validate]"
cp .env.example .env
```

### Run CLI & AEGIS Workbench

```bash
# CLI investigation (offline mock mode by default)
aegis "Production API latency increased to 8 seconds" --service api --severity critical

# Start FastAPI + AEGIS Workbench (http://localhost:8000/ui)
aegis --serve
```

### Round 2 Investigate demo

1. Open `/ui` and select **Start Payment Incident Challenge**. The report badge identifies the telemetry as demo data.
2. Compare the two releases and inspect the database trace and Git diff. The API release changes the pool from **100 to 10**. The later frontend release is listed under **Contradictory Evidence**.
3. Follow a citation to its source finding and timestamp. Review the proposed rollback and the chronological signal timeline. Open the report again from **Recent Reports**.

For a manual investigation, use the optional **Incident onset** field in the Workbench or send an ISO 8601 timestamp with a timezone as `incident_timestamp` to `POST /investigate`. Historical queries are available for Prometheus, Loki, and Jaeger. Alertmanager and Jenkins expose their current alert or build snapshots, with source timestamps when present.

Set `MOCK_MODE=false`, `LLM_PROVIDER=gemini`, `GEMINI_API_KEY`, and the applicable collector URLs for a live investigation. When `API_AUTH_TOKEN` is configured, use **API access** in the Workbench to connect. Set `DATABASE_URL` to a PostgreSQL SQLAlchemy URL for persistent report history. The default in-memory history lasts for the running process.

### Round 2 Validate demo

1. Start the payment challenge, open **Aegis Validate**, and select **Run Fix Validation**.
2. Open **Compare Fixes Under the Same Checkout Load**. The frontend rollback control keeps the pool at 10 connections, while the proposed fix restores the pool to 100. Each case replays the same three bursts in a fresh SQLite database.
3. Inspect the proposed config diff and selected test reasons. The **Workspace Regression Checks** table reports tests run against the current code. The checkout comparison records a separate measurement of the proposed configuration. Both results are saved with the incident report.

### Docker Compose Demo Modes

The `Dockerfile` defines two final targets built from a common `app-base`:
- `demo` *(default target in `docker-compose.yml`, image `aegis:demo`)*: packages `backend/requirements-dev.txt` (`pytest`, `playwright`, `scikit-learn`, `joblib`), Chromium + `libatomic1` (`playwright install --with-deps chromium`), and `PLAYWRIGHT_BROWSERS_PATH=/opt/playwright` so **Aegis Validate** executes real `pytest` and headless Chromium checks inside the container without relaxing sandbox isolation.
- `runtime`: keeps the production application image slim without `pytest` or Playwright browser binaries.

Docker Compose defaults to **live mode** (`MOCK_MODE=false`): configured integrations are used, and missing or failing sources are reported as `unconfigured` or `error` rather than replaced with synthetic evidence. Configure the integrations you want to demonstrate in `.env`.

```bash
# Live mode using the demo target (includes pytest + Chromium Validate runner)
docker compose up --build

# Predictable offline mode with synthetic evidence (Bash)
MOCK_MODE=true docker compose up --build

# Force live mode even if .env sets MOCK_MODE=true (Bash)
MOCK_MODE=false docker compose up --build

# Build the slim runtime image without test/Playwright tooling
docker build --target runtime -t aegis:runtime .
```

In PowerShell, set `$env:MOCK_MODE = "true"` or `"false"` before `docker compose up --build`. Verify the active mode at `http://localhost:8000/health`: `mock_mode` must be `true` for mock mode and `false` for live mode. In live mode, check the investigation's collector statuses to confirm configured sources returned live data and unavailable ones are clearly identified.

### Testing, Linting & Docker Validation

```bash
python -m playwright install chromium
python -m pytest -q
python -m ruff check . ops/

# Verify real pytest + Chromium Validate + PostgreSQL/Redis persistence against running Compose demo:
docker compose up -d --wait --build
python ops/verification/docker_validation.py --check-compose-stores --require-sql
AEGIS_RUN_DOCKER_TESTS=1 python -m pytest -q backend/tests/test_docker_validation.py
```

The Docker CI workflow (`.github/workflows/docker.yml`) builds and smoke-tests both the slim `runtime` image (`/health`) and the `demo` target (`ops/verification/docker_validation.py`), without slowing down the host unit suite in `.github/workflows/tests.yml`.

### Stage 4 integration verification

Use a disposable Docker Compose project for the storage integration test. The Workbench and test runner run from the development environment with the existing dependencies and Chromium installed.

```bash
docker compose -p aegis-stage4 up -d --wait postgres redis
export AEGIS_STAGE4_TEST_DATABASE_URL='postgresql+psycopg2://incident:incident@127.0.0.1:5432/incidents'
export AEGIS_STAGE4_TEST_REDIS_URL='redis://127.0.0.1:6379/0'
python -m pytest -q
```

The storage test reopens the saved report with fresh application instances between investigation, validation, approval, and execution, then checks the final PostgreSQL report and Redis mirror. SQLite runs the same HTTP workflow in the default suite. A configured PostgreSQL outage returns HTTP 503 for report operations and health checks.

To demonstrate the three modules, start **Payment Incident Challenge** in the Workbench. Open **Aegis Validate** and run fix validation. Then open **Aegis Remediate**, preview the dry run, approve it with a reviewer name, and select **Execute**. The report records recovery at **90/90** successful checkouts. Running a new validation before execution requires a fresh human decision.

### Reproducible 10-Scenario Fault-Injection & Baseline Benchmark

```bash
PYTHONPATH=backend/src python -m incident_agent.eval.fault_injection --scenario all --provider mock --json
PYTHONPATH=backend/src python -m incident_agent.eval.fault_injection --benchmark --provider mock --json
```

See [docs/EVALUATION.md](docs/EVALUATION.md) for the complete 10-scenario evaluation methodology and observed comparison against **Naive Single-Prompt LLM Triage**.

---

## API Reference

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service status, auth flag, active mode, LLM/storage readiness, 7 collectors |
| `POST` | `/investigate` | Run investigation across 7 collectors + temporal correlation + LLM reasoning |
| `GET` | `/reports` | List stored reports (`limit`, `offset` pagination) |
| `GET` | `/reports/{id}` | Retrieve full JSON `Report` |
| `GET` | `/reports/{id}/markdown` | Export incident report as Markdown |
| `POST` | `/reports/{id}/approval` | Backward-compatible human approval/rejection gate |
| `POST` | `/validate/select` | Run ML / fallback regression test selection service |
| `GET` | `/validate/git-diff` | Inspect local Git diff & commit magnitude feeding validation |
| `POST` | `/validate/retrain` | Retrain Scikit-learn selector from feedback/JUnit logs & save Joblib artifact |
| `POST` | `/reports/{id}/validate` | Generate proposed fix, select tests, execute in sandbox, persist `ValidationReport` |
| `GET` | `/reports/{id}/validation` | Retrieve validation report |
| `GET` | `/reports/{id}/remediation` | Build/refresh `RemediationPlan` with config diff & validation banner |
| `POST` | `/reports/{id}/remediation/dry-run` | Preview dry-run remediation steps without mutating state |
| `POST` | `/reports/{id}/remediation/decision` | Record explicit approve/reject decision with operator identity |
| `POST` | `/reports/{id}/remediation/execute` | Execute allowlisted demo action (blocked unless approved) |
| `GET` | `/eval/scenarios` | List all 10 fault-injection scenarios |
| `POST` | `/eval/payment-demo` | Start the isolated Round 2 payment challenge |
| `POST` | `/eval/run` | Run the collector clients against loopback demo fixtures |
| `POST` | `/eval/benchmark` | Run 10-scenario AEGIS vs Naive baseline comparison |

## Round 2 regression planning

Use [the local demonstration guide](docs/ROUND2_DEMO.md) for an opt-in, offline
payment incident. The [selection architecture](docs/ML_INTEGRATION.md) explains
artifact trust, budgets and fallback. Existing requests keep the original selector by default.
