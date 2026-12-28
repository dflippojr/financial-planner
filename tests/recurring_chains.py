"""Watches the rule that no stored bill takes two chains that ran side by side (#1104), for tests and for the comparison."""

from collections import defaultdict
from contextlib import contextmanager
from itertools import combinations
from unittest.mock import patch

from finance import recurring_services
from finance.models import RecurringSeriesMember, Transaction


def _overlap(rows, others):
    """Whether the times of two groups of charges overlap. On purpose not the code's own function."""
    days, other_days = ([row.transaction_date for row in group] for group in (rows, others))
    return bool(days and other_days) and max(min(days), min(other_days)) <= min(max(days), max(other_days))


@contextmanager
def chains_taken_side_by_side():
    """The list of each bill and the two chains it took side by side in one refresh, though no exception allows it.

    A bill takes a chain when it had only a part of the chain's charges, or none. The exceptions: before the
    refresh it held charges of both chains side by side already, or it held one that a member added by hand.
    All chains of a refresh count together, however they reached the bill.
    """
    found, before, taken = [], {}, defaultdict(list)
    write, store = recurring_services._write_detected, recurring_services._apply_detection

    def refresh(person, *args, **kwargs):
        before.clear()
        taken.clear()
        for pk, charge, source in RecurringSeriesMember.objects.filter(series__person=person).values_list(
            "series_id", "transaction_id", "source"
        ):
            before.setdefault(pk, {})[charge] = source
        result = write(person, *args, **kwargs)
        for pk, chains in taken.items():
            held = before.get(pk, {})
            if RecurringSeriesMember.Source.MANUAL in held.values():
                continue
            rows = [list(Transaction.objects.filter(pk__in=chain).order_by("transaction_date", "pk")) for chain in chains]
            new = [chain for chain in rows if any(row.pk not in held for row in chain)]
            found.extend(
                (pk, [[f"{row.transaction_date:%m-%d} {row.amount_minor / -100:.2f}" for row in chain] for chain in pair])
                for pair in combinations(new, 2)
                if _overlap(*pair) and not _overlap(*([row for row in chain if row.pk in held] for chain in pair))
            )
        return result

    def apply(series, detected, **kwargs):
        taken[series.pk].extend(item.transaction_ids for item in recurring_services._detected_items(detected))
        return store(series, detected, **kwargs)

    with patch.multiple(recurring_services, _write_detected=refresh, _apply_detection=apply):
        yield found
