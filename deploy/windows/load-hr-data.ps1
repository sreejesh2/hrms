<#
Day Pay HRMS - load HR data files from C:\DayPay\import right now.

Put the files there once (Administrator; nothing goes into the code or git):
    C:\DayPay\import\employee-details.xlsx       employees, profile fields, salaries
    C:\DayPay\import\registers\2026-10.xlsx      a month already paid (YYYY-MM)

update.bat loads new or changed files by itself; use this to load them now.
Each file is loaded once; a changed employee sheet is loaded again.
#>
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
. "$PSScriptRoot\common.ps1"

Assert-Administrator
if (-not (Test-Path $EnvFile)) { Fail "Day Pay is not installed yet. Run install.bat first." }
if (-not (Test-Path "$AppDir\setup\management\commands\import_hr_data.py")) {
    Fail "This Day Pay version cannot load HR data yet. Run update.bat from the new code folder first."
}
Initialize-ImportDir

Say "Backing up first"
Invoke-Manage @("backup")

Say "Loading new HR data files from $ImportDir"
Invoke-Manage @("import_hr_data")
Say "Done."
