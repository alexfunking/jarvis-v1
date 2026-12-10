# Builds the Jarvis Android app (android/) into android\app\build\outputs\apk\debug\app-debug.apk.
#   build_android.ps1             build the debug APK
#   build_android.ps1 -Publish    build, then publish it for the phone's self-update: copies the APK to data\app\jarvis.apk
#                                 and writes data\app\version.json (versionCode, versionName, size, sha256). The phone
#                                 asks the Brain for it (GET /api/app/version) and offers the update with one tap.
#   build_android.ps1 -Task clean
# The toolchain lives in the user folder, outside the repo and without admin rights:
#   %USERPROFILE%\android-dev\jdk-17*      Microsoft OpenJDK 17 (zip)
#   %USERPROFILE%\android-dev\sdk          Android SDK: platform-tools, platforms;android-35, build-tools;35.0.0
# Every build must be signed with the same key as the one on the phone, or Android refuses the update: that is this
# computer's debug key (%USERPROFILE%\.android\debug.keystore). Back it up with the toolchain folder; builds from
# another computer need a copy of it.
param([ValidateSet('debug', 'clean')][string]$Task = 'debug', [switch]$Publish)
$ErrorActionPreference = 'Stop'
$dev = Join-Path $env:USERPROFILE 'android-dev'
$jdk = Get-ChildItem $dev -Directory -Filter 'jdk-17*' | Select-Object -First 1
if (-not $jdk) { throw "No JDK 17 in $dev. See docs in CLAUDE.md (Android app)." }
$env:JAVA_HOME = $jdk.FullName
$env:ANDROID_HOME = Join-Path $dev 'sdk'
$env:Path = "$env:JAVA_HOME\bin;$env:Path"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location (Join-Path $repo 'android')
if ($Task -eq 'clean') { & .\gradlew.bat clean --no-daemon } else { & .\gradlew.bat assembleDebug --no-daemon }
if ($LASTEXITCODE -ne 0) { throw "gradle failed ($LASTEXITCODE)" }
if ($Task -ne 'debug') { exit 0 }
$apk = Get-Item app\build\outputs\apk\debug\app-debug.apk
$apk | Select-Object FullName, Length
if ($Publish) {
    $gradle = Get-Content app\build.gradle.kts -Raw
    $code = [int][regex]::Match($gradle, 'versionCode\s*=\s*(\d+)').Groups[1].Value
    $name = [regex]::Match($gradle, 'versionName\s*=\s*"([^"]+)"').Groups[1].Value
    if (-not $code -or -not $name) { throw 'versionCode or versionName not found in app\build.gradle.kts' }
    $out = Join-Path $repo 'data\app'
    New-Item -ItemType Directory -Force $out | Out-Null
    Copy-Item $apk.FullName (Join-Path $out 'jarvis.apk') -Force
    $hash = (Get-FileHash (Join-Path $out 'jarvis.apk') -Algorithm SHA256).Hash.ToLower()
    [ordered]@{ versionCode = $code; versionName = $name; size = $apk.Length; sha256 = $hash;
                built = (Get-Date).ToString('s') } | ConvertTo-Json | Set-Content -Encoding utf8 (Join-Path $out 'version.json')
    Write-Output "Published $name (code $code) to data\app: the phone will offer it on its next check."
}
