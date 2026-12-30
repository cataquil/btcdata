<#
Manage the seven BTC background services.

  .\services.ps1 status              what is running, since when, last log line
  .\services.ps1 start   [name]      start everything (or one) that is not already running
  .\services.ps1 stop    [name]      stop everything (or one)
  .\services.ps1 restart [name]      stop, then start
  .\services.ps1 logs    <name>      show the last 30 log lines of one service

Names: liq_stream, hl_liq_levels, spot_monitor, btc_server, oi_logger, capture_check, poly_recorder

Each service runs as a hidden python process. On start, the previous log is renamed to
<name>.<yyyyMMdd-HHmmss>.log so every run keeps its own log (build_history.py reads them).
If PowerShell refuses to run scripts, use:
  powershell -ExecutionPolicy Bypass -File .\services.ps1 status
#>
param(
    [Parameter(Position = 0)][ValidateSet('status', 'start', 'stop', 'restart', 'logs')][string]$Action = 'status',
    [Parameter(Position = 1)][string]$Name
)

$Root = Split-Path -Parent $PSScriptRoot          # the project folder
$Logs = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force $Logs | Out-Null

# Python: $env:BTC_PYTHON if set, else the project's .venv, else python on PATH
$Python = $env:BTC_PYTHON
if (-not $Python) {
    $venv = Join-Path $Root '.venv\Scripts\python.exe'
    $Python = if (Test-Path $venv) { $venv } else { (Get-Command python -ErrorAction SilentlyContinue).Source }
}
if (-not $Python) { Write-Host 'Python not found: create .venv (see README) or set $env:BTC_PYTHON.'; exit 1 }

# every script lives in $Root and keeps its data in $Root\data
$Services = @(
    @{ Name = 'liq_stream';    Dir = $Root; Script = 'liq_stream.py';    Args = @('BTCUSDT', '--csv', 'data\liquidations.csv') }
    @{ Name = 'hl_liq_levels'; Dir = $Root; Script = 'hl_liq_levels.py'; Args = @('--range-pct', '50') }
    @{ Name = 'spot_monitor';  Dir = $Root; Script = 'spot_monitor.py';  Args = @('--csv', '--quiet') }
    @{ Name = 'btc_server';    Dir = $Root; Script = 'btc_server.py';    Args = @() }
    @{ Name = 'oi_logger';     Dir = $Root; Script = 'oi_logger.py';     Args = @() }
    @{ Name = 'capture_check'; Dir = $Root; Script = 'research\check_capture.py'; Args = @('--every', '60') }   # hourly volume check vs exchange candles
    @{ Name = 'poly_recorder'; Dir = $Root; Script = 'poly_recorder.py'; Args = @() }   # Polymarket 5-min BTC Up/Down book, read-only
)

if ($Name) {
    $Services = @($Services | Where-Object { $_.Name -eq $Name })
    if (-not $Services) { Write-Host "Unknown service '$Name'. Use liq_stream, hl_liq_levels, spot_monitor, btc_server, oi_logger, capture_check or poly_recorder."; exit 1 }
}

function Get-ServiceProcess($s) {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match ('(^|[\s"\\/])' + [regex]::Escape($s.Script)) }   # not binance_liq_stream.py
}

function Start-One($s) {
    if (Get-ServiceProcess $s) { Write-Host ("{0,-14} already running" -f $s.Name); return }
    $log = Join-Path $Logs "$($s.Name).log"
    $err = Join-Path $Logs "$($s.Name).err.log"
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    foreach ($f in @($log, $err)) {
        if ((Test-Path $f) -and (Get-Item $f).Length -gt 0) {
            Rename-Item $f ($f -replace '\.(err\.)?log$', ".$stamp.`$1log")
        }
    }
    $p = Start-Process -FilePath $Python -ArgumentList (@('-u', $s.Script) + $s.Args) -WorkingDirectory $s.Dir `
        -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError $err -PassThru
    Write-Host ("{0,-14} started, PID {1}" -f $s.Name, $p.Id)
}

function Stop-One($s) {
    $procs = @(Get-ServiceProcess $s)
    if (-not $procs) { Write-Host ("{0,-14} not running" -f $s.Name); return }
    foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    Write-Host ("{0,-14} stopped (PID {1})" -f $s.Name, ($procs.ProcessId -join ', '))
}

function Show-Status {
    $now = Get-Date
    foreach ($s in $Services) {
        $p = @(Get-ServiceProcess $s) | Select-Object -First 1
        $log = Join-Path $Logs "$($s.Name).log"
        $err = Join-Path $Logs "$($s.Name).err.log"
        if ($p) {
            $up = $now - $p.CreationDate
            $state = "RUNNING  PID {0,-6} up {1}d {2:00}h {3:00}m" -f $p.ProcessId, $up.Days, $up.Hours, $up.Minutes
        } else { $state = 'STOPPED' }
        Write-Host ("{0,-14} {1}" -f $s.Name, $state) -ForegroundColor ($(if ($p) { 'Green' } else { 'Red' }))
        if (Test-Path $log) {
            $age = [int]($now - (Get-Item $log).LastWriteTime).TotalMinutes
            $last = Get-Content $log -Tail 1
            Write-Host ("               log updated {0} min ago: {1}" -f $age, $last)
        }
        if ((Test-Path $err) -and (Get-Item $err).Length -gt 0) {
            Write-Host ("               ERRORS in {0}:" -f (Split-Path $err -Leaf)) -ForegroundColor Yellow
            Get-Content $err -Tail 3 | ForEach-Object { Write-Host "                 $_" -ForegroundColor Yellow }
        }
    }
    $db = "$Root\data\btc.db"
    if (Test-Path $db) {
        $db_age = [int]($now - (Get-Item "$db-wal" -ErrorAction SilentlyContinue | ForEach-Object LastWriteTime | Select-Object -First 1)).TotalMinutes
        Write-Host ("database       {0:N0} MB, last write {1} min ago" -f ((Get-Item $db).Length / 1MB), $db_age)
    }
}

switch ($Action) {
    'status'  { Show-Status }
    'start'   { $Services | ForEach-Object { Start-One $_ } }
    'stop'    { $Services | ForEach-Object { Stop-One $_ } }
    'restart' { $Services | ForEach-Object { Stop-One $_ }; Start-Sleep 2; $Services | ForEach-Object { Start-One $_ } }
    'logs'    {
        if (-not $Name) { Write-Host 'Say which: .\services.ps1 logs liq_stream'; exit 1 }
        Get-Content (Join-Path $Logs "$($Services[0].Name).log") -Tail 30
    }
}
