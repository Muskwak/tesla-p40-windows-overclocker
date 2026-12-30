[CmdletBinding()]
param(
    [ValidateSet('Status','Apply','Reset')][string]$Action = 'Status',
    [string]$BusId = '',
    [int]$PowerW = 150,
    [int]$CoreOffset = 150,
    [int]$TargetCoreMhz = 1911,
    [switch]$Bench
)
$ErrorActionPreference = 'Stop'

$SetOffsetScript = Join-Path $PSScriptRoot 'set_offset.py'
$BenchScript = Join-Path $PSScriptRoot 'p40_bench.py'

function Resolve-P40BusId {
    if (-not [string]::IsNullOrWhiteSpace($BusId)) { return $BusId.Trim() }
    $rows = & nvidia-smi --query-gpu=pci.bus_id,name --format=csv,noheader
    if ($LASTEXITCODE -ne 0) { throw "nvidia-smi query failed ($LASTEXITCODE)." }
    $hits = @()
    foreach ($line in $rows) {
        $parts = $line -split ',', 2
        if ($parts.Count -eq 2 -and $parts[1] -match 'Tesla P40') {
            $hits += $parts[0].Trim()
        }
    }
    if ($hits.Count -ne 1) {
        throw "Expected exactly 1 Tesla P40, found $($hits.Count). Pass -BusId explicitly."
    }
    return $hits[0]
}

function Assert-Admin {
    $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run in an administrator PowerShell window.'
    }
}

function Get-P40SmiValues([string]$TargetBus) {
    $csv = & nvidia-smi -i $TargetBus --query-gpu=power.limit,power.default_limit,clocks.applications.memory,clocks.applications.graphics,clocks.max.memory,clocks.max.graphics --format=csv,noheader,nounits
    if ($LASTEXITCODE -ne 0) { throw "nvidia-smi query failed ($LASTEXITCODE) for $TargetBus." }
    $parts = ($csv -split ',') | ForEach-Object { $_.Trim() }
    return [pscustomobject]@{
        PowerLimitW   = [int][math]::Round([double]$parts[0])
        DefaultPowerW = [int][math]::Round([double]$parts[1])
        AppMemMhz     = [int]$parts[2]
        AppCoreMhz    = [int]$parts[3]
        MaxMemMhz     = [int]$parts[4]
        MaxCoreMhz    = [int]$parts[5]
    }
}

function Show-Status([string]$TargetBus) {
    $s = Get-P40SmiValues -TargetBus $TargetBus
    Write-Host "Tesla P40 ($TargetBus):"
    Write-Host "  Power limit        : $($s.PowerLimitW) W (default $($s.DefaultPowerW) W)"
    Write-Host "  Applications clock : $($s.AppMemMhz) MHz MEM / $($s.AppCoreMhz) MHz SM"
    Write-Host "  Max clock          : $($s.MaxMemMhz) MHz MEM / $($s.MaxCoreMhz) MHz SM"
    & python $SetOffsetScript --bus $TargetBus
    if ($LASTEXITCODE -ne 0) { throw "set_offset.py failed ($LASTEXITCODE)." }
}

$targetBus = Resolve-P40BusId

if ($Action -eq 'Status') {
    Show-Status -TargetBus $targetBus
    return
}

Assert-Admin

if ($Action -eq 'Apply') {
    $s = Get-P40SmiValues -TargetBus $targetBus
    $effectiveCore = [math]::Min($TargetCoreMhz, $s.MaxCoreMhz)

    & nvidia-smi -i $targetBus -pl $PowerW
    if ($LASTEXITCODE -ne 0) { throw "nvidia-smi -pl $PowerW failed ($LASTEXITCODE)." }

    & nvidia-smi -i $targetBus -ac "$($s.MaxMemMhz),$effectiveCore"
    if ($LASTEXITCODE -ne 0) { throw "nvidia-smi -ac $($s.MaxMemMhz),$effectiveCore failed ($LASTEXITCODE)." }

    & python $SetOffsetScript $CoreOffset --bus $targetBus
    if ($LASTEXITCODE -ne 0) { throw "set_offset.py $CoreOffset failed ($LASTEXITCODE)." }

    Show-Status -TargetBus $targetBus
    if ($Bench) {
        & python $BenchScript --mem-mb 4096 --mem-iters 25
        if ($LASTEXITCODE -ne 0) { throw "p40_bench.py failed ($LASTEXITCODE)." }
    }
    return
}

if ($Action -eq 'Reset') {
    $s = Get-P40SmiValues -TargetBus $targetBus
    & python $SetOffsetScript 0 --bus $targetBus
    if ($LASTEXITCODE -ne 0) { throw "set_offset.py 0 failed ($LASTEXITCODE)." }

    & nvidia-smi -i $targetBus -rac
    if ($LASTEXITCODE -ne 0) { throw "nvidia-smi -rac failed ($LASTEXITCODE)." }

    & nvidia-smi -i $targetBus -pl $s.DefaultPowerW
    if ($LASTEXITCODE -ne 0) { throw "nvidia-smi -pl $($s.DefaultPowerW) failed ($LASTEXITCODE)." }

    Show-Status -TargetBus $targetBus
}
