@echo off
rem Opening this file inside the ZIP window extracts it alone, without app.
if not exist "%~dp0app\run.ps1" goto incomplete
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0app\run.ps1" install %*
set "result=%errorlevel%"
goto finish
:incomplete
echo Extract the whole ZIP first: right-click it and choose Extract All.
echo Then run install-windows.bat from the extracted folder.
set "result=1"
:finish
rem Keep the outcome on screen when the window was opened by a double-click.
pause
exit /b %result%
