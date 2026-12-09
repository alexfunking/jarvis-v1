# Updates this Jarvis to the commit on GitHub that its branch follows, and restarts the Brain. It runs OUTSIDE the
# Brain (as the Task Scheduler task 'Jarvis Update', started by the Brain when the other computer or the user asks,
# or by hand), because `uv sync` cannot replace the Brain's own files while the Brain runs.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\update_jarvis.ps1          # update now
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\update_jarvis.ps1 -Check   # only say what it would do
#
# Steps: fetch; refuse when there is nothing new, the checkout has local changes or has diverged; fast-forward only;
# stop the Brain; uv sync; the tests; start the Brain and wait until it answers. Any failure goes back to the old
# commit, syncs again and starts the Brain on it. The outcome is written to data\update-status.json, which the Brain
# shows to whoever asked (never the output itself).
param([switch]$Check)
$ErrorActionPreference = 'Continue'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$statusFile = Join-Path $repo 'data\update-status.json'

function Write-Status([string]$state, [string]$detail, [string]$from = '', [string]$to = '') {
    if ($Check) { Write-Output "$state - $detail"; return }
    New-Item -ItemType Directory -Force (Split-Path $statusFile) | Out-Null
    [ordered]@{ state = $state; detail = $detail; from = $from; to = $to; at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() } |
        ConvertTo-Json | Set-Content -Encoding utf8 $statusFile
}
function Restart-Brain { & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repo 'scripts\restart_brain.ps1') | Out-Null; return $LASTEXITCODE }

$old = (& git rev-parse HEAD 2>$null).Trim()
Write-Status 'running' 'fetching' $old
& git fetch --quiet 2>$null
if ($LASTEXITCODE -ne 0) { Write-Status 'failed' 'git fetch failed (offline?)' $old $old; exit 1 }
$new = (& git rev-parse '@{u}' 2>$null)
if (-not $new) { Write-Status 'failed' 'this branch follows no upstream' $old $old; exit 1 }
$new = $new.Trim()
if ($new -eq $old) { Write-Status 'current' 'already up to date' $old $new; exit 0 }
& git merge-base --is-ancestor $new $old 2>$null
if ($LASTEXITCODE -eq 0) { Write-Status 'ahead' 'this checkout has commits GitHub does not; nothing to pull' $old $new; exit 0 }
& git merge-base --is-ancestor $old $new 2>$null
if ($LASTEXITCODE -ne 0) { Write-Status 'blocked' 'this checkout and GitHub have diverged; merge by hand' $old $new; exit 1 }
if ((& git status --porcelain --untracked-files=no 2>$null) -join '') { Write-Status 'blocked' 'uncommitted changes in Jarvis here' $old $new; exit 1 }
$subject = (& git log -1 --format=%s $new 2>$null).Trim()
if ($Check) { Write-Output "would update $($old.Substring(0,7)) -> $($new.Substring(0,7)): $subject"; exit 0 }

Write-Status 'running' "updating to $($new.Substring(0,7))" $old $new
& git merge --ff-only --quiet $new 2>$null
if ($LASTEXITCODE -ne 0) { Write-Status 'failed' 'git merge --ff-only failed' $old $old; exit 1 }
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repo 'scripts\restart_brain.ps1') -StopOnly | Out-Null

$failed = ''
& uv sync --quiet 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { $failed = 'uv sync' }
if (-not $failed) {
    & uv run --no-sync pytest -q -x -p no:cacheprovider 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { $failed = 'the tests' }
}
if ($failed) {
    & git reset --hard --quiet $old 2>$null
    & uv sync --quiet 2>&1 | Out-Null
    Restart-Brain | Out-Null
    Write-Status 'failed' "failed at $failed, so this computer stayed on $($old.Substring(0,7))" $old $old
    exit 1
}
if ((Restart-Brain) -ne 0) {
    Write-Status 'failed' 'updated, but the Brain did not answer in 90 s; see data\brain.log' $old $new
    exit 1
}
Write-Status 'updated' "now on $($new.Substring(0,7)): $subject" $old $new
