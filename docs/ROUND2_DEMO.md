# Round 2 Workbench

Use a new PowerShell session at the Git root. AEGIS serves the static frontend and API together. No JavaScript build or second development server is needed. Use an isolated demo checkout with no production credentials. Do not use a production .env. The demo launcher sets mock mode, a dedicated SQLite database and the mock reasoning provider. Run it in a fresh shell because its environment applies to that shell.

## Fresh installation

~~~powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -c backend/phase6-constraints.txt -r backend/requirements-dev.txt
python -m playwright install chromium
# Only on hosts requiring a SOCKS proxy
python -m pip install socksio==1.0.0
# Optional chart reproduction
python -m pip install matplotlib
.\ops\round2.ps1
~~~

Open [AEGIS Workbench](http://127.0.0.1:8000/ui). The launcher checks backend/ml_artifacts/validate.joblib against ops/phase6.pin and reuses the verified weights. A mismatch stops startup. Restore missing weights from the trusted release before launching.

From a second shell on the same host, check the public health endpoint and the authenticated model endpoint. Supply your existing Authorization header if configured.

~~~powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/validate/model
~~~

## Presenter sequence

1. Start the payment demo. The input is synthetic. Inspect the two releases, pool configuration change from 100 to 10, timeout evidence and the competing frontend change. Describe the database explanation as an evidence-backed hypothesis.
2. Open Validate. Confirm the version, leave Top K blank and select Auto ML. Generate a plan for 30 seconds. Expand the rows to inspect the actual scores and policy reasons.
3. Execute. The catalog contains ten protected pytest targets costing 40.95 estimated seconds. At 30 seconds the run excludes the fault-injection suite and requires review. The checkout replay can succeed while overall validation remains incomplete. Verify the disabled approval control.
4. Change the limit explicitly to 45 seconds. Generate and execute a new plan. Inspect the actual result, protected deferrals and comparison of 10 and 100 connections under the same three bursts. Do not announce success unless the current run passes.
5. Open Remediate. Review the validation ID, results, candidate diff and approval requirement. Stop before approving or executing anything. The fixture exercised the pool change in temporary SQLite. Project tests ran on repository code. No deployment was changed.
6. Allow several minutes for both runs. The budget is a sum of catalog estimates. Process startup, individual timeouts and the separate checkout replay can make wall time substantially longer. Use the generated plan for a shorter presentation.

## Verification and rollback

~~~powershell
$env:PYTHONPATH = "$PWD\backend\src"
$env:MOCK_MODE = 'true'
$env:LLM_PROVIDER = 'mock'
$env:AEGIS_ML_ENABLED = 'false'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
python -m pytest -v -ra -p pytest_asyncio.plugin --tb=short --durations=10
node --check frontend/app.js
.\ops\round2.ps1 -Smoke
# In a fresh shell after stopping the server with Ctrl+C
.\ops\round2.ps1 -Legacy
~~~

The browser check uses a temporary database and an ephemeral localhost port. It attempts approval only on the incomplete run to verify rejection. It never executes remediation. The original application defaults return when AEGIS_ML_ENABLED is false and callers omit selection_strategy. Remove new environment overrides to restore your own prior settings.

## Optional Docker demo

Start Docker Desktop with Linux containers. Use a clean demo checkout without real service tokens and free ports 8000, 5432 and 6379. The override mounts the same verified local weights read-only. The launcher waits for PostgreSQL, Redis and the pinned model endpoint to be healthy. The model file and pin must come from the same trusted checkout.

~~~powershell
.\ops\phase6-docker.ps1
# Stop only this demo stack
docker compose -p aegisround2 -f docker-compose.yml -f docker-compose.ml.yml stop
~~~

The normal runtime target excludes pytest and Chromium. Use the demo target for validation.
