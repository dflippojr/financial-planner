import finance.models
from django.db import migrations, models


class Migration(migrations.Migration):
    """Additive (#1116): the rows each file import left out because SimpleFIN had supplied them.

    Existing batches get null, meaning unknown: their files were discarded.
    Batches committed from here on store an object.
    """

    dependencies = [
        ('finance', '0111_fund_entry_by_app'),
    ]

    operations = [
        migrations.AddField(
            model_name='importbatch',
            name='simplefin_duplicates',
            field=models.JSONField(blank=True, null=True, validators=[finance.models.validate_json_object]),
        ),
        # State only: batches created from now on default to an empty object.
        migrations.AlterField(
            model_name='importbatch',
            name='simplefin_duplicates',
            field=models.JSONField(blank=True, default=dict, null=True, validators=[finance.models.validate_json_object]),
        ),
    ]
