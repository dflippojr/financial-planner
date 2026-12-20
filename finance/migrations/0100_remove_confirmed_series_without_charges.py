import re

from django.db import migrations
from django.db.models import Q

MERCHANT_KEY_MAX_LENGTH = 200


def _merchant_key(description):
    """A frozen copy of recurring_services.merchant_key as of this migration."""
    tokens = re.sub(r"[^a-z]+", " ", description.casefold()).split()
    return " ".join(tokens)[:MERCHANT_KEY_MAX_LENGTH].rstrip()


def _keys(transactions, wanted):
    found = set()
    for description in transactions.values_list("description", flat=True).distinct().iterator(chunk_size=2000):
        key = _merchant_key(description)
        if key in wanted:
            found.add(key)
    return found


def remove_confirmed_series_without_charges(apps, schema_editor):
    """Delete confirmed series with no charges whose bill is another member's.

    Before this change a refresh only made a confirmed series inactive when
    its charges went out of its owner's sight (an account unshared, or a
    member leaving the household), so it kept a name, amount and note taken
    from charges the owner can no longer see. The member rows are gone, so a
    row is matched by merchant: it is removed when an account its owner can
    no longer see, and that belongs or belonged to their household or one of
    its members, holds a charge of the same merchant. A series emptied only
    of the owner's own charges (a cancelled bill whose charges were deleted)
    is kept. Running it again finds nothing more to delete.
    """
    RecurringSeries = apps.get_model("finance", "RecurringSeries")
    RecurringSeriesMember = apps.get_model("finance", "RecurringSeriesMember")
    Transaction = apps.get_model("finance", "Transaction")
    Account = apps.get_model("finance", "Account")
    Membership = apps.get_model("finance", "Membership")
    empty = (
        RecurringSeries.objects.filter(status="confirmed")
        .exclude(pk__in=RecurringSeriesMember.objects.values("series_id"))
        .order_by("pk")
    )
    by_owner = {}
    for pk, owner_id, key in empty.values_list("pk", "person_id", "merchant_key"):
        by_owner.setdefault(owner_id, []).append((pk, key))
    removed = []
    for owner_id, rows in by_owner.items():
        current = Membership.objects.filter(person_id=owner_id, ended_at__isnull=True).values("household_id")
        visible = Account.objects.filter(
            Q(owner_id=owner_id, scope="private") | Q(scope="household", household_id__in=current)
        ).values("pk")
        ever = list(Membership.objects.filter(person_id=owner_id).values_list("household_id", flat=True))
        housemates = Membership.objects.filter(household_id__in=ever, person__isnull=False).values("person_id")
        out_of_sight = (
            Account.objects.filter(Q(household_id__in=ever) | Q(owner_id__in=housemates))
            .exclude(pk__in=visible)
            .values("pk")
        )
        hidden_keys = _keys(Transaction.objects.filter(account_id__in=out_of_sight), {key for _pk, key in rows})
        removed += [pk for pk, key in rows if key in hidden_keys]
    if removed:
        RecurringSeries.objects.filter(pk__in=removed).delete()
    print(f"  confirmed recurring series without charges removed: {len(removed)}")


class Migration(migrations.Migration):
    """Data only: removes confirmed recurring series left with no charges after
    their charges went out of their owner's sight.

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
