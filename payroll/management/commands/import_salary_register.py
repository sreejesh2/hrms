from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from payroll.register_import import import_register, read_register


class Command(BaseCommand):
    help = (
        "Load a month paid outside Day Pay from its salary register (.xlsx/.csv) "
        "as a locked payroll period with the register's exact figures."
    )

    def add_arguments(self, parser):
        parser.add_argument("path", help="Register sheet (.xlsx or .csv)")
        parser.add_argument("--year", type=int, required=True)
        parser.add_argument("--month", type=int, required=True)
        parser.add_argument(
            "--replace",
            action="store_true",
            help="Overwrite payslips of an unlocked period that already has some.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Check only, save nothing.")

    def handle(self, *args, path, year, month, replace, dry_run, **opts):
        try:
            rows, file_errors = read_register(path)
        except FileNotFoundError as exc:
            raise CommandError(f"File not found: {path}") from exc
        if file_errors:
            raise CommandError("; ".join(file_errors))
        try:
            with transaction.atomic():
                stats = import_register(rows, year=year, month=month, replace=replace)
                if dry_run:
                    transaction.set_rollback(True)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        for r in rows:
            for msg in r.warnings:
                self.stdout.write(self.style.WARNING(f"{r.code}: {msg}"))
        period = stats["period"]
        self.stdout.write(
            f"Period {period.short_label} ({period.start_date} to {period.end_date}), locked\n"
            f"Payslips: {stats['payslips']}  Gross: {stats['gross']:,.2f}  Net: {stats['net']:,.2f}\n"
            f"Employees created (not in Day Pay): {stats['employees_created']}"
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run: nothing was saved."))
        else:
            self.stdout.write(self.style.SUCCESS("Register imported."))
