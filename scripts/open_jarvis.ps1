# Opens Jarvis and makes sure the Brain is up first: the Jarvis shortcut runs this (scripts\make_shortcut.ps1).
#   powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File scripts\open_jarvis.ps1
# If http://127.0.0.1:<port>/api/role does not answer, it restarts the Brain cleanly (restart_brain.ps1),
# then opens the page as an app window in Edge (or the default browser). -NoOpen skips the window, for tests.
param([switch]$NoOpen)
$repo = Split-Path -Parent $PSScriptRoot
$port = 8700
$envFile = Join-Path $repo '.env'
if (Test-Path $envFile) {
    $line = Select-String -Path $envFile -Pattern '^\s*JARVIS_PORT\s*=\s*(\d+)' | Select-Object -First 1
    if ($line) { $port = [int]$line.Matches[0].Groups[1].Value }
}
$url = "http://127.0.0.1:$port/"

function Test-Brain { (curl.exe -s -m 3 -o NUL -w '%{http_code}' "${url}api/role") -eq '401' }

if (-not (Test-Brain)) {
    $task = Get-ScheduledTask -TaskName 'Jarvis Brain' -ErrorAction SilentlyContinue
    if ($null -eq $task) {
        & (Join-Path $PSScriptRoot 'register_task.ps1') | Out-Null  # first run on this computer
    }
    & (Join-Path $PSScriptRoot 'restart_brain.ps1') | Out-Null
}
$up = Test-Brain

if ($NoOpen) { if ($up) { Write-Output "Brain is up at $url" } else { Write-Output 'Brain did not start' }; exit [int](-not $up) }

$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
          "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
# Signed in already: the page takes the token from the address fragment (never sent to a server) and drops it.
$open = $url
if (Test-Path $envFile) {
    $tokenLine = Select-String -Path $envFile -Pattern '^\s*JARVIS_TOKEN\s*=\s*(.+?)\s*$' | Select-Object -First 1
    if ($tokenLine) { $open = $url + '#token=' + [Uri]::EscapeDataString($tokenLine.Matches[0].Groups[1].Value.Trim('"', "'")) }
}
if ($edge) { Start-Process $edge -ArgumentList "--app=$open" } else { Start-Process $open }
if (-not $up) {
    # The page shows OFFLINE; this says why, without the user digging through logs.
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show("The Jarvis Brain did not start. See $repo\data\brain.log.", 'Jarvis') | Out-Null
}
