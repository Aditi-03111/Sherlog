# Run from the integration root in a demo checkout.
$ErrorActionPreference = 'Stop'
$pin = (Get-Content ops/phase6.pin) -replace '^AEGIS_ML_SHA256=', ''
if ($pin -notmatch '^[0-9a-f]{64}$' -or (Get-FileHash backend/ml_artifacts/validate.joblib).Hash -ne $pin) {
    throw 'Missing or mismatched Phase 6 release weights.'
}
$compose = @('compose','-p','aegisround2','-f','docker-compose.yml','-f','docker-compose.ml.yml')
docker @compose config --quiet
if ($LASTEXITCODE) { throw 'Invalid Compose configuration.' }
docker @compose up --build -d --wait --wait-timeout 180
if ($LASTEXITCODE) { throw 'Docker stack did not start healthy. Check Docker Desktop access and Compose logs.' }
docker @compose ps
Write-Output "Phase 6 $($pin.Substring(0,12)) ready at http://127.0.0.1:8000/ui"
