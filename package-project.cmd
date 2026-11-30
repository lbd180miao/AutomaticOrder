@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-distributed.ps1" %*
if errorlevel 1 exit /b 1
if not "%PACKAGE_NONINTERACTIVE%"=="1" explorer.exe "%~dp0delivery"
if not "%PACKAGE_NONINTERACTIVE%"=="1" pause
exit /b 0
