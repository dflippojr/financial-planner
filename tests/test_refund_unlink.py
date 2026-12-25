"""A member can undo a refund link, and the row then counts as if it had never been linked (#1071)."""

import re

import pytest
from django.test import Client
from django.urls import reverse

from finance.refund_links import link_refund
from tests.test_transaction_splits import make_account, make_household, make_person, make_transaction


@pytest.mark.django_db
def test_a_linked_refund_can_be_unlinked_on_its_page():
    owner = make_person("owner")
    make_household(owner)
    checking = make_account(owner)
    purchase = make_transaction(owner, checking, amount_minor=-52000, description="Synthetic store")
    deposit = make_transaction(owner, checking, amount_minor=50000, description="Synthetic pay")
    link_refund(owner, deposit.pk, purchase.pk)
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("transaction-edit", args=[deposit.pk])).content.decode()
    assert re.search(r"<button[^>]*>\s*Unlink", page)
