# Keeps the dashboard SSH tunnel (localhost:8700 -> the server's dashboard) open.
#
# Keepalives every 15 seconds stop idle links from resetting it, and when it does drop (Wi-Fi
# change, sleep, a server restart) it reconnects within a few seconds. Started hidden at logon by
# the Startup-folder shortcut that install_dashboard_tunnel.ps1 creates; safe to run by hand too.
# If another tunnel already holds the port (one opened by hand), it waits and takes over when that closes.
param(
    [string]$LightsailIP = "13.127.32.7",
    [string]$KeyPath = "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem",
    [int]$LocalPort = 8700,
    [string]$LogPath = (Join-Path $env:LOCALAPPDATA "nifty-quick-scalp\dashboard_tunnel.log")
)

$logDir = Split-Path $LogPath
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force $logDir | Out-Null }

function Write-Log([string]$Message) {
    try {
        if ((Test-Path $LogPath) -and (Get-Item $LogPath).Length -gt 1MB) { Move-Item -Force $LogPath "$LogPath.old" }
        Add-Content -Path $LogPath -Value ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message) -Encoding utf8
    } catch {}
}

# one keeper at a time
$mutex = New-Object System.Threading.Mutex($false, "Local\NiftyQuickScalpDashboardTunnel")
if (-not $mutex.WaitOne(0)) { Write-Log "another tunnel keeper is already running; exiting"; exit 0 }

Write-Log "tunnel keeper started: localhost:$LocalPort -> ${LightsailIP}:8700"
$wait = 5
while ($true) {
    $busy = $null
    try { $busy = Get-NetTCPConnection -LocalPort $LocalPort -State Listen -ErrorAction Stop } catch {}
    if ($busy) {
        Start-Sleep -Seconds 30           # a tunnel opened by hand holds the port; take over when it closes
        continue
    }
    $started = Get-Date
    & ssh -i $KeyPath -N -L "${LocalPort}:127.0.0.1:8700" `
        -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o TCPKeepAlive=yes `
        -o ExitOnForwardFailure=yes -o ConnectTimeout=15 -o BatchMode=yes `
        -o StrictHostKeyChecking=accept-new "ubuntu@$LightsailIP" 2>$null
    $code = $LASTEXITCODE
    $lasted = [int]((Get-Date) - $started).TotalSeconds
    # quick reconnects after a long-lived tunnel; back off to 60 s while the server is unreachable
    if ($lasted -gt 60) { $wait = 5 } else { $wait = [Math]::Min(60, $wait * 2) }
    Write-Log "tunnel closed after ${lasted}s (ssh exit $code); reconnecting in ${wait}s"
    Start-Sleep -Seconds $wait
}
