param(
    [Parameter(Mandatory)] [string] $Artifacts,
    [Parameter(Mandatory)] [string] $Output,
    [string] $Python = 'python'
)

$ErrorActionPreference = 'Stop'
$frozen = Join-Path $PSScriptRoot 'frozen-protocol.json'

function Invoke-IncidentEvaluation([string] $Panel, [string[]] $Methods) {
    $selection = if ($Methods.Count) { @('--methods') + $Methods } else { @() }
    & $Python -m tracemedic.structured_incidents.cli evaluate --frozen $frozen `
        --panel $Panel --artifacts $Artifacts --output $Output @selection
    if ($LASTEXITCODE -ne 0) { throw "Evaluation failed for $Panel with exit code $LASTEXITCODE" }
}

Invoke-IncidentEvaluation 'primary'
foreach ($prefix in 'seed2', 'matched') {
    $methods = @("$prefix-outcome", "$prefix-verify")
    $available = @($methods | Where-Object {
        Test-Path -LiteralPath (Join-Path $Artifacts "$_/checkpoint.json")
    })
    if ($available.Count -eq 1) { throw "Incomplete comparison for $prefix" }
    if ($available.Count -eq 2) { Invoke-IncidentEvaluation 'primary' $methods }
}
Invoke-IncidentEvaluation 'personalization'
Invoke-IncidentEvaluation 'robustness'
