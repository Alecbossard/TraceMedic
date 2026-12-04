param(
    [Parameter(Mandatory)] [string] $Released,
    [string] $Run = '.runtime/muse-rl-decisions/final',
    [string] $Python = 'python'
)
$ErrorActionPreference = 'Stop'
$config = Join-Path $PSScriptRoot 'preference.json'
$parent = Join-Path $Run 'sft'
function Invoke-TraceMedic {
    & $Python -m @args
    if ($LASTEXITCODE -ne 0) { throw "TraceMedic worker failed with exit code $LASTEXITCODE" }
}
if (Test-Path -LiteralPath $Run) { throw "Choose a new training destination: $Run" }
foreach ($method in 'sft', 'constrained', 'bonus-seed1', 'bonus-seed2') {
    $from = Join-Path $Released $method
    $target = Join-Path $Run $method
    New-Item -ItemType Directory -Force $target | Out-Null
    foreach ($file in 'adapter_model.safetensors', 'adapter_config.json', 'checkpoint.json') {
        Copy-Item -LiteralPath (Join-Path $from $file) -Destination (Join-Path $target $file)
    }
}
foreach ($replicate in 1, 2) {
    $seed = if ($replicate -eq 1) { 3407 } else { 9139 }
    Invoke-TraceMedic tracemedic.decision_incidents.preference_training --parent $parent --output (Join-Path $Run "preference-seed$replicate") --config $config --seed $seed
}
Invoke-TraceMedic tracemedic.decision_incidents.evidence train --parent $parent --output (Join-Path $Run 'evidence-gate')
