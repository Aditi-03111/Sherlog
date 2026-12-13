# AEGIS Round 2 MVP readiness audit

- **Audit date** December 13, 2026
- **Audited revision** `82edcda` + Round 2 blocker fixes

**Verdict.** Ready for the Round 2 demonstration using either the all-Compose `aegis:demo` stack or the host-run Workbench with Docker-backed PostgreSQL and Redis. Both Round 2 blockers have been resolved and verified end-to-end: the `demo` Docker target executes real `pytest` and headless Chromium Playwright validation in-container, and the backend strictly requires a passing current validation before report approval or remediation execution.

## Architecture and capability status

| Area | Status | Audit finding |
| --- | --- | --- |
| Investigate | Implemented | FastAPI intake, Pydantic report schemas, LangGraph orchestration, evidence citations, claim mappings, and change attribution worked together in the payment challenge. |
| Validate | Implemented and verified in `aegis:demo` | The pipeline creates a report-linked fix, selects tests using Scikit-learn or a deterministic fallback, and runs allowlisted `pytest` and headless Chromium Playwright targets inside an isolated subprocess. `Dockerfile` provides a dedicated `demo` target (`target: demo` in `docker-compose.yml`) with `requirements-dev.txt`, `libatomic1`, and Chromium under `PLAYWRIGHT_BROWSERS_PATH=/opt/playwright`, while keeping `target: runtime` slim. |
| Remediate | Implemented with strict backend gating | The plan includes a diff, dry run, explicit decision, idempotent execution, and an audit trail. Backend `record_remediation_decision` and `execute_remediation` reject `not_run`, `incomplete`, and `fail` validations (`HTTP 409`, ignoring any override flag), invalidate stale approvals on re-validation, and block pending/rejected/non-allowlisted execution. Shared API token and operator-entered names still do not establish per-user SSO identities. |
| Persistence | Implemented and verified | PostgreSQL held the authoritative report and Redis mirrored it. SQLite remains covered by the test suite. |
| External telemetry | Partially verified | Prometheus, Alertmanager, Loki, and Jaeger were verified against running local services. Kubernetes, GitHub, and Jenkins are implemented and fixture-tested. Their live targets or credentials were unavailable. |
| Production operations and commercial evidence | Missing or unverified | Cross-worker execution protection, sustained-load results, a validated buyer or pricing model, and customer pilot results were not established by this audit. |

The [README](../README.md), [specification](SPEC.md), and [evaluation methodology](EVALUATION.md) describe the architecture and benchmark scope.

## Rehearsal results

| Stage | Observed result |
| --- | --- |
| Investigate | In Chromium, the built-in fixture server supplied telemetry through seven collectors. Report `rpt_c290214a8cfb` contained 12 evidence items, 7 verified citations, and 10 supported claim mappings. AEGIS identified API deployment `gh_dep_412`, which reduced the pool from 100 to 10, and ruled out frontend deployment `gh_dep_413`. The UI exposed the config diff, failed database span, and source citations. |
| Validate | With demo training samples disabled, the deterministic selector chose checks and six pytest cases passed. The degraded configuration and frontend rollback each completed 30 of 90 checkouts. Restoring the pool to 100 completed 90 of 90 under the same load. The persisted validation report recorded `pass`. |
| Remediate | Dry-run left checkout state unchanged. Execution returned HTTP 401 without authentication and 409 while pending or after rejection. Explicit approval enabled the allowlisted rollback. Recovery completed 90 of 90 checkouts, with one execution audit event after retry. |
| Persist | After Uvicorn restarted, the retrieved API report, PostgreSQL row, and Redis mirror matched, including the validation and recovery records. |

The payment challenge uses fixture telemetry and deterministic reasoning. Checkout counts are measurements from the local SQLite workload.

### Separate live investigation

An actual controlled checkout workload returned HTTP 503s and emitted telemetry to the running Prometheus, Alertmanager, Loki, and Jaeger services. Live Gemini returned report `rpt_8d3dcb205530` in 3.81 seconds with 13 verified citations, zero unverified citations, and 5 supported claims. All 40 concurrent report reads succeeded. These services ran in an isolated local environment.

## Tests and infrastructure

- Full pytest suite with Docker validation (`AEGIS_RUN_DOCKER_TESTS=1`) and Compose PostgreSQL 16 / Redis 7 integration enabled: **170 passed**, 0 failed, 0 skipped. Ruff (`.venv/bin/ruff check . ops/`), Compose config check, `target: runtime` build, and `git diff --check` also passed.
- Docker Engine 29.5.3 and Compose 5.1.4 ran successfully. `aegis:demo` executes real `pytest` (`test_store.py`, `test_api.py`) and headless Chromium Playwright (`workbench_smoke` against `/ui`) inside the container via `ops/verification/docker_validation.py`, verifying `409` approval blocking before validation and PostgreSQL/Redis persistence after execution. [Docker CI](../.github/workflows/docker.yml) now exercises both `target: runtime` and `target: demo` (`ops/verification/docker_validation.py`).
- Stopping PostgreSQL returned HTTP 503 and blocked execution even with a Redis copy. After PostgreSQL recovered, an approved demo action completed while Redis was offline. Mirroring recovered when Redis restarted.

## Evaluation and priorities

The clearest differentiator is the evidence trail from a failing checkout through a plausible but unrelated deployment, a justified rollback, a wrong-fix control, and measured recovery. The published diagnosis benchmark used offline reasoning against fixtures, and the ML holdout used synthetic training history. Present those figures with that scope.

1. **P0 blockers resolved.** The `aegis:demo` image now runs real `pytest` and Chromium Playwright validation in-container, backend approval and execution endpoints enforce current passing validation (`HTTP 409` otherwise), and [Docker CI](../.github/workflows/docker.yml) verifies the end-to-end Docker workflow.
2. **P1 for the presentation.** Lead with the payment challenge (now self-contained in Compose or host-run) and present the separate live Gemini result as an integration check. Avoid extrapolating benchmark results or claiming live coverage for all seven collectors.
3. **P2 after Round 2.** Add PostgreSQL and Redis to CI, connect the remaining live collectors, and run a read-only SRE pilot. Measure time to diagnosis, false attribution, and test-selection recall on real incidents before making customer-impact claims.

## Demo sequence

1. Open the host-run Workbench and select **Start Payment Incident Challenge**. Point out the **Demo Data** badge and the drop from 90 of 90 to 30 of 90 successful checkouts.
2. Pick **Frontend release** to see why it was excluded. Pick **API release**, open the database config diff and failed trace, and follow one evidence citation.
3. Open **Aegis Validate**, uncheck **Include demo training samples**, and select **Run Fix Validation**. Show **Validation PASS** and compare 30 of 90 for the frontend rollback with 90 of 90 for the restored pool.
4. Open **Aegis Remediate** and run the dry-run preview. Show that execution is disabled before approval. Approve, execute the demo rollback, and show recovery and the audit record.
5. Reopen the same report from **Recent Reports**. If time permits, show the separate live Gemini investigation and identify its four configured collectors.
