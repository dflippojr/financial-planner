from django.db import migrations, models


class Migration(migrations.Migration):
    """Where a refund's category came from before its link, and a leg's at the mark (#1071, #1091).

    An empty source means unknown. Links and marked pairs from before this
    migration stay that way: nothing is filled in or guessed. The previous
    release can still write both tables. Reversing drops the columns only.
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
        migrations.AddField(
            model_name="transferpair",
            name="leg_a_category_source_at_mark",
            field=models.CharField(blank=True, max_length=9, null=True),
        ),
        migrations.AddField(
            model_name="transferpair",
            name="leg_b_category_source_at_mark",
            field=models.CharField(blank=True, max_length=9, null=True),
        ),
    ]
