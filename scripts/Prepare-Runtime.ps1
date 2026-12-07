[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$PackDirectory,
    [Parameter(Mandatory)] [string]$VoiceDirectory,
    [Parameter(Mandatory)] [string]$SynapsExe,
    [string]$AvatarExe,
    [string]$ModelsDirectory,
    [string]$RuntimeDirectory = (Join-Path $env:LOCALAPPDATA 'CapriOrca')
)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path
$runtime = [IO.Path]::GetFullPath($RuntimeDirectory)
if ($runtime -eq $project -or $runtime.StartsWith($project + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Place the runtime outside the Git checkout'
}
if (Test-Path -LiteralPath $runtime) { throw "Use a new runtime directory. $runtime already exists" }
if (!$AvatarExe) { $AvatarExe = Join-Path $project '.build\capri-syn\target\release\synaps-avatar.exe' }
$source = Join-Path $project '.build\capri-syn\tools'
$runtimeSources = Join-Path $project 'runtime'
foreach ($file in @($AvatarExe, $SynapsExe, (Join-Path $PackDirectory 'sprites.json'),
        (Join-Path $PackDirectory 'persona.md'), (Join-Path $VoiceDirectory 'python\python.exe'),
        (Join-Path $source 'capri-voice'), (Join-Path $source 'capri_voice_win.py'))) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing input $file" }
}
if ($ModelsDirectory -and !(Test-Path -LiteralPath $ModelsDirectory -PathType Container)) {
    throw "Missing model directory $ModelsDirectory"
}

New-Item -ItemType Directory -Path $runtime | Out-Null
foreach ($relative in @('app\voice', 'synaps', 'models', 'pet-runtime', 'config-synaps', 'run', 'state')) {
    New-Item -ItemType Directory -Force -Path (Join-Path $runtime $relative) | Out-Null
}
Copy-Item -LiteralPath $AvatarExe -Destination (Join-Path $runtime 'app\synaps-avatar.exe')
Copy-Item -LiteralPath $SynapsExe -Destination (Join-Path $runtime 'synaps\synaps.exe')
Copy-Item -LiteralPath $PackDirectory -Destination (Join-Path $runtime 'pack') -Recurse

$voice = Join-Path $runtime 'app\voice'
foreach ($part in @('python', 'site-packages', 'wake', 'licenses', 'LICENSE', 'versions.txt')) {
    $from = Join-Path $VoiceDirectory $part
    if (Test-Path -LiteralPath $from) { Copy-Item -LiteralPath $from -Destination $voice -Recurse }
}
foreach ($file in @('capri-voice', 'capri_voice_win.py')) {
    Copy-Item -LiteralPath (Join-Path $source $file) -Destination $voice
}
Copy-Item -LiteralPath (Join-Path $runtimeSources 'voice\capri_wake_ru.py') -Destination $voice
if ($ModelsDirectory) {
    Get-ChildItem -LiteralPath $ModelsDirectory -File | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $runtime 'models')
    }
}

Get-ChildItem -LiteralPath $runtimeSources -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $runtime
}
& (Join-Path $PSScriptRoot 'Enable-Extensions.ps1') -Name Commentary -RuntimeDirectory $runtime
Write-Output (Join-Path $runtime 'Launch.ps1')
