# The outside watchdog (Worker Plan R2): a Brain that is down cannot say so, so this checks it from outside.
# Run every 10 minutes by the 'Jarvis Watchdog' task (scripts\register_watchdog.ps1):
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\watchdog.ps1
# Two failed checks in a row: restart the Brain (restart_brain.ps1). Still down: one Telegram message, and one
# more when it is back. State in data\watchdog-outside.json. Tokens are read from .env and never printed.
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $repo '.env'
$stateFile = Join-Path $repo 'data\watchdog-outside.json'
$log = Join-Path $repo 'data\watchdog-outside.log'

function Write-Log([string]$text) {
    Add-Content -Path $log -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $text" -Encoding utf8
}

function Get-EnvValue([string]$name) {
    if (-not (Test-Path $envFile)) { return '' }
    $line = Select-String -Path $envFile -Pattern "^\s*$name\s*=\s*(.*)$" | Select-Object -First 1
    if ($line) { return $line.Matches[0].Groups[1].Value.Trim().Trim('"', "'") }
    return ''
}

function Test-Brain([int]$port) {
    # 401 without a token means the Brain is up and answering.
    $code = curl.exe -s -m 5 -o NUL -w '%{http_code}' "http://127.0.0.1:$port/api/role"
    return $code -eq '401'
}

function Send-Alert([string]$text) {
    $token = Get-EnvValue 'JARVIS_TELEGRAM_TOKEN'
    $chat = Get-EnvValue 'JARVIS_TELEGRAM_CHAT_ID'
    if (-not $chat) { $chat = Get-EnvValue 'TELEGRAM_CHAT_ID' }
    if (-not $token -or -not $chat) { Write-Log "no Telegram set up; alert: $text"; return }
    try {
        $body = @{ chat_id = $chat; text = $text } | ConvertTo-Json -Compress
        Invoke-RestMethod -Method Post -Uri "https://api.telegram.org/bot$token/sendMessage" -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
            -ContentType 'application/json; charset=utf-8' -TimeoutSec 20 | Out-Null
    } catch {
        Write-Log "could not send an alert ($($_.Exception.GetType().Name))"  # never the URL: it holds the token
    }
}

$state = @{ failures = 0; alerted = $false }
if (Test-Path $stateFile) {
    try {
        $saved = Get-Content $stateFile -Raw | ConvertFrom-Json
        $state.failures = [int]$saved.failures
        $state.alerted = [bool]$saved.alerted
    } catch { }
}

$portText = Get-EnvValue 'JARVIS_PORT'
$port = if ($portText -match '^\d+$') { [int]$portText } else { 8700 }
$computer = (Get-EnvValue 'JARVIS_ORIGIN')
if (-not $computer) { $computer = $env:COMPUTERNAME }

if (Test-Brain $port) {
    if ($state.alerted) { Send-Alert "OK: Jarvis Brain on the $computer is up again."; Write-Log 'up again' }
    $state.failures = 0
    $state.alerted = $false
} else {
    $state.failures += 1
    Write-Log "no answer ($($state.failures) in a row)"
    if ($state.failures -ge 2 -and -not $state.alerted) {
        Write-Log 'restarting the Brain'
        powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repo 'scripts\restart_brain.ps1') | Out-Null
        if (Test-Brain $port) {
            Write-Log 'restart worked'
            Send-Alert "Restarted: Jarvis Brain on the $computer stopped answering; I restarted it and it is up."
            $state.failures = 0
        } else {
            Send-Alert "Problem: Jarvis Brain on the $computer is down and a restart did not help. Look at data\brain.log there."
            $state.alerted = $true
        }
    }
}

New-Item -ItemType Directory -Force -Path (Split-Path $stateFile) | Out-Null
($state | ConvertTo-Json -Compress) | Set-Content -Path $stateFile -Encoding utf8
