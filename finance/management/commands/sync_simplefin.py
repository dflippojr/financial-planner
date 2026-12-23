import logging
from functools import partial

from finance.audit_commands import AuditedCommand
from finance.audit_operations import journal_run

from finance.audit_services import purge_old_events
from finance.alert_email import notify_after_alert_run
from finance.alert_services import DailyAlertPassIncomplete, run_daily_alert_pass
from finance.csv_import.services import complete_stale_follow_ups
from finance.models import SimpleFinConnection
from finance.pass_isolation import database_unavailable
from finance.simplefin_services import sync_all_connections

logger = logging.getLogger(__name__)


class Command(AuditedCommand):
    audit_operation = "sync_simplefin"
    help = "Sync every enabled SimpleFIN connection, then re-evaluate in-app alerts."

    @notify_after_alert_run
    def handle(self, *args, **options):
        try:
            purged = journal_run("retention_cleanup")(purge_old_events)()
        except Exception as exc:  # The sync and alert pass below must still run (#963).
            if database_unavailable(exc):
                raise  # A lost connection stops the pass and exits the process, as in every step (#513).
            logger.error("Audit retention purge failed (%s); running the sync and alert pass anyway.",
                         type(exc).__name__)
            self.stderr.write("Audit retention purge failed; the sync and alerts still run.")
        else:
            self.stdout.write(f"Purged {purged} expired audit event(s).")
        try:
            self._sync()
        except Exception as exc:  # The alert pass below must still run.
            logger.error("SimpleFIN sync stage failed (%s); running the alert pass anyway.", type(exc).__name__)
            self.stderr.write("SimpleFIN sync stage failed; alerts are still processed.")
        try:
            # Also finishes imports whose follow-up did not finish (#954).
            run_daily_alert_pass(import_follow_ups=partial(complete_stale_follow_ups, logger=logger))
        except DailyAlertPassIncomplete as exc:
            # Every other step ran and the journal records the failure; keep
            # the background lanes up rather than restarting them daily.
            self.stderr.write(f"Some alert pass steps failed: {', '.join(exc.steps)}.")
            return
        self.stdout.write("Processed alerts.")

    def _sync(self):
        if not SimpleFinConnection.objects.exists():
            self.stdout.write("No SimpleFIN connections.")
            return
        attempted = sync_all_connections()
        self.stdout.write(self.style.SUCCESS(f"Attempted SimpleFIN sync for {attempted} connection(s)."))
