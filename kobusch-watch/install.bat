@echo off
setlocal
cd /d "%~dp0"
title Kobusch Watch - Setup

where py >nul 2>nul
if errorlevel 1 (
  echo Python not found. Install it from https://www.python.org/downloads/
  echo and tick "Add python.exe to PATH". Then run this again.
  pause & exit /b 1
)

echo [1/4] Installing Python packages...
py -m pip install -r requirements.txt || (echo pip failed & pause & exit /b 1)

echo [2/4] Installing Chromium for Playwright...
py -m playwright install chromium || (echo playwright install failed & pause & exit /b 1)

if not exist config.toml (
  echo.
  echo [3/4] Install the "ntfy" app on your phone, tap +, and subscribe to a topic.
  echo       Use letters, digits, - or _ only, e.g. kobusch-bro-83jq2x
  set /p TOPIC=Type the same topic name here: 
  call :writecfg || (pause & exit /b 1)
) else (
  echo [3/4] config.toml already exists, keeping it.
)

echo [4/4] Sending a test push and doing one check...
py kobusch_watch.py --test-notify
py kobusch_watch.py --once
echo.
echo Done. Double-click start.bat to run it. autostart-on.bat starts it at every logon.
pause
exit /b 0

:writecfg
powershell -NoProfile -Command ^
  "$t=$env:TOPIC; if($t -notmatch '^[A-Za-z0-9_-]{6,64}$'){Write-Host 'Invalid topic name.'; exit 1};" ^
  "$c=[IO.File]::ReadAllText('config.example.toml') -replace 'kobusch-CHANGE-ME-7f3k9q',$t;" ^
  "[IO.File]::WriteAllText((Join-Path (Get-Location) 'config.toml'),$c,(New-Object Text.UTF8Encoding $false))"
exit /b %errorlevel%
