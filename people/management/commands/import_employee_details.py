from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from people.details_import import apply_rows, read_workbook


class Command(BaseCommand):
    help = (
        "Load employees, personal/visa details, bank and salary structures from the "
        "HR 'Employee Details' Excel sheet. Matched by Emp No; safe to run again."
    )

    def add_arguments(self, parser):
        parser.add_argument("path", help="Path to the .xlsx file")
        parser.add_argument(
            "--effective-from",
            help=(
                "Start date (YYYY-MM-DD) for a salary that changed. Default: first "
                "day of this month. New structures start on the joining date."
            ),
        )
        parser.add_argument("--currency", default="AED")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change, then undo everything.",
        )

    def handle(self, *args, path, effective_from, currency, dry_run, **opts):
        if effective_from:
            try:
                effective = date.fromisoformat(effective_from)
            except ValueError as exc:
                raise CommandError("--effective-from must be YYYY-MM-DD") from exc
        else:
            effective = date.today().replace(day=1)
        try:
            rows, specs, file_errors = read_workbook(path)
        except FileNotFoundError as exc:
            raise CommandError(f"File not found: {path}") from exc
        if file_errors:
            raise CommandError("; ".join(file_errors))

        with transaction.atomic():
            stats = apply_rows(rows, specs, effective_from=effective, currency=currency)
            if dry_run:
                transaction.set_rollback(True)

        for r in rows:
            for msg in r.errors:
                self.stdout.write(self.style.WARNING(f"Row {r.line} {r.code}: {msg}"))
        self.stdout.write(
            f"Rows read: {len(rows)}\n"
            f"Employees created: {stats['created']}, updated: {stats['updated']}, "
            f"skipped (errors): {stats['skipped']}\n"
            f"Salary structures created: {stats['salary_created']}, "
            f"revised from {effective}: {stats['salary_revised']}, "
            f"corrected: {stats['salary_updated']}, unchanged: {stats['salary_unchanged']}\n"
            f"Banks created: {stats['banks_created']}\n"
            f"Profile fields: {len(specs)} in sheet, {stats['fields_created']} new "
            f"({', '.join(s.label for s in specs)})"
        )
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run: nothing was saved."))
        else:
            self.stdout.write(self.style.SUCCESS("Import saved."))
