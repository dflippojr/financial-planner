
from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive (#1070, #1100): when a member last answered for a bill's cadence, and last chose one, and what its charges showed then. Existing series get null, nobody did."""

    dependencies = [
        ('finance', '0112_import_batch_simplefin_duplicates'),
    ]

    operations = [
        migrations.AddField(
            model_name='recurringseries',
            name='cadence_answered_on',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='recurringseries',
            name='cadence_chosen_on',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='recurringseries',
            name='cadence_declined',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='recurringseries',
            name='cadence_misfit_from',
            field=models.DateField(blank=True, null=True),
        ),
    ]
