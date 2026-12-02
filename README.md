# Sherlog

> AI-assisted incident investigation for cloud-native systems with telemetry-cited root cause analysis and a strict human-in-the-loop remediation gate.

---

## Overview

During production incidents, on-call engineers switch across Prometheus, Alertmanager, Loki, Kubernetes clusters, CI/CD logs, and commit histories while alert storms obscure the underlying fault. **Sherlog** automates the initial triage pass: it gathers telemetry across six operational sources, correlates anomalies with similar historical incidents, synthesizes a confidence-scored root cause using **Google Gemini**, links every conclusion to verifiable telemetry IDs (`ev_*`), and waits for explicit engineer sign-off before any action is authorized.

### Target Scope

| Dimension | Definition |
| --- | --- |
| **Target User** | On-call SRE or Platform Engineer triaging production service or Kubernetes alerts. |
| **Bottleneck Addressed** | Manual correlation across dashboards, logs, alerts, pods/events, and recent deploys during initial incident triage. |
| **Measurable Outcomes** | Investigation latency (`duration_ms`), telemetry citation precision (`valid_citations` vs `unverified_refs`), and zero unapproved system mutations. |

---

## Architecture & Pipeline

```
  Incident Intake (CLI / FastAPI / Web Console)
                        │
                        ▼
        ┌───────────────────────────────┐
        │   LangGraph / Sequential      │
        │   1. plan_node                │
        │   2. memory_node              │
        │   3. collect_node (6 sources) │
        │   4. reason_node (Gemini JSON)│
        │   5. recollect_node (<50% conf)
        └───────────────┬───────────────┘
                        │
        ┌───────────────┼───────────────────┬─────────────────┐
        ▼               ▼                   ▼                 ▼
   Prometheus      Alertmanager            Loki          Kubernetes API
   (PromQL p99,    (Active Firing        (Error/OOM     (Pod Restarts,
    5xx, CPU/Mem)   Alerts v2 API)        Log Lines)     Exit 137, Events)
                        │                                     │
                        └───────────────┬─────────────────────┘
                                        ▼
                            GitHub Commits & Jenkins CI
                                        │
                                        ▼
                     Cited Incident Report (Markdown / JSON)
                                        │
                                        ▼
                      Human Approval Gate (Approve / Reject)
```

---

## Core Capabilities

- **Strict `LIVE` vs. `MOCK` Separation:** In live mode (`MOCK_MODE=false`), missing integrations surface explicit `unconfigured` or `error` statuses and failed LLM calls report explicit provider errors—synthetic data is never silently substituted.
- **Evidence-Cited Root Cause Synthesis:** Every collected finding is assigned a deterministic ID (`ev_1`, `ev_2`, ...). Structured JSON responses from Gemini (`google-genai`, defaulting to `gemini-3.5-flash-lite`) are validated so unverified or hallucinated citation IDs are separated from verified `evidence_refs`.
- **Multi-Source Collectors:** Queries Prometheus PromQL metrics, Alertmanager active alerts, Loki error/timeout/OOM log streams, Kubernetes pod container statuses/OOMKills/events/logs, GitHub recent commits, and Jenkins build statuses.
- **Incident Memory & Confidence Retry:** Matches incoming alerts against persisted historical reports and triggers one automatic widened recollection pass if reasoning confidence drops below `0.50`.
- **Human-in-the-Loop Safety Gate:** Reports always initialize with `approved=false`. Engineers review telemetry, export Markdown/JSON reports, and record approve/reject audit decisions; nothing auto-executes.
- **Persistent Storage:** Supports SQLAlchemy (`postgresql+psycopg2` or SQLite via `DATABASE_URL`) and Redis (`REDIS_URL` with sorted-set pagination indexing), with zero-dependency in-memory fallback.
- **Unified CRT Web Console & Terminal UI:** Terminal-styled landing page (`/`) and Incident Console (`/ui`) featuring six synchronized themes (`Phosphor`, `Amber`, `Ice`, `Magenta`, `Mono`, `Paper`), clickable `[ev_*]` citation highlighting, collector health badges, and in-UI fault-injection benchmark controls.

---

## Tech Stack

- **Backend & API:** Python 3.10+, FastAPI, Pydantic v2, Uvicorn
- **Orchestration:** LangGraph (with pure-Python sequential fallback)
- **LLM Providers:** Google Gemini (`google-genai`), OpenAI, Anthropic, offline rule-based `MockProvider`
- **Telemetry & Integrations:** `kubernetes`, `prometheus-api-client`, `httpx` (Alertmanager, Loki, GitHub, Jenkins)
- **Storage:** SQLAlchemy (`postgresql+psycopg2` / SQLite), Redis
- **Frontend:** Vanilla HTML/CSS/JavaScript with synchronized CRT themes
- **Deployment:** Docker & Docker Compose

---

## Getting Started

Sherlog runs out of the box in offline mock mode with zero external dependencies, or in full live mode with Gemini and real observability services.

### 1. Local Installation

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev,llm,integrations,orchestration,storage]"
```

### 2. Configuration

```bash
cp .env.example .env
```

Edit `.env` to set `LLM_PROVIDER=gemini`, your `GEMINI_API_KEY` (from Google AI Studio), and `MOCK_MODE=false` alongside any live collector endpoints (`PROMETHEUS_URL`, `ALERTMANAGER_URL`, `LOKI_URL`, `KUBECONFIG`, `GITHUB_TOKEN`, `GITHUB_REPO`, `JENKINS_URL`). Leave `MOCK_MODE=true` for offline demos.

### 3. CLI & API Server

Run an investigation directly from the terminal:

```bash
sherlog "Production API latency increased to 8 seconds" --service api --severity critical
```

Start the FastAPI server and Web Console (`/` and `/ui`):

```bash
sherlog --serve            # or: uvicorn incident_agent.main:app --host 0.0.0.0 --port 8000
```

Submit an investigation via `curl`:

```bash
curl -X POST http://localhost:8000/investigate \
  -H "Content-Type: application/json" \
  -d '{"title":"Checkout 503 spike and high latency","service":"checkout","namespace":"production","severity":"critical"}'
```

---

## Docker Compose Deployment

### Base Stack (App + PostgreSQL 16 + Redis 7)

```bash
docker compose up -d --build --wait
```

### Full Live Observability Stack (`MOCK_MODE=false`)

Launches Sherlog connected to real **Prometheus v2.55.1**, **Alertmanager v0.28.1**, **Loki 2.9.10**, PostgreSQL 16, Redis 7, and a fault-injectable target microservice (`demo-service` on port `8081`):

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d --wait
```

Trigger a live DB-pool latency fault, wait for Prometheus/Alertmanager alerts and Loki error logs, run an end-to-end live Gemini investigation, and clean up:

```bash
python3 ops/observability/verify_live_stack.py
```

Access the running services:
- **Landing Page:** `http://localhost:8000/`
- **Incident Console:** `http://localhost:8000/ui`
- **OpenAPI Docs:** `http://localhost:8000/docs`
- **Prometheus / Alertmanager / Loki / Demo Service:** `:9090`, `:9093`, `:3100`, `:8081`

---

## Reproducible Fault-Injection Evaluation

Run deterministic `MOCK_MODE=false` live-collector benchmarks against the local Kubernetes/Prometheus/Loki/Alertmanager/GitHub/Jenkins fault simulator (`oomkill-checkout` and `db-pool-latency`), plus an optional Docker 32 MiB OOMKill reproduction (exit code `137`):

```bash
PYTHONPATH=backend/src python3 -m incident_agent.eval.fault_injection --scenario all --docker-oom --json
```

If running offline without a `GEMINI_API_KEY`, pass `--allow-heuristic-baseline` to keep all six collectors in `LIVE` mode while evaluating with the deterministic heuristic baseline. Benchmarks can also be run directly inside `/ui` via **Run OOMKill Eval** and **Run DB-Pool Eval**.

---

## Testing & Linting

```bash
pytest -q
ruff check . ops/observability
```

---

## API Reference

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service liveness, active mode, LLM/storage status, collector readiness |
| `POST` | `/investigate` | Run an investigation and persist the citation-backed `Report` |
| `GET` | `/reports` | List stored reports (`limit`, `offset` pagination) |
| `GET` | `/reports/{id}` | Retrieve full JSON report including evidence and collector outcomes |
| `GET` | `/reports/{id}/markdown` | Export incident report formatted as Markdown |
| `POST` | `/reports/{id}/approval` | Record human-in-the-loop approve/reject decision and audit note |
| `GET` | `/eval/scenarios` | List available fault-injection evaluation scenarios |
| `POST` | `/eval/run` | Execute a live-collector fault-injection scenario and store the report |

> **Security Note:** The API ships without authentication for local development and evaluation. Place it behind an authenticating reverse proxy or add authentication middleware before exposing it on a shared network.

---

## Repository Structure

```text
frontend/
├── home.html                  # CRT landing page (GET /)
├── index.html                 # Unified Incident Console & benchmark UI (GET /ui)
├── styles.css                 # CRT multi-theme CSS system
└── app.js                     # Console API client, citation jumper, theme sync & modals

ops/observability/
├── demo_service.py            # Fault-injectable service emitting Prometheus metrics & Loki logs
├── prometheus.yml             # Prometheus scrape & alerting config
├── alert_rules.yml            # SLO alert rules (HighServiceLatency, High5xxErrorRate)
├── alertmanager.yml           # Alertmanager routing config
└── verify_live_stack.py       # Live Prometheus/Alertmanager/Loki + Gemini E2E verifier

backend/
├── requirements.txt           # Runtime & integration dependencies
├── requirements-dev.txt       # CI/test dependencies
├── tests/                     # Pytest suite
└── src/incident_agent/
    ├── config.py              # Typed Pydantic settings & provider helpers
    ├── models/                # Incident, Evidence, RootCause, Report, Eval schemas
    ├── collectors/            # Prometheus, Alertmanager, Loki, Kubernetes, GitHub, Jenkins
    ├── llm/                   # Gemini (google-genai), OpenAI, Anthropic, Mock, citation parser
    ├── agent/                 # LangGraph / sequential orchestration, planner, similarity memory
    ├── eval/                  # Fault-injection scenarios & Docker OOM reproduction
    ├── api/                   # FastAPI router endpoints
    ├── store.py               # SQLAlchemy (Postgres/SQLite), Redis, & in-memory persistence
    ├── reporting.py           # Markdown renderer & report serializer
    ├── main.py                # FastAPI entrypoint & static UI serving
    └── cli.py                 # CLI entrypoint (`sherlog` / `incident-agent`)

docs/
├── SPEC.md                    # Challenge specification & working rules
└── IMPLEMENTATION_AUDIT.md    # Phase 0 baseline audit
```

---

## Contributing

Issues and pull requests are welcome. Ensure `pytest -q` and `ruff check . ops/observability` pass before submitting changes, and never commit `.env` files or API credentials.
