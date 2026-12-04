# Implementation Audit — `AEGIS` (Post-Evolution Verification)

**Date:** 2026-12-04  
**Team:** Veronica Protocol · **Event:** CODERED '26 – Track 01 – PS 02

---

## 1. Repository & Technology Stack Audit (`Technology | Declared | Imported | Actually used | Tested | Status`)

| Technology | Declared | Imported | Actually used | Tested | Status |
| --- | --- | --- | --- | --- | --- |
| **FastAPI** (`0.115.0`) | `pyproject.toml`, `requirements*.txt` | `main.py`, `api/__init__.py`, `security.py` | Yes (HTTP API & static Workbench hosting) | `test_api.py`, `test_phase6_workbench.py` | **Working** |
| **Pydantic / pydantic-settings** (`2.9.2` / `2.5.2`) | `pyproject.toml`, `requirements*.txt` | `models/__init__.py`, `config.py`, `llm/prompts.py`, `validate/catalog.py` | Yes (schemas, settings, Gemini JSON contract) | Full `pytest` suite | **Working** |
| **Uvicorn** (`0.30.6`) | `pyproject.toml`, `requirements*.txt` | `cli.py` (`--serve`), `Dockerfile` CMD | Yes (ASGI server) | `test_cli.py`, `test_phase6_workbench.py` (live HTTP) | **Working** |
| **httpx** (`0.27.2`) | `pyproject.toml`, `requirements*.txt` | `collectors/base.py`, `prometheus.py`, `alertmanager.py`, `loki.py`, `jaeger.py`, `github.py`, `jenkins.py` | Yes (all HTTP telemetry collectors) | `test_collectors.py`, `test_fault_injection.py`, `test_phase2_*` | **Working** |
| **python-dotenv** (`1.0.1`) | `pyproject.toml`, `requirements*.txt` | Implicit via `pydantic-settings` (`env_file=".env"`) | Yes (`.env` parsing when `.env` exists) | Implicit in config/API tests | **Working** |
| **Gemini (`google-genai 0.3.0`)** | `pyproject.toml` `[llm]`, `requirements*.txt` (`>=1.0`) | `llm/gemini.py` (lazy) | Live RCA when key & `MOCK_MODE=false` set | Mocked SDK unit/eval tests (`test_llm.py`, `test_phase1_*`, `test_phase7_*`); live key probe failed (`403`) | **Partial (Mock-Tested; Live Key Blocked)** |
| **OpenAI (`openai`)** | `pyproject.toml` `[llm]`, `requirements.txt` | `llm/openai_provider.py` (lazy) | Only if `LLM_PROVIDER=openai` | Not installed locally; untested | **Optional Uninstalled Stub** |
| **Anthropic (`anthropic`)** | `pyproject.toml` `[llm]`, `requirements.txt` | `llm/anthropic_provider.py` (lazy) | Only if `LLM_PROVIDER=anthropic` | Not installed locally; untested | **Optional Uninstalled Stub** |
| **LangGraph** (`1.2.25`) | `pyproject.toml` `[orchestration]`, `requirements*.txt` | `agent/graph.py` | Yes (`plan -> memory -> collect -> correlate -> reason`) | `test_agent.py::test_langgraph_orchestrator_runs_directly` + E2E | **Working** |
| **Prometheus API** (`/api/v1/query`) | Configured collector (`PROMETHEUS_URL`) | `collectors/prometheus.py` via `httpx` | Yes (`p99`, `5xx`, CPU, memory queries) | `test_collectors.py`, `FaultTelemetryServer` live HTTP | **Working** *(Unused `prometheus-api-client` removed)* |
| **Alertmanager API** (`/api/v2/alerts`) | Configured collector (`ALERTMANAGER_URL`) | `collectors/alertmanager.py` via `httpx` | Yes (active firing alerts + `startsAt`) | `test_collectors.py`, `FaultTelemetryServer` live HTTP | **Working** |
| **Loki API** (`/loki/api/v1/query_range`) | Configured collector (`LOKI_URL`) | `collectors/loki.py` via `httpx` | Yes (LogQL error log streaming) | `test_collectors.py`, `FaultTelemetryServer` live HTTP | **Working** |
| **Jaeger / OTel Traces** (`/api/traces`) | Configured collector (`JAEGER_URL`); `opentelemetry-*` not declared | `collectors/jaeger.py` via `httpx` (no `opentelemetry` Python SDK imports) | Yes (Jaeger trace/span tree, DB latency, service edges) | `test_phase2_change_and_traces.py`, `test_phase7_*`, live HTTP | **Working (Jaeger HTTP API)** |
| **GitHub API** | Configured collector (`GITHUB_TOKEN`, `GITHUB_REPO`) | `collectors/github.py` via `httpx` | Yes (commits, file diffs, config changes, PR merges, deployments) | `test_collectors.py`, `test_phase2_change_and_traces.py`, live HTTP | **Working** |
| **Jenkins API** | Configured collector (`JENKINS_URL`) | `collectors/jenkins.py` via `httpx` | Yes (recent CI/CD build status) | `test_collectors.py`, `FaultTelemetryServer` live HTTP | **Working** |
| **Kubernetes** (`36.0.3`) | `pyproject.toml` `[integrations]`, `requirements*.txt` | `collectors/kubernetes.py` (`CoreV1Api`, `AppsV1Api`) | Yes (pods, OOM/137, Warning events, Deployment/RS rollouts, Service/env dependencies) | `test_collectors.py`, `test_phase2_*`, `FaultTelemetryServer` live HTTP; no external cluster attached | **Working vs. HTTP K8s Mock API** |
| **SQLAlchemy** (`2.0.35`) | `pyproject.toml` `[storage]`, `requirements*.txt` | `store.py` | Yes (SQL `ReportStore`) | `test_store.py::test_sql_database_persistence_across_store_restarts` (SQLite) | **Working (SQLite Verified)** |
| **PostgreSQL / `psycopg2-binary`** (`2.9.9`) | `pyproject.toml` `[storage]`, `requirements.txt`, `docker-compose.yml` | Implicit SQLAlchemy dialect driver | Yes when `DATABASE_URL=postgresql+psycopg2://...` | SQLAlchemy logic tested via SQLite; live Postgres container blocked locally (Docker daemon offline) | **Partial (Live Container Requires Docker)** |
| **Redis** (`5.0.3`) | `pyproject.toml` `[storage]`, `requirements.txt`, `docker-compose.yml` | `store.py` | Yes when `REDIS_URL` reachable | Mocked unit tests (`_FakeRedis`, `_IndexedFakeRedis`); live Redis container blocked locally (Docker daemon offline) | **Partial (Mocked Unit Verified; Live Container Requires Docker)** |
| **Docker & Compose** | `Dockerfile`, `docker-compose.yml`, `docker-compose.observability.yml` | N/A | Container & local stack manifests | `docker compose config -q` passed (`COMPOSE_EXIT=0`); container run blocked locally (Docker Desktop engine stopped) | **Config Valid; Local Daemon Stopped** |
| **Scikit-learn & Joblib** (`1.9.1` / `1.6.0`) | `pyproject.toml` `[validate]`, `requirements*.txt` | `validate/selector.py` (`sklearn`, `joblib`) | Yes (`StandardScaler` + `LogisticRegression`, Joblib `save_model`/`load_model`, retraining) | `test_phase3_validate_ml.py`, `test_phase4_validate_exec.py`, `test_phase7_evaluation.py` | **Working** |
| **pytest** (`8.3.3`) | `pyproject.toml` `[dev]`, `requirements-dev.txt` | Executed via subprocess in `validate/runner.py` | Yes (isolated validation & full test suite) | `test_phase4_validate_exec.py` + full suite | **Working** |
| **Playwright** (`1.44.0`) | `pyproject.toml` `[validate]`, `requirements-dev.txt` | Executed via headless Chromium subprocess in `validate/runner.py` & `test_phase6_workbench.py` | Yes (relevant UI tests + Workbench E2E) | `test_phase4_validate_exec.py`, `test_phase6_workbench.py` | **Working** |

---

## 2. Verification Classification (Unit vs. Mocked vs. Live Execution)

| Layer | What Was Run | Condition / Environment | Outcome |
| --- | --- | --- | --- |
| **Static Analysis (`ruff`)** | `python -m ruff check . ops/observability` | Offline linter across full repository | Passed (`All checks passed!`) |
| **Unit & FastAPI Mocked Integration** | `python -m pytest -q` (core unit, LangGraph flow, claim-level verification, ML selector, approval gates, Store SQLite & fake Redis) | Local Python `3.12.9`; `addopts = "-p no:langsmith"` | **Passed** |
| **Local Live HTTP / Subprocess Tests** | `FaultTelemetryServer` 10-scenario live-collector loop (`MOCK_MODE=false`), `IsolatedTestRunner` real isolated `pytest` & Chromium `playwright`, live Uvicorn Workbench E2E | Real loopback HTTP/K8s servers & child subprocesses on Windows | **Passed** |
| **Compose YAML Validation** | `docker compose -f docker-compose.yml -f docker-compose.observability.yml config -q` | Local Docker Compose CLI (`COMPOSE_EXIT=0`) | **Passed** |
| **External Live Gemini API** | Direct `GeminiProvider` probe | Shell `GEMINI_API_KEY` rejected with `403 PERMISSION_DENIED (reported as leaked)`; `.env` file not present | **Blocked (Requires Fresh Valid Key in `.env`)** |
| **Live PostgreSQL / Redis / Compose Stack** | `docker info` / `docker-compose.yml` + `docker-compose.observability.yml` | Windows Docker Desktop engine not started (`npipe:////./pipe/dockerDesktopLinuxEngine` absent) | **Blocked Locally (Docker Engine Not Running)** |

---

## 3. Remaining Known Limitations

1. **Live Google Gemini API Key Required in `.env`:** Shell `GEMINI_API_KEY` returned `403 PERMISSION_DENIED` (`reported as leaked`), and `.env` is absent locally. Place a fresh `GEMINI_API_KEY`, `LLM_PROVIDER=gemini`, and `MOCK_MODE=false` inside `.env` (not `.env.example`) for live LLM testing.
2. **Offline Docker Engine / External Cluster:** Live PostgreSQL, live Redis, Docker Compose observability stack, and live external Kubernetes integration tests cannot run locally until Docker Desktop or a remote/`kind` cluster is started.
3. **Optional Uninstalled Providers:** `openai` and `anthropic` adapters in `backend/src/incident_agent/llm/` remain untested stubs unless those optional packages and API keys are supplied.
4. **Demo-Scoped Remediation & Sandbox Boundary:** `execute_remediation` mutates only an allowlisted `IsolatedDemoTarget` state store (`REMEDIATION_STATE_PATH` when persisted) and `IsolatedTestRunner` forces `MOCK_MODE=true` to guarantee zero autonomous production mutations.
