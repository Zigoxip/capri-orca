param([switch]$Stop, [switch]$Restart, [switch]$Indicator, [switch]$English, [switch]$SpeakAlerts)

$ErrorActionPreference = 'Stop'
$avatar = Join-Path $PSScriptRoot 'app\synaps-avatar.exe'
$python = Join-Path $PSScriptRoot 'app\voice\python\python.exe'
$bridge = Join-Path $PSScriptRoot 'bridge.py'
foreach ($file in @($avatar, $python, $bridge)) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing runtime file $file" }
}

if ($Stop -or $Restart) {
    $running = @(Get-Process -Name 'synaps-avatar' -ErrorAction SilentlyContinue | Where-Object Path -EQ $avatar)
    if ($running) {
        & $python -B $bridge --quit
        if ($LASTEXITCODE) { throw 'Capri rejected the quit command' }
        $running | Wait-Process -Timeout 15
    }
    if ($Stop) { return }
}

$arguments = '-B "' + $bridge + '"'
if (!$Indicator) { $arguments += ' --pet --synaps' }
if ($English) { $arguments += ' --english' }
if ($SpeakAlerts) { $arguments += ' --speak-alerts' }

Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
