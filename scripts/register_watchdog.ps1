# Creates (or replaces) the 'Jarvis Watchdog' task: scripts\watchdog.ps1 every 10 minutes, hidden, for the
# current user only (no admin rights). It only checks and restarts the Brain; it never keeps the computer awake.
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\register_watchdog.ps1
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$user = "$env:USERDOMAIN\$env:USERNAME"

# Without an explicit duration, Windows PowerShell 5.1 limits the repetition to one interval (it ran once).
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$action = New-ScheduledTaskAction -Execute powershell.exe -WorkingDirectory $repo `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$repo\scripts\watchdog.ps1`""
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask -TaskName 'Jarvis Watchdog' -Force -Action $action -Trigger $every -Settings $settings `
    -User $user | Out-Null
Write-Output "Task 'Jarvis Watchdog' registered for $user (every 10 minutes)."
