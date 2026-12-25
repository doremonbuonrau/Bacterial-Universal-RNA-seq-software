@if "%BRA_RUNTIME_BACKEND%"=="legacy-wsl" goto BRA_LEGACY_WSL
@powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Check-BundledRuntime.ps1"
@exit /b %ERRORLEVEL%
:BRA_LEGACY_WSL
@echo off
setlocal EnableExtensions
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0maintenance_wsl.ps1" -Mode check
set "CHECK_EXIT=%ERRORLEVEL%"
pause
exit /b %CHECK_EXIT%
