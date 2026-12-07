param([long]$Window, [string]$OutputPath, [switch]$Fingerprint)
$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.Drawing,System.Windows.Forms
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class CapriWindow {
    [StructLayout(LayoutKind.Sequential)]
    public struct Rectangle { public int left, top, right, bottom; }
    [DllImport("user32.dll")]
    public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
    [DllImport("user32.dll")]
    public static extern bool GetWindowRect(IntPtr window, out Rectangle rect);
    [DllImport("dwmapi.dll")]
    public static extern int DwmGetWindowAttribute(IntPtr window, int attribute, out Rectangle rect, int size);
}
'@

$null = [CapriWindow]::SetThreadDpiAwarenessContext([IntPtr](-4))
$handle = [IntPtr]$Window
if ($Window -eq 0 -or [CapriWindow]::GetForegroundWindow() -ne $handle) {
    throw 'The active window changed'
}
[uint32]$ownerId = 0
$null = [CapriWindow]::GetWindowThreadProcessId($handle, [ref]$ownerId)
$owner = Get-Process -Id $ownerId
if ($owner.ProcessName -eq 'synaps-avatar') { throw 'Select another window first' }

$bounds = New-Object CapriWindow+Rectangle
if ([CapriWindow]::DwmGetWindowAttribute($handle, 9, [ref]$bounds, 16) -ne 0 -and
    -not [CapriWindow]::GetWindowRect($handle, [ref]$bounds)) {
    throw 'Window is unavailable'
}
$box = [Drawing.Rectangle]::FromLTRB($bounds.left, $bounds.top, $bounds.right, $bounds.bottom)
$area = [Drawing.Rectangle]::Intersect($box, [Windows.Forms.SystemInformation]::VirtualScreen)
if ($area.Width -lt 16 -or $area.Height -lt 16) { throw 'Window is out of view' }
if ([CapriWindow]::GetForegroundWindow() -ne $handle) { throw 'The active window changed' }

$capture = New-Object Drawing.Bitmap($area.Width, $area.Height)
try {
    $draw = [Drawing.Graphics]::FromImage($capture)
    try { $draw.CopyFromScreen($area.Location, [Drawing.Point]::Empty, $area.Size) }
    finally { $draw.Dispose() }

    $scale = [Math]::Min(1.0, 1600.0 / [Math]::Max($area.Width, $area.Height))
    if ($scale -lt 1.0) {
        $scaled = New-Object Drawing.Bitmap($capture, [int]($area.Width * $scale), [int]($area.Height * $scale))
        try { $scaled.Save($OutputPath, [Drawing.Imaging.ImageFormat]::Jpeg) }
        finally { $scaled.Dispose() }
    } else {
        $capture.Save($OutputPath, [Drawing.Imaging.ImageFormat]::Jpeg)
    }

    if ($Fingerprint) {
        $thumbnail = New-Object Drawing.Bitmap($capture, 24, 16)
        try {
            $pixels = [byte[]]::new(24 * 16 * 3)
            $index = 0
            for ($y = 0; $y -lt $thumbnail.Height; $y++) {
                for ($x = 0; $x -lt $thumbnail.Width; $x++) {
                    $pixel = $thumbnail.GetPixel($x, $y)
                    $pixels[$index++] = $pixel.R
                    $pixels[$index++] = $pixel.G
                    $pixels[$index++] = $pixel.B
                }
            }
            [Console]::WriteLine([Convert]::ToBase64String($pixels))
        } finally {
            $thumbnail.Dispose()
        }
    }
} finally {
    $capture.Dispose()
}
