[CmdletBinding()]
param(
    [string]$Upstream = 'https://github.com/HaseebKhalid1507/capri-syn.git',
    [switch]$PatchOnly
)

$ErrorActionPreference = 'Stop'
$revision = '52246a3af3023473c52bd6ce869319519bee8c7e'
$project = Split-Path -Parent $PSScriptRoot
$source = Join-Path $project '.build\capri-syn'
$patch = Join-Path $project 'patches\capri-syn.patch'

function Invoke-Git([string[]]$Arguments) {
    & git @Arguments
    if ($LASTEXITCODE) { throw "Git command failed ($LASTEXITCODE)" }
}

if (!(Test-Path -LiteralPath (Join-Path $source '.git'))) {
    Invoke-Git @('init', '--initial-branch=build', $source)
}

$current = & git -C $source rev-parse --verify --quiet HEAD
if (!$current) {
    Invoke-Git @('-C', $source, 'fetch', '--depth=1', $Upstream, $revision)
    Invoke-Git @('-C', $source, 'checkout', '--detach', $revision)
} elseif ($current -ne $revision) {
    throw "Expected Capri-Syn $revision in $source"
}

$alreadyApplied = & {
    $ErrorActionPreference = 'SilentlyContinue'
    & git -C $source apply --reverse --check $patch 2>$null
    $LASTEXITCODE -eq 0
}
if (!$alreadyApplied) {
    Invoke-Git @('-C', $source, 'apply', '--check', $patch)
    Invoke-Git @('-C', $source, 'apply', $patch)
}

if (!$PatchOnly) {
    Push-Location -LiteralPath $source
    try {
        & cargo build --release --locked
        if ($LASTEXITCODE) { throw "Cargo build failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
    Write-Output (Join-Path $source 'target\release\synaps-avatar.exe')
}
