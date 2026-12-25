@if "%BRA_RUNTIME_BACKEND%"=="legacy-wsl" goto BRA_LEGACY_WSL
@echo This shortcut provides information for the bundled Portable runtime.
@echo Open Bacterial RNA Analysis.exe for runtime information and supported actions.
@echo No WSL distribution, package or saved result was changed.
@exit /b 0
:BRA_LEGACY_WSL
@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\App\environment\setup_windows_wsl.ps1"
if errorlevel 1 pause
