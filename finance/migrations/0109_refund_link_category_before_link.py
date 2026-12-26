from django.db import migrations, models


class Migration(migrations.Migration):
    """The category a refund had before its link, and where it came from (#1091).

    An empty source means unknown. Links from before this migration stay that
    way: nothing is filled in or guessed. The previous release can still write
    the table. Reversing drops the two columns only.
    """

    dependencies = [
        ("finance", "0108_lost_replacement_own_private_item"),
    ]

    operations = [
        migrations.AddField(
            model_name="refundlink",
            name="category_id_before_link",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="refundlink",
            name="category_source_before_link",
            field=models.CharField(blank=True, max_length=9, null=True),
        ),
    ]
