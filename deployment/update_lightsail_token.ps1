param(
    [Parameter(Mandatory = $true)]
    [string]$LightsailIP,
    [string]$KeyPath = "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem",
    [string]$EnvPath = (Join-Path $PSScriptRoot "..\.env")
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $KeyPath -PathType Leaf)) {
    throw "SSH key not found at $KeyPath. Specify -KeyPath."
}
if (-not (Test-Path -LiteralPath $EnvPath -PathType Leaf)) {
    throw "Local .env not found at $EnvPath. Specify -EnvPath."
}

$tokenLines = @(Get-Content -LiteralPath $EnvPath | Where-Object { $_ -match '^DHAN_ACCESS_TOKEN=' })
if ($tokenLines.Count -ne 1) {
    throw "Expected exactly one DHAN_ACCESS_TOKEN entry in the local .env."
}
$token = $tokenLines[0].Substring('DHAN_ACCESS_TOKEN='.Length).Trim()
if ($token.Length -ge 2 -and (($token.StartsWith('"') -and $token.EndsWith('"')) -or ($token.StartsWith("'") -and $token.EndsWith("'")))) {
    $token = $token.Substring(1, $token.Length - 2)
}
if ([string]::IsNullOrWhiteSpace($token) -or $token -match '[\r\n\x00]') {
    throw "DHAN_ACCESS_TOKEN must be a nonempty, single-line value."
}

$remote = "ubuntu@${LightsailIP}"
$sshOptions = @('-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=accept-new', '-i', $KeyPath)
$helper = Join-Path $PSScriptRoot 'update_remote_token.py'

Write-Host "Uploading token update helper to Lightsail..." -ForegroundColor Cyan
& scp -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i $KeyPath $helper "${remote}:/home/ubuntu/update_remote_token.py"
if ($LASTEXITCODE -ne 0) { throw "Helper upload failed; token was not changed." }

try {
    Write-Host "Updating AWS token and restarting service..." -ForegroundColor Cyan
    $token | & ssh @sshOptions $remote 'sudo -n python3 /home/ubuntu/update_remote_token.py && sudo -n systemctl restart nifty-quick-scalp && sudo -n systemctl status nifty-quick-scalp --no-pager'
    if ($LASTEXITCODE -ne 0) { throw "Remote update or restart failed; inspect the service on AWS." }
    Write-Host "AWS token updated and service restarted." -ForegroundColor Green
}
finally {
    & ssh @sshOptions $remote 'rm -f /home/ubuntu/update_remote_token.py'
}
