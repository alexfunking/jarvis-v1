# Puts a Jarvis shortcut on the desktop (and in the Start menu) that starts the Brain if needed and opens Jarvis.
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\make_shortcut.ps1
$repo = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot 'open_jarvis.ps1'
$icon = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
          "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
$shell = New-Object -ComObject WScript.Shell
$places = @([Environment]::GetFolderPath('Desktop'), (Join-Path ([Environment]::GetFolderPath('StartMenu')) 'Programs'))
foreach ($place in $places) {
    $link = $shell.CreateShortcut((Join-Path $place 'Jarvis.lnk'))
    $link.TargetPath = (Get-Command powershell.exe).Source
    $link.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`""
    $link.WorkingDirectory = $repo
    $link.WindowStyle = 7  # minimized, so no console flashes
    if ($icon) { $link.IconLocation = "$icon,0" }
    $link.Description = 'Start the Jarvis Brain if needed and open Jarvis'
    $link.Save()
}
Write-Output 'Jarvis shortcut added to the desktop and the Start menu.'
