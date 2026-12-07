"""Load a month already paid outside Day Pay from its salary register.

The sheet has one row per employee with the columns of the printed company
salary sheet (EMP-Code, W-Days, Basic, Cost of Living, OT Hours, OT Amt, Total
Salary, Food Allow, HRA, Extra OT Amt, Extra Allow Amt, Gross, Other
Deduction, Net). It becomes a *locked* payroll period with one final payslip
per row holding exactly those figures, so history, reports and the company
salary sheet match what was paid. Nothing is recalculated from attendance.

Basic and Cost of Living on the register are monthly rates; what was earned is
Total Salary − OT Amt. The payslip splits that between BASIC and COL in the
rates' proportion, the same way a Day Pay run prorates.
"""

from __future__ import annotations

import csv
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from .models import PayrollPeriod, Payslip, PayslipLine, SalaryComponent

ZERO = Decimal("0.00")
CENT = Decimal("0.01")

# field → accepted header keys (normalised: lower case, non-alphanumerics → _)
COLUMNS = {
    "code": ("emp_code", "emp_no", "employee_code", "code"),
    "name": ("employee_name", "name"),
    "days": ("w_days", "working_days", "days"),
    "basic": ("basic_salary", "basic"),
    "col": ("cost_of_living", "col"),
    "ot_hours": ("ot_hours",),
    "ot_amount": ("ot_amt", "ot_amount"),
    "total": ("total_salary", "total"),
    "food": ("food_allow_fixed", "food_allow", "food"),
    "hra": ("hra",),
    "extra_ot": ("extra_ot_amt", "extra_ot"),
    "extra_allow": ("extra_allow_amt", "extra_allow"),
    "gross": ("gross_salary", "gross"),
    "other_ded": ("other_deduction", "other_ded"),
    "net": ("net_salary", "net"),
    "bank": ("bank",),
}
REQUIRED = ("code", "days", "gross", "net")
MONEY = (
    "basic", "col", "ot_amount", "total", "food", "hra",
    "extra_ot", "extra_allow", "gross", "other_ded", "net",
)


def _key(value) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _num(value, what) -> Decimal:
    if value in (None, ""):
        return ZERO
    try:
        return Decimal(str(value).replace(",", "").strip()).quantize(CENT)
    except InvalidOperation as exc:
        raise ValueError(f"{what} {value!r} is not a number") from exc


@dataclass
class RegisterRow:
    line: int
    code: str
    name: str = ""
    bank: str = ""
    values: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __getitem__(self, item) -> Decimal:
        return self.values.get(item, ZERO)


def _read_table(path) -> list[list]:
    path = Path(path)
    if path.suffix.lower() == ".csv":
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        return list(csv.reader(text.splitlines()))
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]


def read_register(path) -> tuple[list[RegisterRow], list[str]]:
    """Read and check the sheet. Saves nothing."""
    table = _read_table(path)
    if not table:
        return [], ["The sheet is empty."]
    header = [_key(h) for h in table[0]]
    idx = {}
    for name, aliases in COLUMNS.items():
        for alias in aliases:
            if alias in header:
                idx[name] = header.index(alias)
                break
    missing = [n for n in REQUIRED if n not in idx]
    if missing:
        return [], ["Missing column(s): " + ", ".join(COLUMNS[n][0] for n in missing)]

    rows = []
    for line, raw in enumerate(table[1:], start=2):
        get = lambda n: raw[idx[n]] if n in idx and idx[n] < len(raw) else None  # noqa: E731
        code = str(get("code") or "").strip().upper()
        if not code:
            if any(v not in (None, "") for v in raw):
                rows.append(RegisterRow(line, "", errors=["EMP-Code is empty"]))
            continue
        row = RegisterRow(
            line, code, name=str(get("name") or "").strip(), bank=str(get("bank") or "").strip()
        )
        try:
            row.values["days"] = _num(get("days"), "W-Days")
            row.values["ot_hours"] = _num(get("ot_hours"), "OT Hours")
            for n in MONEY:
                row.values[n] = _num(get(n), n)
        except ValueError as exc:
            row.errors.append(str(exc))
            rows.append(row)
            continue
        earned = row["total"] + row["food"] + row["hra"] + row["extra_ot"] + row["extra_allow"]
        if "total" in idx and earned != row["gross"]:
            row.errors.append(
                f"Gross {row['gross']} is not Total + Food + HRA + Extra OT + Extra Allow ({earned})"
            )
        if row["net"] != row["gross"] - row["other_ded"] and row["net"] != row["gross"]:
            row.errors.append(
                f"Net {row['net']} is neither Gross {row['gross']} nor Gross − Other Deduction"
            )
        rows.append(row)

    counts = Counter(r.code for r in rows if r.code)
    for r in rows:
        if counts[r.code] > 1:
            r.errors.append(f"EMP-Code {r.code} appears more than once")
    return rows, []


def _split_base(row) -> tuple[Decimal, Decimal]:
    """Earned Basic / Cost of Living: Total − OT, split in the rates' proportion."""
    earned = row["total"] - row["ot_amount"]
    rate = row["basic"] + row["col"]
    if not rate:
        return earned, ZERO
    basic = (earned * row["basic"] / rate).quantize(CENT)
    return basic, earned - basic


@transaction.atomic
def import_register(
    rows, *, year: int, month: int, replace: bool = False, create_missing: bool = True
) -> dict:
    """Create the locked period and its payslips. Raises ValueError, saving nothing."""
    from people.models import Bank, Employee

    from .run import create_period
    from .services import seed_default_components, structure_on

    bad = [r for r in rows if r.errors]
    if bad:
        raise ValueError(
            "Fix these rows first: "
            + "; ".join(f"row {r.line} {r.code}: {', '.join(r.errors)}" for r in bad[:10])
        )

    period = PayrollPeriod.objects.filter(year=year, month=month).first()
    if period and period.is_locked:
        raise ValueError(f"Payroll {year}-{month:02d} is locked already; nothing imported.")
    if period and period.payslips.exists() and not replace:
        raise ValueError(
            f"Payroll {year}-{month:02d} already has payslips. "
            "Use --replace to overwrite them with the register."
        )
    if period is None:
        period = create_period(year=year, month=month, notes="Imported from salary register")
    else:
        period.payslips.all().delete()

    seed_default_components()
    comps = {c.code: c for c in SalaryComponent.objects.all()}
    employees = {e.employee_code.upper(): e for e in Employee.objects.select_related("bank")}
    banks = {b.code.upper(): b for b in Bank.objects.all()}
    stats = Counter()
    calendar_days = period.days_in_period

    for r in rows:
        emp = employees.get(r.code)
        if emp is None:
            if not create_missing:
                raise ValueError(f"Employee {r.code} is not in Day Pay")
            first, _, last = (r.name or r.code).partition(" ")
            bank = banks.get(r.bank.upper()) if r.bank else None
            if r.bank and bank is None:
                bank = Bank.objects.create(code=r.bank.upper()[:32], description=r.bank.upper())
                banks[bank.code] = bank
            emp = Employee.objects.create(
                employee_code=r.code,
                first_name=first[:100],
                last_name=last[:100],
                bank=bank,
                status=Employee.Status.INACTIVE,
            )
            employees[r.code] = emp
            r.warnings.append("not in Day Pay: created as Inactive from the register")
            stats["employees_created"] += 1

        basic, col = _split_base(r)
        hidden_ded = r["net"] == r["gross"] and r["other_ded"]
        deductions = r["gross"] - r["net"]
        lines = [
            ("BASIC", "earning", basic, None),
            ("COL", "earning", col, None),
            ("OT", "earning", r["ot_amount"], "Overtime"),
            ("FOOD", "earning", r["food"], None),
            ("HRA", "earning", r["hra"], None),
            ("SPECIAL_OT", "earning", r["extra_ot"], "Extra OT Amt"),
            ("EXTRA_ALLOW", "earning", r["extra_allow"], None),
            ("OTHER_DED", "deduction", deductions, None),
        ]
        notes = "Imported from salary register"
        if hidden_ded:
            # e.g. pension: register shows −250 in Extra Allow and 250 under
            # Other Deduction, but net = gross, so it is taken only once.
            notes += f"; Other Deduction {r['other_ded']} on register is the negative Extra Allow"
        slip = Payslip.objects.create(
            period=period,
            employee=emp,
            structure=structure_on(emp, period.end_date),
            currency=period.currency,
            status=Payslip.Status.FINAL,
            calendar_days=calendar_days,
            paid_days=r["days"],
            unpaid_days=max(ZERO, Decimal(calendar_days) - r["days"]),
            ot_hours=r["ot_hours"],
            ot_amount=r["ot_amount"],
            special_ot_amount=r["extra_ot"],
            total_salary=r["total"],
            earnings_total=r["gross"],
            deductions_total=deductions,
            net_pay=r["net"],
            notes=notes[:255],
        )
        objs = []
        for code, kind, amount, name in lines:
            if not amount:
                continue
            comp = comps.get(code)
            objs.append(
                PayslipLine(
                    payslip=slip,
                    component=comp if comp and code not in ("OT", "SPECIAL_OT") else None,
                    code=code,
                    name=name or (comp.name if comp else code),
                    kind=kind,
                    amount=amount,
                    sort_order={"OT": 90, "SPECIAL_OT": 91}.get(
                        code, comp.sort_order if comp else 100
                    ),
                )
            )
        PayslipLine.objects.bulk_create(objs)
        stats["payslips"] += 1
        stats["gross"] += r["gross"]
        stats["net"] += r["net"]
        if r.bank and emp.bank and emp.bank.code.upper() != r.bank.upper():
            r.warnings.append(f"bank on register {r.bank}, in Day Pay {emp.bank.code}")

    now = timezone.now()
    period.status = PayrollPeriod.Status.LOCKED
    period.calculated_at = period.calculated_at or now
    period.locked_at = now
    period.notes = (period.notes or "Imported from salary register")[:255]
    period.save(update_fields=["status", "calculated_at", "locked_at", "notes", "updated_at"])
    stats["period"] = period
    return stats
