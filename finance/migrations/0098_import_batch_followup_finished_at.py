from django.db import migrations, models
from django.db.models import F


def mark_existing_batches_finished(apps, schema_editor):
    """Every batch that exists now counts as finished, at the time it was imported.

    The daily pass completes only batches whose follow-up never finished, so
    this keeps it from rerunning transfer matching and rules over history.
    """
    apps.get_model("finance", "ImportBatch").objects.update(followup_finished_at=F("imported_at"))


class Migration(migrations.Migration):
    """Additive (#954): when each import batch's follow-up finished.

    The follow-up after a file import or manual entry (transfer matching,
    rules, suggestions and alerts) runs after the rows commit. A null value
    means it has not finished, so the next import into the account or the
    daily pass runs it. Every existing batch, of every source and state, is
    marked finished at its own imported_at, so no history is reprocessed.
    followup_pending_ids (null on every existing batch) names the rows a
    reopened batch still owes the follow-up. No row is added or deleted.
    Rolling back drops both columns.
    """

    dependencies = [
        ('finance', '0096_deleted_refund_provenance'),
    ]

    operations = [
        migrations.AddField(
            model_name='importbatch',
            name='followup_finished_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(mark_existing_batches_finished, migrations.RunPython.noop),
        migrations.AddField(
            model_name='importbatch',
            name='followup_pending_ids',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
