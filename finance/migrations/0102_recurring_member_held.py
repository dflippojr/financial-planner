from django.db import migrations, models


class Migration(migrations.Migration):
    """Record which of a confirmed series' charges it holds while they do not count.

    Existing rows get False; the next refresh marks the ones it holds.
    Reversing drops the column and keeps every row.
    """

    dependencies = [
        ("finance", "0101_recurring_series_name_typed"),
    ]

    operations = [
        migrations.AddField(
            model_name="recurringseriesmember",
            name="held",
            field=models.BooleanField(default=False),
        ),
    ]
