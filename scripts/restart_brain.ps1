# Restarts the Jarvis Brain cleanly, for example after git pull and uv sync:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\restart_brain.ps1
# Stops the 'Jarvis Brain' task, ends anything left from this checkout, starts the task again and waits
# until /api/role answers (401 without a token means it is up).
param([switch]$StopOnly)  # -StopOnly: stop the Brain and leave it stopped (update_jarvis.ps1 runs uv sync meanwhile)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $repo '.venv'
$port = 8700
$envFile = Join-Path $repo '.env'
if (Test-Path $envFile) {
    $line = Select-String -Path $envFile -Pattern '^\s*JARVIS_PORT\s*=\s*(\d+)' | Select-Object -First 1
    if ($line) { $port = [int]$line.Matches[0].Groups[1].Value }
}

Stop-ScheduledTask -TaskName 'Jarvis Brain' -ErrorAction SilentlyContinue
$left = Get-CimInstance Win32_Process | Where-Object {
    ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($venv, [StringComparison]::OrdinalIgnoreCase)) -or
    ($_.Name -eq 'uv.exe' -and $_.CommandLine -like '*jarvis-brain*') -or
    ($_.Name -eq 'powershell.exe' -and $_.CommandLine -like "*$repo\scripts\brain.ps1*")
}
foreach ($p in $left) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Write-Output "Stopped the task and $(@($left).Count) process(es)."
Start-Sleep -Seconds 2
if ($StopOnly) { exit 0 }

Start-ScheduledTask -TaskName 'Jarvis Brain'
for ($i = 0; $i -lt 45; $i++) {
    Start-Sleep -Seconds 2
    $code = curl.exe -s -m 3 -o NUL -w '%{http_code}' "http://127.0.0.1:$port/api/role"
    if ($code -eq '401') { Write-Output "Jarvis Brain is up on port $port."; exit 0 }
}
Write-Output 'The Brain did not answer in 90 s. Last lines of data\brain.log:'
Get-Content (Join-Path $repo 'data\brain.log') -Tail 15
exit 1
