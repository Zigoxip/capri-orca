[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string]$RuntimeDirectory,
    [Parameter(Mandatory)] [ValidateSet('Commentary', 'Axel', 'Marstek', 'Messages')] [string[]]$Name
)

$ErrorActionPreference = 'Stop'
$runtime = (Resolve-Path -LiteralPath $RuntimeDirectory).Path
$python = Join-Path $runtime 'app\voice\python\python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw "Missing bundled Python in $runtime" }
$examples = Join-Path (Split-Path -Parent $PSScriptRoot) 'examples\synaps-extensions.json'
$extensions = Get-Content -LiteralPath $examples -Raw -Encoding UTF8 | ConvertFrom-Json

foreach ($key in $Name) {
    $definition = $extensions.$key
    $script = Join-Path $runtime $definition.script
    if (!(Test-Path -LiteralPath $script -PathType Leaf)) { throw "Missing extension script $script" }
    $directory = Join-Path $runtime "synaps-data\plugins\$($definition.name)\.synaps-plugin"
    $file = Join-Path $directory 'plugin.json'
    if (Test-Path -LiteralPath $file) { continue }
    New-Item -ItemType Directory -Force -Path $directory | Out-Null
    $extension = [ordered]@{
        protocol_version = 1
        runtime = 'process'
        command = $python.Replace('\','/')
        args = @('-X', 'utf8', '-u', $script.Replace('\','/'))
        permissions = $definition.permissions
    }
    if ($definition.hooks) {
        $extension.hooks = @($definition.hooks | ForEach-Object { @{hook = $_} })
    }
    $manifest = [ordered]@{
        name = $definition.name
        version = '0.1.0'
        description = $definition.description
        extension = $extension
    }
    $json = $manifest | ConvertTo-Json -Depth 8
    [IO.File]::WriteAllText($file, $json, [Text.UTF8Encoding]::new($false))
    Write-Output $file
}
