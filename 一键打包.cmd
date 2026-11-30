@echo off
setlocal
cd /d "%~dp0"
echo Building complete AGV and External deployments. Please keep this window open.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-distributed.ps1" %*
if errorlevel 1 (
  echo BUILD FAILED. See the error above. Do not deploy incomplete output.
  if not "%PACKAGE_NONINTERACTIVE%"=="1" pause
  exit /b 1
)
echo BUILD SUCCESS. Output is in the delivery folder.
if not "%PACKAGE_NONINTERACTIVE%"=="1" explorer.exe "%~dp0delivery"
if not "%PACKAGE_NONINTERACTIVE%"=="1" pause
