"""One definition of a household bill, shared by the Recurring page, cancel and the projection.

Members may each confirm their own series for the same household bill. Series
belong to one bill when shared charges link them, directly or through a third
series, so a charge is one bill whatever name or cadence each member gave it.
A copy whose charges a sync replaced links through their replacements, when it
is certain which those are (`group_bills`). The copy with the latest eligible
charge holds the current price and schedule, then the lowest id. Everything
here is grouping and eligibility; the page keeps its own presentation, and
detection stays in `recurring_services`.
"""

from collections import Counter, defaultdict

from django.db.models import Exists, OuterRef, Q

from .imported_values import imported_values
from .ledger_counting import exclusion_exists_for
from .merchant_keys import merchant_key
from .models import (
    Account,
    ImportBatch,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
    TransactionCorrectionHistory,
)


def eligible_bill_charges(principal, *, household_only=True):
    """Charges that count as a bill's history: the ones the actual cash flow counts.

    Active cash-flow charges on live accounts the viewer can see, leaving out
    confirmed transfer legs, so a transfer or an archived account's charge never
    sets a bill's last date or ranks its copies. `household_only` judges
    transfer pairs by their household legs, so every member gets one answer.
    """
    return (
        Transaction.objects.visible_to(principal)
        .filter(
            status=Transaction.Status.ACTIVE,
            kind=Transaction.Kind.CASH_FLOW,
            account__status=Account.Status.ACTIVE,
            account__archived_at__isnull=True,
        )
        .annotate(_excluded=exclusion_exists_for(principal, household_only=household_only))
        .filter(_excluded=False)
    )


def household_only_ids(queryset):
    """The pks in `queryset` whose stored charges all sit in household accounts.

    Only such a series joins a household bill: a private history never links
    bills. Read from every stored membership, not a caller's prefetch, which
    may hold only some of a series' charges, so the page, the alerts and the
    dismissals agree on which copies are household bills.
    """
    outside = RecurringSeriesMember.objects.filter(series_id=OuterRef("pk")).exclude(
        transaction__account__scope=Account.Scope.HOUSEHOLD
    )
    return set(queryset.exclude(Exists(outside)).values_list("pk", flat=True))


def stored_charge_ids(series_ids):
    """Each series' stored charge ids, as {series id: set of transaction ids}."""
    charges = {pk: set() for pk in series_ids}
    rows = RecurringSeriesMember.objects.filter(series_id__in=list(series_ids)).values_list(
        "series_id", "transaction_id"
    )
    for series_id, transaction_id in rows:
        charges[series_id].add(transaction_id)
    return charges


def _same_day_rows(charge_ids):
    """The replaced charges among `charge_ids`, and every row a sync could have paired with them.

    Returns ({file row id: (its purchase, its merchant)}, {purchase: (file rows, SimpleFIN rows)}).
    A purchase is an account, imported day and imported amount; its rows are
    {row id: merchant}.
    """
    replaced = Transaction.objects.filter(pk__in=charge_ids, retired_by__isnull=False)
    held = dict(replaced.values_list("pk", "account_id"))
    if not held:
        return {}, {}
    accounts, days = set(held.values()), set(replaced.values_list("provisional_day", flat=True))
    redated = TransactionCorrectionHistory.objects.filter(
        transaction__account__in=accounts, field_name=TransactionCorrectionHistory.Field.TRANSACTION_DATE
    ).values("transaction_id")
    rows = Transaction.objects.filter(
        (Q(provisional_day__in=days) & (Q(status=Transaction.Status.ACTIVE) | Q(retired_by__isnull=False)))
        | (
            Q(status=Transaction.Status.ACTIVE, import_batch__source=ImportBatch.Source.SIMPLEFIN)
            & (Q(transaction_date__in=days) | Q(pk__in=redated))
        ),
        account__in=accounts,
    )
    imported = imported_values(rows)
    charges, purchases = {}, defaultdict(lambda: ({}, {}))
    for pk, account_id, file_day, day, amount, description in rows.values_list(
        "pk", "account_id", "provisional_day", "transaction_date", "amount_minor", "description"
    ):
        purchase = (account_id, file_day or imported.day(pk, day), imported.amount(pk, amount))
        merchant = merchant_key(description)
        purchases[purchase][file_day is None][pk] = merchant
        if pk in held:
            charges[pk] = (purchase, merchant)
    return charges, purchases


def _certain(charges, purchases):
    found = {}
    for pk, (purchase, merchant) in charges.items():
        file_rows, synced = ([row for row, name in side.items() if name == merchant] for side in purchases[purchase])
        if merchant and len(file_rows) == len(synced) == 1:
            found[pk] = synced[0]
    return found


def certain_replacements(charge_ids):
    """The SimpleFIN row that is the same purchase as each replaced charge, as {file row id: SimpleFIN row id}.

    A sync pairs file rows with SimpleFIN rows by account, day and amount, so
    `retired_by` can name another merchant's purchase of that day and price.
    The same purchase is the one SimpleFIN row with the file row's account,
    imported day, imported amount and merchant, when only one file row has
    them too. Under another name nothing tells a purchase from a different
    one, so it is never certain. A charge without an entry is not certain.
    """
    return _certain(*_same_day_rows(charge_ids))


def own_replacements(charge_ids):
    """The rows one stored copy may take for its replaced charges, as {file row id: SimpleFIN row id}.

    `charge_ids` are the copy's charges. It takes the certain rows, and those
    of a bill that SimpleFIN seems to have renamed: apart from certain pairs,
    the file and SimpleFIN each name one merchant for the charge's day and
    amount; the file never uses the new name on that account and SimpleFIN
    never uses the old one; and one new name stands for more than half of the
    copy's replaced charges. That is enough to keep a member's answer on their
    own bill, never to link two.
    """
    charges, purchases = _same_day_rows(charge_ids)
    found = _certain(charges, purchases)
    paired_with = dict(Transaction.objects.filter(pk__in=charges).values_list("pk", "retired_by_id"))
    renamed = {}
    for pk, (purchase, merchant) in charges.items():
        file_names, synced_names = (Counter(side.values()) for side in purchases[purchase])
        paired = {name for name in file_names if name and file_names[name] == synced_names[name] == 1}
        new_names = synced_names.keys() - paired
        if file_names.keys() - paired == {merchant} and len(new_names) == 1:
            new_name = purchases[purchase][1].get(paired_with[pk])
            replacement_id = paired_with[pk] if new_name in new_names else _only_row(purchases[purchase][1], new_names)
            if replacement_id is not None:
                renamed[pk] = (purchase[0], merchant, replacement_id, *new_names)
    if not renamed:
        return found
    (name, count), *_rest = Counter(new_name for *_row, new_name in renamed.values()).most_common(1)
    if 2 * count <= len(charges):
        return found
    rows = Transaction.objects.filter(account__in={account_id for account_id, *_row in renamed.values()})
    fed = Q(import_batch__source=ImportBatch.Source.SIMPLEFIN)
    in_feed = _merchants(rows.filter(fed, status=Transaction.Status.ACTIVE))
    in_file = _merchants(rows.exclude(fed).filter(Q(status=Transaction.Status.ACTIVE) | Q(retired_by__isnull=False)))
    for pk, (account_id, merchant, replacement_id, new_name) in renamed.items():
        if new_name == name and (account_id, merchant) not in in_feed and (account_id, new_name) not in in_file:
            found[pk] = replacement_id
    return found


def _only_row(rows, names):
    """The one row among `rows` ({row id: merchant}) with one of `names`, or None."""
    ids = [pk for pk, name in rows.items() if name in names]
    return ids[0] if len(ids) == 1 else None


def _merchants(rows):
    """The merchants that `rows` name, as {(account id, merchant)}."""
    named = rows.order_by().values_list("account_id", "description").distinct()
    return {(account_id, merchant_key(description)) for account_id, description in named}


def group_bills(series_ids):
    """Split series ids into bills: lists of ids linked by shared charges, in input order.

    One charge that both hold links two series. A sync replaces a file's
    charges with SimpleFIN's rows and brings only the syncing member's copy up
    to date. A copy that still holds replaced charges counts them as their
    certain replacements, and links to a series when the charges they then
    share are more than half of each one's (#1084). One is not enough: two
    bills of one merchant can share a day and a price once, and detection can
    put two bills into one series. A charge that the copy's member may not
    know yet does not count against the link, because the same sync can bring
    many new ones: it is outside the days of the copy's own charges, and no
    other bill of that member holds it.
    """
    charges_by_series = stored_charge_ids(series_ids)
    parent = {pk: pk for pk in charges_by_series}

    def find(pk):
        while parent[pk] != pk:
            parent[pk] = parent[parent[pk]]
            pk = parent[pk]
        return pk

    holders = defaultdict(list)
    for pk, charge_ids in charges_by_series.items():
        for charge_id in charge_ids:
            holders[charge_id].append(pk)
    for first, *others in holders.values():
        for pk in others:
            parent[find(pk)] = find(first)
    replacements = certain_replacements(holders)
    if not replacements:
        return _bills(charges_by_series, find)
    days = dict(Transaction.objects.filter(pk__in=holders).values_list("pk", "transaction_date"))
    person_of = dict(RecurringSeries.objects.filter(pk__in=charges_by_series).values_list("pk", "person_id"))
    held = defaultdict(set)
    for pk, charge_ids in charges_by_series.items():
        held[person_of[pk]] |= {replacements.get(charge_id, charge_id) for charge_id in charge_ids}
    for pk, charge_ids in charges_by_series.items():
        agreeing = Counter(
            other
            for charge_id in charge_ids & replacements.keys()
            for other in holders.get(replacements[charge_id], ())
        )
        if not agreeing:
            continue
        own_days = sorted(days[charge_id] for charge_id in charge_ids)
        for other, count in agreeing.items():
            known = [
                charge_id for charge_id in charges_by_series[other]
                if own_days[0] <= days[charge_id] <= own_days[-1] or charge_id in held[person_of[pk]]
            ]
            if 2 * count > max(len(charge_ids), len(known)):
                parent[find(other)] = find(pk)
    return _bills(charges_by_series, find)


def _bills(series_ids, find):
    """`series_ids` as lists with one root, in input order."""
    bills = defaultdict(list)
    for pk in series_ids:
        bills[find(pk)].append(pk)
    return list(bills.values())


def choose_copy(copies, latest_ordinal):
    """The copy holding the current price: latest eligible charge, then lowest id.

    `latest_ordinal` maps a series id to the ordinal of its last eligible
    charge; a copy with none ranks last.
    """
    return min(copies, key=lambda series: (-latest_ordinal.get(series.pk, 0), series.pk))


def charges_in(queryset, series_ids):
    """`queryset` narrowed to charges stored on any of `series_ids`."""
    return queryset.filter(
        Exists(
            RecurringSeriesMember.objects.filter(series_id__in=list(series_ids), transaction_id=OuterRef("pk"))
        )
    )
