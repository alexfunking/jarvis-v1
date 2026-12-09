# Builds the Jarvis Android app (android/) into android\app\build\outputs\apk\debug\app-debug.apk.
# The toolchain lives in the user folder, outside the repo and without admin rights:
#   %USERPROFILE%\android-dev\jdk-17*      Microsoft OpenJDK 17 (zip)
#   %USERPROFILE%\android-dev\sdk          Android SDK: platform-tools, platforms;android-35, build-tools;35.0.0
param([ValidateSet('debug', 'clean')][string]$Task = 'debug')
$ErrorActionPreference = 'Stop'
$dev = Join-Path $env:USERPROFILE 'android-dev'
$jdk = Get-ChildItem $dev -Directory -Filter 'jdk-17*' | Select-Object -First 1
if (-not $jdk) { throw "No JDK 17 in $dev. See docs in CLAUDE.md (Android app)." }
$env:JAVA_HOME = $jdk.FullName
$env:ANDROID_HOME = Join-Path $dev 'sdk'
$env:Path = "$env:JAVA_HOME\bin;$env:Path"
Set-Location (Join-Path (Split-Path -Parent $PSScriptRoot) 'android')
if ($Task -eq 'clean') { & .\gradlew.bat clean --no-daemon } else { & .\gradlew.bat assembleDebug --no-daemon }
if ($LASTEXITCODE -ne 0) { throw "gradle failed ($LASTEXITCODE)" }
if ($Task -eq 'debug') { Get-Item app\build\outputs\apk\debug\app-debug.apk | Select-Object FullName, Length }
