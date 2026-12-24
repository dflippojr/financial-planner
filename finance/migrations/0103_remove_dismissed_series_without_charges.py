import re

from django.db import migrations
from django.db.models import Exists, OuterRef

MERCHANT_KEY_MAX_LENGTH = 200


def _merchant_key(description):
    """A frozen copy of recurring_services.merchant_key, the same as in 0101."""
    tokens = re.sub(r"[^a-z]+", " ", description.casefold()).split()
    return " ".join(tokens)[:MERCHANT_KEY_MAX_LENGTH].rstrip()


def _keys(descriptions, wanted):
    found = set()
    for description in descriptions.distinct().iterator(chunk_size=2000):
        key = _merchant_key(description)
        if key in wanted:
            found.add(key)
    return found


def remove_dismissed_series_without_charges(apps, schema_editor):
    """Delete dismissed series with no charges that were not built from their owner's own.

    0101 did this for confirmed series; the rule is the same. A row is kept
    when an account its owner owns and keeps (so not a co-owned one) holds a
    charge of the same merchant, now or before its description was corrected,
    and removed otherwise. Other members' accounts never decide it, and a
    series with no merchant is always removed. A series that still has charges
    is never touched. Running it again finds nothing more to delete.
    """
    RecurringSeries = apps.get_model("finance", "RecurringSeries")
    RecurringSeriesMember = apps.get_model("finance", "RecurringSeriesMember")
    Transaction = apps.get_model("finance", "Transaction")
    TransactionCorrectionHistory = apps.get_model("finance", "TransactionCorrectionHistory")
    has_members = Exists(RecurringSeriesMember.objects.filter(series_id=OuterRef("pk")))
    empty = RecurringSeries.objects.filter(status="dismissed").exclude(has_members).order_by("pk")
    by_owner = {}
    for pk, owner_id, key in empty.values_list("pk", "person_id", "merchant_key"):
        by_owner.setdefault(owner_id, []).append((pk, key))
    removed = []
    for owner_id, rows in by_owner.items():
        own = Transaction.objects.filter(account__owner_id=owner_id).exclude(account__share_mode="co_owned")
        wanted = {key for _pk, key in rows if key}
        own_keys = _keys(own.values_list("description", flat=True), wanted)
        earlier = TransactionCorrectionHistory.objects.filter(field_name="description", transaction__in=own)
        own_keys |= _keys(earlier.values_list("previous_description", flat=True), wanted - own_keys)
        removed += [pk for pk, key in rows if not key or key not in own_keys]
    count = 0
    if removed:
        # A series that gained charges since it was read keeps them.
        _total, by_model = RecurringSeries.objects.filter(pk__in=removed).exclude(has_members).delete()
        count = by_model.get(RecurringSeries._meta.label, 0)
    print(f"  dismissed recurring series without charges removed: {count}")


class Migration(migrations.Migration):
    """Data only: removes dismissed recurring series left with no charges that
    were not built from their owner's own charges.

    No schema change. Not reversible in data: rolling back keeps the rows
    deleted, and only a backup from before the upgrade has them. Price
    acknowledgements of a removed series go with it, and a planned item that
    replaced one keeps its own amounts with the link cleared.
    """

    dependencies = [
        ("finance", "0102_recurring_series_name_typed"),
    ]

    operations = [
        migrations.RunPython(remove_dismissed_series_without_charges, migrations.RunPython.noop),
    ]
