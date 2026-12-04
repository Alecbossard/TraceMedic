param(
    [Parameter(Mandatory)] [string] $PriorSft,
    [Parameter(Mandatory)] [string] $PriorRl,
    [string] $Run = '.runtime/muse-rl-constraints/final',
    [string] $Python = 'python'
)

$ErrorActionPreference = 'Stop'
$config = Join-Path $PSScriptRoot 'rl.json'
$data = Join-Path $Run 'data'
$sft = Join-Path $Run 'sft'

function Invoke-IncidentCli {
    & $Python -m tracemedic.constrained_incidents.cli @args
    if ($LASTEXITCODE -ne 0) { throw "TraceMedic command failed with exit code $LASTEXITCODE" }
}

if (Test-Path -LiteralPath $Run) { throw "Choose a new training destination: $Run" }
Invoke-IncidentCli generate --output $data
foreach ($label in 'prior', 'prior-sft') {
    $source = if ($label -eq 'prior') { $PriorRl } else { $PriorSft }
    $target = Join-Path $Run $label
    New-Item -ItemType Directory -Path $target | Out-Null
    foreach ($file in 'adapter_model.safetensors', 'adapter_config.json', 'checkpoint.json') {
        Copy-Item -LiteralPath (Join-Path $source $file) -Destination (Join-Path $target $file)
    }
}
Invoke-IncidentCli train --stage sft --config (Join-Path $PSScriptRoot 'sft.json') --data $data --from-adapter (Join-Path $Run 'prior-sft') --output $sft
Invoke-IncidentCli train --stage constrained --config $config --data $data --from-adapter $sft --output (Join-Path $Run 'constrained')
foreach ($replicate in 1, 2) {
    $seed = if ($replicate -eq 1) { 3407 } else { 9139 }
    foreach ($stage in 'bonus', 'conditional') {
        $target = Join-Path $Run "$stage-seed$replicate"
        Invoke-IncidentCli train --stage $stage --seed $seed --config $config --data $data --from-adapter $sft --output $target
    }
}
