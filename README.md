# AEGIS

> **AEGIS – Evidence-Grounded Root-Cause Intelligence for Cloud-Native Systems**  
> **Team:** Veronica Protocol · **Event:** CODERED '26 – Track 01 – PS 02  
> **Primary Direction:** Root-Cause Localization · **Differentiator:** Change-Aware Investigation

*(Preserving all core telemetry collectors, persistence layers, and CRT terminal styling alongside distributed tracing, temporal change attribution, ML-based fix validation, and human-controlled remediation.)*

---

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
- **Zero Autonomous Mutation:** Pending or rejected remediations are blocked (`HTTP 409`) and logged. Failed validations require explicit `acknowledge_validation_failure=true` before approval. Only a small allowlisted set of demo actions can execute against `IsolatedDemoTarget`.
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

### Docker Compose Demo Modes

Docker Compose defaults to **live mode** (`MOCK_MODE=false`): configured integrations are used, and missing or failing sources are reported as `unconfigured` or `error` rather than replaced with synthetic evidence. Configure the integrations you want to demonstrate in `.env`.

```bash
# Live mode (default, unless MOCK_MODE is set in your environment or .env)
docker compose up --build

# Predictable offline mode with synthetic evidence (Bash)
MOCK_MODE=true docker compose up --build

# Force live mode even if .env sets MOCK_MODE=true (Bash)
MOCK_MODE=false docker compose up --build
```

In PowerShell, set `$env:MOCK_MODE = "true"` or `"false"` before `docker compose up --build`. Verify the active mode at `http://localhost:8000/health`: `mock_mode` must be `true` for mock mode and `false` for live mode. In live mode, check the investigation's collector statuses to confirm configured sources returned live data and unavailable ones are clearly identified.

### Testing & Linting

```bash
python -m pytest -q
python -m ruff check . ops/observability
```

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
| `POST` | `/eval/run` | Execute one fault-injection scenario in LIVE collector mode |
| `POST` | `/eval/benchmark` | Run 10-scenario AEGIS vs Naive baseline comparison |
