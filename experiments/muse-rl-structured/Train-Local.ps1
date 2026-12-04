param(
    [Parameter(Mandatory)] [string] $PriorSft,
    [string] $Run = '.runtime/muse-rl-structured/final',
    [string] $Python = 'python'
)

$ErrorActionPreference = 'Stop'
$experiment = Join-Path $PSScriptRoot '.'
$sftConfig = Join-Path $experiment 'sft.json'
$rlConfig = Join-Path $experiment 'rl.json'
$data = Join-Path $Run 'data'
$sft = Join-Path $Run 'sft'

function Invoke-IncidentCli {
    & $Python -m tracemedic.structured_incidents.cli @args
    if ($LASTEXITCODE -ne 0) { throw "TraceMedic command failed with exit code $LASTEXITCODE" }
}

function Invoke-RlTraining([string] $Stage, [string] $Name, [string[]] $ExtraOptions) {
    Invoke-IncidentCli train --stage $Stage --config $rlConfig --data $data `
        --from-adapter $sft --output (Join-Path $Run $Name) @ExtraOptions
}

Invoke-IncidentCli generate --output $data
Invoke-IncidentCli train --stage sft --config $sftConfig --data $data `
    --from-adapter $PriorSft --output $sft
Invoke-RlTraining 'outcome' 'rl-outcome'
Invoke-RlTraining 'verify' 'rl-verify'

$updates = @{}
foreach ($stage in 'outcome', 'verify') {
    $manifestPath = Join-Path $Run "rl-$stage/checkpoint.json"
    $manifest = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json
    $updates[$stage] = [int] $manifest.training.optimizer_updates
}
$smaller = if ($updates.outcome -lt $updates.verify) { 'outcome' } else { 'verify' }
$larger = if ($smaller -eq 'outcome') { 'verify' } else { 'outcome' }
$target = $updates[$smaller]
$largest = $updates[$larger]
if ($target -gt 0 -and $largest - $target -ge 5 -and $largest -ge 1.5 * $target) {
    $source = Join-Path $Run "rl-$smaller"
    $destination = Join-Path $Run "matched-$smaller"
    if (Test-Path -LiteralPath $destination) { throw "Matched artifact already exists at $destination" }
    Copy-Item -LiteralPath $source -Destination $destination -Recurse
    Invoke-RlTraining $larger "matched-$larger" @('--max-updates', [string]$target)
    $matched = Get-Content -Raw -LiteralPath (Join-Path $Run "matched-$larger/checkpoint.json") |
        ConvertFrom-Json
    if ($matched.training.optimizer_updates -ne $target) { throw 'RL update counts did not match' }
}

Invoke-RlTraining 'outcome' 'seed2-outcome' @('--seed', '9139')
Invoke-RlTraining 'verify' 'seed2-verify' @('--seed', '9139')
