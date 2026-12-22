from django.db import migrations, models


class Migration(migrations.Migration):
    """Record whether a member typed a recurring series' name.

    Existing rows get False: their name counts as taken from their charges,
    so a later refresh or charge loss may replace it. Reversing drops the
    column and keeps every row.
    """

    dependencies = [
        ("finance", "0101_remove_confirmed_series_without_charges"),
    ]

    operations = [
        migrations.AddField(
            model_name="recurringseries",
            name="name_typed",
            field=models.BooleanField(default=False),
        ),
    ]
