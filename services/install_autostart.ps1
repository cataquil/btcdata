<#
Make the five BTC services start by themselves when you sign in to Windows (run once).

  powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1            install
  powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1 -Remove    uninstall

It adds a Task Scheduler task "BTC services" that waits 1 minute after sign-in (so Wi-Fi and the
VPN are up), then runs "services.ps1 start". Services already running are left alone, so it is
also safe to run the task by hand: Start-ScheduledTask "BTC services".
It runs at sign-in, not at boot: after a restart for updates, the services start once you log in.
#>
param([switch]$Remove)

$TaskName = 'BTC services'

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed task '$TaskName'."
    exit
}

$script = Join-Path $PSScriptRoot 'services.ps1'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`" start" `
    -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger.Delay = 'PT1M'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "Starts liq_stream, hl_liq_levels, spot_monitor, btc_server and oi_logger ($script)" -Force | Out-Null
Write-Host "Installed task '$TaskName': starts the services 1 minute after you sign in."
Write-Host "Check it in Task Scheduler, or run now with: Start-ScheduledTask '$TaskName'"
