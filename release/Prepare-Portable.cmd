@echo off
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0Join-Portable.ps1"
if errorlevel 1 (echo Download verification failed. Read the message above. & pause & exit /b 1)
pause
