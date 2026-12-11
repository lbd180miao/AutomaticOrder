param(
    [switch]$AgvOnly,
    [string]$Python = "$PSScriptRoot\.venv\Scripts\python.exe",
    [string]$Output = (Join-Path $PSScriptRoot ('delivery\dual-' + (Get-Date -Format 'yyyyMMdd-HHmmss')))
)
$ErrorActionPreference = 'Stop'
$Python = [IO.Path]::GetFullPath($Python)
$Output = [IO.Path]::GetFullPath($Output)
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python not found: $Python" }
Push-Location $PSScriptRoot
$logDirectory = Join-Path $PSScriptRoot 'build\package-logs'
New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
Start-Transcript -Path (Join-Path $logDirectory ('package-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.log')) | Out-Null
$previousRvc = $env:RVC_CAMERA_AUTO_START
$previousDm = $env:DM_CAMERA_AUTO_CONNECT
$previousOutput = $env:DISTRIBUTED_OUTPUT
$previousData = $env:AUTOMATIC_ORDER_DATA_DIR
$previousDatabase = $env:DJANGO_DATABASE_PATH
$previousPlc = $env:PLC_LISTENER_AUTO_START
$previousFoam = $env:FOAM_STREAM_AUTO_START
$packageLock = $null
$numericalThreads = @{}
foreach ($key in @('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS')) {
    $numericalThreads[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, '1', 'Process')
}
try {
    # The seed and PyInstaller cache are shared: reject overlapping builds.
    $packageLock = [IO.File]::Open((Join-Path $logDirectory 'package.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    if (Test-Path -LiteralPath $Output) { throw 'Use a new output directory to avoid stale deployment data.' }
    $env:RVC_CAMERA_AUTO_START = 'false'
    $env:DM_CAMERA_AUTO_CONNECT = 'false'
    $env:PLC_LISTENER_AUTO_START = 'false'
    $env:FOAM_STREAM_AUTO_START = 'false'
    & $Python -c "import PyInstaller, django; print('Build dependencies available')"
    if ($LASTEXITCODE -ne 0) { throw 'Missing build dependencies' }
    & $Python -c "import sys; sys.path.insert(0, 'tools'); from package_halcon import runtime_source; print('HALCON runtime:', runtime_source())"
    if ($LASTEXITCODE -ne 0) { throw 'Missing HALCON deployment runtime' }
    & $Python manage.py check
    if ($LASTEXITCODE -ne 0) { throw 'Django configuration check failed' }
    & $Python manage.py makemigrations --check --dry-run
    if ($LASTEXITCODE -ne 0) { throw 'Model changes require migrations before packaging' }
    & $Python -m unittest rvc_service.test_reconnect
    if ($LASTEXITCODE -ne 0) { throw '3D camera reconnection regression checks failed' }
    & $Python -m unittest tests_machine_license
    if ($LASTEXITCODE -ne 0) { throw 'Machine license checks failed' }
    & $Python -m unittest tests_param_storage
    if ($LASTEXITCODE -ne 0) { throw 'External parameter storage checks failed' }
    & $Python tools/run_packaging_tests.py
    if ($LASTEXITCODE -ne 0) { throw 'Rivet and dual-default regression checks failed' }

    & $Python tools/prepare_distributed.py
    if ($LASTEXITCODE -ne 0) { throw 'Preparation failed' }
    $env:AUTOMATIC_ORDER_DATA_DIR = Join-Path $PSScriptRoot 'build\distributed_seed'
    $env:DJANGO_DATABASE_PATH = Join-Path $env:AUTOMATIC_ORDER_DATA_DIR 'db.sqlite3'
    & $Python manage.py migrate --noinput
    if ($LASTEXITCODE -ne 0) { throw 'Snapshot migration failed' }
    & $Python tools/snapshot_deployment_baseline.py
    if ($LASTEXITCODE -ne 0) { throw 'Preservation baseline failed' }
    & $Python tools/clean_deployment_seed.py
    if ($LASTEXITCODE -ne 0) { throw 'Snapshot visual history cleanup failed' }
    & $Python manage.py collectstatic --noinput --clear
    if ($LASTEXITCODE -ne 0) { throw 'Static asset collection failed' }
    & $Python -m PyInstaller --noconfirm --distpath $Output --workpath build/agv AGVControl.spec
    if ($LASTEXITCODE -ne 0) { throw 'Application build failed' }
    $env:DISTRIBUTED_OUTPUT = $Output
    if ($AgvOnly) {
        & $Python tools/finalize_distributed.py --agv-only
    } else {
        & $Python tools/finalize_distributed.py
    }
    if ($LASTEXITCODE -ne 0) { throw 'Release finalization failed' }
    if ($AgvOnly) {
        & $Python tools/audit_clean_release.py $Output --agv-only
    } else {
        & $Python tools/audit_clean_release.py $Output
    }
    if ($LASTEXITCODE -ne 0) { throw 'Release audit failed' }
    $auditArgs = @($Output)
    if ($AgvOnly) { $auditArgs += '--agv-only' }
    & $Python tools/verify_release_current.py @auditArgs
    if ($LASTEXITCODE -ne 0) { throw 'Packaged runtime verification failed' }
    & $Python tools/verify_rivet_release.py $Output
    if ($LASTEXITCODE -ne 0) { throw 'Packaged rivet/default-routing regressions failed' }

    & $Python tools/smoke_licensed_release.py @auditArgs
    if ($LASTEXITCODE -ne 0) { throw 'Packaged page startup verification failed' }
    Set-Content -LiteralPath (Join-Path $Output 'BUILD_SUCCESS.txt') -Value "Verified complete deployment: $(Get-Date -Format o)" -Encoding UTF8
    Write-Host "BUILD SUCCESS: $Output" -ForegroundColor Green
} finally {
    foreach ($key in $numericalThreads.Keys) {
        [Environment]::SetEnvironmentVariable($key, $numericalThreads[$key], 'Process')
    }
    $env:RVC_CAMERA_AUTO_START = $previousRvc
    $env:DM_CAMERA_AUTO_CONNECT = $previousDm
    $env:DISTRIBUTED_OUTPUT = $previousOutput
    $env:AUTOMATIC_ORDER_DATA_DIR = $previousData
    $env:DJANGO_DATABASE_PATH = $previousDatabase
    $env:PLC_LISTENER_AUTO_START = $previousPlc
    $env:FOAM_STREAM_AUTO_START = $previousFoam
    if ($null -ne $packageLock) { $packageLock.Dispose() }
    Stop-Transcript | Out-Null
    Pop-Location
}
