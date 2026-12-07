r"""Load HR data files from the server's import folder (run by install / update).

The files hold passport, Emirates ID, IBAN and salary data, so they are never
part of the code or git. They live on the server only, next to the app:

    Windows  C:\DayPay\import\        Linux  /opt/daypay/import/
    (or the folder in the DAYPAY_IMPORT_DIR environment variable)

    import/employee-details.xlsx     → import_employee_details
    import/registers/YYYY-MM.xlsx    → import_salary_register (month already paid)

Each file is loaded once: its checksum is remembered, so an update with the
same file does nothing and changes HR made in Day Pay are not overwritten.
A changed employee sheet is loaded again. A register month that is already
locked, or that Day Pay has calculated itself, is left alone.
"""

import hashlib
import os
import re
from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from setup.models import DataImport

REGISTER_NAME = re.compile(r"^(\d{4})-(\d{2})\.(xlsx|csv)$", re.I)


def default_folder() -> Path:
    custom = os.getenv("DAYPAY_IMPORT_DIR", "").strip()
    return Path(custom) if custom else Path(settings.BASE_DIR).parent / "import"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Command(BaseCommand):
    help = "Load new or changed HR data files from the server's import folder."

    def add_arguments(self, parser):
        parser.add_argument("--dir", help=f"Folder to read (default: {default_folder()})")
        parser.add_argument(
            "--force", action="store_true", help="Load files even if loaded before."
        )

    def handle(self, *args, dir=None, force=False, **opts):
        folder = Path(dir) if dir else default_folder()
        if not folder.is_dir():
            self.stdout.write(f"No import folder ({folder}): nothing to import.")
            return
        done = {d.name: d for d in DataImport.objects.all()}

        def fresh(name, path):
            digest = _sha256(path)
            seen = done.get(name)
            return digest, force or seen is None or seen.sha256 != digest

        def remember(name, digest, summary):
            DataImport.objects.update_or_create(
                name=name, defaults={"sha256": digest, "summary": summary[:255]}
            )

        sheet = folder / "employee-details.xlsx"
        if sheet.is_file():
            digest, new = fresh(sheet.name, sheet)
            if new:
                self._employees(sheet, digest, remember)
            else:
                self.stdout.write(f"{sheet.name}: already loaded")

        reg_dir = folder / "registers"
        for path in sorted(reg_dir.iterdir()) if reg_dir.is_dir() else []:
            m = REGISTER_NAME.match(path.name)
            if not m:
                continue
            name = f"registers/{path.name}"
            digest, new = fresh(name, path)
            if not new:
                self.stdout.write(f"{name}: already loaded")
                continue
            self._register(path, name, int(m[1]), int(m[2]), digest, remember)

    def _employees(self, path, digest, remember):
        from people.details_import import apply_rows, read_workbook

        rows, specs, errors = read_workbook(path)
        if errors:
            self.stdout.write(self.style.ERROR(f"{path.name}: {'; '.join(errors)}"))
            return
        self.stdout.write(f"{path.name}: loading {len(rows)} employees")
        with transaction.atomic():
            stats = apply_rows(rows, specs, effective_from=date.today().replace(day=1))
            summary = (
                f"{stats['created']} created, {stats['updated']} updated, "
                f"{stats['skipped']} skipped"
            )
            remember(path.name, digest, summary)
        for r in rows:
            for msg in r.errors:
                self.stdout.write(self.style.WARNING(f"  row {r.line} {r.code}: {msg}"))
        self.stdout.write(self.style.SUCCESS(f"{path.name}: employees {summary}"))

    def _register(self, path, name, year, month, digest, remember):
        from payroll.models import PayrollPeriod
        from payroll.register_import import import_register, read_register

        period = PayrollPeriod.objects.filter(year=year, month=month).first()
        if period and (period.is_locked or period.payslips.exists()):
            state = "locked" if period.is_locked else "already calculated in Day Pay"
            self.stdout.write(f"{name}: {year}-{month:02d} is {state}; left as it is")
            remember(name, digest, f"skipped: period {state}")
            return
        rows, errors = read_register(path)
        if errors:
            self.stdout.write(self.style.ERROR(f"{name}: {'; '.join(errors)}"))
            return
        try:
            with transaction.atomic():
                stats = import_register(rows, year=year, month=month)
                summary = f"{stats['payslips']} payslips, net {stats['net']:,.2f}, locked"
                remember(name, digest, summary)
        except ValueError as exc:
            self.stdout.write(self.style.ERROR(f"{name}: {exc}"))
            return
        self.stdout.write(self.style.SUCCESS(f"{name}: {summary}"))
