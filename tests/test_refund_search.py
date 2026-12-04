from datetime import date, timedelta
import pytest
from django.test import Client
from django.urls import reverse
from finance.models import Account, RefundLink, Transaction, TransferPair
from finance.splits import split_transaction
from tests.test_categorization import make_person, make_household, make_account, make_transaction

pytestmark = pytest.mark.django_db


def setup_refund():
    owner = make_person('search-owner')
    household = make_household(owner)
    account = make_account(owner)
    refund = make_transaction(owner, account, amount_minor=1234)
    client = Client()
    client.force_login(owner.user)
    return owner, household, account, refund, client


def test_refund_search_caps_newest_results_and_links_purchase():
    owner, _, account, refund, client = setup_refund()
    purchases = [make_transaction(owner, account, description=f'Synthetic shop {i}', transaction_date=date(2026, 1, 1) + timedelta(days=i)) for i in range(30)]
    url = reverse('transaction-edit', args=(refund.pk,))
    initial = client.get(url)
    assert b'Search purchases' in initial.content
    assert b'name="original_part"' not in initial.content
    response = client.get(url, {'refund_search': 'Synthetic shop'})
    assert [p.pk for p in response.context['refund_results']] == [p.pk for p in reversed(purchases[5:])]
    assert b'Synthetic shop 0 ' not in response.content
    selected = client.get(url, {'original': purchases[-1].pk})
    assert str(purchases[-1].pk).encode() in selected.content
    linked = client.post(reverse('transaction-link-refund', args=(refund.pk,)), {'original': purchases[-1].pk})
    assert linked.status_code == 302
    assert RefundLink.objects.get(refund=refund).original_id == purchases[-1].pk
    assert b'Search purchases' not in client.get(url).content


def test_refund_search_filters_amount_account_kind_status_and_visibility():
    owner, household, account, refund, client = setup_refund()
    other = make_person('private-owner')
    from finance.models import Membership
    Membership.objects.create(person=other, household=household)
    private = make_account(other)
    second = make_account(owner)
    match = make_transaction(owner, account, amount_minor=-1234, description='Needle purchase')
    hidden = make_transaction(other, private, amount_minor=-1234, description='Needle private secret')
    make_transaction(owner, second, amount_minor=-1234, description='Needle other account')
    make_transaction(owner, account, amount_minor=-2222, description='Needle wrong amount')
    make_transaction(owner, account, amount_minor=1234, description='Needle inflow')
    make_transaction(owner, account, amount_minor=-1234, description='Needle investment', kind=Transaction.Kind.INVESTMENT_ACTIVITY)
    archived = make_transaction(owner, account, amount_minor=-1234, description='Needle archived')
    from django.utils import timezone
    archived.status = Transaction.Status.ARCHIVED
    archived.archived_at = timezone.now()
    archived.save()
    url = reverse('transaction-edit', args=(refund.pk,))
    response = client.get(url, {'refund_search': 'needle', 'refund_amount': '12.34', 'refund_same_account': 'on'})
    assert [p.pk for p in response.context['refund_results']] == [match.pk]
    for data in [{'refund_search': 'private secret'}, {'original': hidden.pk}, {'original': 'invalid'}, {'refund_search': '', 'refund_amount': 'oops'}]:
        response = client.get(url, data)
        assert b'Needle private secret' not in response.content
    rejected = client.post(reverse('transaction-link-refund', args=(refund.pk,)), {'original': hidden.pk})
    assert rejected.status_code == 200
    assert not RefundLink.objects.filter(refund=refund).exists()


@pytest.mark.parametrize('amount', [-1234, 0])
def test_nonpositive_transaction_has_no_refund_search(amount):
    owner, _, account, _, client = setup_refund()
    purchase = make_transaction(owner, account, amount_minor=amount)
    response = client.get(reverse('transaction-edit', args=(purchase.pk,)))
    assert b'Search purchases' not in response.content
    assert b'name="original"' not in response.content
    assert b'name="original_part"' not in response.content


def test_split_selection_loads_only_selected_purchase_parts():
    owner, household, account, refund, client = setup_refund()
    category = household.categories.get(name='Groceries')
    purchases = [make_transaction(owner, account, amount_minor=-2000, description=f'Synthetic split {i}') for i in range(2)]
    for purchase in purchases:
        split_transaction(owner, purchase.pk, [{'category_id': category.pk, 'amount_minor': -1000}, {'category_id': category.pk, 'amount_minor': -1000}])
    response = client.get(reverse('transaction-edit', args=(refund.pk,)), {'original': purchases[0].pk})
    form = response.context['refund_form']
    assert {p.pk for p in form.fields['original_part'].queryset} == set(purchases[0].splits.values_list('pk', flat=True))
    part = purchases[0].splits.first()
    response = client.post(reverse('transaction-link-refund', args=(refund.pk,)), {'original': purchases[0].pk, 'original_part': part.pk})
    assert response.status_code == 302
    assert RefundLink.objects.get(refund=refund).original_part_id == part.pk


def test_excluded_transfer_has_no_refund_search():
    from finance.ledger_counting import with_transfer_state
    from finance.transfer_pairing import refresh_transfer_pairs
    owner, _, account, refund, client = setup_refund()
    second = make_account(owner, name='Synthetic Savings')
    make_transaction(owner, second, amount_minor=-refund.amount_minor, description='Synthetic transfer out')
    refresh_transfer_pairs(owner)
    refund.refresh_from_db()
    assert with_transfer_state(owner, refund).is_excluded_transfer
    response = client.get(reverse('transaction-edit', args=(refund.pk,)))
    assert b'Search purchases' not in response.content


@pytest.mark.parametrize('paired_type', [Account.Type.SAVINGS, Account.Type.CREDIT_CARD])
def test_excluded_leg_is_never_a_refund_original(paired_type):
    from django.core.exceptions import ValidationError
    from finance.ledger_counting import income_and_spending_totals
    from finance.refund_links import link_refund, REFUND_LINK_RULE
    from finance.transfer_pairing import refresh_transfer_pairs
    owner, _, account, refund, client = setup_refund()
    paired = make_account(owner, name='Synthetic Paired', account_type=paired_type)
    out_leg = make_transaction(owner, account, amount_minor=-50000, description='Synthetic paired transfer out')
    make_transaction(owner, paired, amount_minor=50000, description='Synthetic paired transfer in')
    groceries = make_transaction(owner, account, amount_minor=-10000, description='Synthetic paired groceries')
    refresh_transfer_pairs(owner)
    assert TransferPair.objects.excluding_income_and_spending().filter(leg_a__in=[out_leg]).exists() or (
        TransferPair.objects.excluding_income_and_spending().filter(leg_b__in=[out_leg]).exists()
    )
    before = income_and_spending_totals(owner)
    url = reverse('transaction-edit', args=(refund.pk,))
    results = client.get(url, {'refund_search': 'Synthetic paired'}).context['refund_results']
    assert [p.pk for p in results] == [groceries.pk]
    assert client.get(url, {'original': out_leg.pk}).context['selected_original'] is None
    rejected = client.post(reverse('transaction-link-refund', args=(refund.pk,)), {'original': out_leg.pk})
    assert rejected.status_code == 200
    assert REFUND_LINK_RULE in rejected.content.decode()
    with pytest.raises(ValidationError) as raised:
        link_refund(owner, refund.pk, out_leg.pk)
    assert raised.value.messages == [REFUND_LINK_RULE]
    assert not RefundLink.objects.filter(refund=refund).exists()
    assert income_and_spending_totals(owner) == before


def test_pair_hidden_from_viewer_does_not_block_refund_original():
    from finance.refund_links import link_refund
    from finance.transfer_pairing import refresh_transfer_pairs
    from finance.models import Membership
    owner, household, account, _, _ = setup_refund()
    member = make_person('refund-member')
    Membership.objects.create(person=member, household=household)
    shared = make_account(owner, name='Synthetic Joint', scope=Account.Scope.HOUSEHOLD, household=household)
    private = make_account(owner, name='Synthetic Owner Savings', account_type=Account.Type.SAVINGS)
    out_leg = make_transaction(owner, shared, amount_minor=-50000, description='Synthetic joint transfer out')
    make_transaction(owner, private, amount_minor=50000, description='Synthetic private transfer in')
    refresh_transfer_pairs(owner)
    assert TransferPair.objects.excluding_income_and_spending().exists()
    refund = make_transaction(member, shared, amount_minor=4000, description='Synthetic joint reversal')
    link_refund(member, refund.pk, out_leg.pk)
    assert RefundLink.objects.get(refund=refund).original_id == out_leg.pk


def test_refund_search_and_selection_show_the_amount_once():
    # #857: amount_display already ends in the currency, so the page printed "12.34 USD USD".
    owner, _, account, refund, client = setup_refund()
    purchase = make_transaction(owner, account, amount_minor=-1234, description='Needle purchase')
    url = reverse('transaction-edit', args=(refund.pk,))
    results = client.get(url, {'refund_search': 'needle'}).content.decode()
    selected = client.get(url, {'original': purchase.pk}).content.decode()
    for body in (results, selected):
        assert 'USD USD' not in body
        assert '12.34 USD' not in body
        assert 'Needle purchase · −$12.34 · ' in body


def test_split_parts_and_amount_history_use_the_shared_money_format():
    # #857: split part amounts and correction history amounts printed "-10.00 USD".
    from django.utils import timezone
    from finance.models import TransactionCorrectionHistory
    owner, household, account, _, client = setup_refund()
    category = household.categories.get(name='Groceries')
    purchase = make_transaction(owner, account, amount_minor=-2000, description='Synthetic split edit')
    TransactionCorrectionHistory.objects.create(
        transaction=purchase, actor=owner, recorded_at=timezone.now(),
        field_name=TransactionCorrectionHistory.Field.AMOUNT_MINOR,
        previous_amount_minor=-1500, new_amount_minor=-2000, currency='USD',
    )
    split_transaction(owner, purchase.pk, [{'category_id': category.pk, 'amount_minor': -1250}, {'category_id': category.pk, 'amount_minor': -750}])
    body = client.get(reverse('transaction-edit', args=(purchase.pk,))).content.decode()
    assert '<p class="mb-0">−$12.50</p>' in body
    assert '<p class="mb-0">−$7.50</p>' in body
    assert 'Amount: −$15.00 → −$20.00' in body
    for raw in ('12.50 USD', '7.50 USD', '15.00 USD', '20.00 USD'):
        assert raw not in body


def test_split_part_choices_and_refund_part_labels_use_the_shared_money_format():
    # #857 review: split choices printed "Groceries -10.00 USD", refund labels "(12.34 USD)".
    from finance.refund_links import link_refund
    owner, household, account, refund, client = setup_refund()
    category = household.categories.get(name='Groceries')
    purchase = make_transaction(owner, account, amount_minor=-2000, description='Synthetic split choice')
    split_transaction(owner, purchase.pk, [{'category_id': category.pk, 'amount_minor': -1250}, {'category_id': category.pk, 'amount_minor': -750}])
    choices = client.get(reverse('transaction-edit', args=(refund.pk,)), {'original': purchase.pk}).content.decode()
    assert '>Groceries −$12.50</option>' in choices
    assert '12.50 USD' not in choices
    other = make_transaction(owner, account, amount_minor=-5000, description='Synthetic refunded purchase')
    link_refund(owner, refund.pk, other.pk)
    labels = client.get(reverse('transaction-edit', args=(other.pk,))).content.decode()
    assert f'Refund on {refund.transaction_date} (+$12.34)' in labels
    assert '12.34 USD' not in labels


def test_history_formats_only_amount_entries():
    # #857 review: a description that looks like money stays as recorded.
    from django.utils import timezone
    from finance.models import TransactionCorrectionHistory
    owner, _, account, _, client = setup_refund()
    purchase = make_transaction(owner, account, amount_minor=-2000, description='56.78 USD')
    TransactionCorrectionHistory.objects.create(
        transaction=purchase, actor=owner, recorded_at=timezone.now(),
        field_name=TransactionCorrectionHistory.Field.DESCRIPTION,
        previous_description='12.34 USD', new_description='56.78 USD',
    )
    body = client.get(reverse('transaction-edit', args=(purchase.pk,))).content.decode()
    assert 'Description: 12.34 USD → 56.78 USD' in body
