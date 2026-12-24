"""How an alert names the transaction it is about, and how it follows the purchase to another row (#1034).

An alert stores a link and a dedupe key that hold the transaction's id. When
SimpleFIN's copy replaces a file row the purchase gets a new id, so both must
move. Needs only the models, so alert, report and sync code can all use it.
"""

from django.urls import reverse

from finance.models import Alert


def transaction_link(transaction_id):
    return reverse("transaction-edit", args=[transaction_id])


def large_alert_key(transaction_id):
    return f"large:{transaction_id}"


def move_alerts_to_replacements(pairs):
    """Point every alert about a retired row at the row that replaces it, for every recipient.

    `pairs` are (retired id, replacement id). The replacement is the same
    purchase, so an alert keeps its title and its read state, and the dedupe
    key follows, so the alert step finds the purchase already alerted on.
    """
    replaced = {transaction_link(old): (old, new) for old, new in pairs}
    alerts = list(Alert.objects.filter(link__in=replaced.keys()))
    for alert in alerts:
        old, new = replaced[alert.link]
        alert.link = transaction_link(new)
        if alert.dedupe_key == large_alert_key(old):
            alert.dedupe_key = large_alert_key(new)
    if alerts:
        Alert.objects.bulk_update(alerts, ("link", "dedupe_key"))
