param([string]$RequestId = '')
$ErrorActionPreference = 'Stop'
function Assert-CurrentRequest {
    if (-not $RequestId) { throw 'A confirmed mining request from the local AI control panel is required.' }
    $permitPath = Join-Path $PSScriptRoot 'mining-permit.json'
    if (-not (Test-Path -LiteralPath $permitPath)) { throw 'Mining request was cancelled.' }
    $permit = Get-Content -LiteralPath $permitPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($permit.id -ne $RequestId -or [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() -gt $permit.expires) {
        throw 'Mining request was superseded or expired.'
    }
}
Assert-CurrentRequest
$identity = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script through elevate -c. No UAC fallback is permitted.'
}
$miningRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'Pearl-mining'
$consoleStatePath = Join-Path $PSScriptRoot 'console-state.json'
if (Test-Path -LiteralPath $consoleStatePath) {
    $consoleState = Get-Content -LiteralPath $consoleStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($consoleState.owned_pids.Count -gt 0) { throw 'Local AI is starting or running; mining was not started.' }
}
$modelPorts = foreach ($name in @('model.json', 'model-35b.json')) {
    [int]((Get-Content -LiteralPath (Join-Path $PSScriptRoot $name) -Raw -Encoding UTF8 | ConvertFrom-Json).port)
}
if (Get-NetTCPConnection -LocalPort $modelPorts -State Listen -ErrorAction SilentlyContinue) {
    throw 'Local AI is still listening; mining was not started.'
}
if (Get-Process SRBMiner-MULTI,krig-miner -ErrorAction SilentlyContinue) {
    Write-Output 'Miner already running.'
    exit 0
}
Assert-CurrentRequest
& (Join-Path $miningRoot 'console_boot.ps1') -Manual
foreach ($marker in @('HOLD', 'STOP_REQUEST', 'console-mode-hold')) {
    $markerPath = Join-Path $miningRoot $marker
    if (Test-Path -LiteralPath $markerPath) { Remove-Item -LiteralPath $markerPath -Force }
}
$task = Get-ScheduledTask -TaskName 'PearlAutoStart' -ErrorAction SilentlyContinue
Assert-CurrentRequest
if ($task) {
    Start-ScheduledTask -InputObject $task
    Write-Output 'Started existing PearlAutoStart task.'
} else {
    $existing = Get-CimInstance Win32_Process | Where-Object {
        $_.Name -in @('powershell.exe','pwsh.exe') -and $_.CommandLine -like ('*' + $miningRoot + '\boot_start.ps1*')
    }
    if ($existing) { Write-Output 'Existing mining supervisor is running.'; exit 0 }
    Start-Process powershell.exe -WindowStyle Hidden -WorkingDirectory $miningRoot -ArgumentList @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $miningRoot + '\boot_start.ps1"')
    )
    Write-Output 'Started existing mining supervisor in background.'
}
