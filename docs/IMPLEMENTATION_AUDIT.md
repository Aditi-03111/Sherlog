# Implementation Audit — `veronica_protocol` (Phase 0)

**Date:** 2026-12-02  
**Audited Commit:** `5d125d4` (`master` / `origin/master`)  
**Source of Truth:** [docs/SPEC.md](file:///Users/aditi/Desktop/codered/devops-incident-agent/docs/SPEC.md) (PS 02: *AI Incident Investigation for Cloud-Native Systems* + Working Rules 1–7)

---

## 1. Environment & Dependency Reality Check

Verified directly by inspecting `.venv/bin/pip list`, shell environment variables, and installed binaries:

| Dependency / Tool | Status | Observed Details |
| --- | --- | --- |
| Python runtime | Installed | Python `3.13.7` in `.venv` |
| Core + dev deps | Installed | `fastapi==0.165.0`, `uvicorn==0.55.0`, `pydantic==2.14.4`, `pydantic-settings==2.16.3`, `httpx==0.29.0`, `python-dotenv==1.2.4`, `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `ruff==0.15.22` |
| `google-generativeai` (or `google-genai`) | **NOT installed** | Optional `[llm]` extra not installed in `.venv` |
| `kubernetes`, `prometheus-api-client` | **NOT installed** | Optional `[integrations]` extra not installed in `.venv` |
| `langgraph` | **NOT installed** | Optional `[orchestration]` extra not installed; agent always falls back to `_run_sequential()` |
| `sqlalchemy`, `psycopg2-binary`, `redis` | **NOT installed** | Optional `[storage]` extra not installed |
| `GEMINI_API_KEY` / `.env` | **Missing / Mock** | `.env` sets `MOCK_MODE=true` and `GEMINI_API_KEY=` (empty); no `GEMINI_API_KEY` in shell env |
| `docker` | Installed | `Docker version 29.5.3, build d1c06ef` |
| `kubectl` | Installed | `Client Version: v1.34.1` (no cluster verified) |
| `kind` / `helm` | **NOT installed** | `kind: not installed`, `helm: not installed` |
| Existing test suite | **67 passed** | `.venv/bin/pytest -q` → `67 passed, 1 warning in 1.32s` (all run in forced `MOCK_MODE=true`) |

---

## 2. Component-by-Component Code Audit

### 2.1 Configuration (`backend/src/incident_agent/config.py`)
- **Works:** Typed `Settings` via `pydantic-settings`, loads `.env`, defaults to `mock_mode=True`, `llm_provider="gemini"`.
- **Gaps:**
  - `effective_provider()` (`config.py:92-104`) silently returns `"mock"` when `mock_mode=False` and `api_key_for(self.llm_provider)` is missing, violating Rule 4 when a user explicitly selects LIVE mode without a key.
  - `DEFAULT_MODELS["gemini"]` is hardcoded to `"gemini-1.5-flash"` (`config.py:19`), and `pyproject.toml:39` references the legacy `google-generativeai>=0.7` SDK rather than `google-genai` (or a current supported Gemini model).

### 2.2 Data Models (`backend/src/incident_agent/models/__init__.py`)
- **Works:** `Incident`, `Evidence`, `RootCause`, `SimilarIncident`, `Report`, `InvestigateRequest`, `ApprovalRequest`, `ReportSummary`, `ReportListResponse`.
- **Gaps:**
  - `Evidence` has no unique `id` field (e.g., `ev_...`) for deterministic citation.
  - `RootCause` only stores free-text `contributing_factors: list[str]` (`models/__init__.py:87`) — there are no structured `evidence_refs` / `citations` linking conclusions to specific `Evidence` records, nor any collector status tracking on `Report` (`collector_statuses` / `errors`) to distinguish live success, unconfigured skip, and live failure!
  - `Report` does not record investigation duration/latency (`duration_ms`) or approval audit metadata (`approved_at`, `approval_note`) beyond appending a string to `timeline`.

### 2.3 Evidence Collectors (`backend/src/incident_agent/collectors/`)
- **Critical Violation (`base.py:31-48`):**
  - `Collector.collect()` does:
    ```python
    if self.settings.mock_mode or not self.available():
        return self._mock(incident)
    ```
    In LIVE mode (`mock_mode=False`), any unconfigured collector **silently returns synthetic mock evidence** with no warning or status!
  - On exception during `_collect_live()`, it catches `exc` and still inserts `self._mock(incident)` synthetic evidence alongside a single `Evidence(summary=f"Live collection failed, using mock data: {exc}")`! This directly violates Rule 4 (*"In LIVE mode, never silently substitute mock or synthetic evidence. Failures must surface as explicit statuses."*).
- **Collector-specific findings:**
  - `prometheus.py:44-75`: `_collect_live()` queries hardcoded global `histogram_quantile(0.99, ...)` and `process_cpu_seconds_total` ignoring `incident.service` and `incident.namespace`; emits `value = 0.0` if result array is empty without distinguishing "no metric series found" from `0.0`.
  - `alertmanager.py:43-78`: Queries `/api/v2/alerts?active=true`; parses `status.state == "active"` but does not filter or prioritize by `incident.service` / `incident.namespace`.
  - `loki.py:41-64`: Queries `/loki/api/v1/query_range` with `{app="{service}"}` but **only counts lines** (`total`) and drops the actual log lines/timestamps (`streams[...]["values"]`), so neither Gemini nor the engineer sees actual error log messages.
  - `kubernetes.py:45-80`: `_collect_live()` only inspects `pod.status.phase` and `waiting.reason == "CrashLoopBackOff"`. It misses `OOMKilled` (`last_state.terminated.reason`), container exit codes (`137`), restart counts, pod log tails, and Kubernetes Warning Events (`list_namespaced_event`), even though the mock/README claims K8s event and OOMKill analysis. Also `kubernetes` package is not installed in `.venv`.
  - `github.py:36-70`: Queries recent 5 commits and unconditionally flags `evidence[0].anomalous = True` (`github.py:68`) even if the commit was weeks old or unrelated to the incident.
  - `jenkins.py:28-58`: Queries all Jenkins jobs globally (`result not in (None, "SUCCESS")`), ignoring `incident.service`.

### 2.4 Gemini & LLM Layer (`backend/src/incident_agent/llm/`)
- **Works:** Clean `LLMProvider` ABC, `MockProvider`, `prompts.py` balanced-brace JSON extraction (`_iter_balanced_braces`), `heuristics.py` deterministic decision tree.
- **Critical Violations (`llm/base.py:32-43`, `llm/gemini.py:16-29`):**
  - `LLMProvider.analyze()` catches all exceptions from `complete()` (or `"Undetermined root cause"`) and **silently falls back** to `heuristic_root_cause(...)`. Meanwhile `agent/graph.py:96` sets `provider=llm.name` (e.g. `"gemini"`), misattributing heuristic fallback output as Gemini output!
  - `GeminiProvider` uses legacy `google.generativeai` (not installed in `.venv`), embeds system prompt into user prompt as plain text (`f"{system}\n\n{user}"`), has no timeout/retry configuration, and does not request structured JSON (`response_mime_type="application/json"`).
  - `prompts.py` does not assign stable IDs (`E1`, `E2`, ... or `ev_...`) to evidence items or require Gemini to cite exact evidence IDs in its JSON response, nor does it pass `similar_incidents` context to Gemini.

### 2.5 Orchestration Graph & Memory (`backend/src/incident_agent/agent/`)
- **Works:** Shared node functions (`plan_node`, `memory_node`, `collect_node`, `reason_node`, `recollect_node`), single-retry guard (`MAX_RECOLLECTIONS = 1`), deterministic `memory.py` token-overlap similarity.
- **Gaps:**
  - `langgraph` is not installed in `.venv` — `run_investigation()` catches `ImportError` inside `except Exception` (`graph.py:172`) and runs `_run_sequential()`, while `test_run_investigation_langgraph_or_fallback` passes regardless of which orchestrator actually ran.
  - `memory_node` runs *before* `collect_node`, and `similar_incidents` are never passed to `reason_node` / Gemini prompt.
  - `recollect_node` re-runs the exact same collectors with the exact same parameters (`graph.py:135-140`), so in deterministic/live runs without widened lookback or alternate queries it just duplicates identical `Evidence` items.

### 2.6 Persistence & Store (`backend/src/incident_agent/store.py`)
- **Works:** Thread-safe in-memory dict (`_mem`) + optional Redis `get`/`save` backfill (verified with `_FakeRedis` in `test_store.py`).
- **Gaps:**
  - `DATABASE_URL` (`config.py:76`, `docker-compose.yml:13`) is **completely unused** — no SQLAlchemy models or database persistence exist anywhere in `backend/src/`.
  - `store.list_reports()` (`store.py:60-72`) only enumerates `self._mem` and never queries Redis, so after a server restart `GET /reports` and `memory.py` return empty lists even with Redis configured.

### 2.7 API, CLI, & Frontend (`api/`, `main.py`, `cli.py`, `frontend/`)
- **Works:**
  - FastAPI routes `/health`, `/investigate`, `/reports`, `/reports/{id}`, `/reports/{id}/markdown`, `/reports/{id}/approval`, `/ui`, `/`.
  - CRT-terminal homepage (`frontend/home.html` at `/`) and accessible Incident Console (`frontend/index.html`, `styles.css`, `app.js` at `/ui`).
  - CLI (`veronica_protocol` / `incident-agent`) runs offline investigations and writes Markdown reports.
- **Gaps:**
  - `GET /health` does not report collector readiness/configuration status or whether `google-genai` / `kubernetes` / `langgraph` SDKs are actually installed.
  - `POST /investigate` and `frontend/app.js` have no per-collector live status/error banner (only the generic `evidence` table), so if a live collector fails or is unconfigured in LIVE mode, the UI has no dedicated collector-status breakdown.
  - `frontend/index.html` preset scenarios and `frontend/home.html` sample terminal trace show idealized mock-mode outputs; there is no fault-injection runner or evaluation/benchmark view or script.

### 2.8 Evaluation & Fault Injection (PS 02 Requirement)
- **Missing completely:** No reproducible fault-injection script/manifest (e.g., triggering a narrow K8s/container fault like OOMKill / CrashLoopBackOff or DB-pool latency regression) and no reproducible evaluation harness measuring Time-to-Root-Cause and telemetry citation accuracy.

---

## 3. Prioritized P0 Blockers (Ordered)

Fix in this exact order across upcoming phases:

1. **P0-1: Enforce Strict LIVE vs MOCK Separation (No Silent Mock Fallback)**
   - Fix `Collector.collect()` (`collectors/base.py`), `LLMProvider.analyze()` (`llm/base.py`), and `Settings.effective_provider()` (`config.py`) so that when `mock_mode=False` (LIVE mode):
     - Unconfigured collectors report explicit `unconfigured` / `skipped` status and **never** return `_mock()` data.
     - Failed live collectors report explicit `error` status (`CollectorStatus`) and **never** inject `_mock()` synthetic evidence.
     - Failed/missing Gemini calls surface an explicit error/status (`provider_error` or HTTP/report failure state) instead of silently running `heuristic_root_cause()` under `provider="gemini"`.
2. **P0-2: Real Gemini Integration & Evidence Citation Contract**
   - Install/upgrade to the supported Google Gemini SDK (`google-genai` or verified working `google-generativeai` if pinned — `google-genai` recommended) in `pyproject.toml` / `backend/requirements.txt` and `.venv`.
   - Assign stable evidence IDs (`ev_1`, `ev_2`, ...) to every `Evidence` item, enforce structured JSON output in `GeminiProvider` citing specific evidence IDs in `RootCause` (`evidence_refs` + `contributing_factors`), and validate citations against the actual collected evidence (stripping/flagging any hallucinated citation IDs).
3. **P0-3: Define & Implement the Narrow Cloud-Native Incident + Real Live Collectors**
   - Lock the PS 02 target scope in `docs/SPEC.md` (user, bottleneck, measurable outcome, narrow fault: e.g., Kubernetes pod `OOMKilled` / `CrashLoopBackOff` or service latency/error spike post-deploy).
   - Upgrade live collectors (`kubernetes.py`, `prometheus.py`, `loki.py`, `alertmanager.py`, `github.py`) so `KubernetesCollector._collect_live` collects pod statuses, container `OOMKilled`/exit codes, restart counts, pod logs/events; `LokiCollector._collect_live` returns actual matched log lines; `PrometheusCollector._collect_live` scopes queries by `service`/`namespace`.
   - Install `kubernetes`, `prometheus-api-client`, and `langgraph` in `.venv` (and verify LangGraph path runs directly, not just fallback).
4. **P0-4: Reproducible Fault-Injection Test & Measurable Outcome Harness**
   - Build a deterministic, reproducible fault-injection test + evaluation script (working against real `docker compose` / `kubectl` / `kind` when available, plus a realistic local fault-injected HTTP/K8s test harness for automated CI) that triggers the target cloud-native fault, runs `veronica_protocol`, verifies cited telemetry evidence + human approval gate, and records real measured Time-to-Root-Cause and citation accuracy.
5. **P0-5: Surface Collector & Provider Statuses in API & Frontend Console**
   - Add `collector_statuses` and `mode`/`provider_status` to `Report` and `/health`, and display explicit live/error/skipped collector badges in `frontend/index.html` / `frontend/app.js` so failures in LIVE mode are immediately visible to the on-call engineer.
