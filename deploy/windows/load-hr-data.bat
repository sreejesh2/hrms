@echo off
setlocal
rem Day Pay HRMS - load new HR data files from C:\DayPay\import now (no need to wait for the next update).
rem Windows asks for administrator rights.
cd /d "%~dp0"
net session >/dev/null 2>&1
if errorlevel 1 (
    echo Asking for administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0load-hr-data.ps1"
echo.
pause
