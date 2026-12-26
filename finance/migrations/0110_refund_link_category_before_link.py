from django.db import migrations, models


class Migration(migrations.Migration):
    """The refund's own category that its purchase's replaced, and where it came from (#1091).

    A source of null means unknown; an empty one means the refund had no category.
    Links from before this migration stay null: nothing is filled in or guessed.
    The previous release can still write the table. Reversing drops the two
    columns only.
    """

    dependencies = [
        ("finance", "0109_transfer_pair_decided_at"),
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
