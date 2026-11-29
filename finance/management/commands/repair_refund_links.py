"""Repair refund links left stale by earlier account shares (#620)."""

from finance.audit_commands import AuditedCommand
from finance.refund_links import repair_shared_account_refund_links


class Command(AuditedCommand):
    audit_operation = "repair_refund_links"
    help = "Reapply refund link rules for all shared accounts (idempotent; run in a maintenance window)."

    def handle(self, *args, **options):
        ambiguous = repair_shared_account_refund_links()
        self.stdout.write(self.style.SUCCESS("Shared-account refund links repaired."))
        self.stdout.write(f"Ambiguous historical refunds left as income: {ambiguous}.")
