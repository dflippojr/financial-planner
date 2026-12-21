"""Subscriptions and bills on the Recurring page (#859). Synthetic data only."""

import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.urls import reverse

from finance.export import collect_export_tables
from finance.models import Account, AuditEvent, Category, RecurringSeries, Transaction
from finance.planning_services import visible_projection_inputs
from finance.recurring_kinds import bill_kind, default_kind, dominant_category_name, kind_for_category
from finance.recurring_services import (
    cancel_recurring_series,
    confirm_recurring_series,
    create_manual_series,
    merge_recurring_series,
    refresh_recurring_series,
    set_recurring_series_kind,
)
from finance.year_end import year_end_report
from tests.page_payload import json_script_payload
from tests.test_recurring_review import (
    TODAY,
    _add_member,
    _page,
    _shared_bill,
    add_member,
    make_account,
    make_household,
    make_person,
    make_series,
    make_transaction,
)

SUBSCRIPTION, BILL = RecurringSeries.Kind.SUBSCRIPTION, RecurringSeries.Kind.BILL
MONTHLY = RecurringSeries.Cadence.MONTHLY
TODAY_AT = datetime(2026, 10, 3, 12, tzinfo=UTC)


def _category(person, name):
    return Category.objects.visible_to(person).get(name=name)


def _categorize(person, transactions, name):
    Transaction.objects.filter(pk__in=[txn.pk for txn in transactions]).update(
        category=_category(person, name), category_source=Transaction.CategorySource.MANUAL
    )


def _charges(owner, account, name, *, amount_minor=-1500, months=(7, 8, 9), day=12):
    return [
        make_transaction(owner, account, transaction_date=date(2026, month, day), amount_minor=amount_minor, description=name)
        for month in months
    ]


def _series(owner, account, name, *, category=None, amount_minor=-1500, status=RecurringSeries.Status.CONFIRMED, day=12):
    """A series of three monthly charges, in `category` when given."""
    series = make_series(owner, name=name, cadence=MONTHLY, typical_minor=amount_minor)
    charges = _charges(owner, account, name, amount_minor=amount_minor, day=day)
    for txn in charges:
        add_member(series, txn)
    if category:
        _categorize(owner, charges, category)
    if status != RecurringSeries.Status.CONFIRMED:
        RecurringSeries.objects.filter(pk=series.pk).update(status=status)
        series.refresh_from_db()
    return series


def _owner():
    owner = make_person("owner")
    make_household(owner)
    return owner, make_account(owner)


def _post(person, **data):
    client = Client()
    client.force_login(person.user)
    return client.post(reverse("recurring-review"), data)


def _kind_totals(page):
    return {row["label"]: (row["monthly_minor"], row["annual_minor"]) for row in page.context["kind_totals"]}


def _shown_kinds(page):
    return {series.display_name: series.bill_kind for series in page.context["confirmed"]}


# The default rule.

D1, D2, D3 = date(2026, 7, 1), date(2026, 8, 1), date(2026, 9, 1)


@pytest.mark.parametrize(
    ("rows", "dominant"),
    [
        ([], ""),
        ([("Subscriptions", "custom", "manual", D1, 1)], "Subscriptions"),
        # The category with the most charges wins.
        ([("Subscriptions", "custom", "rule", D1, 1), ("Subscriptions", "custom", "rule", D2, 2),
          ("Utilities", "custom", "manual", D3, 3)], "Subscriptions"),
        ([("Subscriptions", "custom", "rule", D3, 3), ("Utilities", "custom", "rule", D1, 1),
          ("Utilities", "custom", "manual", D2, 2)], "Utilities"),
        # Charges with no category, Uncategorized or a split name no category.
        ([(None, None, "", D1, 1), (None, None, "", D2, 2), ("Uncategorized", "uncategorized", "manual", D2, 4),
          (None, None, "split", D2, 5), ("Subscriptions", "custom", "manual", D3, 3)], "Subscriptions"),
        ([(None, None, "", D1, 1), ("Uncategorized", "uncategorized", "manual", D2, 2)], ""),
        # A tie goes to the category with the latest charge, then the highest id.
        ([("Subscriptions", "custom", "manual", D1, 1), ("Utilities", "custom", "manual", D2, 2)], "Utilities"),
        ([("Subscriptions", "custom", "manual", D2, 2), ("Utilities", "custom", "manual", D1, 1)], "Subscriptions"),
        ([("Subscriptions", "custom", "manual", D1, 2), ("Utilities", "custom", "manual", D1, 1)], "Subscriptions"),
    ],
)
def test_dominant_category_is_the_one_most_charges_carry(rows, dominant):
    assert dominant_category_name(rows) == dominant


@pytest.mark.parametrize(
    ("name", "kind"),
    [("Subscriptions", SUBSCRIPTION), (" subscriptions ", SUBSCRIPTION), ("Utilities", BILL),
     ("Subscriptions and apps", BILL), ("", BILL)],
)
def test_only_the_subscriptions_category_gives_subscription(name, kind):
    assert kind_for_category(name) == kind


@pytest.mark.django_db
@pytest.mark.parametrize(("category", "kind"), [("Subscriptions", SUBSCRIPTION), ("Utilities", BILL), (None, BILL)])
def test_confirming_a_suggestion_stores_the_default_from_its_dominant_category(category, kind):
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Stream", category=category, status=RecurringSeries.Status.SUGGESTED)
    assert series.kind == BILL  # A suggestion has no kind of its own yet.

    confirmed = confirm_recurring_series(owner, series.pk)

    assert default_kind(series) == kind
    assert (confirmed.kind, confirmed.kind_set_at) == (kind, None)
    series.refresh_from_db()
    assert (series.kind, series.kind_set_at) == (kind, None)


@pytest.mark.django_db
def test_a_series_created_by_hand_gets_the_default_from_its_charges():
    owner, account = _owner()
    charges = _charges(owner, account, "Synthetic Cloud Drive")
    _categorize(owner, charges, "Subscriptions")

    series = create_manual_series(owner, "Synthetic Cloud Drive", MONTHLY, [txn.pk for txn in charges])

    series.refresh_from_db()
    assert (series.kind, series.kind_set_at) == (SUBSCRIPTION, None)


@pytest.mark.django_db
def test_a_suggestion_merged_into_being_confirmed_takes_the_confirmed_series_kind():
    owner, account = _owner()
    confirmed = _series(owner, account, "Synthetic Stream A", category="Subscriptions")
    set_recurring_series_kind(owner, confirmed.pk, SUBSCRIPTION)
    target = _series(owner, account, "Synthetic Stream B", status=RecurringSeries.Status.SUGGESTED, day=20)

    merged = merge_recurring_series(owner, confirmed.pk, target.pk)

    merged.refresh_from_db()
    assert merged.status == RecurringSeries.Status.CONFIRMED
    assert merged.kind == SUBSCRIPTION and merged.kind_set_at is not None


# A member's choice.


@pytest.mark.django_db
def test_a_member_changes_the_kind_on_the_page_and_later_refreshes_keep_it():
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Water", category="Subscriptions")
    RecurringSeries.objects.filter(pk=series.pk).update(kind=SUBSCRIPTION)
    page = _page(owner)
    assert _shown_kinds(page) == {"Synthetic Water": SUBSCRIPTION}
    assert "Mark as a bill" in page.content.decode()

    response = _post(owner, series_id=series.pk, action="set_kind", kind="bill")

    assert response.status_code == 302
    series.refresh_from_db()
    assert series.kind == BILL and series.kind_set_at is not None
    event = AuditEvent.objects.filter(target_type=AuditEvent.TargetType.RECURRING, target_id=series.pk).latest("pk")
    assert (event.action, event.changed_fields) == (AuditEvent.Action.RECORD_EDITED, ["kind"])
    # Its charges still say Subscriptions; the default must not come back on a
    # refresh, a new charge or a page load.
    new_charge = make_transaction(
        owner, account, transaction_date=date(2026, 10, 12), amount_minor=-1500, description="Synthetic Water"
    )
    _categorize(owner, [new_charge], "Subscriptions")
    refresh_recurring_series(owner)
    page = _page(owner, today=date(2026, 10, 20))
    series.refresh_from_db()
    assert series.kind == BILL
    assert _shown_kinds(page) == {"Synthetic Water": BILL}
    assert "Mark as a subscription" in page.content.decode()


@pytest.mark.django_db
def test_a_default_kind_stays_as_stored_when_a_charge_is_recategorized():
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Water", category="Utilities")

    _categorize(owner, [member.transaction for member in series.members.all()], "Subscriptions")
    refresh_recurring_series(owner)
    page = _page(owner)

    series.refresh_from_db()
    assert (series.kind, series.kind_set_at) == (BILL, None)
    assert _shown_kinds(page) == {"Synthetic Water": BILL}


@pytest.mark.django_db
def test_an_unknown_kind_and_another_household_s_series_are_refused():
    owner, _member, outsider, series = _shared_bill()

    with pytest.raises(PermissionDenied):
        set_recurring_series_kind(owner, series.pk, "membership")
    with pytest.raises(PermissionDenied):
        set_recurring_series_kind(outsider, series.pk, SUBSCRIPTION)
    assert _post(outsider, series_id=series.pk, action="set_kind", kind="subscription").status_code == 404
    assert _post(owner, series_id=series.pk, action="set_kind", kind="membership").status_code == 404
    series.refresh_from_db()
    assert (series.kind, series.kind_set_at) == (BILL, None)


@pytest.mark.django_db
def test_a_series_with_a_private_charge_is_only_its_owner_s_to_change():
    owner = make_person("owner")
    member = make_person("member")
    make_household(owner, member)
    series = _series(owner, make_account(owner), "Synthetic Private Stream")

    with pytest.raises(PermissionDenied):
        set_recurring_series_kind(member, series.pk, SUBSCRIPTION)
    assert _page(member).context["confirmed"] == []
    assert _kind_totals(_page(member)) == {"Subscriptions": (0, 0), "Bills": (0, 0)}


# Split totals and the filter.


@pytest.mark.django_db
def test_subscription_and_bill_totals_add_up_to_the_confirmed_totals():
    owner, account = _owner()
    _series(owner, account, "Synthetic Stream", category="Subscriptions", amount_minor=-1599)
    _series(owner, account, "Synthetic Cloud", category="Subscriptions", amount_minor=-299, day=20)
    _series(owner, account, "Synthetic Power", category="Utilities", amount_minor=-8250, day=3)
    for series in RecurringSeries.objects.all():
        RecurringSeries.objects.filter(pk=series.pk).update(kind=default_kind(series))
    cancelled = _series(owner, account, "Synthetic Old Box", amount_minor=-999, day=25)
    RecurringSeries.objects.filter(pk=cancelled.pk).update(kind=SUBSCRIPTION, cancelled_at=TODAY_AT)

    page = _page(owner)

    assert (page.context["monthly_minor"], page.context["annual_minor"]) == (10148, 121776)
    assert _kind_totals(page) == {"Subscriptions": (1898, 22776), "Bills": (8250, 99000)}
    body = page.content.decode()
    assert "18.98" in body and "227.76" in body and "82.50" in body and "990.00" in body


@pytest.mark.django_db
def test_split_monthly_totals_add_up_when_rounding_each_kind_alone_would_not():
    # Two annual charges of $0.06: each kind is 0.5 cents a month, which rounds
    # half-even to 0, while the overall monthly total is 1 cent.
    owner, account = _owner()
    for name, kind in (("Synthetic Tiny Stream", SUBSCRIPTION), ("Synthetic Tiny Fee", BILL)):
        series = make_series(owner, name=name, cadence=RecurringSeries.Cadence.ANNUAL, typical_minor=-6)
        add_member(series, make_transaction(owner, account, transaction_date=date(2026, 6, 2), amount_minor=-6, description=name))
        RecurringSeries.objects.filter(pk=series.pk).update(kind=kind)

    page = _page(owner)
    totals = _kind_totals(page)

    assert (page.context["monthly_minor"], page.context["annual_minor"]) == (1, 12)
    assert totals == {"Subscriptions": (0, 6), "Bills": (1, 6)}
    assert sum(monthly for monthly, _annual in totals.values()) == page.context["monthly_minor"]
    assert sum(annual for _monthly, annual in totals.values()) == page.context["annual_minor"]


@pytest.mark.django_db
def test_the_kind_filter_changes_the_list_and_never_the_totals():
    owner, account = _owner()
    stream = _series(owner, account, "Synthetic Stream", amount_minor=-1599)
    power = _series(owner, account, "Synthetic Power", amount_minor=-8250, day=3)
    _series(owner, account, "Synthetic Insurance", amount_minor=-4000, day=20)
    set_recurring_series_kind(owner, stream.pk, SUBSCRIPTION)
    client = Client()
    client.force_login(owner.user)

    pages = {kind: client.get(reverse("recurring-review"), {"kind": kind} if kind else {}) for kind in ("", "subscription", "bill", "other")}

    listed = {kind: sorted(series.display_name for series in page.context["confirmed"]) for kind, page in pages.items()}
    assert listed == {
        "": ["Synthetic Insurance", "Synthetic Power", "Synthetic Stream"],
        "subscription": ["Synthetic Stream"],
        "bill": ["Synthetic Insurance", "Synthetic Power"],
        # An unknown filter value lists everything.
        "other": ["Synthetic Insurance", "Synthetic Power", "Synthetic Stream"],
    }
    for page in pages.values():
        assert (page.context["monthly_minor"], page.context["annual_minor"]) == (13849, 166188)
        assert _kind_totals(page) == {"Subscriptions": (1599, 19188), "Bills": (12250, 147000)}
        payload = json_script_payload(page.content.decode(), "recurring-chart-data")
        assert (payload["monthly_minor"], payload["annual_minor"], len(payload["series"])) == (13849, 166188, 3)
        assert [(option["label"], option["count"]) for option in page.context["kind_options"]] == [
            ("All", 3), ("Subscriptions", 1), ("Bills", 2)
        ]
    assert [option["current"] for option in pages["bill"].context["kind_options"]] == [False, False, True]
    body = pages["subscription"].content.decode()
    assert f'id="series-{stream.pk}"' in body
    assert f'id="series-{power.pk}"' not in body


@pytest.mark.django_db
def test_an_empty_filter_says_so_and_keeps_the_filter_links():
    owner, account = _owner()
    _series(owner, account, "Synthetic Power", amount_minor=-8250)
    client = Client()
    client.force_login(owner.user)

    page = client.get(reverse("recurring-review"), {"kind": "subscription"})

    body = page.content.decode()
    assert page.context["confirmed"] == []
    assert "No confirmed subscriptions." in body
    assert "?kind=bill" in body
    assert page.context["annual_minor"] == 99000


@pytest.mark.django_db
def test_changing_the_kind_from_a_filtered_list_returns_to_that_filter():
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Power")

    response = _post(owner, series_id=series.pk, action="set_kind", kind="subscription", shown_kind="bill")

    assert response.status_code == 302
    assert response["Location"] == reverse("recurring-review") + "?kind=bill"


# One household bill, one kind.


def _second_copy(member, series, name="Synthetic Net"):
    copy = make_series(member, name=name, cadence=MONTHLY, typical_minor=-6000)
    for row in series.members.all():
        add_member(copy, row.transaction)
    return copy


@pytest.mark.django_db
def test_a_household_bill_two_members_confirmed_has_one_kind_and_counts_once():
    owner, member, _outsider, series = _shared_bill()
    copy = _second_copy(member, series)
    # Each copy got its own default: the owner's says bill, the member's subscription.
    RecurringSeries.objects.filter(pk=copy.pk).update(kind=SUBSCRIPTION)

    for person in (owner, member):
        page = _page(person)
        # With no member's choice, the oldest copy's default is the bill's kind.
        assert set(_shown_kinds(page).values()) == {BILL}
        assert len(page.context["confirmed"]) == 1
        assert (page.context["monthly_minor"], page.context["annual_minor"]) == (6000, 72000)
        assert _kind_totals(page) == {"Subscriptions": (0, 0), "Bills": (6000, 72000)}

    # The member changes it through their own copy; the bill changes for both.
    assert _post(member, series_id=copy.pk, action="set_kind", kind="subscription").status_code == 302

    series.refresh_from_db()
    copy.refresh_from_db()
    assert (series.kind, copy.kind) == (SUBSCRIPTION, SUBSCRIPTION)
    assert series.kind_set_at == copy.kind_set_at is not None
    for person in (owner, member):
        page = _page(person)
        assert set(_shown_kinds(page).values()) == {SUBSCRIPTION}
        assert (page.context["monthly_minor"], page.context["annual_minor"]) == (6000, 72000)
        assert _kind_totals(page) == {"Subscriptions": (6000, 72000), "Bills": (0, 0)}


@pytest.mark.django_db
def test_a_member_changes_a_bill_only_another_member_confirmed():
    owner, member, _outsider, series = _shared_bill()
    page = _page(member)
    assert [row.shared_by_other for row in page.context["confirmed"]] == [True]
    assert "Mark as a subscription" in page.content.decode()

    assert _post(member, series_id=series.pk, action="set_kind", kind="subscription").status_code == 302

    series.refresh_from_db()
    assert series.kind == SUBSCRIPTION
    assert _shown_kinds(_page(owner)) == {"Synthetic Internet": SUBSCRIPTION}
    assert _shown_kinds(_page(member)) == {"Synthetic Internet": SUBSCRIPTION}


@pytest.mark.django_db
def test_a_copy_confirmed_after_a_member_chose_shows_the_bill_s_kind():
    owner, member, _outsider, series = _shared_bill()
    set_recurring_series_kind(owner, series.pk, SUBSCRIPTION)

    # The member's later copy defaults to bill from its (uncategorized) charges.
    copy = _second_copy(member, series)
    RecurringSeries.objects.filter(pk=copy.pk).update(status=RecurringSeries.Status.SUGGESTED)
    confirm_recurring_series(member, copy.pk)
    copy.refresh_from_db()
    assert (copy.kind, copy.kind_set_at) == (BILL, None)

    for person in (owner, member):
        page = _page(person)
        assert set(_shown_kinds(page).values()) == {SUBSCRIPTION}
        assert _kind_totals(page) == {"Subscriptions": (6000, 72000), "Bills": (0, 0)}


@pytest.mark.django_db
def test_the_latest_choice_wins_whichever_copy_it_sits_on():
    owner, member, _outsider, series = _shared_bill()
    copy = _second_copy(member, series)
    set_recurring_series_kind(owner, series.pk, SUBSCRIPTION)
    set_recurring_series_kind(member, copy.pk, BILL)

    series.refresh_from_db()
    copy.refresh_from_db()
    assert bill_kind([series, copy]) == BILL == bill_kind([copy, series])
    # A copy that linked in after an older choice does not outrank a later one.
    RecurringSeries.objects.filter(pk=series.pk).update(kind=SUBSCRIPTION, kind_set_at=TODAY_AT)
    series.refresh_from_db()
    assert bill_kind([series, copy]) == BILL == bill_kind([copy, series])


# Year-end, the projection and the export.


def _projection(person):
    # Every field of each projected series: name, amount, cadence, start, source copy.
    return sorted(
        repr(item)
        for item in visible_projection_inputs(person, today=TODAY_AT.date(), scope=Account.Scope.HOUSEHOLD)
        if item.source == "series"
    )


@pytest.mark.django_db
def test_year_end_and_the_projection_do_not_change_with_the_kind():
    owner, member, _outsider, series = _shared_bill()

    def snapshot():
        report = year_end_report(owner, year=2026, scope="", today=TODAY).recurring
        rows = [(row.name, row.cadence, row.annual_minor) for row in report.rows]
        return (report.monthly_minor, report.annual_minor, rows, _projection(owner), _projection(member))

    before = snapshot()
    assert before[1] == 72000 and before[3]

    set_recurring_series_kind(member, series.pk, SUBSCRIPTION)

    assert snapshot() == before


@pytest.mark.django_db
def test_the_export_carries_the_stored_kind():
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Stream")
    set_recurring_series_kind(owner, series.pk, SUBSCRIPTION)

    row = collect_export_tables(owner)["recurring_series"][0]

    series.refresh_from_db()
    assert (row["kind"], row["kind_set_at"]) == ("subscription", series.kind_set_at)


# Review round 1 on the PR.


@pytest.mark.django_db
def test_a_merge_that_first_confirms_its_target_defaults_from_the_merged_charges():
    owner, account = _owner()
    source = make_series(owner, name="Synthetic Stream Old", cadence=MONTHLY, typical_minor=-1500)
    for txn in _charges(owner, account, "Synthetic Stream Old", months=(5, 6)):
        add_member(source, txn)
    target = _series(
        owner, account, "Synthetic Stream New", category="Subscriptions", status=RecurringSeries.Status.SUGGESTED
    )
    assert (source.kind, source.kind_set_at) == (BILL, None)

    merged = merge_recurring_series(owner, source.pk, target.pk)

    merged.refresh_from_db()
    assert merged.status == RecurringSeries.Status.CONFIRMED
    assert (merged.kind, merged.kind_set_at) == (SUBSCRIPTION, None)


@pytest.mark.django_db
def test_a_cancelled_series_still_shows_its_kind():
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Old Box")
    set_recurring_series_kind(owner, series.pk, SUBSCRIPTION)
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=TODAY_AT)

    page = _page(owner)

    assert page.context["confirmed"] == []
    assert [item.series.bill_kind_label for item in page.context["cancelled_series"]] == ["Subscription"]
    cancelled = page.content.decode().split('id="recurring-cancelled"')[1]
    assert "Synthetic Old Box" in cancelled and ">Subscription</span>" in cancelled


@pytest.mark.django_db
def test_a_choice_stamps_every_copy_even_one_that_already_stores_that_kind():
    owner, member, _outsider, series = _shared_bill()
    copy = _second_copy(member, series)
    old_choice = datetime(2026, 1, 5, tzinfo=UTC)
    RecurringSeries.objects.filter(pk=series.pk).update(kind=SUBSCRIPTION, kind_set_at=old_choice)
    events = AuditEvent.objects.filter(target_type=AuditEvent.TargetType.RECURRING)
    before = events.count()

    set_recurring_series_kind(member, copy.pk, SUBSCRIPTION)

    series.refresh_from_db()
    copy.refresh_from_db()
    assert (series.kind, copy.kind) == (SUBSCRIPTION, SUBSCRIPTION)
    assert series.kind_set_at == copy.kind_set_at > old_choice
    # Only the copy whose kind or choice changed is recorded as edited.
    assert list(events.order_by("pk").values_list("target_id", flat=True)[before:]) == [copy.pk]


# The kind on every confirmed row the page lists, active or cancelled (owner decision 2026-12-15).
# Grid: {active own row, active row another member confirmed, cancelled own row, cancelled row another
# member confirmed} x {shows the kind, the menu offers the change, the change applies to every copy}.

_SECTION_IDS = {"active": "recurring-confirmed", "cancelled": "recurring-cancelled"}
_SECTION_ENDS = {"active": 'id="recurring-suggestions"', "cancelled": 'aria-label="Needs attention'}
_GRID_ROWS = [("active", "own"), ("active", "other"), ("cancelled", "own"), ("cancelled", "other")]
_GRID_IDS = ["active-own", "active-other", "cancelled-own", "cancelled-other"]


def _grid_bill(state):
    """A household bill with two stored copies (owner's and a third member's), and a member with none."""
    owner, member, _outsider, series = _shared_bill()
    third = _add_member("third")
    copy = _second_copy(third, series)
    if state == "cancelled":
        cancel_recurring_series(owner, series.pk)
    copies = [series, copy]
    for row in copies:
        row.refresh_from_db()
    assert all((row.cancelled_at is not None) == (state == "cancelled") for row in copies)
    return {"own": owner, "other": member, "third": third}, copies


def _section(page, state):
    html = page.content.decode()
    return html.split(f'id="{_SECTION_IDS[state]}"', 1)[1].split(_SECTION_ENDS[state], 1)[0]


def _listed_rows(page, state):
    if state == "active":
        return list(page.context["confirmed"])
    return [item.series for item in page.context["cancelled_series"]]


def _grid_row(people, copies, state, whose):
    """The one row the viewer sees for the bill, checked to be the case the grid names."""
    page = _page(people[whose])
    rows = _listed_rows(page, state)
    assert len(rows) == 1
    row = rows[0]
    assert row.pk in {copy.pk for copy in copies}
    assert bool(getattr(row, "shared_by_other", False)) == (whose == "other")
    return page, row


def _set_kind_forms(section, series_id):
    forms = re.findall(r"<form\b.*?</form>", section, flags=re.DOTALL)
    return [
        form
        for form in forms
        if 'name="action" value="set_kind"' in form and f'name="series_id" value="{series_id}"' in form
    ]


def _shows_kind(section, label):
    return re.search(rf"<span\b[^>]*\bdata-kind\b[^>]*>{label}</span>", section) is not None


@pytest.mark.django_db
@pytest.mark.parametrize(("state", "whose"), _GRID_ROWS, ids=_GRID_IDS)
def test_grid_every_confirmed_row_shows_the_bill_s_kind(state, whose):
    people, copies = _grid_bill(state)

    page, _row = _grid_row(people, copies, state, whose)

    assert _shows_kind(_section(page, state), "Bill")


@pytest.mark.django_db
@pytest.mark.parametrize(("state", "whose"), _GRID_ROWS, ids=_GRID_IDS)
def test_grid_every_confirmed_row_s_menu_offers_the_change(state, whose):
    people, copies = _grid_bill(state)

    page, row = _grid_row(people, copies, state, whose)

    forms = _set_kind_forms(_section(page, state), row.pk)
    assert len(forms) == 1
    assert 'name="kind" value="subscription"' in forms[0] and "Mark as a subscription" in forms[0]


@pytest.mark.django_db
@pytest.mark.parametrize(("state", "whose"), _GRID_ROWS, ids=_GRID_IDS)
def test_grid_a_change_through_any_row_applies_to_every_copy_of_the_bill(state, whose):
    people, copies = _grid_bill(state)
    _page_before, row = _grid_row(people, copies, state, whose)

    assert _post(people[whose], series_id=row.pk, action="set_kind", kind="subscription").status_code == 302

    for copy in copies:
        copy.refresh_from_db()
    assert {copy.kind for copy in copies} == {SUBSCRIPTION}
    assert len({copy.kind_set_at for copy in copies}) == 1 and copies[0].kind_set_at is not None
    for person in people.values():
        assert _shows_kind(_section(_page(person), state), "Subscription")


@pytest.mark.django_db
def test_changing_a_cancelled_row_s_kind_leaves_the_totals_and_the_filter_counts():
    people, copies = _grid_bill("cancelled")
    owner = people["own"]
    _series(owner, make_account(owner, name="Synthetic Own Checking"), "Synthetic Power", amount_minor=-4000)

    def snapshot():
        page = _page(owner)
        counts = [(option["label"], option["count"]) for option in page.context["kind_options"]]
        return _kind_totals(page), counts, (page.context["monthly_minor"], page.context["annual_minor"])

    before = snapshot()
    assert before[0] == {"Subscriptions": (0, 0), "Bills": (4000, 48000)}
    assert before[1] == [("All", 1), ("Subscriptions", 0), ("Bills", 1)]

    set_recurring_series_kind(owner, copies[0].pk, SUBSCRIPTION)

    assert snapshot() == before


def test_one_template_piece_holds_the_kind_label_and_one_holds_the_change():
    """Both tables render the kind through the same two partials, not a copy per table."""
    templates = Path(__file__).resolve().parent.parent / "templates"
    sources = {path.relative_to(templates).as_posix(): path.read_text() for path in templates.rglob("*.html")}
    label = [name for name, text in sources.items() if re.search(r"\bdata-kind(?![-\w])", text)]
    change = [name for name, text in sources.items() if 'value="set_kind"' in text]
    assert len(label) == 1 and len(change) == 1, (label, change)
    assert label[0].rsplit("/", 1)[-1].startswith("_") and change[0].rsplit("/", 1)[-1].startswith("_")

    page = sources["finance/recurring_review.html"]
    confirmed = page.split('id="recurring-confirmed"', 1)[1].split('id="recurring-suggestions"', 1)[0]
    cancelled = page.split('id="recurring-cancelled"', 1)[1].split('aria-label="Needs attention', 1)[0]
    for table in (confirmed, cancelled):
        assert f'{{% include "{label[0]}"' in table
    for menu in ("finance/_recurring_menu_items.html", "finance/_recurring_cancelled_items.html"):
        assert f'{{% include "{change[0]}"' in sources[menu], menu


@pytest.mark.django_db
def test_a_cancelled_series_with_no_charges_left_shows_its_kind_but_offers_no_change_the_service_refuses():
    owner, account = _owner()
    series = _series(owner, account, "Synthetic Gone Box")
    charge_ids = list(series.members.values_list("transaction_id", flat=True))
    series.members.all().delete()
    Transaction.objects.filter(pk__in=charge_ids).delete()
    RecurringSeries.objects.filter(pk=series.pk).update(cancelled_at=TODAY_AT, is_active=False)

    page = _page(owner)

    assert [item.series.pk for item in page.context["cancelled_series"]] == [series.pk]
    section = _section(page, "cancelled")
    assert _shows_kind(section, "Bill")
    # The service refuses a change to an inactive series, so the menu does not offer one.
    assert _set_kind_forms(section, series.pk) == []
    assert _post(owner, series_id=series.pk, action="set_kind", kind="subscription").status_code == 404
