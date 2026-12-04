"""A browser test's teardown flush waits for the live-server request still in flight (#877).

A browser test ends by closing its pages, but the live server can still be answering a request the
page sent. With in-memory SQLite that request reads through the connection the live server shares
with every request thread, while the flush pytest-django runs after each transactional test uses
the test thread's own connection (see test_live_server_test_thread_writes.py for why a browser
test's thread has one). Shared-cache connections lock whole tables and fail at once rather than
wait, so the flush could fail with "database table is locked", leave the test's rows behind and
break the next test's seed (CI run 47327405636, attempt 1: finance_membersession, then a duplicate
budget).

Here one request holds a read on auth_group, a table the flush empties, until the flush asks for
the request gate; it finishes a moment later, so the flush starts while the request is in flight.
"""

import threading

import pytest
from django.contrib.auth.models import Group

from tests.browser_support import browser  # noqa: F401 - the fixture, so the test thread has its own connection
from tests.test_live_server_test_thread_writes import _ReadingRequest, _shared_connection

pytestmark = pytest.mark.django_db(transaction=True)

# How long the request keeps reading after the flush asks for the gate.
FINISH_AFTER_SECONDS = 0.2


def test_the_teardown_flush_waits_for_a_request_in_flight(live_server, browser, monkeypatch):  # noqa: F811
    _shared_connection(live_server)
    gate = live_server.request_gate
    Group.objects.create(name="SYN readers")
    request = _ReadingRequest(live_server, monkeypatch).__enter__()
    acquire = gate.acquire

    def flush_acquire(timeout=-1):
        # Requests take the gate without a timeout; only the flush passes one.
        if timeout == -1:
            return acquire()
        del gate.acquire
        in_flight = not request.release.is_set()
        threading.Timer(FINISH_AFTER_SECONDS, request.release.set).start()
        taken = acquire(timeout=timeout)
        if not in_flight:
            if taken:
                gate.release()
            pytest.fail("The request ended before the flush began, so the race was not exercised")
        return taken

    # A plain attribute, not monkeypatch: monkeypatch is undone before the flush runs.
    gate.acquire = flush_acquire
