[CmdletBinding()]
param(
    [ValidateSet('Check','Apply','Verify','Revert')][string]$Action = 'Check',
    [ValidateSet('readback','unlock-1911')][string]$Profile = 'readback',
    [Nullable[int]]$VcapMv = $null,
    [Nullable[int]]$MemMhz = $null,
    [Nullable[int]]$PowerW = $null,
    [switch]$LooseMemTiming,
    [string]$RomPath = '',
    [string]$InstanceId = '',
    [switch]$AllowUntestedDriver,
    [switch]$NoRestart,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'

$ExpectedDriverVersion = '32.0.15.8266'
$VerifyScript = Join-Path $PSScriptRoot 'verify_override.py'

function Format-HexBytes([byte[]]$Bytes) {
    if ($null -eq $Bytes -or $Bytes.Length -eq 0) { return '<empty>' }
    return ($Bytes | ForEach-Object { '{0:x2}' -f $_ }) -join ' '
}

function ConvertFrom-HexString([string]$Hex) {
    $clean = $Hex -replace '\s+', ''
    if (($clean.Length % 2) -ne 0) { throw "Invalid hex length: '$Hex'" }
    $bytes = New-Object byte[] ($clean.Length / 2)
    for ($i = 0; $i -lt $bytes.Length; $i++) {
        $bytes[$i] = [Convert]::ToByte($clean.Substring($i * 2, 2), 16)
    }
    return ,$bytes
}

function Assert-Admin {
    $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run in an administrator PowerShell window.'
    }
}

function Get-TargetP40 {
    $pciRoot = 'HKLM:\SYSTEM\CurrentControlSet\Enum\PCI'
    $p40 = @()
    foreach ($dev in (Get-ChildItem -LiteralPath $pciRoot | Where-Object { $_.PSChildName -match '^VEN_10DE&DEV_1B38&' })) {
        foreach ($inst in (Get-ChildItem -LiteralPath $dev.PSPath)) {
            $classKey = $inst.GetValue('Driver')
            if ([string]::IsNullOrEmpty($classKey)) { continue }
            $classPath = "HKLM:\SYSTEM\CurrentControlSet\Control\Class\$classKey"
            if (-not (Test-Path -LiteralPath $classPath)) { continue }
            $id = "PCI\$($dev.PSChildName)\$($inst.PSChildName)"
            if (-not [string]::IsNullOrWhiteSpace($InstanceId) -and $id -ine $InstanceId) { continue }
            $k = Get-Item -LiteralPath $classPath
            $p40 += [pscustomobject]@{
                InstanceId    = $id
                ClassKey      = $classKey
                ClassPath     = $classPath
                DriverVersion = $k.GetValue('DriverVersion')
                DriverDesc    = $k.GetValue('DriverDesc')
            }
        }
    }
    if ($p40.Count -ne 1) {
        throw "Expected exactly 1 Tesla P40 (VEN_10DE&DEV_1B38), found $($p40.Count). Pass -InstanceId on multi-P40 systems."
    }
    $target = $p40[0]
    if ($target.DriverVersion -ne $ExpectedDriverVersion -and -not $AllowUntestedDriver) {
        throw "Untested driver version '$($target.DriverVersion)' (verified on '$ExpectedDriverVersion' / 582.66). Pass -AllowUntestedDriver to override."
    }
    return $target
}

function Get-RomOverrideProperties([string]$ClassPath) {
    $key = Get-Item -LiteralPath $ClassPath
    $names = @($key.GetValueNames() | Where-Object { $_ -match '^romOverride[0-9A-Fa-f]{2}$' } | Sort-Object)
    $list = @()
    foreach ($n in $names) {
        $val = $key.GetValue($n)
        $list += [pscustomobject]@{
            Name  = $n
            Kind  = $key.GetValueKind($n)
            Bytes = $val
        }
    }
    return $list
}

function Remove-AllRomOverrides([string]$ClassPath) {
    $existing = @(Get-RomOverrideProperties -ClassPath $ClassPath)
    foreach ($o in $existing) {
        Remove-ItemProperty -LiteralPath $ClassPath -Name $o.Name
    }
    $remaining = @(Get-RomOverrideProperties -ClassPath $ClassPath)
    if ($remaining.Count -gt 0) {
        $names = ($remaining | ForEach-Object { $_.Name }) -join ', '
        throw "Failed to remove all romOverride values: still present: $names"
    }
    return $existing.Count
}

function Show-RomOverrides([string]$ClassPath) {
    $overrides = @(Get-RomOverrideProperties -ClassPath $ClassPath)
    if ($overrides.Count -eq 0) {
        Write-Host 'romOverride*   : <none>'
    } else {
        foreach ($o in $overrides) {
            $hex = if ($o.Bytes -is [byte[]]) { Format-HexBytes $o.Bytes } else { "$($o.Bytes)" }
            Write-Host "romOverride*   : $($o.Name) ($($o.Kind)) = $hex"
        }
    }
}

function Invoke-Verify([string[]]$PyArgs) {
    & python $VerifyScript @PyArgs
    if ($LASTEXITCODE -ne 0) {
        throw "verify_override.py $($PyArgs -join ' ') failed with exit code $LASTEXITCODE."
    }
}

function Get-CommonArgs([bool]$IncludeDefaultProfile) {
    $a = @()
    if ($IncludeDefaultProfile -or $PSBoundParameters.ContainsKey('Profile')) {
        $a += @('--profile', $Profile)
    }
    if (-not [string]::IsNullOrWhiteSpace($RomPath)) {
        $a += @('--rom', $RomPath)
    }
    if ($null -ne $VcapMv) {
        $a += @('--vcap-mv', "$VcapMv")
    }
    if ($null -ne $MemMhz) {
        $a += @('--mem-mhz', "$MemMhz")
    }
    if ($null -ne $PowerW) {
        $a += @('--power-w', "$PowerW")
    }
    if ($LooseMemTiming) {
        $a += @('--loose-mem-timing')
    }
    return $a
}

function Restart-P40Device([string]$TargetId) {
    Write-Host "Restarting ONLY P40 device: $TargetId"
    $pnputil = Join-Path $env:SystemRoot 'System32\pnputil.exe'
    $out = & $pnputil /restart-device $TargetId 2>&1
    $rc = $LASTEXITCODE
    foreach ($line in $out) { Write-Host "  $line" }
    if ($rc -eq 0) {
        Start-Sleep -Seconds 2
        return 'restarted'
    }
    if ($rc -eq 3010) {
        Write-Warning 'Windows requested a reboot (exit code 3010) to complete the P40 device restart.'
        return 'reboot_required'
    }
    throw "pnputil /restart-device failed with exit code $rc."
}

$p40 = Get-TargetP40

if ($Action -eq 'Check') {
    Write-Host "P40 InstanceId : $($p40.InstanceId)"
    Write-Host "P40 ClassKey   : $($p40.ClassKey)"
    Write-Host "DriverVersion  : $($p40.DriverVersion)"
    Write-Host "DriverDesc     : $($p40.DriverDesc) (matched strictly by PCI ID 10DE:1B38)"
    Show-RomOverrides -ClassPath $p40.ClassPath
    $vargs = @('--verify') + (Get-CommonArgs -IncludeDefaultProfile $false)
    Invoke-Verify -PyArgs $vargs
    return
}

if ($Action -eq 'Verify') {
    Show-RomOverrides -ClassPath $p40.ClassPath
    $vargs = @('--verify') + (Get-CommonArgs -IncludeDefaultProfile $false)
    Invoke-Verify -PyArgs $vargs
    return
}

Assert-Admin

if ($Action -eq 'Apply') {
    $emitArgs = @('--emit-json') + (Get-CommonArgs -IncludeDefaultProfile $true)
    $jsonText = & python $VerifyScript @emitArgs
    if ($LASTEXITCODE -ne 0) {
        throw "verify_override.py $($emitArgs -join ' ') failed with exit code $LASTEXITCODE."
    }
    $plan = ($jsonText -join "`n") | ConvertFrom-Json

    $existing = @(Get-RomOverrideProperties -ClassPath $p40.ClassPath)
    if ($existing.Count -gt 0 -and -not $Force) {
        $names = ($existing | ForEach-Object { $_.Name }) -join ', '
        throw "Refusing to overwrite existing override value(s) on $($p40.ClassKey): $names. Use Revert first or pass -Force."
    }
    if ($existing.Count -gt 0) {
        $removed = Remove-AllRomOverrides -ClassPath $p40.ClassPath
        Write-Host "Cleared $removed existing romOverride* value(s) (-Force)."
    }

    foreach ($entry in $plan.entries) {
        $bytes = ConvertFrom-HexString -Hex $entry.hex
        New-ItemProperty -LiteralPath $p40.ClassPath -Name $entry.name -PropertyType Binary -Value $bytes -Force | Out-Null
        $readBack = (Get-Item -LiteralPath $p40.ClassPath).GetValue($entry.name)
        $expectedHex = Format-HexBytes $bytes
        $actualHex = Format-HexBytes $readBack
        if ($actualHex -ne $expectedHex) {
            throw "Registry readback mismatch for $($entry.name): wrote '$expectedHex', read '$actualHex'."
        }
        Write-Host "Wrote $($entry.name) ($($bytes.Length) B) @$($entry.offset): $($entry.desc)"
    }

    if ($NoRestart) {
        Write-Host 'Skipped device restart (-NoRestart). Reboot or run Verify after restarting the P40.'
        return
    }
    $status = Restart-P40Device -TargetId $p40.InstanceId
    if ($status -eq 'reboot_required') {
        Write-Host 'Reboot Windows, then run: .\override.ps1 Verify'
        return
    }
    $vargs = @('--verify') + (Get-CommonArgs -IncludeDefaultProfile $true)
    Invoke-Verify -PyArgs $vargs
    return
}

if ($Action -eq 'Revert') {
    $removed = Remove-AllRomOverrides -ClassPath $p40.ClassPath
    if ($removed -gt 0) {
        Write-Host "Removed $removed romOverride* value(s) from $($p40.ClassKey)."
    } else {
        Write-Host "No romOverride* values present on $($p40.ClassKey)."
    }

    if ($NoRestart) {
        Write-Host 'Skipped device restart (-NoRestart). Reboot or run Verify after restarting the P40.'
        return
    }
    $status = Restart-P40Device -TargetId $p40.InstanceId
    if ($status -eq 'reboot_required') {
        Write-Host 'Reboot Windows, then run: .\override.ps1 Verify'
        return
    }
    $vargs = @('--verify')
    if (-not [string]::IsNullOrWhiteSpace($RomPath)) {
        $vargs += @('--rom', $RomPath)
    }
    Invoke-Verify -PyArgs $vargs
}
