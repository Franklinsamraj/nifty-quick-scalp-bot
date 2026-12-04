# Starts the dashboard tunnel keeper (dashboard_tunnel.ps1) hidden at every logon, and now.
# No admin rights needed: it adds a shortcut to your Startup folder. -Remove takes it out again
# and stops the running keeper.
param([switch]$Remove)

$script = Join-Path $PSScriptRoot "dashboard_tunnel.ps1"
$link = Join-Path ([Environment]::GetFolderPath("Startup")) "Nifty Quick Scalp dashboard tunnel.lnk"
$argLine = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""

function Stop-Keeper {
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
        Where-Object { $_.CommandLine -like "*dashboard_tunnel.ps1*" -and $_.ProcessId -ne $PID } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -Confirm:$false }
    Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" |
        Where-Object { $_.CommandLine -like "*-L 8700:127.0.0.1:8700*" -and $_.CommandLine -like "*ServerAliveInterval*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -Confirm:$false }
}

if ($Remove) {
    if (Test-Path $link) { Remove-Item $link -Confirm:$false }
    Stop-Keeper
    Write-Host "Removed the startup shortcut and stopped the tunnel keeper."
    exit 0
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = (Get-Command powershell.exe).Source
$shortcut.Arguments = $argLine
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.WindowStyle = 7                      # minimized; the script itself runs hidden
$shortcut.Description = "Keeps the Nifty Quick Scalp dashboard tunnel (localhost:8700) open"
$shortcut.Save()

Stop-Keeper                                     # restart with the current script
Start-Process -FilePath (Get-Command powershell.exe).Source -ArgumentList $argLine -WindowStyle Hidden
Write-Host "Installed: $link"
Write-Host "The tunnel keeper is running. Dashboard: http://127.0.0.1:8700/"
Write-Host ("Log: " + (Join-Path $env:LOCALAPPDATA "nifty-quick-scalp\dashboard_tunnel.log"))
