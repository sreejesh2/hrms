@echo off
setlocal
rem Day Pay HRMS - load the HR "Employee Details" Excel sheet. Drag the .xlsx onto this file,
rem or double-click and type the path. Windows asks for administrator rights.
cd /d "%~dp0"
net session >nul 2>&1
if errorlevel 1 (
    echo Asking for administrator rights...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList ('\"' + '%~1' + '\"') -Verb RunAs"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0import-employees.ps1" "%~1"
echo.
pause
