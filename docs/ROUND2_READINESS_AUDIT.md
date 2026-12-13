# AEGIS Round 2 MVP readiness audit

- **Audit date** December 13, 2026
- **Audited revision** `c522e8c`

**Verdict.** Ready for the Round 2 demonstration using the host-run Workbench with Docker-backed PostgreSQL and Redis. The stock Docker application image serves the Workbench but returns `incomplete` for fix validation because it lacks pytest and Playwright. No application code changed during the audit.

## Architecture and capability status

| Area | Status | Audit finding |
| --- | --- | --- |
| Investigate | Implemented | FastAPI intake, Pydantic report schemas, LangGraph orchestration, evidence citations, claim mappings, and change attribution worked together in the payment challenge. |
| Validate | Implemented, with a container packaging gap | The pipeline creates a report-linked fix, selects tests using Scikit-learn or a deterministic fallback, and runs allowlisted tests in an isolated subprocess. The rehearsal verified the fallback using the host environment. The stock image could not run the selected tests. |
| Remediate | Implemented for the demo target | The plan includes a diff, dry run, explicit decision, and an execution audit. Execution requires approval and an allowlisted action. The shared API token and operator-entered name do not establish distinct reviewer identities. The API can accept approval before validation, so the rehearsal explicitly validated before approving. |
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

- Full pytest suite with Docker-backed storage enabled. **168 passed in 45.02 seconds**, including Chromium Workbench, sandbox Playwright, and the Compose PostgreSQL and Redis integration case. Ruff, JavaScript syntax, and `git diff --check` also passed. The frontend is static and has no separate build step.
- Docker Engine 29.5.3 and Compose 5.1.4 ran successfully. Both Compose configurations validated. The application image built, its health and Workbench endpoints returned HTTP 200, PostgreSQL 16.16 answered queries, and Redis returned `PONG`.
- Stopping PostgreSQL returned HTTP 503 and blocked execution even with a Redis copy. After PostgreSQL recovered, an approved demo action completed while Redis was offline. Mirroring recovered when Redis restarted.
- The stock image returned `incomplete` from the actual validation endpoint. Its Python environment lacked pytest and Playwright, and the selected test produced no conclusive JUnit result. The current [Docker CI smoke test](../.github/workflows/docker.yml) checks health only. The [default test workflow](../.github/workflows/tests.yml) does not provision PostgreSQL and Redis.

## Evaluation and priorities

The clearest differentiator is the evidence trail from a failing checkout through a plausible but unrelated deployment, a justified rollback, a wrong-fix control, and measured recovery. The published diagnosis benchmark used offline reasoning against fixtures, and the ML holdout used synthetic training history. Present those figures with that scope.

1. **P0 before Round 2.** Run the demonstration from the verified host environment with Docker-backed storage. If an all-Compose demo is required, provide a demo image with the validation tooling and exercise the payment validation endpoint in its smoke test.
2. **P1 for the presentation.** Lead with the payment challenge and present the separate live Gemini result as an integration check. Avoid extrapolating benchmark results or claiming live coverage for all seven collectors.
3. **P2 after Round 2.** Add PostgreSQL and Redis to CI, connect the remaining live collectors, and run a read-only SRE pilot. Measure time to diagnosis, false attribution, and test-selection recall on real incidents before making customer-impact claims.

## Demo sequence

1. Open the host-run Workbench and select **Start Payment Incident Challenge**. Point out the **Demo Data** badge and the drop from 90 of 90 to 30 of 90 successful checkouts.
2. Pick **Frontend release** to see why it was excluded. Pick **API release**, open the database config diff and failed trace, and follow one evidence citation.
3. Open **Aegis Validate**, uncheck **Include demo training samples**, and select **Run Fix Validation**. Show **Validation PASS** and compare 30 of 90 for the frontend rollback with 90 of 90 for the restored pool.
4. Open **Aegis Remediate** and run the dry-run preview. Show that execution is disabled before approval. Approve, execute the demo rollback, and show recovery and the audit record.
5. Reopen the same report from **Recent Reports**. If time permits, show the separate live Gemini investigation and identify its four configured collectors.
