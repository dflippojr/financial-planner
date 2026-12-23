import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Record the household a recurring series' note was saved for.

    Existing notes start without a household; saving the note again sets it.
    Reversing drops the column and keeps every row.
    """

    dependencies = [
        ("finance", "0103_remove_dismissed_series_without_charges"),
    ]

    operations = [
        migrations.AddField(
            model_name="recurringseries",
            name="note_household",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="+", to="finance.household",
            ),
        ),
    ]
