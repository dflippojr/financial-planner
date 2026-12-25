from django.db import migrations, models


class Migration(migrations.Migration):
    """Whether a lost-replacement notice is about the member's own private item (#1057).

    Notices already waiting get False: what the item was when its bill went is
    not known, so their text leaves out why. The database holds the default too,
    so the previous release can still write a notice. Reversing drops the column only.
    """

    dependencies = [
        ("finance", "0107_recurring_series_shared_words"),
    ]

    operations = [
        migrations.AddField(
            model_name="lostreplacementnotice",
            name="own_private_item",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
