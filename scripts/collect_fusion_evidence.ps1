[CmdletBinding()]
param(
    [string] $Repo = (Split-Path -Parent $PSScriptRoot),
    [Parameter(Mandatory = $true)]
    [string] $ReviewRunFile,
    [Parameter(Mandatory = $true)]
    [string] $DetCensus,
    [Parameter(Mandatory = $true)]
    [string] $ReviewCensus,
    [Parameter(Mandatory = $true)]
    [string] $Truth,
    [string] $Output
)
$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path -LiteralPath $Repo).Path
$ReviewRunFile = (Resolve-Path -LiteralPath $ReviewRunFile).Path
$DetCensus = (Resolve-Path -LiteralPath $DetCensus).Path
$ReviewCensus = (Resolve-Path -LiteralPath $ReviewCensus).Path
$Truth = (Resolve-Path -LiteralPath $Truth).Path
if (-not $Output) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $Output = Join-Path $Repo "outputs/fusion-evidence-$stamp"
}
if (Test-Path -LiteralPath $Output) { throw 'Choose a new output directory.' }
$python = Join-Path $Repo '.venv/Scripts/python.exe'
$original = $env:PYTHONPATH
try {
    $env:PYTHONPATH = (Join-Path $Repo 'scripts') + [IO.Path]::PathSeparator + (Join-Path $Repo 'src')
    & $python -B -X utf8 (Join-Path $PSScriptRoot 'collect_fusion_evidence.py') --review-run $ReviewRunFile --det-census $DetCensus --review-census $ReviewCensus --truth $Truth --output (Join-Path $Output 'computed')
    if ($LASTEXITCODE -ne 0) { throw "Collector exited with code $LASTEXITCODE." }
    Write-Output "Local working directory: $Output"
} finally {
    $env:PYTHONPATH = $original
}
