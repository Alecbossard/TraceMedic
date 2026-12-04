param(
    [Parameter(Mandatory)] [string] $Artifacts,
    [Parameter(Mandatory)] [string] $Output,
    [string] $Frozen = (Join-Path $PSScriptRoot 'frozen.json'),
    [string] $Python = 'python'
)
$ErrorActionPreference = 'Stop'
foreach ($panel in 'personalization', 'verification') {
    & $Python -m tracemedic.decision_incidents.evaluation evaluate --frozen $Frozen --panel $panel --artifacts $Artifacts --output $Output
    if ($LASTEXITCODE -ne 0) { throw "Evaluation failed for $panel with exit code $LASTEXITCODE" }
}
