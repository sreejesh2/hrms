<#
Day Pay HRMS - load employees from the HR "Employee Details" Excel sheet.

Drag the .xlsx onto deploy\windows\import-employees.bat (or double-click it
and type the path). It takes a backup, shows what would change, and saves only
after you type YES. Safe to run again with a newer sheet: employees are matched
by Emp No and updated, never duplicated.
#>
param([string]$Path = "")
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
. "$PSScriptRoot\common.ps1"

Assert-Administrator
if (-not (Test-Path $EnvFile)) { Fail "Day Pay is not installed yet. Run install.bat first." }
if (-not (Test-Path "$AppDir\people\management\commands\import_employee_details.py")) {
    Fail "This Day Pay version cannot import the sheet yet. Run update.bat from the new code folder first."
}

$Path = $Path.Trim().Trim('"')
if (-not $Path) { $Path = (Read-Host "Full path of the Employee Details .xlsx file").Trim().Trim('"') }
if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { Fail "File not found: $Path" }
$Path = (Resolve-Path -LiteralPath $Path).Path

Say "Backing up before the import"
Invoke-Manage @("backup")

Say "Checking the sheet (nothing is saved yet)"
Invoke-Manage @("import_employee_details", $Path, "--dry-run")

Write-Host ""
$answer = Read-Host "Save these changes? Type YES to import"
if ($answer -ne "YES") {
    Say "Nothing imported."
    exit 0
}

Say "Importing"
Invoke-Manage @("import_employee_details", $Path)
Say "Done. Check People and Payroll > Salary structures in Day Pay."
