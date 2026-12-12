# Shared by the delayed mining task and the interactive panel. Read-only unless -Gate is used.
param([switch]$Gate, [switch]$Manual)
$ErrorActionPreference = 'Stop'
$record = 'unknown'
$state = 'unknown'
try {
    $boot = Get-WinEvent -FilterHashtable @{LogName='System';ProviderName='Microsoft-Windows-Kernel-Boot';Id=20} -MaxEvents 1
    $started = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
    $fields = @{}
    foreach ($item in ([xml]$boot.ToXml()).Event.EventData.Data) { $fields[$item.Name] = $item.'#text' }
    $record = "$($boot.RecordId)-$($boot.TimeCreated.Ticks)"
    $unexpected = Get-WinEvent -FilterHashtable @{LogName='System'; Id=41,6008; StartTime=$boot.TimeCreated.AddSeconds(-5)} -ErrorAction SilentlyContinue |
        Where-Object { $_.ProviderName -in @('Microsoft-Windows-Kernel-Power','EventLog') }
    if ($unexpected -or $fields.LastShutdownGood -eq 'false' -or $fields.LastBootGood -eq 'false') {
        $state = 'crash'
    } elseif ($fields.LastShutdownGood -eq 'true' -and $fields.LastBootGood -eq 'true' -and
              $boot.TimeCreated -ge $started.AddSeconds(-90)) {
        $state = 'clean'
    }
} catch { $state = 'unknown' }
$hold = Join-Path $PSScriptRoot 'HOLD'
$disabled = Join-Path $PSScriptRoot 'console-autostart.disabled'
$manualFile = Join-Path $PSScriptRoot 'console-manual-boot.txt'
if ($Manual) {
    if ($record -eq 'unknown') { throw 'Unable to identify the current boot.' }
    Set-Content -LiteralPath $manualFile -Value $record -Encoding ASCII
    return
}
$manualBoot = (Test-Path -LiteralPath $manualFile) -and ((Get-Content -LiteralPath $manualFile -First 1) -eq $record)
if ($state -eq 'clean' -and (Test-Path -LiteralPath $disabled)) { $state = 'disabled' }
if ($state -eq 'clean' -and (Test-Path -LiteralPath $hold)) {
    if ((Get-Item -LiteralPath $hold).LastWriteTime -ge $boot.TimeCreated -or
        -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'console-mode-hold'))) {
        $state = 'hold'
    } elseif ($Gate) {
        # A game/quiet/AI-only selection expires on the next clean boot.
        Remove-Item -LiteralPath $hold
        Remove-Item -LiteralPath (Join-Path $PSScriptRoot 'console-mode-hold') -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath (Join-Path $PSScriptRoot 'STOP_REQUEST') -ErrorAction SilentlyContinue
    }
}
if ($Gate -and $manualBoot) { Remove-Item -LiteralPath $manualFile; return 'manual' }
return $state
