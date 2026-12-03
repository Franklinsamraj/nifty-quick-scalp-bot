# Double-click handler for the "AWS Bot Dashboard" desktop icon (install_dashboard_shortcut.ps1).
#
# Not connected -> connects now (restarts the tunnel keeper, so no waiting out its retry back-off),
#                  then opens the dashboard in the browser.
# Connected     -> asks: Open dashboard / Disconnect / Close.
#
# The tunnel itself is dashboard_tunnel.ps1 (keepalives, auto-reconnect). "Connected" means the
# dashboard answered through the tunnel, not just that the local port is open.
param(
    [int]$LocalPort = 8700,
    [string]$Page = "/updated"
)

Add-Type -AssemblyName System.Windows.Forms, System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$keeper = Join-Path $PSScriptRoot "dashboard_tunnel.ps1"
$url = "http://127.0.0.1:$LocalPort$Page"
$logPath = Join-Path $env:LOCALAPPDATA "nifty-quick-scalp\dashboard_tunnel.log"

function Test-Dashboard {
    # Any HTTP answer (the dashboard asks for a password: 401) means tunnel and bot are both up.
    try {
        $request = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:$LocalPort/")
        $request.Timeout = 2000
        $request.Method = "HEAD"
        $response = $request.GetResponse()
        $response.Close()
        return $true
    } catch [System.Net.WebException] {
        if ($_.Exception.Response) { $_.Exception.Response.Close(); return $true }
        return $false
    } catch { return $false }
}

function Stop-Tunnel {
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
        Where-Object { $_.CommandLine -like "*dashboard_tunnel.ps1*" -and $_.ProcessId -ne $PID } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -Confirm:$false -ErrorAction SilentlyContinue }
    # Also a tunnel opened by hand from a PowerShell window.
    Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" |
        Where-Object { $_.CommandLine -like "*-L ${LocalPort}:127.0.0.1:8700*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -Confirm:$false -ErrorAction SilentlyContinue }
}

function Start-Tunnel {
    Stop-Tunnel                       # a fresh keeper connects at once instead of after its back-off
    Start-Sleep -Milliseconds 300
    Start-Process -FilePath (Get-Command powershell.exe).Source -WindowStyle Hidden -ArgumentList `
        "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$keeper`""
}

# ---------------------------------------------------------------- the small window
$form = New-Object System.Windows.Forms.Form
$form.Text = "AWS Bot Dashboard"
$form.Size = New-Object System.Drawing.Size(420, 190)
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.TopMost = $true
$form.Font = New-Object System.Drawing.Font("Segoe UI", 10)
$iconFile = Join-Path $env:LOCALAPPDATA "nifty-quick-scalp\aws-bot-dashboard.ico"
if (Test-Path $iconFile) { $form.Icon = New-Object System.Drawing.Icon($iconFile) }

$status = New-Object System.Windows.Forms.Label
$status.Location = New-Object System.Drawing.Point(20, 20)
$status.Size = New-Object System.Drawing.Size(370, 60)
$form.Controls.Add($status)

function New-Button([string]$text, [int]$x) {
    $button = New-Object System.Windows.Forms.Button
    $button.Text = $text
    $button.Location = New-Object System.Drawing.Point($x, 95)
    $button.Size = New-Object System.Drawing.Size(120, 34)
    $form.Controls.Add($button)
    return $button
}
$openButton = New-Button "Open dashboard" 20
$disconnectButton = New-Button "Disconnect" 148
$closeButton = New-Button "Close" 276
$closeButton.Add_Click({ $form.Close() })
$openButton.Add_Click({ Start-Process $url; $form.Close() })

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 1000
$script:deadline = $null
$script:closeAt = $null

function Show-State([string]$text, [System.Drawing.Color]$colour, [bool]$open, [bool]$disconnect) {
    $status.Text = $text
    $status.ForeColor = $colour
    $openButton.Enabled = $open
    $disconnectButton.Enabled = $disconnect
}

function Start-Connect {
    Show-State "Connecting to the bot on AWS..." ([System.Drawing.Color]::DarkSlateGray) $false $false
    $form.Refresh()
    Start-Tunnel
    $script:deadline = (Get-Date).AddSeconds(25)
    $timer.Start()
}

$disconnectButton.Add_Click({
    if ($disconnectButton.Text -eq "Retry") { Start-Connect; return }
    $timer.Stop()
    Stop-Tunnel
    Show-State ("Disconnected. The dashboard is closed on this PC.`n" +
                "Double-click the icon again to reconnect.") ([System.Drawing.Color]::DimGray) $false $false
    $script:closeAt = (Get-Date).AddSeconds(3)
    $timer.Start()
})

$timer.Add_Tick({
    if ($script:closeAt) {
        if ((Get-Date) -ge $script:closeAt) { $timer.Stop(); $form.Close() }
        return
    }
    if (Test-Dashboard) {
        $timer.Stop()
        Show-State "Connected. Opening the dashboard..." ([System.Drawing.Color]::ForestGreen) $true $true
        Start-Process $url
        $script:closeAt = (Get-Date).AddSeconds(2)
        $timer.Start()
    } elseif ((Get-Date) -ge $script:deadline) {
        $timer.Stop()
        Show-State ("Could not reach the bot. Check the internet connection, then Retry.`n" +
                    "Details: $logPath") ([System.Drawing.Color]::Firebrick) $false $true
        $disconnectButton.Text = "Retry"
    }
})

$form.Add_Shown({
    if (Test-Dashboard) {
        Show-State ("Connected to the bot on AWS.`n" +
                    "Dashboard: $url") ([System.Drawing.Color]::ForestGreen) $true $true
    } else {
        Start-Connect
    }
})
$form.Add_FormClosed({ $timer.Stop() })
[void]$form.ShowDialog()
