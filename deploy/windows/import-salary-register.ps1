<#
Day Pay HRMS - load a month already paid outside Day Pay from its salary register.

Drag the register .xlsx (or .csv) onto deploy\windows\import-salary-register.bat.
It asks for the month, takes a backup, checks the sheet, and saves only after
you type YES. The month becomes a locked payroll period with the register's
figures. Load the employees first (import-employees.bat).
#>
param([string]$Path = "")
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
. "$PSScriptRoot\common.ps1"

Assert-Administrator
if (-not (Test-Path $EnvFile)) { Fail "Day Pay is not installed yet. Run install.bat first." }
if (-not (Test-Path "$AppDir\payroll\management\commands\import_salary_register.py")) {
    Fail "This Day Pay version cannot import registers yet. Run update.bat from the new code folder first."
}

$Path = $Path.Trim().Trim('"')
if (-not $Path) { $Path = (Read-Host "Full path of the salary register .xlsx file").Trim().Trim('"') }
if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { Fail "File not found: $Path" }
$Path = (Resolve-Path -LiteralPath $Path).Path

$Year = (Read-Host "Salary of which year? (e.g. 2026)").Trim()
$Month = (Read-Host "Salary of which month number? (e.g. 10 for October)").Trim()
if ($Year -notmatch '^\d{4}$' -or $Month -notmatch '^\d{1,2}$') { Fail "Year must be 4 digits and month 1-12." }
$CmdArgs = @("import_salary_register", $Path, "--year", $Year, "--month", $Month)

Say "Backing up before the import"
Invoke-Manage @("backup")

Say "Checking the register (nothing is saved yet)"
Invoke-Manage ($CmdArgs + @("--dry-run"))

Write-Host ""
$answer = Read-Host "Save this month as paid and locked? Type YES to import"
if ($answer -ne "YES") {
    Say "Nothing imported."
    exit 0
}

Say "Importing"
Invoke-Manage $CmdArgs
Say "Done. See Payroll > periods and Reports > Company salary sheet in Day Pay."
