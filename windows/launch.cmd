@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0.."
if not exist "windows\install.py" exit /b 1
chcp 65001 >nul
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "result=1"
if /i "%~1"=="setup" goto start
if /i "%~1"=="check" goto start
if /i "%~1"=="paths" goto start
if /i "%~1"=="codex" goto start
if /i "%~1"=="status" goto start
if /i "%~1"=="install" goto start
if /i "%~1"=="run" goto start
if /i "%~1"=="dot" goto start
goto finish

:start
if exist "runtime\python.exe" goto launch
echo Preparing the Windows x64 runtime from the official Astral release...
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; $info=(Get-Content -Raw -LiteralPath 'windows\dependencies.json' | ConvertFrom-Json).python; $file=[IO.Path]::GetTempFileName(); $stage=Join-Path (Get-Location) ('.staging-'+[Guid]::NewGuid().ToString('N')); try { if (-not $info.url.StartsWith('https://github.com/astral-sh/python-build-standalone/releases/download/')) {throw 'Unexpected source'}; Invoke-WebRequest -UseBasicParsing -Uri $info.url -OutFile $file; if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash -ne $info.sha256) {throw 'Runtime checksum mismatch'}; New-Item -ItemType Directory -Path $stage | Out-Null; $tar=Join-Path $env:SystemRoot 'System32\tar.exe'; & $tar -xf $file -C $stage; if ($LASTEXITCODE -ne 0) {throw 'Runtime extraction failed'}; [IO.Directory]::Move((Join-Path $stage 'python'), (Join-Path (Get-Location) 'runtime')); [IO.Directory]::Delete($stage) } finally { [IO.File]::Delete($file) }"
if errorlevel 1 goto finish
:launch
"runtime\python.exe" -I -B -X utf8 "windows\install.py" %~1
set "result=%errorlevel%"
:finish
popd
if not "%result%"=="0" echo Setup did not complete. Please see WINDOWS.md or use the full Windows ZIP.
if "%TG_SETUP_BATCH%"=="1" exit /b %result%
if /i "%~1"=="setup" if "%result%"=="0" exit /b 0
pause
exit /b %result%
