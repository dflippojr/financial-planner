import re

from django.db import migrations
from django.db.models import Exists, OuterRef

MERCHANT_KEY_MAX_LENGTH = 200


def _merchant_key(description):
    """A frozen copy of recurring_services.merchant_key as of this migration."""
    tokens = re.sub(r"[^a-z]+", " ", description.casefold()).split()
    return " ".join(tokens)[:MERCHANT_KEY_MAX_LENGTH].rstrip()


def _keys(descriptions, wanted):
    found = set()
    for description in descriptions.distinct().iterator(chunk_size=2000):
        key = _merchant_key(description)
        if key in wanted:
            found.add(key)
    return found


def remove_confirmed_series_without_charges(apps, schema_editor):
    """Delete confirmed series with no charges that were not built from their owner's own.

    Before this change a refresh only made a confirmed series inactive when it
    lost every charge, even when they were another member's (an account
    unshared, archived, emptied of its imports or deleted, or a member leaving
    the household), so it kept a name, amount and note taken from them. The
    member rows are gone, so a row is judged by merchant against its owner's
    own accounts only (those they own and keep, so not co-owned ones): it is
    kept when one of them holds a charge of the same merchant (a cancelled
    bill on the owner's own card), now or before its description was
    corrected, and removed otherwise. Other members' accounts never decide
    it. A series with no merchant is always removed, even one built from the
    owner's own charges, since no description can show it was. Running it
    again finds nothing more to delete.
    """
    RecurringSeries = apps.get_model("finance", "RecurringSeries")
    RecurringSeriesMember = apps.get_model("finance", "RecurringSeriesMember")
    Transaction = apps.get_model("finance", "Transaction")
    TransactionCorrectionHistory = apps.get_model("finance", "TransactionCorrectionHistory")
    has_members = Exists(RecurringSeriesMember.objects.filter(series_id=OuterRef("pk")))
    empty = RecurringSeries.objects.filter(status="confirmed").exclude(has_members).order_by("pk")
    by_owner = {}
    for pk, owner_id, key in empty.values_list("pk", "person_id", "merchant_key"):
        by_owner.setdefault(owner_id, []).append((pk, key))
    removed = []
    for owner_id, rows in by_owner.items():
        # A co-owned account passes to another member when its owner leaves,
        # so only accounts the owner keeps count as their own.
        own = Transaction.objects.filter(account__owner_id=owner_id).exclude(account__share_mode="co_owned")
        # A series with no merchant (built by hand from charges whose
        # descriptions have no letters) has nothing to match, so it goes.
        wanted = {key for _pk, key in rows if key}
        own_keys = _keys(own.values_list("description", flat=True), wanted)
        # A series keeps the merchant it was confirmed under when its charges'
        # descriptions are corrected, so their earlier descriptions count too.
        earlier = TransactionCorrectionHistory.objects.filter(field_name="description", transaction__in=own)
        own_keys |= _keys(earlier.values_list("previous_description", flat=True), wanted - own_keys)
        removed += [pk for pk, key in rows if not key or key not in own_keys]
    count = 0
    if removed:
        # A series that gained charges since it was read keeps them.
        _total, by_model = RecurringSeries.objects.filter(pk__in=removed).exclude(has_members).delete()
        count = by_model.get(RecurringSeries._meta.label, 0)
    print(f"  confirmed recurring series without charges removed: {count}")


class Migration(migrations.Migration):
    """Data only: removes confirmed recurring series left with no charges that
    were not built from their owner's own charges.

    No schema change. Not reversible in data: rolling back keeps the rows
    deleted. Price acknowledgements of a removed series go with it, and a
    planned item that replaced one keeps its own amounts with the link
    cleared.
    """

    dependencies = [
        ("finance", "0099_transaction_provisional"),
    ]

    operations = [
        migrations.RunPython(remove_confirmed_series_without_charges, migrations.RunPython.noop),
    ]
