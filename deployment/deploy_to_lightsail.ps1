param(
    [Parameter(Mandatory=$true)]
    [string]$LightsailIP,
    [string]$KeyPath = "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem",
    # The screener and the Zerodha stock executor are off since 1 Dec 2026: on this small host they
    # wrote ~98% of the disk traffic and used a fifth of the memory beside the live bot.
    # Pass -WithScreener to deploy and start them again.
    [switch]$WithScreener
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $KeyPath)) {
    Write-Error "SSH Key not found at $KeyPath. Please specify -KeyPath."
    exit 1
}

$Workspace = (Get-Item -Path $PSScriptRoot\..).FullName
Set-Location $Workspace

Write-Host "==> Packaging latest source code (excluding local secrets and cache)..." -ForegroundColor Cyan
& .\.venv\Scripts\python deployment\package_release.py
if ($LASTEXITCODE -ne 0) {
    Write-Host "Local Python is unavailable; packaging with Windows tar..." -ForegroundColor Yellow
    Remove-Item -LiteralPath "nifty-quick-scalp.tar.gz" -ErrorAction SilentlyContinue
    & tar -czf "nifty-quick-scalp.tar.gz" `
        --exclude=.env --exclude=.venv --exclude=__pycache__ --exclude=.pytest_cache `
        --exclude=runtime --exclude=logs --exclude=review_artifacts --exclude=.git `
        quick_scalp_live deployment docs tests README.md config.yaml pyproject.toml requirements.txt .env.example
    if ($LASTEXITCODE -ne 0) { throw "Packaging failed; nothing was uploaded." }
}

Write-Host "==> Uploading latest package to Lightsail instance ($LightsailIP)..." -ForegroundColor Cyan
scp -o StrictHostKeyChecking=accept-new -i $KeyPath "nifty-quick-scalp.tar.gz" "ubuntu@${LightsailIP}:/home/ubuntu/"
if ($LASTEXITCODE -ne 0) { throw "Upload failed; deployment stopped." }

if ($WithScreener) {
    $SideServices = " && { sudo install -m 0644 /opt/nifty-quick-scalp/deployment/nifty-quick-scalp-screener.service /etc/systemd/system/nifty-quick-scalp-screener.service && sudo systemctl daemon-reload && sudo systemctl enable nifty-quick-scalp-screener --quiet && sudo systemctl restart nifty-quick-scalp-screener && echo 'screener service restarted' || echo 'WARNING: screener service step failed; the trading service is unaffected'; } && { sudo install -m 0644 /opt/nifty-quick-scalp/deployment/nifty-quick-scalp-stock-executor.service /etc/systemd/system/nifty-quick-scalp-stock-executor.service && sudo systemctl daemon-reload && sudo systemctl enable nifty-quick-scalp-stock-executor --quiet && sudo systemctl restart nifty-quick-scalp-stock-executor && echo 'stock executor restarted' || echo 'WARNING: stock executor step failed; the trading service is unaffected'; }"
} else {
    $SideServices = " && { sudo systemctl disable --now nifty-quick-scalp-screener nifty-quick-scalp-stock-executor --quiet 2>/dev/null; echo 'screener and stock executor left off (pass -WithScreener to start them)'; }"
}

Write-Host "==> Validating package, deploying update, and restarting service..." -ForegroundColor Cyan
ssh -n -o StrictHostKeyChecking=accept-new -i $KeyPath "ubuntu@${LightsailIP}" "rm -rf /home/ubuntu/nifty-quick-scalp && tar -xzf /home/ubuntu/nifty-quick-scalp.tar.gz -C /home/ubuntu/ && /opt/nifty-quick-scalp/.venv/bin/python -m compileall -q /home/ubuntu/nifty-quick-scalp/quick_scalp_live && ( ! /opt/nifty-quick-scalp/.venv/bin/python -c 'import pytest' 2>/dev/null || cd /home/ubuntu/nifty-quick-scalp && /opt/nifty-quick-scalp/.venv/bin/python -m pytest -q ) && sudo rsync -a --delete --exclude '.env' --exclude '.venv' --exclude 'runtime' --exclude 'logs' /home/ubuntu/nifty-quick-scalp/ /opt/nifty-quick-scalp/ && sudo -u ubuntu /opt/nifty-quick-scalp/.venv/bin/python -m pip install -e /opt/nifty-quick-scalp && sudo systemctl restart nifty-quick-scalp && sudo systemctl status nifty-quick-scalp --no-pager$SideServices"

if ($LASTEXITCODE -ne 0) { throw "Remote deployment failed; inspect the service before retrying." }
Write-Host "`n==> Upload and restart completed. Review the dashboard and service logs." -ForegroundColor Green
Write-Host "To access the dashboard, run:" -ForegroundColor Yellow
Write-Host "ssh -i `"$KeyPath`" -N -L 8700:127.0.0.1:8700 ubuntu@${LightsailIP}" -ForegroundColor White
Write-Host "Then open: http://127.0.0.1:8700/" -ForegroundColor Yellow
