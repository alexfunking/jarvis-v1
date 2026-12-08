# Jarvis beta: a test copy of this checkout in ..\<name>-beta (a git worktree), run as a second Brain on port 8701.
#
#   beta.ps1 -Action reset    make the copy afresh from this checkout's HEAD plus its uncommitted work (erases the
#                             beta's own changes), then install its packages
#   beta.ps1 -Action start    (re)start the beta Brain with JARVIS_BETA=1 and open it in an Edge app window
#                             (-NoOpen: start only)
#   beta.ps1 -Action stop     stop the beta Brain
#   beta.ps1 -Action status   is it running, and where
#   beta.ps1 -Action open     open the running beta
#
# JARVIS_BETA turns off everything that reaches outside the copy's own data folder (config.py): Telegram, the brief,
# sync, routines, the watchdog, the memory review, self-update, the microphone and the browser; the vault is
# read-only to it. The real Brain, its data and its port 8700 are never touched. The beta Brain runs from the
# beta's own .venv (not through uv), so the real Brain's leftover cleanup never matches it, and stopping the beta
# matches only processes under that .venv.
param(
    [ValidateSet('reset', 'start', 'stop', 'status', 'open')][string]$Action = 'status',
    [switch]$NoOpen
)
$ErrorActionPreference = 'Continue'
$main = Split-Path -Parent $PSScriptRoot
$beta = Join-Path (Split-Path -Parent $main) ((Split-Path -Leaf $main) + '-beta')
$port = 8701
$data = Join-Path $beta 'data'
$venv = Join-Path $beta '.venv'
$url = "http://127.0.0.1:$port/"

function Invoke-Git {
    & git @args
    if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed ($LASTEXITCODE)" }
}

function Read-EnvFile([string]$Path) {
    $values = @{}
    if (-not (Test-Path $Path)) { return $values }
    foreach ($line in Get-Content -Encoding utf8 $Path) {
        $text = $line.Trim()
        if (-not $text -or $text.StartsWith('#') -or -not $text.Contains('=')) { continue }
        $key, $value = $text.Split('=', 2)
        $values[$key.Trim()] = $value.Trim().Trim('"').Trim("'")
    }
    return $values
}

function Stop-Beta {
    $procs = @(Get-CimInstance Win32_Process | Where-Object {
        $_.ExecutablePath -and $_.ExecutablePath.StartsWith($venv + '\', [StringComparison]::OrdinalIgnoreCase) })
    foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($procs.Count) { Start-Sleep -Seconds 1 }
    return $procs.Count
}

function Test-BetaUp {
    # Up means the Brain answers; without the token it answers 401.
    try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 ($url + 'api/role') | Out-Null; return $true }
    catch { return [bool]($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 401) }
}

function Test-IsWorktree {
    $listed = (& git -C $main worktree list --porcelain) -match '^worktree ' | ForEach-Object {
        [IO.Path]::GetFullPath(($_ -replace '^worktree ', '').Replace('/', '\')).TrimEnd('\') }
    return $listed -contains [IO.Path]::GetFullPath($beta).TrimEnd('\')
}

function Open-Beta {
    $token = (Read-EnvFile (Join-Path $main '.env'))['JARVIS_TOKEN']
    Start-Process 'msedge.exe' -ArgumentList "--app=$url#token=$token"
}

switch ($Action) {
    'reset' {
        $stopped = Stop-Beta
        if (Test-Path $beta) {
            if (Test-IsWorktree) {
                Invoke-Git -C $main worktree remove --force $beta
            } elseif (-not (Get-ChildItem -Force $beta | Select-Object -First 1)) {
                Remove-Item $beta  # the empty folder /beta made
            } else {
                throw "$beta exists and is not the beta worktree; not deleting it"
            }
        }
        Invoke-Git -C $main worktree prune
        Invoke-Git -C $main worktree add --detach $beta HEAD
        # The real checkout's uncommitted work: tracked changes as a patch, untracked (not ignored) files copied.
        $patch = Join-Path $env:TEMP 'jarvis-beta.patch'
        Invoke-Git -C $main diff HEAD --binary "--output=$patch"
        if ((Get-Item $patch).Length -gt 0) { Invoke-Git -C $beta apply --whitespace=nowarn $patch }
        Remove-Item $patch -ErrorAction SilentlyContinue
        $untracked = @(& git -C $main ls-files --others --exclude-standard)
        foreach ($file in $untracked) {
            $target = Join-Path $beta $file
            New-Item -ItemType Directory -Force (Split-Path -Parent $target) | Out-Null
            Copy-Item (Join-Path $main $file) $target -Force
        }
        Push-Location $beta
        try { & uv sync --quiet; if ($LASTEXITCODE -ne 0) { throw "uv sync failed ($LASTEXITCODE)" } }
        finally { Pop-Location }
        Write-Output "Beta copy made at $beta (HEAD $(& git -C $beta rev-parse --short HEAD) + uncommitted work, $($untracked.Count) untracked file(s))."
        if ($stopped) { Write-Output 'The beta Brain was stopped; run -Action start.' }
    }
    'start' {
        if (-not (Test-IsWorktree)) { throw "No beta copy yet: run -Action reset first." }
        $exe = Join-Path $venv 'Scripts\jarvis-brain.exe'
        if (-not (Test-Path $exe)) { throw "The beta has no installed Brain ($exe): run -Action reset." }
        Stop-Beta | Out-Null
        foreach ($entry in (Read-EnvFile (Join-Path $main '.env')).GetEnumerator()) {
            [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value, 'Process')
        }
        $env:JARVIS_BETA = '1'
        $env:JARVIS_PORT = "$port"
        $env:JARVIS_HOST = '127.0.0.1'
        $env:JARVIS_DATA_DIR = $data
        $env:JARVIS_CORS_ORIGINS = "http://127.0.0.1:$port,http://localhost:$port"
        New-Item -ItemType Directory -Force $data | Out-Null
        # Through ShellExecute (no -Redirect*), so the Brain inherits none of this script's handles: a caller that
        # reads this script's output (Jarvis) is not kept waiting until the Brain exits. cmd writes the log.
        $log = Join-Path $data 'brain.log'
        Start-Process -FilePath $env:ComSpec -ArgumentList "/c `"`"$exe`" >> `"$log`" 2>&1`"" `
            -WorkingDirectory $beta -WindowStyle Hidden
        $deadline = (Get-Date).AddSeconds(90)
        while (-not (Test-BetaUp)) {
            if ((Get-Date) -gt $deadline) {
                $tail = (Get-Content -Tail 15 $log -ErrorAction SilentlyContinue) -join "`n"
                throw "The beta Brain did not come up within 90 s. Last lines of its log:`n$tail"
            }
            Start-Sleep -Seconds 1
        }
        Write-Output "Beta Brain running on $url (from $beta)."
        if (-not $NoOpen) { Open-Beta }
    }
    'stop' {
        $count = Stop-Beta
        Write-Output $(if ($count) { "Beta Brain stopped ($count process(es))." } else { 'The beta Brain was not running.' })
    }
    'open' {
        if (-not (Test-BetaUp)) { throw "The beta Brain is not running: -Action start." }
        Open-Beta
    }
    'status' {
        $copy = if (Test-IsWorktree) { "$beta (HEAD $(& git -C $beta rev-parse --short HEAD))" } else { 'none' }
        $up = if (Test-BetaUp) { "running on $url" } else { 'not running' }
        Write-Output "Beta copy: $copy. Beta Brain: $up."
    }
}
