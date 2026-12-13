# Isolated Git fixture for ZIP checkouts. Run at repository root.
$ErrorActionPreference = "Stop"
$fixture = Join-Path $env:TEMP ("aegis-tests-" + [guid]::NewGuid())
git init -q $fixture
foreach ($file in 'critical.py','scale5.py') {
    Copy-Item "backend/src/incident_agent/eval/$file" $fixture
    git -C $fixture add $file
    git -C $fixture -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgSign=false commit -q -m "Test fixture $file"
}
$oldDir = $env:GIT_DIR
$oldTree = $env:GIT_WORK_TREE
try {
    $env:GIT_DIR = Join-Path $fixture '.git'
    $env:GIT_WORK_TREE = $fixture
    python backend/offline5.py test backend/tests/test_phase5.py backend/tests/test_critical.py backend/tests/test_priority.py backend/tests/test_train_v2.py backend/tests/test_history_v2.py backend/tests/test_selection_history.py backend/tests/test_phase3_validate_ml.py | Tee-Object -FilePath docs/selector/phase5/tests.txt
    if ($LASTEXITCODE) { throw 'Tests failed' }
} finally {
    $env:GIT_DIR = $oldDir
    $env:GIT_WORK_TREE = $oldTree
}
