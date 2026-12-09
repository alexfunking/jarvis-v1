# Creates (or replaces) the on-demand Task Scheduler task 'Jarvis Update', which runs scripts\update_jarvis.ps1.
# Run it once on each computer:   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\register_update_task.ps1
# It has no trigger: only the Brain (when the other computer or the user asks) or you start it. Current user only,
# no admin rights, outside the Brain's job object, so it survives stopping the Brain. 30 minutes at most.
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute powershell.exe -WorkingDirectory $repo `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$repo\scripts\update_jarvis.ps1`""
Register-ScheduledTask -TaskName 'Jarvis Update' -Force -Action $action `
    -Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)) |
    Out-Null
Write-Output "Task 'Jarvis Update' registered for $user (on demand)."
