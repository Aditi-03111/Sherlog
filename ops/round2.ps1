# Run from the repository root using the team's Python environment.
param([int]$Port = 8000, [switch]$Smoke, [switch]$Legacy)
$ErrorActionPreference = "Stop"
if (!(Test-Path "backend/src/incident_agent")) { throw "Start in the repository root." }
$env:PYTHONPATH = (Resolve-Path backend/src).Path
$env:MOCK_MODE = "true"
$env:LLM_PROVIDER = "mock"
$env:REDIS_URL = ""
$env:LANGSMITH_TRACING = "false"
$env:LANGCHAIN_TRACING_V2 = "false"
$env:DOTNET_CLI_TELEMETRY_OPTOUT = "1"
$env:VSCMD_SKIP_SENDTELEMETRY = "1"
$env:AEGIS_ML_ENABLED = "false"
$env:AEGIS_ML_CALIBRATION_ENABLED = "false"
$env:AEGIS_ML_DEFAULT_BUDGET_SECONDS = "30"
$env:AEGIS_ML_STRATEGY = "auto"
$env:AEGIS_ML_MODEL_PATH = "validate.joblib"
$env:AEGIS_ML_SHA256 = ""
$env:TEST_HISTORY_PATH = ""
$env:TEST_MODEL_PATH = ""
$env:JUNIT_REPORTS_DIR = ""
$env:DATABASE_URL = "sqlite:///./round2-demo.db"
$weights = "backend/ml_artifacts/validate.joblib"
if (!$Legacy -and (Test-Path $weights)) {
    $expected = (Get-Content ops/phase6.pin) -replace '^AEGIS_ML_SHA256=', ''
    if ($expected -notmatch '^[0-9a-f]{64}$' -or (Get-FileHash $weights).Hash -ne $expected) {
        throw "Phase 6 weights differ from the trusted release. Restore the original file."
    }
    $env:AEGIS_ML_SHA256 = $expected
    $env:AEGIS_ML_ENABLED = "true"
} elseif (!$Legacy) {
    throw "Missing Phase 6 weights. Restore backend/ml_artifacts/validate.joblib from the trusted release."
}
if ($Smoke) {
    if ($Legacy) { throw "The ML browser check needs ML enabled." }
    python -u backend/round2_smoke.py
} else {
    Write-Output "Open http://127.0.0.1:$Port/ui"
    python -m uvicorn incident_agent.main:app --host 127.0.0.1 --port $Port
}
if ($LASTEXITCODE) { throw "Round 2 command failed." }
