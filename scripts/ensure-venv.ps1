[CmdletBinding()]
param(
    [switch]$Recreate,
    [switch]$InstallDependencies
)

$ErrorActionPreference = 'Stop'

# Always resolve paths from this script, so it is safe to run from any directory.
$projectRoot = Split-Path -Parent $PSScriptRoot
$venvPath = Join-Path $projectRoot '.venv'
$venvPython = Join-Path $venvPath 'Scripts\python.exe'

try {
    $basePython = (& py -3.12 -c "import sys; print(sys.executable)").Trim()
    if ($LASTEXITCODE -ne 0 -or -not $basePython) {
        throw 'Python launcher did not return a Python 3.12 interpreter.'
    }
}
catch {
    throw @"
Python 3.12 is required but is not installed or registered with the Windows Python launcher.
Install the official 64-bit Python 3.12 release, then run this command again:
  .\scripts\ensure-venv.ps1 -InstallDependencies
"@
}

$venvHealthy = $false
if (-not $Recreate -and (Test-Path -LiteralPath $venvPython)) {
    & $venvPython -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)"
    $venvHealthy = ($LASTEXITCODE -eq 0)
}

if (-not $venvHealthy) {
    Write-Host 'Creating a fresh Python 3.12 virtual environment...'
    # --clear removes only this project's disposable virtual-environment files.
    & $basePython -m venv --clear $venvPath
    if ($LASTEXITCODE -ne 0) {
        throw 'Virtual-environment creation failed.'
    }
    $InstallDependencies = $true
}

if ($InstallDependencies) {
    Write-Host 'Installing project and development dependencies...'
    & $venvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed.' }
    & $venvPython -m pip install -e '.[dev]'
    if ($LASTEXITCODE -ne 0) { throw 'Project dependency installation failed.' }
}

& $venvPython -c "import sys; print(f'Virtual environment ready: Python {sys.version.split()[0]}')"
if ($LASTEXITCODE -ne 0) { throw 'Virtual-environment validation failed.' }
