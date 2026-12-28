@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\run.ps1" update %*
exit /b %errorlevel%
