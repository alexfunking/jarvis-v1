# Keeps the Jarvis Brain running: started by the 'Jarvis Brain' task at logon (see register_task.ps1).
# At logon Tailscale may not have its address yet, so binding fails and the Brain exits; this loop
# simply starts it again 30 seconds later. Output goes to data\brain.log, cut when it passes 1 MB.
#
# The Brain runs as a chain (this script > cmd > uv > jarvis-brain > python). Stopping the task kills only
# this script, so the rest used to live on and hold the port, and the next start could not bind. Now:
#   1. this script puts itself in a Windows job object that kills every child when the script ends;
#   2. at start it ends any Brain left over from this checkout;
#   3. a named mutex lets only one copy of this loop run per checkout.
# To restart by hand (after an update): scripts\restart_brain.ps1
$repo = Split-Path -Parent $PSScriptRoot
$log = Join-Path $repo 'data\brain.log'
New-Item -ItemType Directory -Force (Join-Path $repo 'data') | Out-Null
Set-Location $repo

function Write-Log([string]$Text) {
    # The running Brain holds the log open; a line that cannot be written is skipped, never fatal.
    try { Add-Content -Encoding utf8 $log "==== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Text ====" -ErrorAction Stop } catch { }
}

# 3. One loop per checkout.
$hash = [BitConverter]::ToString([Security.Cryptography.SHA1]::Create().ComputeHash(
    [Text.Encoding]::UTF8.GetBytes($repo.ToLowerInvariant()))).Replace('-', '').Substring(0, 12)
$mutex = New-Object Threading.Mutex($false, "Local\JarvisBrain-$hash")
if (-not $mutex.WaitOne(0)) { Write-Log 'another copy of brain.ps1 is running; this one exits'; exit 0 }

# 1. Children die with this script.
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class JarvisJob {
    [StructLayout(LayoutKind.Sequential)] struct Basic { public long A, B; public uint LimitFlags; public UIntPtr C, D; public uint E; public UIntPtr F; public uint G, H; }
    [StructLayout(LayoutKind.Sequential)] struct Io { public ulong A, B, C, D, E, F; }
    [StructLayout(LayoutKind.Sequential)] struct Extended { public Basic Basic; public Io Io; public UIntPtr G, H, I, J; }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern IntPtr CreateJobObject(IntPtr a, string name);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr job, int cls, ref Extended info, uint size);
    [DllImport("kernel32.dll")] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    public static IntPtr KillChildrenOnExit() {
        IntPtr job = CreateJobObject(IntPtr.Zero, null);
        Extended info = new Extended();
        info.Basic.LimitFlags = 0x2000;  // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (!SetInformationJobObject(job, 9, ref info, (uint)Marshal.SizeOf(typeof(Extended)))) return IntPtr.Zero;
        return AssignProcessToJobObject(job, GetCurrentProcess()) ? job : IntPtr.Zero;
    }
}
'@
$script:job = [JarvisJob]::KillChildrenOnExit()  # kept open for the life of this script
if ($script:job -eq [IntPtr]::Zero) { Write-Log 'could not create the job object; children may outlive this script' }

# 2. End a Brain left over from this checkout (python under .venv, and the uv that started it).
function Stop-LeftoverBrain {
    $venv = Join-Path $repo '.venv'
    $left = Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and (
            ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($venv, [StringComparison]::OrdinalIgnoreCase)) -or
            ($_.Name -eq 'uv.exe' -and $_.CommandLine -like '*jarvis-brain*'))
    }
    foreach ($p in $left) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($left) { Write-Log "ended $(@($left).Count) leftover Brain process(es)"; Start-Sleep -Seconds 2 }
}
Stop-LeftoverBrain

while ($true) {
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) { Remove-Item $log }
    Write-Log 'starting'
    cmd.exe /c "uv run --no-sync jarvis-brain >> `"$log`" 2>&1"
    Write-Log "exited with $LASTEXITCODE, retrying in 30 s"
    Start-Sleep -Seconds 30
    Stop-LeftoverBrain
}
