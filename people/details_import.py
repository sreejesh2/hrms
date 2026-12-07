"""Load the HR "Employee Details" Excel sheet into Day Pay.

One row per employee, matched by Emp No (A1P104 …). Safe to run again: an
employee already in Day Pay is updated, never duplicated. For each row it sets

* the employee record (name, joining date, division / department / position,
  bank, mobile) — new employees start Active with machine ID = code number;
* every other column as an employee profile field (Settings → Employee
  fields): known ones (Emirates ID, passport, work permit, IBAN, …) get a fixed
  label and type, and any new column added to the sheet becomes a field
  automatically, named after its header;
* the salary structure (Basic, Cost of Living, HRA, Food Allow). An employee
  with no structure gets one from the joining date; a changed salary opens a
  new revision from ``effective_from`` so past payslips keep their numbers.

Monthly figures on the salary register (OT, extra allowances, deductions) are
not master data and are not read here.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction

from .importer import (
    _clean,
    _get_or_create_master,
    _key,
    _master_lookup,
    biometric_from_code,
    split_name,
)
from .models import (
    Bank,
    Department,
    Division,
    Employee,
    EmployeeAttributeDefinition,
    EmployeeAttributeValue,
    OnboardingChecklist,
    Position,
)

SALARY_COLUMNS = (
    ("BASIC", "basic_salary"),
    ("COL", "cost_of_living"),
    ("HRA", "hra"),
    ("FOOD", "food_allow_fixed"),
)

# key, label, type, column in the sheet
ATTRIBUTES = (
    ("full_legal_name", "Full name (as on visa)", "text", "person_name"),
    ("date_of_birth", "Date of birth", "date", "date_of_birth_dd_mm_yyyy"),
    ("nationality", "Nationality", "text", "nationality"),
    ("gender", "Gender", "text", "gender"),
    ("marital_status", "Marital status", "text", "marital_status"),
    ("mol_job_name", "MOL job name", "text", "mol_job_name"),
    ("emirates_id", "Emirates ID number", "text", "emirates_id_number"),
    ("uid_no", "UID number", "text", "uid_no"),
    ("visa_file_number", "Visa file number", "text", "visafilenumber"),
    ("passport_no", "Passport number", "text", "passport_no"),
    ("work_permit_no", "Work permit (card) number", "text", "work_permit_card_no"),
    ("work_permit_expiry", "Work permit expiry", "date", "work_permit_expiry"),
    ("mol_person_code", "MOL person code", "text", "mol_person_code"),
    ("iban", "IBAN", "text", "iban"),
)

REQUIRED = ("emp_no", "person_name", "join_date", "basic_salary")

# Columns used for the employee record / salary. Every other column becomes a
# profile field: the known ones above with a fixed label, any new column in
# the sheet automatically, named after its header.
CORE_COLUMNS = {
    "emp_no", "first_name", "middle_name", "last_name", "join_date", "division",
    "department", "position", "basic_salary", "cost_of_living", "hra",
    "food_allow_fixed", "total_salary", "mobile_no", "bank",
}


@dataclass(frozen=True)
class FieldSpec:
    key: str
    label: str
    kind: str  # text | date
    column: str
PHONE_COUNTRY_CODE = "+971"


def _header_key(value) -> str:
    return re.sub(r"[^a-z0-9]+", "_", _clean(value).lower()).strip("_")


def _as_date(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _clean(value).split(" ")[0]
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"{value!r} is not a date")


def _as_money(value) -> Decimal:
    if value in (None, ""):
        return Decimal("0.00")
    try:
        return Decimal(str(value).replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError(f"{value!r} is not an amount") from exc


def _as_phone(value) -> str:
    """Excel keeps 0547421108 as text but 523899259 as a number: store both as 5xxxxxxxx."""
    if value in (None, ""):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = re.sub(r"[^\d+]", "", str(value))
    # Stored without the country code (+971 goes in its own field) or trunk 0.
    for prefix in ("+971", "00971", "971"):
        if text.startswith(prefix) and len(text) - len(prefix) == 9:
            text = text[len(prefix):]
    if len(text) == 10 and text.startswith("05"):
        text = text[1:]
    return text[:20]


@dataclass
class DetailRow:
    line: int
    code: str
    data: dict
    first_name: str = ""
    last_name: str = ""
    joined: date | None = None
    salary: dict = field(default_factory=dict)
    attributes: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _field_specs(header, keys, value_rows) -> list[FieldSpec]:
    """Profile fields for this sheet: known columns first, then any extra column."""
    specs = [FieldSpec(k, label, kind, col) for k, label, kind, col in ATTRIBUTES if col in keys]
    taken = {s.column for s in specs} | CORE_COLUMNS
    used_keys = {s.key for s in specs}
    for i, (raw_header, col) in enumerate(zip(header, keys)):
        if not col or col in taken:
            continue
        values = [v[i] for v in value_rows if i < len(v) and v[i] not in (None, "")]
        if not values:
            continue  # empty column: no field
        is_date = all(isinstance(v, (date, datetime)) for v in values)
        key = col[:64]
        if key in used_keys:
            continue
        used_keys.add(key)
        taken.add(col)
        specs.append(FieldSpec(key, _clean(raw_header)[:120], "date" if is_date else "text", col))
    return specs


def read_workbook(path) -> tuple[list[DetailRow], list[FieldSpec], list[str]]:
    """Read the first sheet: rows, profile fields, file-level errors. Saves nothing."""
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    it = ws.iter_rows(values_only=True)
    try:
        header = next(it)
    except StopIteration:
        return [], [], ["The sheet is empty."]
    keys = [_header_key(h) for h in header]
    missing = [k for k in REQUIRED if k not in keys]
    if missing:
        return [], [], ["Missing column(s): " + ", ".join(missing)]

    value_rows = list(it)
    specs = _field_specs(header, keys, value_rows)
    rows = []
    for line, values in enumerate(value_rows, start=2):
        data = dict(zip(keys, values))
        code = _clean(data.get("emp_no")).upper()
        if not code and not any(v not in (None, "") for v in values):
            continue
        row = DetailRow(line=line, code=code, data=data)
        if not code:
            row.errors.append("Emp No is empty")
        first = _clean(data.get("first_name"))
        rest = " ".join(
            p for p in (_clean(data.get("middle_name")), _clean(data.get("last_name"))) if p
        )
        if first:
            row.first_name, row.last_name = first, rest
        else:
            row.first_name, row.last_name = split_name(data.get("person_name"))
        if not row.first_name:
            row.errors.append("Name is empty")
        row.first_name, row.last_name = row.first_name[:100], row.last_name[:100]
        try:
            row.joined = _as_date(data.get("join_date"))
        except ValueError as exc:
            row.errors.append(f"Join Date: {exc}")
        for comp, col in SALARY_COLUMNS:
            try:
                row.salary[comp] = _as_money(data.get(col))
            except ValueError as exc:
                row.errors.append(f"{col}: {exc}")
        if row.salary.get("BASIC", Decimal("0")) <= 0:
            row.errors.append("Basic Salary is empty")
        for spec in specs:
            raw = data.get(spec.column)
            if spec.kind == "date":
                try:
                    d = _as_date(raw)
                except ValueError as exc:
                    row.errors.append(f"{spec.label}: {exc}")
                    continue
                row.attributes[spec.key] = d.isoformat() if d else ""
            elif isinstance(raw, float) and raw.is_integer():
                row.attributes[spec.key] = str(int(raw))
            else:
                row.attributes[spec.key] = _clean(raw)
        rows.append(row)

    counts = Counter(r.code for r in rows if r.code)
    for r in rows:
        if counts[r.code] > 1:
            r.errors.append(f"Emp No {r.code} appears more than once")
    return rows, specs, []


def _ensure_attribute_definitions(specs) -> tuple[dict, int]:
    """Create missing profile fields (Settings → Employee fields). Existing ones keep HR's label."""
    defs, created = {}, 0
    start = (
        EmployeeAttributeDefinition.objects.order_by("-sort_order")
        .values_list("sort_order", flat=True)
        .first()
        or 0
    )
    for i, spec in enumerate(specs, start=1):
        obj, made = EmployeeAttributeDefinition.objects.get_or_create(
            key=spec.key,
            defaults={
                "label": spec.label,
                "field_type": spec.kind,
                "sort_order": start + i * 10,
            },
        )
        defs[spec.key] = obj
        created += int(made)
    return defs, created


def _ensure_components():
    from payroll.models import SalaryComponent
    from payroll.services import seed_default_components

    seed_default_components()
    comps = {c.code: c for c in SalaryComponent.objects.filter(code__in=[c for c, _ in SALARY_COLUMNS])}
    missing = [c for c, _ in SALARY_COLUMNS if c not in comps]
    if missing:
        raise RuntimeError("Salary components missing: " + ", ".join(missing))
    return comps


def _sync_salary(emp, row, comps, effective_from, currency) -> str:
    """Return 'created' | 'revised' | 'updated' | 'unchanged'."""
    from payroll.models import SalaryStructure, SalaryStructureLine
    from payroll.services import create_structure

    wanted = {code: row.salary[code] for code, _ in SALARY_COLUMNS}
    structures = list(SalaryStructure.objects.filter(employee=emp))
    open_st = next((s for s in structures if s.effective_to is None), None)

    if open_st is None:
        latest_end = max((s.effective_to for s in structures), default=None)
        start = row.joined or effective_from
        if latest_end and start <= latest_end:
            start = latest_end + timedelta(days=1)
        create_structure(
            employee=emp,
            effective_from=start,
            lines=[
                {"component": comps[c], "amount": a}
                for c, a in wanted.items()
                if a or c == "BASIC"
            ],
            currency=currency,
            notes="From Employee Details sheet",
            close_previous=False,
        )
        return "created"

    current = {
        line.component.code: line
        for line in open_st.lines.select_related("component")
    }
    if all(
        (current[c].amount if c in current else Decimal("0.00")) == a
        for c, a in wanted.items()
    ):
        return "unchanged"

    if open_st.effective_from >= effective_from:
        # The open revision already starts on/after the new date: correct it.
        for code, amount in wanted.items():
            line = current.get(code)
            if line:
                if amount or code == "BASIC":
                    line.amount = amount
                    line.save(update_fields=["amount"])
                else:
                    line.delete()
            elif amount:
                SalaryStructureLine.objects.create(
                    structure=open_st, component=comps[code], amount=amount
                )
        return "updated"

    # Keep any other heads (e.g. Extra Allow) and replace the four from the sheet.
    lines = [
        {"component": line.component, "amount": line.amount, "percent": line.percent}
        for code, line in current.items()
        if code not in wanted
    ]
    lines += [
        {"component": comps[c], "amount": a} for c, a in wanted.items() if a or c == "BASIC"
    ]
    create_structure(
        employee=emp,
        effective_from=effective_from,
        lines=lines,
        currency=open_st.currency or currency,
        notes="Revised from Employee Details sheet",
    )
    return "revised"


@transaction.atomic
def apply_rows(rows, specs, *, effective_from: date, currency: str = "AED") -> Counter:
    """Write all error-free rows. Raises if anything fails, saving nothing."""
    stats = Counter()
    comps = _ensure_components()
    used = {k for r in rows if not r.errors for k, v in r.attributes.items() if v}
    defs, stats["fields_created"] = _ensure_attribute_definitions(
        [s for s in specs if s.key in used]
    )
    divisions = _master_lookup(Division)
    departments = _master_lookup(Department)
    positions = _master_lookup(Position)
    banks = {_key(b.code): b for b in Bank.objects.all()}
    banks.update({_key(b.description): b for b in Bank.objects.all()})
    bio_owner = {
        e.biometric_id.upper(): e.employee_code.upper()
        for e in Employee.objects.exclude(biometric_id="")
    }

    for row in rows:
        if row.errors:
            stats["skipped"] += 1
            continue
        d = row.data
        division = _get_or_create_master(Division, divisions, _clean(d.get("division")))
        department = _get_or_create_master(
            Department, departments, _clean(d.get("department")), division=division
        )
        position = _get_or_create_master(Position, positions, _clean(d.get("position")))
        bank_name = _clean(d.get("bank")).upper()
        bank = banks.get(_key(bank_name)) if bank_name else None
        if bank_name and bank is None:
            bank = Bank.objects.create(code=bank_name[:32], description=bank_name)
            banks[_key(bank_name)] = bank
            stats["banks_created"] += 1

        emp = Employee.objects.filter(employee_code__iexact=row.code).first()
        is_new = emp is None
        if is_new:
            emp = Employee(employee_code=row.code, status=Employee.Status.ACTIVE)
        if not emp.biometric_id:
            bio = biometric_from_code(row.code)
            owner = bio_owner.get(bio.upper()) if bio else None
            if bio and (owner is None or owner == row.code):
                emp.biometric_id = bio
                bio_owner[bio.upper()] = row.code
            elif bio:
                row.errors.append(f"machine ID {bio} already used by {owner}; left blank")
        emp.first_name = row.first_name
        emp.last_name = row.last_name
        emp.date_of_joining = row.joined
        emp.division = division
        emp.department = department
        emp.position = position
        emp.bank = bank
        phone = _as_phone(d.get("mobile_no"))
        if phone:
            emp.phone = phone
            emp.phone_country_code = PHONE_COUNTRY_CODE
        emp.save()

        checklist, _ = OnboardingChecklist.objects.get_or_create(employee=emp)
        if bank and not checklist.bank_done:
            checklist.bank_done = True
            checklist.save(update_fields=["bank_done", "updated_at"])
        stats["created" if is_new else "updated"] += 1

        for key, value in row.attributes.items():
            if value and key in defs:
                EmployeeAttributeValue.objects.update_or_create(
                    employee=emp, definition=defs[key], defaults={"value": value}
                )

        stats["salary_" + _sync_salary(emp, row, comps, effective_from, currency)] += 1
    return stats
