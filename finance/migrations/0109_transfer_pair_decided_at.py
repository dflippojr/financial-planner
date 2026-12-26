from django.db import migrations, models


class Migration(migrations.Migration):
    """When a member last confirmed or restored a transfer pair (#1067).

    Stored pairs keep an empty time: it is not known, and nothing is guessed.
    The previous release neither reads nor needs the column. Reversing drops it only.
    """

    dependencies = [
        ("finance", "0108_lost_replacement_own_private_item"),
    ]

    operations = [
        migrations.AddField(
            model_name="transferpair",
            name="decided_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
