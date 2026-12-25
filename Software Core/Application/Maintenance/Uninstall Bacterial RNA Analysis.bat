@if "%BRA_RUNTIME_BACKEND%"=="legacy-wsl" goto BRA_LEGACY_WSL
@echo This shortcut provides information for the bundled Portable runtime.
@echo Open Bacterial RNA Analysis.exe for runtime information and supported actions.
@echo No WSL distribution, package or saved result was changed.
@exit /b 0
:BRA_LEGACY_WSL
@echo off
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0uninstall_environment.ps1"
