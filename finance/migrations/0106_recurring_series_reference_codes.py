import re
from collections import Counter

from django.db import migrations

MERCHANT_KEY_MAX_LENGTH = 200
# Frozen copies of recurring_services.SHARED_WORDS and its two lengths as of this migration.
SHARED_WORDS = frozenset(
    """
    the and for with from via new www com net org http https
    ach atm pos pin web tel ppd ccd eft wire bank card cards debit credit check checkcard chkcard visa mastercard amex
    discover purchase purchases payment payments paymt pymt pmt pmts pay paid autopay epay billpay bill bills billing
    recurring subscription subscriptions subscr membership member monthly annual online mobile digital direct deposit
    withdrawal withdrawl transfer transfers xfer electronic external internal preauthorized authorized authorization
    auth pending posted contactless tap signature charge charges fee fees refund return order orders invoice inv
    ref reference number num trace conf confirmation trans tran transaction trn txn terminal
    paypal venmo zelle cash cashapp square stripe toast tst shopify klarna affirm afterpay clover sumup
    zettle izettle worldpay adyen paddle fastspring sezzle doordash grubhub postmates
    sale sales purch acct account checking savings debitcard hold
    jan feb mar apr may jun jul aug sep sept oct nov dec
    inc llc ltd corp company intl international usa
    store stores shop shops shopping market markets marketplace mart outlet cafe coffee bar grill restaurant kitchen
    pizza deli food foods gas fuel station hotel motel inn gym fitness club studio studios salon spa pharmacy
    parking garage car auto wash service services center centre group film films media music video entertainment
    games gaming rental rentals travel tickets hour
    """.split()
)
MIN_MERCHANT_WORD = 3
MIN_REFERENCE_CODE = 4


def _cut(words):
    return " ".join(words)[:MERCHANT_KEY_MAX_LENGTH].rstrip()


def _key_with_codes(description):
    """A frozen copy of recurring_services.merchant_key before this migration, the same as in 0101 and 0103."""
    return _cut(re.findall(r"[a-z]+", description.casefold()))


def _key_without_codes(description):
    """A frozen copy of recurring_services.merchant_key as of this migration."""
    words = []
    merchant_named = False
    for token in re.findall(r"[a-z0-9]+", description.casefold()):
        letters = re.findall(r"[a-z]+", token)
        mixed = bool(letters) and letters != [token]
        if mixed and merchant_named and len(token) >= MIN_REFERENCE_CODE:
            continue
        words += letters
        merchant_named = merchant_named or any(
            len(word) >= MIN_MERCHANT_WORD and word not in SHARED_WORDS for word in letters
        )
    return _cut(words)


def _choice(counts, stored):
    """The most common key; on a tie the stored one, then the one with the earliest charge."""
    most = max(counts.values())
    return stored if counts[stored] == most else next(key for key, count in counts.items() if count == most)


def _count_held(apps, stored, old_key, new_key):
    """New keys of the charges each series holds, counting only charges that carry its stored merchant."""
    counts = {}
    rows = (
        apps.get_model("finance", "RecurringSeriesMember")
        .objects.order_by("series_id", "transaction__transaction_date", "transaction_id")
        .values_list("series_id", "transaction__description")
    )
    for pk, description in rows.iterator(chunk_size=2000):
        found = counts.setdefault(pk, Counter())
        if old_key(description) == stored[pk]:
            found[new_key(description)] += 1
    return counts


def _count_own(apps, owner_id, wanted, old_key, new_key):
    """New keys of the owner's own charges by old key, for series with no charges left.

    Own accounts are those 0101 judged by: owned and kept, so not co-owned.
    A charge's earlier descriptions count only for a merchant no current one carries.
    """
    own = apps.get_model("finance", "Transaction").objects.filter(account__owner_id=owner_id).exclude(
        account__share_mode="co_owned"
    )
    history = apps.get_model("finance", "TransactionCorrectionHistory").objects.filter(
        field_name="description", transaction__in=own
    )
    found = {}
    for descriptions in (
        own.order_by("transaction_date", "pk").values_list("description", flat=True),
        history.order_by("pk").values_list("previous_description", flat=True),
    ):
        missing = wanted - found.keys()
        if not missing:
            break
        for description in descriptions.iterator(chunk_size=2000):
            key = old_key(description)
            if key in missing:
                found.setdefault(key, Counter())[new_key(description)] += 1
    return found


def _rekey(apps, old_key, new_key):
    Series = apps.get_model("finance", "RecurringSeries")
    rows = list(Series.objects.order_by("pk").values_list("pk", "person_id", "merchant_key"))
    stored = {pk: key for pk, _owner, key in rows}
    counts = _count_held(apps, stored, old_key, new_key) if rows else {}
    emptied = {}
    for pk, owner_id, key in rows:
        if pk not in counts and key:
            emptied.setdefault(owner_id, []).append((pk, key))
    for owner_id, series in emptied.items():
        own = _count_own(apps, owner_id, {key for _pk, key in series}, old_key, new_key)
        counts.update((pk, own.get(key)) for pk, key in series)
    changed = 0
    for pk, found in counts.items():
        key = _choice(found, stored[pk]) if found else stored[pk]
        if key != stored[pk]:
            # update() leaves updated_at and every other column alone.
            changed += Series.objects.filter(pk=pk).update(merchant_key=key)
    return changed


def drop_reference_codes(apps, schema_editor):
    """Recompute each stored merchant the way detection now reads descriptions (#925).

    A series takes the merchant its own charges now give, from those that
    carried the stored one, so a merged series keeps the merchant it had. A
    series with no charges is judged by its owner's own charges, and one whose
    stored merchant no charge carries is left alone. Two series may end up
    with one merchant: both stay. Running it again changes nothing.
    """
    print(f"  recurring series merchants recomputed: {_rekey(apps, _key_with_codes, _key_without_codes)}")


def restore_reference_codes(apps, schema_editor):
    """The same with the two readings swapped, so the earlier version still finds each series' charges."""
    print(f"  recurring series merchants restored: {_rekey(apps, _key_without_codes, _key_with_codes)}")


class Migration(migrations.Migration):
    """Data only: recomputes RecurringSeries.merchant_key without reference codes.

    No row is added, merged or deleted and no other column changes. Going back
    recomputes the earlier form from the charges. That is a merchant one of
    the series' charges carries, not always the very one stored before when
    its charges carry several.
    """

    dependencies = [
        ("finance", "0105_lost_replacement_notice"),
    ]

    operations = [
        migrations.RunPython(drop_reference_codes, restore_reference_codes),
    ]
