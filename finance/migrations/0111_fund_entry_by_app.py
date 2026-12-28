from django.db import migrations, models


class Migration(migrations.Migration):
    """Whether the app, not a member, undid a draw-down or took money out of a fund (#1111).

    No backfill: before this release the app never put a draw-down back, so
    every stored entry is rightly "not by the app". The previous release runs on
    this schema: the database fills the column in for its inserts. Reversing
    drops the column, and with it what the app had put back since.
    """

    dependencies = [
        ("finance", "0110_refund_link_category_before_link"),
    ]

    operations = [
        migrations.AddField(
            model_name="fundentry",
            name="by_app",
            field=models.BooleanField(default=False, db_default=False),
        ),
    ]
