"""Detection adapter for tests that do not inspect skipped merchants."""

from finance.recurring_services import detect_recurring_series_with_skips


def detect_recurring_series(transactions):
    return detect_recurring_series_with_skips(transactions)[0]
