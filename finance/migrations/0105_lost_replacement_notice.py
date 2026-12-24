import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """A new, empty table: planned items whose bill a refresh removed, until the member is told.

    No existing row is read or changed, so links lost before this get no
    notice. Reversing drops the table and the notices still waiting.
    """

    dependencies = [
        ("finance", "0104_recurring_series_note_household"),
    ]

    operations = [
        migrations.CreateModel(
            name="LostReplacementNotice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "person",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="lost_replacement_notices", to="finance.person",
                    ),
                ),
                (
                    "planned_item",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="lost_replacement_notices", to="finance.planneditem",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("person", "planned_item"), name="lost_replacement_notice_unique"),
                ],
            },
        ),
    ]
