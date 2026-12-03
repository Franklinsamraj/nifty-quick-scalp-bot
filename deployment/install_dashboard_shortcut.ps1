# Puts an "AWS Bot Dashboard" icon on the desktop. Double-clicking it runs dashboard_connect.ps1:
# connect (and open the dashboard) when not connected, or open / disconnect when connected.
# No admin rights needed. -Remove takes the icon away. The logon tunnel keeper
# (install_dashboard_tunnel.ps1) is separate and unchanged.
param([switch]$Remove)

$name = "AWS Bot Dashboard"
$link = Join-Path ([Environment]::GetFolderPath("Desktop")) "$name.lnk"
$dataDir = Join-Path $env:LOCALAPPDATA "nifty-quick-scalp"
$iconPath = Join-Path $dataDir "aws-bot-dashboard.ico"

if ($Remove) {
    if (Test-Path $link) { Remove-Item $link -Confirm:$false }
    Write-Host "Removed $link"
    exit 0
}

if (-not (Test-Path $dataDir)) { New-Item -ItemType Directory -Force $dataDir | Out-Null }

# ---- draw the icon: a white cloud with a rising chart line on a dark blue tile
Add-Type -AssemblyName System.Drawing
$size = 256
$bitmap = New-Object System.Drawing.Bitmap($size, $size, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$g = [System.Drawing.Graphics]::FromImage($bitmap)
$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$g.Clear([System.Drawing.Color]::Transparent)

$tile = New-Object System.Drawing.Drawing2D.GraphicsPath
$r = 48
$tile.AddArc(8, 8, $r, $r, 180, 90)
$tile.AddArc($size - 8 - $r, 8, $r, $r, 270, 90)
$tile.AddArc($size - 8 - $r, $size - 8 - $r, $r, $r, 0, 90)
$tile.AddArc(8, $size - 8 - $r, $r, $r, 90, 90)
$tile.CloseFigure()
$tileBrush = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
    (New-Object System.Drawing.Point(0, 0)), (New-Object System.Drawing.Point(0, $size)),
    [System.Drawing.Color]::FromArgb(255, 30, 58, 110), [System.Drawing.Color]::FromArgb(255, 14, 28, 56))
$g.FillPath($tileBrush, $tile)

$cloud = New-Object System.Drawing.Drawing2D.GraphicsPath
$cloud.AddEllipse(38, 104, 84, 84)
$cloud.AddEllipse(82, 62, 104, 104)
$cloud.AddEllipse(146, 100, 76, 76)
$cloud.AddRectangle((New-Object System.Drawing.Rectangle(80, 136, 104, 52)))
$cloud.FillMode = [System.Drawing.Drawing2D.FillMode]::Winding
$g.FillPath([System.Drawing.Brushes]::White, $cloud)

$pen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(255, 22, 163, 74), 12)
$pen.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
$pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
$pen.LineJoin = [System.Drawing.Drawing2D.LineJoin]::Round
$points = [System.Drawing.Point[]]@(
    (New-Object System.Drawing.Point(72, 164)), (New-Object System.Drawing.Point(108, 136)),
    (New-Object System.Drawing.Point(134, 152)), (New-Object System.Drawing.Point(186, 104)))
$g.DrawLines($pen, $points)
$g.FillEllipse((New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 22, 163, 74))), 174, 92, 24, 24)

$font = New-Object System.Drawing.Font("Segoe UI", 30, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
$format = New-Object System.Drawing.StringFormat
$format.Alignment = [System.Drawing.StringAlignment]::Center
$g.DrawString("BOT", $font, [System.Drawing.Brushes]::White,
    (New-Object System.Drawing.RectangleF(0, 200, $size, 40)), $format)
$g.Dispose()

# ---- write a PNG-compressed .ico (one 256x256 image; Windows scales it for the desktop)
$png = New-Object System.IO.MemoryStream
$bitmap.Save($png, [System.Drawing.Imaging.ImageFormat]::Png)
$bitmap.Dispose()
$bytes = $png.ToArray()
$file = [System.IO.File]::Create($iconPath)
$writer = New-Object System.IO.BinaryWriter($file)
$writer.Write([UInt16]0); $writer.Write([UInt16]1); $writer.Write([UInt16]1)   # header: icon, 1 image
$writer.Write([Byte]0); $writer.Write([Byte]0)                                 # 256 x 256
$writer.Write([Byte]0); $writer.Write([Byte]0)                                 # no palette
$writer.Write([UInt16]1); $writer.Write([UInt16]32)                            # planes, bits per pixel
$writer.Write([UInt32]$bytes.Length); $writer.Write([UInt32]22)                # size, offset
$writer.Write($bytes)
$writer.Close()

# ---- the desktop shortcut
$script = Join-Path $PSScriptRoot "dashboard_connect.ps1"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = (Get-Command powershell.exe).Source
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.WindowStyle = 7                       # minimized: no console window flashing up
$shortcut.IconLocation = "$iconPath,0"
$shortcut.Description = "Connect to the trading bot on AWS and open its dashboard, or disconnect"
$shortcut.Save()

Write-Host "Created: $link"
Write-Host "Double-click it to connect and open the dashboard, or to disconnect."
