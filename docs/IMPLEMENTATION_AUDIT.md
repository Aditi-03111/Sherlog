# Implementation Audit — `AEGIS` (Post-Evolution Verification)

**Date:** 2026-12-13
**Team:** Veronica Protocol · **Event:** CODERED '26 – Track 01 – PS 02

---

## 1. Repository & Technology Stack Audit (`Technology | Declared | Imported | Actually used | Tested | Status`)

| Technology | Declared | Imported | Actually used | Tested | Status |
| --- | --- | --- | --- | --- | --- |
| **FastAPI** (`0.115.0`) | `pyproject.toml`, `requirements*.txt` | `main.py`, `api/__init__.py`, `security.py` | Yes (HTTP API & static Workbench hosting) | `test_api.py`, `test_phase6_workbench.py` | **Working** |
| **Pydantic / pydantic-settings** (`2.9.2` / `2.5.2`) | `pyproject.toml`, `requirements*.txt` | `models/__init__.py`, `config.py`, `llm/prompts.py`, `validate/catalog.py` | Yes (schemas, settings, Gemini JSON contract) | Full `pytest` suite | **Working** |
| **Uvicorn** (`0.30.6`) | `pyproject.toml`, `requirements*.txt` | `cli.py` (`--serve`), `Dockerfile` CMD | Yes (ASGI server) | `test_cli.py`, `test_phase6_workbench.py` (live HTTP) | **Working** |
| **httpx** (`0.27.2`) | `pyproject.toml`, `requirements*.txt` | `collectors/base.py`, `prometheus.py`, `alertmanager.py`, `loki.py`, `jaeger.py`, `github.py`, `jenkins.py` | Yes (all HTTP telemetry collectors) | `test_collectors.py`, live Compose containers, GitHub public API | **Working** |
| **python-dotenv** (`1.0.1`) | `pyproject.toml`, `requirements*.txt` | Implicit via `pydantic-settings` (`env_file=".env"`) | Yes (`.env` parsing when not shadowed by shell env vars) | Live Gemini verification & config tests | **Working** |
| **Gemini (`google-genai 0.3.0`)** | `pyproject.toml` `[llm]`, `requirements*.txt` (`>=1.0`) | `llm/gemini.py` (lazy) | Live RCA (`gemini-3.5-flash-lite`) via `.env` | Verified live (`verify_integrations`, 10-scenario benchmark, Compose E2E) + mocked failure tests | **Working (Live & Mock Verified)** |
| **OpenAI (`openai`)** | `pyproject.toml` `[llm]`, `requirements.txt` | `llm/openai_provider.py` (lazy) | Only if `LLM_PROVIDER=openai` | Not installed locally; untested | **Optional Uninstalled Stub** |
| **Anthropic (`anthropic`)** | `pyproject.toml` `[llm]`, `requirements.txt` | `llm/anthropic_provider.py` (lazy) | Only if `LLM_PROVIDER=anthropic` | Not installed locally; untested | **Optional Uninstalled Stub** |
| **LangGraph** (`1.2.25`) | `pyproject.toml` `[orchestration]`, `requirements*.txt` | `agent/graph.py` | Yes (`plan -> memory -> collect -> correlate -> reason`) | `test_agent.py::test_langgraph_orchestrator_runs_directly` + E2E | **Working** |
| **Prometheus API** (`/api/v1/query`) | Configured collector (`PROMETHEUS_URL`) | `collectors/prometheus.py` via `httpx` | Yes (`p99`, `5xx`, CPU, memory queries) | Live `prom/prometheus:v2.55.1` container + unit/fault-injection | **Working (Live Container Verified)** |
| **Alertmanager API** (`/api/v2/alerts`) | Configured collector (`ALERTMANAGER_URL`) | `collectors/alertmanager.py` via `httpx` | Yes (active firing alerts + `startsAt`) | Live `prom/alertmanager:v0.28.1` container + unit/fault-injection | **Working (Live Container Verified)** |
| **Loki API** (`/loki/api/v1/query_range`) | Configured collector (`LOKI_URL`) | `collectors/loki.py` via `httpx` | Yes (LogQL error log streaming) | Live `grafana/loki:2.9.10` container + unit/fault-injection | **Working (Live Container Verified)** |
| **Jaeger / OTel Traces** (`/api/traces`) | Configured collector (`JAEGER_URL`) + `jaeger` in Compose | `collectors/jaeger.py` via `httpx` | Yes (Jaeger trace/span tree, DB latency, service edges) | Live `jaegertracing/all-in-one:1.60` container + unit/fault-injection | **Working (Live Container Verified)** |
| **GitHub API** | Configured collector (`GITHUB_REPO`, optional `GITHUB_TOKEN`) | `collectors/github.py` via `httpx` | Yes (commits, diffs, config changes, PR merges, deployments; public repos work without PAT) | Live `api.github.com/repos/Aditi-03111/Sherlog` + unit/fault-injection | **Working (Live GitHub API Verified)** |
| **Jenkins API** | Configured collector (`JENKINS_URL`) | `collectors/jenkins.py` via `httpx` | Yes (recent CI/CD build status) | `test_collectors.py` + `FaultTelemetryServer` HTTP; no external Jenkins server attached locally | **Verified vs. HTTP Mock API** |
| **Kubernetes** (`36.0.3`) | `pyproject.toml` `[integrations]`, `requirements*.txt` | `collectors/kubernetes.py` (`CoreV1Api`, `AppsV1Api`) | Yes (pods, OOM/137, Warning events, Deployment/RS rollouts, Service/env dependencies) | `test_collectors.py`, `test_phase2_*`, `FaultTelemetryServer` live HTTP; no external cluster attached locally | **Verified vs. HTTP K8s Mock API** |
| **SQLAlchemy** (`2.0.35`) | `pyproject.toml` `[storage]`, `requirements*.txt` | `store.py` | Yes (SQL `ReportStore`) | Verified with live PostgreSQL `16-alpine` & SQLite | **Working** |
| **PostgreSQL / `psycopg2-binary`** (`2.9.9`) | `pyproject.toml` `[storage]`, `requirements.txt`, `docker-compose.yml` | Implicit SQLAlchemy dialect driver | Yes (`DATABASE_URL=postgresql+psycopg2://...`) | Verified live via `test_stage4_integration.py` + `verify_integrations` (`postgres:16-alpine`) | **Working (Live Container Verified)** |
| **Redis** (`5.0.3`) | `pyproject.toml` `[storage]`, `requirements*.txt`, `docker-compose.yml` | `store.py` | Yes (`REDIS_URL`) | Verified live via `test_stage4_integration.py` + `verify_integrations` (`redis:7-alpine`) + mocked unit tests | **Working (Live Container Verified)** |
| **Docker & Compose** | `Dockerfile`, `docker-compose.yml`, `docker-compose.observability.yml` | N/A | Full local observability & storage stack (`POSTGRES_HOST_PORT` / `REDIS_HOST_PORT` overridable) | `docker compose config -q` + live 7-container `aegis-verify` run | **Working** |
| **Scikit-learn & Joblib** (`1.9.1` / `1.6.0`) | `pyproject.toml` `[validate]`, `requirements*.txt` | `validate/selector.py` (`sklearn`, `joblib`) | Yes (`StandardScaler` + `LogisticRegression`, Joblib `save_model`/`load_model`, retraining) | `test_phase3_validate_ml.py`, `test_phase4_validate_exec.py`, `docs/EVALUATION.md` | **Working** |
| **pytest** (`8.3.3`) | `pyproject.toml` `[dev]`, `requirements-dev.txt` | Executed via subprocess in `validate/runner.py` | Yes (isolated validation & full test suite) | `test_phase4_validate_exec.py` + full suite | **Working** |
| **Playwright** (`1.44.0`) | `pyproject.toml` `[validate]`, `requirements-dev.txt` | Executed via headless Chromium subprocess in `validate/runner.py` & `test_phase6_workbench.py` | Yes (relevant UI tests + Workbench E2E) | `test_phase4_validate_exec.py`, `test_phase6_workbench.py` | **Working** |

---

## 2. Verification Classification (Unit vs. Mocked vs. Live Execution)

| Layer | What Was Run | Condition / Environment | Outcome |
| --- | --- | --- | --- |
| **Static Analysis (`ruff`)** | `python -m ruff check . ops/observability` | Offline linter across full repository | **Passed (`All checks passed!`)** |
| **Unit, API, Validation & Browser E2E (`pytest`)** | `python -m pytest -q --tb=short -rs` | Local Python `3.12.9`; `addopts = "-p no:langsmith"` | **Passed** |
| **Live External Stack (`docker compose`)** | `verify_integrations`, Compose E2E investigation, and `test_payment_workflow_with_compose_postgres_and_redis` | Live `postgres:16-alpine` (`POSTGRES_HOST_PORT=15432` avoiding Windows host 5432), `redis:7-alpine`, `prom/prometheus:v2.55.1`, `prom/alertmanager:v0.28.1`, `grafana/loki:2.9.10`, `jaegertracing/all-in-one:1.60`, `demo-service` | **Passed** |
| **Live GitHub Public REST API** | `GitHubCollector` + `verify_integrations` | `GITHUB_REPO=Aditi-03111/Sherlog` | **Passed (`5` real commits fetched)** |
| **Live Google Gemini API** | `verify_integrations`, `payment-pool-exhaustion --provider gemini`, Compose E2E, and 10-scenario benchmark | Real key from `.env` (`MOCK_MODE=false`, stale shell `GEMINI_API_KEY` cleared) | **Passed** |

---

## 3. Remaining Known Limitations

1. **Shell Environment Variable Precedence Over `.env`:** `pydantic-settings` always prioritizes parent shell environment variables over `.env`. If an older leaked `GEMINI_API_KEY` remains exported in the shell environment, unset it (`Remove-Item Env:GEMINI_API_KEY` in PowerShell / `unset GEMINI_API_KEY` in bash) before running live commands so `.env` takes effect.
2. **External Kubernetes Cluster & Jenkins Server:** Local verification confirmed all 7 HTTP/SDK collector implementations against loopback `FaultTelemetryServer` and real Prometheus/Alertmanager/Loki/Jaeger/GitHub backends; connecting `KubernetesCollector` or `JenkinsCollector` to a production or staging target requires supplying an actual cluster `KUBECONFIG` and/or `JENKINS_URL`.
3. **Optional Uninstalled Providers:** `openai` and `anthropic` adapters in `backend/src/incident_agent/llm/` remain untested stubs unless those optional packages and API keys are supplied.
4. **Demo-Scoped Remediation & Sandbox Boundary:** `execute_remediation` mutates only an allowlisted `IsolatedDemoTarget` state store and `IsolatedTestRunner` forces `MOCK_MODE=true` to guarantee zero autonomous production mutations.
