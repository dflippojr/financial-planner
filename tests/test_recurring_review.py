from datetime import date, datetime, timedelta, UTC
from hashlib import sha256
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.db.models import Q
from django.utils import timezone

from finance.category_services import ensure_household_categories
from finance.models import (
    Account,
    Alert,
    AlertSettings,
    Household,
    ImportBatch,
    Membership,
    Person,
    RecurringExclusion,
    RecurringSeries,
    RecurringSeriesMember,
    Transaction,
)
from finance.planning_services import projected_months_for
from finance.recurring_review import (
    is_resumed,
    missed_charge,
    acknowledged_amounts,
    build_recurring_review,
    price_change,
    raise_recurring_review_alerts,
    upcoming_charge,
    upcoming_charges,
)
from finance.recurring_services import (
    cancel_recurring_series,
    confirm_resume_recurring_series,
    confirmed_totals,
    dismiss_price_change,
    keep_cancelled_recurring_series,
    undo_cancel_recurring_series,
)


PASSWORD = "Synthetic-passphrase-42!"
TODAY = date(2026, 10, 3)


def make_person(username):
    user = get_user_model().objects.create_user(username=username, password=PASSWORD)
    return Person.objects.create(user=user, display_name=f"{username.title()} Example")


def make_household(*people, name="Synthetic Household"):
    household = Household.objects.create(name=name)
    for person in people:
        Membership.objects.create(person=person, household=household)
    ensure_household_categories(household)
    return household


def make_account(
    owner,
    *,
    name="Synthetic Checking",
    account_type=Account.Type.CHECKING,
    scope=Account.Scope.PRIVATE,
    household=None,
    share_mode=None,
):
    if share_mode is None:
        share_mode = Account.ShareMode.CO_OWNED if scope == Account.Scope.HOUSEHOLD else ""
    return Account.objects.create(
        name=name,
        account_type=account_type,
        owner=owner,
        scope=scope,
        household=household,
        share_mode=share_mode,
    )


def make_transaction(
    owner,
    account,
    *,
    transaction_date=date(2026, 1, 2),
    amount_minor=-1000,
    description="Synthetic row",
    range_start=date(2026, 1, 1),
    range_end=date(2026, 12, 31),
):
    batch = ImportBatch.objects.create(
        account=account,
        imported_by=owner,
        source=ImportBatch.Source.HUNTINGTON,
        source_file_sha256=sha256(
            f"{account.pk}-{transaction_date}-{amount_minor}-{description}".encode()
        ).hexdigest(),
        date_range_start=range_start,
        date_range_end=range_end,
    )
    digest = sha256(f"txn-{account.pk}-{amount_minor}-{transaction_date}-{description}".encode()).hexdigest()
    return Transaction.objects.create(
        account=account,
        import_batch=batch,
        transaction_date=transaction_date,
        amount_minor=amount_minor,
        description=description,
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=2,
        fingerprint=digest,
        original_fields={"Synthetic Amount": str(amount_minor)},
    )


def make_series(person, *, name, cadence, typical_minor=-1000, fingerprint=None, cancelled_at=None):
    digest = fingerprint or sha256(f"{person.pk}-{name}-{cadence}".encode()).hexdigest()
    return RecurringSeries.objects.create(
        person=person,
        merchant_key=name.casefold(),
        display_name=name,
        cadence=cadence,
        typical_amount_minor=typical_minor,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint=digest,
        cancelled_at=cancelled_at,
    )


def add_member(series, txn):
    return RecurringSeriesMember.objects.create(series=series, transaction=txn)


@pytest.mark.django_db
def test_upcoming_lists_next_dates_for_each_cadence():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    cases = (
        (RecurringSeries.Cadence.WEEKLY, date(2026, 9, 28), date(2026, 10, 5)),
        (RecurringSeries.Cadence.BIWEEKLY, date(2026, 9, 21), date(2026, 10, 5)),
        (RecurringSeries.Cadence.MONTHLY, date(2026, 9, 15), date(2026, 10, 15)),
        (RecurringSeries.Cadence.QUARTERLY, date(2026, 7, 15), date(2026, 10, 15)),
        (RecurringSeries.Cadence.ANNUAL, date(2025, 10, 20), date(2026, 10, 20)),
    )
    series_rows = []
    for cadence, last_on, _expected in cases:
        series = make_series(owner, name=f"Synthetic {cadence}", cadence=cadence)
        add_member(
            series,
            make_transaction(owner, account, transaction_date=last_on, description=f"Synthetic {cadence}"),
        )
        series_rows.append(series)

    upcoming = upcoming_charges(series_rows, today=TODAY)
    found = {item.series.cadence: item.expected_on for item in upcoming}
    for cadence, _last_on, expected in cases:
        assert found[cadence] == expected
    dates = [item.expected_on for item in upcoming]
    assert dates == sorted(dates)


def make_priced_series(owner, account, name, amounts, *, start=date(2025, 1, 10)):
    series = make_series(owner, name=name, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1000)
    for index, amount in enumerate(amounts):
        day = date(start.year + (start.month - 1 + index) // 12, (start.month - 1 + index) % 12 + 1, start.day)
        add_member(
            series,
            make_transaction(owner, account, transaction_date=day, amount_minor=amount, description=name),
        )
    return series


@pytest.mark.django_db
def test_drift_just_under_at_and_over_the_threshold():
    # The boundary is strict (>): a drift of exactly the threshold does not flag.
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    under = make_priced_series(owner, account, "Synthetic Under", (-1000, -1000, -1099))
    at = make_priced_series(owner, account, "Synthetic At", (-1000, -1000, -1100))
    over = make_priced_series(owner, account, "Synthetic Over", (-1000, -1000, -1101))
    drop = make_priced_series(owner, account, "Synthetic Drop", (-1000, -1000, -899))

    assert price_change(under) is None
    assert price_change(at) is None
    change = price_change(over)
    assert change is not None
    assert change.previous_minor == -1000
    assert change.previous_display == "10.00 USD"
    assert change.new_minor == -1101
    assert change.percent_display == "10.1%"
    assert price_change(drop).percent_display == "-10.1%"
    assert price_change(at, 9) is not None
    assert price_change(over, 11) is None


@pytest.mark.django_db
def test_drift_baseline_is_the_median_of_up_to_twelve_prior_charges():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    # One old outlier among the prior charges does not move the median, so the
    # real increase is still measured against $10.00.
    outlier = make_priced_series(owner, account, "Synthetic Outlier", (-5000, -1000, -1000, -1000, -1200))
    change = price_change(outlier)
    assert change is not None
    assert change.previous_minor == -1000
    assert change.percent_display == "20.0%"
    # Only the 12 charges before the latest count: three old $50.00 charges fall
    # out of the window, leaving a $10.00 median.
    windowed = make_priced_series(owner, account, "Synthetic Window", (-5000,) * 3 + (-1000,) * 12 + (-1200,))
    assert price_change(windowed).previous_minor == -1000
    # The latest charge is not part of its own baseline: a steady creep still flags.
    creep = make_priced_series(owner, account, "Synthetic Creep", (-1000, -1000, -1000, -1150))
    assert price_change(creep).previous_minor == -1000
    # An even number of prior charges averages the two middle values.
    even = make_priced_series(owner, account, "Synthetic Even", (-1000, -1100, -1300))
    assert price_change(even).previous_minor == -1050


@pytest.mark.django_db
def test_no_baseline_never_flags():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    single = make_priced_series(owner, account, "Synthetic Single", (-1000, -5000))
    zero = make_priced_series(owner, account, "Synthetic Zero", (0, 0, -5000))
    assert price_change(single) is None
    assert price_change(zero) is None


@pytest.mark.django_db
def test_acknowledged_amount_suppresses_until_the_amount_changes():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    flagged = make_priced_series(owner, account, "Synthetic Rise", (-1000, -1000, -1200))
    assert price_change(flagged) is not None

    dismiss_price_change(owner, flagged.pk)
    flagged.refresh_from_db()
    acknowledged = acknowledged_amounts(owner, [flagged])
    assert acknowledged == {flagged.pk: {-1200}}
    assert price_change(flagged, acknowledged=acknowledged[flagged.pk]) is None
    raise_recurring_review_alerts(owner, [flagged], today=TODAY)
    assert not Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE).exists()
    extra = make_transaction(
        owner, account, transaction_date=date(2026, 10, 10), amount_minor=-1400, description="Synthetic Rise later"
    )
    add_member(flagged, extra)
    again = price_change(flagged, acknowledged=acknowledged[flagged.pk])
    assert again is not None
    assert again.new_minor == -1400


@pytest.mark.django_db
def test_review_page_shows_usual_price_drift_and_viewer_threshold():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    AlertSettings.objects.create(person=owner, recurring_price_percent=20)
    make_priced_series(owner, account, "Synthetic Small Rise", (-1000, -1000, -1150), start=date(2026, 7, 10))
    big = make_priced_series(owner, account, "Synthetic Big Rise", (-1000, -1000, -1240), start=date(2026, 7, 11))
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("recurring-review"))
    html = page.content.decode()
    assert [item.series.pk for item in page.context["price_changes"]] == [big.pk]
    assert "Usual price" in html
    assert "Drift 24.0% from the usual price" in html
    assert "No price changes over 20%" not in html


@pytest.mark.django_db
def test_missed_charge_shows_missing_import_state():
    owner = make_person("owner")
    make_household(owner)
    missing_account = make_account(owner, name="Missing Account")
    present_account = make_account(owner, name="Present Account")
    missing_series = make_series(owner, name="Synthetic Missing", cadence=RecurringSeries.Cadence.MONTHLY)
    present_series = make_series(owner, name="Synthetic Present", cadence=RecurringSeries.Cadence.MONTHLY)
    add_member(
        missing_series,
        make_transaction(
            owner,
            missing_account,
            transaction_date=date(2026, 8, 15),
            description="Synthetic Missing",
            range_start=date(2026, 8, 1),
            range_end=date(2026, 8, 31),
        ),
    )
    add_member(
        present_series,
        make_transaction(
            owner,
            present_account,
            transaction_date=date(2026, 8, 15),
            description="Synthetic Present",
            range_start=date(2026, 1, 1),
            range_end=date(2026, 12, 31),
        ),
    )

    missing = missed_charge(missing_series, owner, today=TODAY)
    present = missed_charge(present_series, owner, today=TODAY)
    assert missing is not None
    assert missing.expected_on == date(2026, 9, 15)
    assert missing.missing_import is True
    assert present is not None
    assert present.missing_import is False


@pytest.mark.django_db
def test_cancel_leaves_totals_and_projection_and_resume_resolutions_work():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    txn = make_transaction(
        owner, account, transaction_date=date(2026, 9, 10), amount_minor=-2500, description="Synthetic Stream"
    )
    series = make_series(
        owner, name="Synthetic Stream", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-2500
    )
    add_member(series, txn)
    before_months, before_annual = confirmed_totals([series])
    assert before_months > 0
    projected = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)
    assert projected[0].spending_minor == 2500

    cancel_recurring_series(owner, series.pk)
    series.refresh_from_db()
    assert series.cancelled_at is not None
    assert confirmed_totals([series]) == (0, 0)
    cancelled_projection = projected_months_for(owner, today=date(2026, 10, 1), horizon=3)
    assert cancelled_projection[0].spending_minor == 0

    later = make_transaction(
        owner,
        account,
        transaction_date=timezone.localdate() + timedelta(days=14),
        amount_minor=-2500,
        description="Synthetic Stream",
    )
    add_member(series, later)
    assert is_resumed(series) is True
    confirm_resume_recurring_series(owner, series.pk)
    series.refresh_from_db()
    assert series.cancelled_at is None
    assert confirmed_totals([series]) == (before_months, before_annual)

    cancel_recurring_series(owner, series.pk)
    keep_cancelled_recurring_series(owner, series.pk)
    series.refresh_from_db()
    assert series.cancelled_at is not None
    assert RecurringExclusion.objects.filter(person=owner, transaction=later).exists()
    assert not RecurringSeriesMember.objects.filter(series=series, transaction=later).exists()
    assert is_resumed(series) is False
    undo_cancel_recurring_series(owner, series.pk)
    series.refresh_from_db()
    assert series.cancelled_at is None


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_recurring_page_shows_review_sections_and_actions(_refresh_today, _view_today):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(
        owner, name="Synthetic Monthly", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1000
    )
    add_member(
        series,
        make_transaction(owner, account, transaction_date=date(2026, 9, 15), description="Synthetic Monthly"),
    )
    client = Client()
    client.force_login(owner.user)
    page = client.get(reverse("recurring-review"))
    html = page.content.decode()
    assert page.status_code == 200
    assert "Upcoming" in html
    expected_dates = [item.expected_on for item in page.context["upcoming"]]
    assert date(2026, 10, 15) in expected_dates
    assert "Mark cancelled" in html
    # A charge is stored negative and reads as money out; the monthly total is a positive outflow.
    assert "+$10.00" not in html
    assert html.count("\N{MINUS SIGN}$10.00") >= 3

    cancel = client.post(reverse("recurring-review"), {"series_id": series.pk, "action": "cancel"})
    assert cancel.status_code == 302
    series.refresh_from_db()
    cancelled_page = client.get(reverse("recurring-review"))
    cancelled_html = cancelled_page.content.decode()
    assert series.cancelled_at is not None
    assert "Cancelled" in cancelled_html
    assert cancelled_page.context["monthly_minor"] == 0


@pytest.mark.django_db
def test_cancelled_series_is_not_upcoming():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(
        owner,
        name="Synthetic Ended",
        cadence=RecurringSeries.Cadence.MONTHLY,
        cancelled_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    add_member(
        series,
        make_transaction(owner, account, transaction_date=date(2026, 9, 15), description="Synthetic Ended"),
    )
    assert upcoming_charge(series, today=TODAY) is None
    assert missed_charge(series, owner, today=TODAY) is None
    assert price_change(series) is None



@pytest.mark.django_db
def test_overdue_charge_is_due_until_it_posts_or_is_missed():
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name="Synthetic Rent", cadence=RecurringSeries.Cadence.MONTHLY)
    add_member(series, make_transaction(owner, account, transaction_date=date(2026, 9, 12), description="Synthetic Rent"))

    due = upcoming_charge(series, today=date(2026, 10, 13))
    assert due.due is True and due.expected_on == date(2026, 10, 12)
    assert missed_charge(series, owner, today=date(2026, 10, 13)) is None
    # On its expected date it is simply upcoming, not due.
    assert upcoming_charge(series, today=date(2026, 10, 12)).due is False
    # The last tolerated day is still due; the day after, it is missed.
    assert upcoming_charge(series, today=date(2026, 10, 15)).due is True
    assert missed_charge(series, owner, today=date(2026, 10, 15)) is None
    assert upcoming_charge(series, today=date(2026, 10, 16)) is None
    assert missed_charge(series, owner, today=date(2026, 10, 16)).expected_on == date(2026, 10, 12)

    # Once it posts, the next expected charge is a month on and nothing is due.
    add_member(series, make_transaction(owner, account, transaction_date=date(2026, 10, 13), description="Synthetic Rent"))
    assert upcoming_charge(series, today=date(2026, 10, 13)) is None
    assert upcoming_charge(series, today=date(2026, 10, 20)).due is False  # Nov 13 is inside the horizon


def _shared_bill():
    owner = make_person("owner")
    member = make_person("member")
    outsider = make_person("outsider")
    household = make_household(owner, member)
    make_household(outsider, name="Other Household")
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    series = make_series(
        owner, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000
    )
    for month in (7, 8, 9):
        add_member(
            series,
            make_transaction(
                owner,
                shared,
                transaction_date=date(2026, month, 12),
                amount_minor=-6000,
                description="Synthetic Internet",
            ),
        )
    return owner, member, outsider, series


@pytest.mark.django_db
def test_a_household_member_can_cancel_and_resume_a_series_another_member_confirmed():
    owner, member, _outsider, series = _shared_bill()

    cancel_recurring_series(member, series.pk)
    series.refresh_from_db()
    assert series.cancelled_at is not None
    undo_cancel_recurring_series(member, series.pk)
    series.refresh_from_db()
    assert series.cancelled_at is None
    assert projected_months_for(owner, today=date(2026, 10, 1), horizon=3)[0].spending_minor == 6000
    cancel_recurring_series(member, series.pk)
    assert projected_months_for(owner, today=date(2026, 10, 1), horizon=3)[0].spending_minor == 0


@pytest.mark.django_db
def test_cancelling_a_series_needs_household_charges_and_household_membership():
    from django.core.exceptions import PermissionDenied

    _owner, member, outsider, series = _shared_bill()
    with pytest.raises(PermissionDenied):
        cancel_recurring_series(outsider, series.pk)

    owner_series = RecurringSeries.objects.create(
        person=series.person,
        merchant_key="mixed",
        display_name="Synthetic Mixed",
        cadence=RecurringSeries.Cadence.MONTHLY,
        typical_amount_minor=-6000,
        status=RecurringSeries.Status.CONFIRMED,
        confidence=RecurringSeries.Confidence.HIGH,
        reasons=["synthetic"],
        fingerprint="c" * 64,
    )
    add_member(owner_series, series.members.first().transaction)
    add_member(
        owner_series,
        make_transaction(series.person, make_account(series.person, name="Owner Private"), description="Private"),
    )
    with pytest.raises(PermissionDenied):
        cancel_recurring_series(member, owner_series.pk)
    owner_series.refresh_from_db()
    assert owner_series.cancelled_at is None


@pytest.mark.django_db
def test_keep_cancelled_stays_with_the_series_owner():
    from django.core.exceptions import PermissionDenied

    owner, member, _outsider, series = _shared_bill()
    cancel_recurring_series(member, series.pk)
    with pytest.raises(PermissionDenied):
        keep_cancelled_recurring_series(member, series.pk)
    keep_cancelled_recurring_series(owner, series.pk)


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_recurring_page_lists_a_shared_bill_with_cancel_only_and_counts_a_joint_bill_once(_refresh, _view):
    owner, member, _outsider, series = _shared_bill()
    client = Client()
    client.force_login(member.user)
    page = client.get(reverse("recurring-review"))
    html = page.content.decode()
    assert [row.pk for row in page.context["confirmed"]] == [series.pk]
    assert "Mark cancelled" in html
    assert f"series-{series.pk}-add" not in html
    assert f"series-{series.pk}-charges" not in html
    assert page.context["monthly_minor"] > 0

    # Once the member confirms the same bill themselves, only their copy shows.
    own = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for row in series.members.all():
        add_member(own, row.transaction)
    both = client.get(reverse("recurring-review"))
    assert [row.pk for row in both.context["confirmed"]] == [own.pk]

    cancel = client.post(reverse("recurring-review"), {"series_id": series.pk, "action": "cancel"})
    assert cancel.status_code == 302
    series.refresh_from_db()
    assert series.cancelled_at is not None


@pytest.mark.django_db
def test_cancelling_one_copy_of_a_joint_bill_cancels_every_copy_the_member_can_act_on():
    owner, member, _outsider, series = _shared_bill()
    own = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for row in series.members.all():
        add_member(own, row.transaction)

    cancel_recurring_series(member, own.pk)

    series.refresh_from_db()
    own.refresh_from_db()
    assert own.cancelled_at is not None
    assert series.cancelled_at is not None
    assert projected_months_for(owner, today=date(2026, 10, 1), horizon=3)[0].spending_minor == 0


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_recurring_page_shows_a_joint_bill_once_when_two_other_members_confirmed_it(_refresh, _view):
    owner, member, _outsider, series = _shared_bill()
    third = make_person("third")
    Membership.objects.create(person=third, household=Household.objects.get(name="Synthetic Household"))
    other = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for row in series.members.all():
        add_member(other, row.transaction)

    client = Client()
    client.force_login(third.user)
    page = client.get(reverse("recurring-review"))
    assert len(page.context["confirmed"]) == 1
    assert page.context["monthly_minor"] == confirmed_totals([series])[0]


@pytest.mark.django_db
def test_a_shared_cancelled_series_does_not_offer_keep_cancelled():
    _owner, member, _outsider, series = _shared_bill()
    # Fixed dates: the resumed charge must stay inside the monthly tolerance of
    # the bill's 12th-of-the-month cadence, or the owner's refresh drops it.
    later = make_transaction(
        series.person,
        series.members.first().transaction.account,
        transaction_date=date(2026, 10, 12),
        amount_minor=-6000,
        description="Synthetic Internet",
    )
    add_member(series, later)
    series.cancelled_at = datetime(2026, 9, 20, 12, tzinfo=UTC)
    series.save(update_fields=["cancelled_at"])
    client = Client()
    client.force_login(member.user)
    html = client.get(reverse("recurring-review")).content.decode()
    assert "Undo cancel" in html
    assert "Keep cancelled" not in html
    client.force_login(series.person.user)
    assert "Keep cancelled" in client.get(reverse("recurring-review")).content.decode()


def _chain_of_copies():
    owner, member, _outsider, first = _shared_bill()
    third = make_person("third")
    Membership.objects.create(person=third, household=Household.objects.get(name="Synthetic Household"))
    shared = first.members.first().transaction.account
    extra = [
        make_transaction(owner, shared, transaction_date=date(2026, 6, 12), amount_minor=-6000, description="Synthetic Internet"),
        make_transaction(owner, shared, transaction_date=date(2026, 5, 12), amount_minor=-6000, description="Synthetic Internet"),
    ]
    first_txns = [row.transaction for row in first.members.all()]
    # first covers t0..t2, middle covers t2 and the June charge, last covers June and May: first and last are disjoint.
    middle = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    last = make_series(third, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(middle, first_txns[-1])
    add_member(middle, extra[0])
    add_member(last, extra[0])
    add_member(last, extra[1])
    return owner, member, third, [first, middle, last]


@pytest.mark.django_db
def test_cancel_and_resume_cover_every_copy_of_a_chained_bill():
    _owner, member, _third, copies = _chain_of_copies()

    cancel_recurring_series(member, copies[1].pk)
    assert all(RecurringSeries.objects.get(pk=copy.pk).cancelled_at is not None for copy in copies)

    undo_cancel_recurring_series(member, copies[1].pk)
    assert all(RecurringSeries.objects.get(pk=copy.pk).cancelled_at is None for copy in copies)


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_recurring_page_counts_a_chained_bill_once(_refresh, _view):
    _owner, member, _third, copies = _chain_of_copies()
    # The member's own copy bridges the two shared ones, so only it shows.
    client = Client()
    client.force_login(member.user)
    page = client.get(reverse("recurring-review"))
    assert [row.pk for row in page.context["confirmed"]] == [copies[1].pk]

    # A viewer with no copy of their own sees a bridged pair once, not twice.
    fourth = make_person("fourth")
    Membership.objects.create(person=fourth, household=Household.objects.get(name="Synthetic Household"))
    other = Client()
    other.force_login(fourth.user)
    shown = other.get(reverse("recurring-review")).context["confirmed"]
    assert len(shown) == 1


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_shared_bill_row_is_the_copy_with_the_latest_charge_and_cancelled_copies_bridge(_refresh, _view):
    owner, member, _outsider, older = _shared_bill()
    shared = older.members.first().transaction.account
    newest = make_transaction(
        owner, shared, transaction_date=date(2026, 9, 30), amount_minor=-7000, description="Synthetic Internet"
    )
    newer = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-7000)
    add_member(newer, newest)
    add_member(newer, older.members.order_by("transaction__transaction_date").first().transaction)
    fourth = make_person("fourth")
    Membership.objects.create(person=fourth, household=Household.objects.get(name="Synthetic Household"))
    client = Client()
    client.force_login(fourth.user)
    shown = client.get(reverse("recurring-review")).context["confirmed"]
    assert [row.pk for row in shown] == [newer.pk]

    # A cancelled copy bridging two active ones, disjoint from each other, is still one bill.
    older.members.exclude(transaction__transaction_date=date(2026, 9, 12)).delete()
    newer.members.exclude(transaction=newest).delete()
    bridge = make_series(
        owner, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000,
        cancelled_at=timezone.now(), fingerprint="d" * 64,
    )
    add_member(bridge, newest)
    add_member(bridge, older.members.first().transaction)
    shown = client.get(reverse("recurring-review")).context["confirmed"]
    assert len(shown) == 1


@pytest.mark.django_db
def test_a_series_with_a_private_charge_does_not_link_household_bills_when_cancelling():
    owner, member, _outsider, household_bill = _shared_bill()
    private = make_account(member, name="Member Private")
    mixed = make_series(member, name="Synthetic Mixed", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(mixed, household_bill.members.first().transaction)
    add_member(mixed, make_transaction(member, private, description="Private", amount_minor=-6000))

    cancel_recurring_series(member, mixed.pk)

    household_bill.refresh_from_db()
    assert RecurringSeries.objects.get(pk=mixed.pk).cancelled_at is not None
    assert household_bill.cancelled_at is None


@pytest.mark.django_db
def test_a_shared_bill_whose_household_account_is_archived_is_not_offered():
    owner, member, _outsider, series = _shared_bill()
    assert RecurringSeries.objects.shared_with(member).filter(pk=series.pk).exists()
    account = series.members.first().transaction.account
    account.status = Account.Status.ARCHIVED
    account.archived_at = timezone.now()
    account.save(update_fields=["status", "archived_at"])
    assert not RecurringSeries.objects.shared_with(member).filter(pk=series.pk).exists()


@pytest.mark.django_db
def test_a_bridging_copy_on_an_archived_account_still_links_the_bill_for_cancel():
    owner, member, _outsider, first = _shared_bill()
    third = make_person("third")
    Membership.objects.create(person=third, household=Household.objects.get(name="Synthetic Household"))
    old_account = make_account(
        owner, name="Synthetic Old Joint", scope=Account.Scope.HOUSEHOLD,
        household=Household.objects.get(name="Synthetic Household"),
    )
    old_one = make_transaction(owner, old_account, transaction_date=date(2025, 5, 12), amount_minor=-6000, description="Synthetic Internet")
    old_two = make_transaction(owner, old_account, transaction_date=date(2025, 6, 12), amount_minor=-6000, description="Synthetic Internet")
    live = make_transaction(
        owner, first.members.first().transaction.account, transaction_date=date(2026, 6, 12),
        amount_minor=-6000, description="Synthetic Internet",
    )
    add_member(first, old_one)
    third_copy = make_series(third, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(third_copy, old_two)
    add_member(third_copy, live)
    # The viewer's copy shares one charge with each other copy only through an archived-account history.
    bridge = make_series(owner, name="Synthetic Bridge", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000, fingerprint="e" * 64)
    add_member(bridge, old_one)
    add_member(bridge, old_two)
    old_account.status = Account.Status.ARCHIVED
    old_account.archived_at = timezone.now()
    old_account.save(update_fields=["status", "archived_at"])
    bridge.is_active = False
    bridge.save(update_fields=["is_active"])

    cancel_recurring_series(member, first.pk)

    assert RecurringSeries.objects.get(pk=third_copy.pk).cancelled_at is not None
    assert RecurringSeries.objects.get(pk=bridge.pk).cancelled_at is None


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_shared_bill_row_ignores_archived_account_charges_when_choosing_the_current_copy(_refresh, _view):
    owner, member, _outsider, stale = _shared_bill()
    household = Household.objects.get(name="Synthetic Household")
    old_account = make_account(owner, name="Synthetic Old Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    late = make_transaction(owner, old_account, transaction_date=date(2026, 9, 29), amount_minor=-9000, description="Synthetic Internet")
    add_member(stale, late)
    old_account.status = Account.Status.ARCHIVED
    old_account.archived_at = timezone.now()
    old_account.save(update_fields=["status", "archived_at"])
    third = make_person("third")
    Membership.objects.create(person=third, household=household)
    current = make_series(third, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(current, stale.members.order_by("-transaction__transaction_date").exclude(transaction=late).first().transaction)
    live = make_transaction(
        owner, stale.members.first().transaction.account, transaction_date=date(2026, 10, 1),
        amount_minor=-6000, description="Synthetic Internet",
    )
    add_member(current, live)

    client = Client()
    client.force_login(member.user)
    shown = client.get(reverse("recurring-review")).context["confirmed"]
    assert [row.pk for row in shown] == [current.pk]


def _household():
    return Household.objects.get(name="Synthetic Household")


def _add_member(name):
    person = make_person(name)
    Membership.objects.create(person=person, household=_household())
    return person


def _page(person, today=TODAY):
    client = Client()
    client.force_login(person.user)
    with patch("finance.recurring_views.timezone.localdate", return_value=today), patch(
        "finance.recurring_services.timezone.localdate", return_value=today
    ):
        return client.get(reverse("recurring-review"))


def _series_inputs(person):
    from finance.planning_services import visible_projection_inputs

    return [
        item
        for item in visible_projection_inputs(person, today=TODAY, scope=Account.Scope.HOUSEHOLD)
        if item.source == "series"
    ]


@pytest.mark.django_db
def test_page_and_plan_pick_the_same_copy_when_a_later_transfer_sits_on_the_older_copy():
    from finance.models import TransferPair

    owner, _member, _outsider, older = _shared_bill()
    shared = older.members.first().transaction.account
    other = make_account(owner, name="Synthetic Other Joint", scope=Account.Scope.HOUSEHOLD, household=_household())
    newest = make_transaction(
        owner, shared, transaction_date=date(2026, 9, 30), amount_minor=-7000, description="Synthetic Internet"
    )
    newer = make_series(
        _add_member("third"), name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-7000
    )
    add_member(newer, newest)
    add_member(newer, older.members.get(transaction__transaction_date=date(2026, 8, 12)).transaction)
    # A confirmed transfer after both is not a charge: it must not make the $60 copy look current.
    leg = make_transaction(
        owner, shared, transaction_date=date(2026, 10, 1), amount_minor=-6000, description="Synthetic Internet"
    )
    add_member(older, leg)
    pair_leg = make_transaction(owner, other, transaction_date=date(2026, 10, 1), amount_minor=6000, description="Synthetic Move")
    TransferPair.objects.create(
        leg_a=leg,
        leg_b=pair_leg,
        status=TransferPair.Status.CONFIRMED,
        kind=TransferPair.Kind.TRANSFER,
        confidence=TransferPair.Confidence.HIGH,
        reasons=["synthetic"],
    )

    viewer = _add_member("fourth")
    shown = _page(viewer).context["confirmed"]
    planned = _series_inputs(viewer)

    assert [row.pk for row in shown] == [newer.pk]
    assert [(item.source_id, item.amount_minor) for item in planned] == [(newer.pk, 7000)]


@pytest.mark.django_db
def test_shared_row_ignores_archived_account_history_for_upcoming_and_price_change():
    owner, member, _outsider, series = _shared_bill()
    old_account = make_account(owner, name="Synthetic Old Joint", scope=Account.Scope.HOUSEHOLD, household=_household())
    add_member(
        series,
        make_transaction(owner, old_account, transaction_date=date(2026, 9, 29), amount_minor=-9000, description="Synthetic Internet"),
    )
    old_account.status = Account.Status.ARCHIVED
    old_account.archived_at = timezone.now()
    old_account.save(update_fields=["status", "archived_at"])

    page = _page(member)

    assert [item.expected_on for item in page.context["upcoming"]] == [date(2026, 10, 12)]
    assert page.context["price_changes"] == []


@pytest.mark.django_db
def test_totals_count_a_bill_once_when_the_viewer_owns_disjoint_copies_another_member_links():
    owner, member, _outsider, linking = _shared_bill()
    shared = linking.members.first().transaction.account
    by_month = {row.transaction.transaction_date.month: row.transaction for row in linking.members.all()}
    earlier = make_transaction(
        owner, shared, transaction_date=date(2026, 5, 12), amount_minor=-6000, description="Synthetic Internet"
    )
    first = make_series(member, name="Synthetic Internet A", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    last = make_series(member, name="Synthetic Internet C", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(first, earlier)
    add_member(first, by_month[7])
    add_member(last, by_month[8])
    add_member(last, by_month[9])

    page = _page(member)

    # Both owned copies stay as editable rows; the bill still costs one amount.
    assert {row.pk for row in page.context["confirmed"]} == {first.pk, last.pk}
    assert page.context["monthly_minor"] == confirmed_totals([linking])[0]
    assert page.context["annual_minor"] == confirmed_totals([linking])[1]


@pytest.mark.django_db
def test_shared_row_follows_the_households_current_charges_without_writing_to_the_owner():
    owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    # The member imports October's payment; nobody has confirmed a series holding it.
    make_transaction(member, shared, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet")
    before = (series.members.count(), RecurringSeries.objects.get(pk=series.pk).updated_at)

    page = _page(member, today=date(2026, 10, 20))

    assert page.context["missed_charges"] == []
    assert [item.expected_on for item in page.context["upcoming"]] == [date(2026, 11, 12)]
    assert [item.start for item in _series_inputs(member)] == [date(2026, 11, 12)]
    assert (series.members.count(), RecurringSeries.objects.get(pk=series.pk).updated_at) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("description", "amount_minor", "posted"),
    [
        ("Synthetic Water", -6000, date(2026, 10, 12)),
        ("Synthetic Internet", -20000, date(2026, 10, 12)),
        ("Synthetic Internet", -6000, date(2026, 10, 25)),
    ],
    ids=["other-merchant", "outside-amount-band", "outside-cadence-tolerance"],
)
def test_a_household_charge_that_does_not_fit_the_bill_leaves_it_missed(description, amount_minor, posted):
    _owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    make_transaction(member, shared, transaction_date=posted, amount_minor=amount_minor, description=description)

    page = _page(member, today=date(2026, 10, 30))

    assert [item.expected_on for item in page.context["missed_charges"]] == [date(2026, 10, 12)]


@pytest.mark.django_db
def test_only_a_household_bill_holds_a_payment_back_from_continuing_another_bill():
    from finance.bill_grouping import eligible_bill_charges
    from finance.recurring_services import resolve_household_bills

    _owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    october = make_transaction(
        member, shared, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet"
    )
    mixed = make_series(member, name="Synthetic Mixed", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(mixed, october)
    add_member(mixed, make_transaction(member, make_account(member, name="Member Private"), description="Private", amount_minor=-6000))

    def last_on():
        (bill,) = resolve_household_bills([series], eligible_bill_charges(member))
        return bill.last_on

    # A series with a private charge never reaches a household bill, so it holds nothing back.
    assert last_on() == date(2026, 10, 12)

    # Another household bill that holds the payment does.
    mixed.members.filter(transaction__description="Private").delete()
    assert last_on() == date(2026, 9, 12)


@pytest.mark.django_db
def test_a_single_account_plan_keeps_a_bill_whose_latest_payment_moved_to_that_account():
    from finance.planning_services import visible_projection_inputs

    owner, member, _outsider, series = _shared_bill()
    new_account = make_account(owner, name="Synthetic New Joint", scope=Account.Scope.HOUSEHOLD, household=_household())
    make_transaction(owner, new_account, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet")

    inputs = visible_projection_inputs(member, today=TODAY, account=new_account, scope=Account.Scope.HOUSEHOLD)

    assert [(item.source_id, item.start) for item in inputs if item.source == "series"] == [(series.pk, date(2026, 11, 12))]


@pytest.mark.django_db
def test_acknowledging_a_shared_rows_price_change_records_the_current_charge():
    _owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    make_transaction(member, shared, transaction_date=date(2026, 10, 12), amount_minor=-7000, description="Synthetic Internet")
    today = date(2026, 10, 13)
    assert [item.series.pk for item in _page(member, today=today).context["price_changes"]] == [series.pk]

    dismiss_price_change(member, series.pk)

    assert acknowledged_amounts(member, [series]) == {series.pk: {-7000}}
    assert _page(member, today=today).context["price_changes"] == []


@pytest.mark.django_db
def test_a_removal_by_another_bills_owner_does_not_hide_a_payment_from_this_bill():
    from finance.bill_grouping import eligible_bill_charges
    from finance.recurring_services import resolve_household_bills

    _owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    october = make_transaction(
        member, shared, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet"
    )
    phone = make_series(member, name="Synthetic Phone", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-3000)
    for month in (8, 9):
        add_member(
            phone,
            make_transaction(member, shared, transaction_date=date(2026, month, 3), amount_minor=-3000, description="Synthetic Phone"),
        )
    eligible = eligible_bill_charges(member)

    # The member removed the payment from their own grouping, but they do not own the Internet bill.
    RecurringExclusion.objects.create(person=member, transaction=october)
    bills = {bill.copies[0].pk: bill for bill in resolve_household_bills([series, phone], eligible)}
    assert bills[series.pk].last_on == date(2026, 10, 12)

    # Their removal does count against a bill they own a copy of.
    own = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(own, series.members.first().transaction)
    (bill,) = resolve_household_bills([series, own], eligible)
    assert bill.last_on == date(2026, 9, 12)


@pytest.mark.django_db
def test_a_payment_fitting_two_bills_goes_to_the_one_still_projecting_whatever_the_input_order():
    from finance.bill_grouping import eligible_bill_charges
    from finance.recurring_services import resolve_household_bills

    owner, member, _outsider, cancelled = _shared_bill()
    cancelled.cancelled_at = timezone.now()
    cancelled.save(update_fields=["cancelled_at"])
    shared = cancelled.members.first().transaction.account
    active = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for month in (8, 9):
        add_member(
            active,
            make_transaction(member, shared, transaction_date=date(2026, month, 14), amount_minor=-6000, description="Synthetic Internet"),
        )
    make_transaction(member, shared, transaction_date=date(2026, 10, 14), amount_minor=-6000, description="Synthetic Internet")
    eligible = eligible_bill_charges(member)

    for copies in ([cancelled, active], [active, cancelled]):
        last = {bill.copies[0].pk: bill.last_on for bill in resolve_household_bills(copies, eligible)}
        assert last == {cancelled.pk: date(2026, 9, 12), active.pk: date(2026, 10, 14)}


@pytest.mark.django_db
def test_the_calendar_follows_a_payment_that_moved_to_another_household_account():
    from finance.bills_calendar import calendar_inputs

    owner, member, _outsider, series = _shared_bill()
    new_account = make_account(owner, name="Synthetic New Joint", scope=Account.Scope.HOUSEHOLD, household=_household())
    payment = make_transaction(
        owner, new_account, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet"
    )

    (item,) = [row for row in calendar_inputs(member, scope=Account.Scope.HOUSEHOLD, today=date(2026, 10, 13)) if row.source_id == series.pk]

    assert (item.start, item.account_id, item.charge_transaction_id) == (date(2026, 11, 12), new_account.pk, payment.pk)


@pytest.mark.django_db
def test_a_former_members_series_does_not_hold_a_payment_from_the_remaining_bill():
    from finance.bill_grouping import eligible_bill_charges
    from finance.recurring_services import resolve_household_bills

    owner, member, _outsider, series = _shared_bill()
    departed = _add_member("departed")
    shared = series.members.first().transaction.account
    october = make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet"
    )
    held = make_series(departed, name="Synthetic Internet Old", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(held, october)
    eligible = eligible_bill_charges(member)

    (bill,) = resolve_household_bills([series], eligible)
    assert bill.last_on == date(2026, 9, 12)

    Membership.objects.filter(person=departed).update(ended_at=timezone.now())
    (bill,) = resolve_household_bills([series], eligible)
    assert bill.last_on == date(2026, 10, 12)


@pytest.mark.django_db
def test_a_series_spanning_another_household_does_not_hold_a_payment_from_this_bill():
    from finance.bill_grouping import eligible_bill_charges
    from finance.recurring_services import resolve_household_bills

    owner, member, outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    october = make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-6000, description="Synthetic Internet"
    )
    elsewhere = make_account(
        outsider, name="Synthetic Elsewhere", scope=Account.Scope.HOUSEHOLD, household=Household.objects.get(name="Other Household")
    )
    spanning = make_series(member, name="Synthetic Spanning", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(spanning, october)
    add_member(spanning, make_transaction(outsider, elsewhere, description="Synthetic Elsewhere", amount_minor=-6000))

    (bill,) = resolve_household_bills([series], eligible_bill_charges(member))

    assert bill.last_on == date(2026, 10, 12)


@pytest.mark.django_db
def test_a_charge_at_the_end_of_the_calendar_does_not_crash_a_bill_that_ends_there():
    from finance.bill_grouping import eligible_bill_charges
    from finance.recurring_services import resolve_household_bills

    owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    series.members.all().delete()
    for day in (date(9999, 9, 30), date(9999, 10, 31), date(9999, 11, 30)):
        add_member(series, make_transaction(owner, shared, transaction_date=day, amount_minor=-6000, description="Synthetic Internet"))
    make_transaction(owner, shared, transaction_date=date(9999, 12, 31), amount_minor=-6000, description="Synthetic Internet")

    (bill,) = resolve_household_bills([series], eligible_bill_charges(member))

    assert bill.last_on in (date(9999, 11, 30), date(9999, 12, 31))


def _two_copies_of_a_risen_bill(*, risen_minor=-9000):
    owner, member, _outsider, series = _shared_bill()
    copy = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    shared = series.members.first().transaction.account
    for item in series.members.all():
        add_member(copy, item.transaction)
    if risen_minor is not None:
        risen = make_transaction(
            owner, shared, transaction_date=date(2026, 10, 12), amount_minor=risen_minor, description="Synthetic Internet"
        )
        add_member(series, risen)
        add_member(copy, risen)
    return owner, member, series, copy


def _review_alerts(kind):
    return sorted(Alert.objects.filter(kind=kind).values_list("recipient_id", "dedupe_key"))


def _run_both_passes(owner, member, today):
    from finance.recurring_services import _raise_review_alerts

    _raise_review_alerts(owner, today=today)
    _raise_review_alerts(member, today=today)


@pytest.mark.django_db
def test_each_member_gets_one_price_alert_per_shared_bill_whoever_confirmed_it():
    owner, member, series, _copy = _two_copies_of_a_risen_bill()
    risen = series.members.order_by("-transaction__transaction_date").first().transaction_id

    _run_both_passes(owner, member, date(2026, 10, 13))
    _run_both_passes(owner, member, date(2026, 10, 14))

    key = f"recurring:bill:{risen}:-9000"
    assert _review_alerts(Alert.Kind.RECURRING_PRICE) == sorted([(owner.pk, key), (member.pk, key)])
    assert {alert.title for alert in Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE)} == {
        "Synthetic Internet changed from 60.00 USD to 90.00 USD"
    }


@pytest.mark.django_db
def test_a_later_charge_at_the_same_new_price_does_not_alert_again():
    owner, member, series, copy = _two_copies_of_a_risen_bill()
    _run_both_passes(owner, member, date(2026, 10, 13))
    shared = series.members.first().transaction.account
    later = make_transaction(
        owner, shared, transaction_date=date(2026, 11, 12), amount_minor=-9000, description="Synthetic Internet"
    )
    add_member(series, later)
    add_member(copy, later)

    _run_both_passes(owner, member, date(2026, 11, 13))

    assert Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE).count() == 2


@pytest.mark.django_db
def test_each_member_gets_one_missed_alert_per_shared_bill():
    owner, member, series, _copy = _two_copies_of_a_risen_bill(risen_minor=None)
    latest = series.members.order_by("-transaction__transaction_date").first().transaction_id

    _run_both_passes(owner, member, date(2026, 10, 20))

    key = f"recurring:bill:{latest}:missed:2026-10-12"
    assert _review_alerts(Alert.Kind.RECURRING_MISSED) == sorted([(owner.pk, key), (member.pk, key)])


@pytest.mark.django_db
def test_two_bills_from_one_merchant_still_alert_separately():
    owner, member, series, _copy = _two_copies_of_a_risen_bill()
    second_account = make_account(
        owner, name="Synthetic Second Joint", scope=Account.Scope.HOUSEHOLD, household=_household()
    )
    second = make_series(
        owner, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-2000, fingerprint="c" * 64
    )
    for month, amount in ((7, -2000), (8, -2000), (9, -2000), (10, -3000)):
        add_member(second, make_transaction(
            owner, second_account, transaction_date=date(2026, month, 20), amount_minor=amount,
            description="Synthetic Internet",
        ))

    _run_both_passes(owner, member, date(2026, 10, 21))

    for person in (owner, member):
        assert Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE, recipient=person).count() == 2


@pytest.mark.django_db
def test_dismissing_a_bills_price_change_silences_only_that_member():
    owner, member, series, copy = _two_copies_of_a_risen_bill()
    today = date(2026, 10, 13)

    dismiss_price_change(member, series.pk)
    _run_both_passes(owner, member, today)

    assert acknowledged_amounts(member, [series, copy]) == {series.pk: {-9000}, copy.pk: {-9000}}
    assert acknowledged_amounts(owner, [series, copy]) == {}
    assert [recipient for recipient, _key in _review_alerts(Alert.Kind.RECURRING_PRICE)] == [owner.pk]
    assert _page(member, today=today).context["price_changes"] == []
    _upcoming, owner_changes, _missed, _cancelled = build_recurring_review(owner, [series], today=today)
    assert [item.series.pk for item in owner_changes] == [series.pk]


@pytest.mark.django_db
def test_a_bill_alerted_before_grouping_is_not_alerted_again():
    owner, member, series, copy = _two_copies_of_a_risen_bill()
    Alert.objects.create(
        recipient=owner, kind=Alert.Kind.RECURRING_PRICE, title="Synthetic earlier", link="/recurring/",
        dedupe_key=f"recurring:{copy.pk}:-9000",
    )

    _run_both_passes(owner, member, date(2026, 10, 13))

    keys = dict(_review_alerts(Alert.Kind.RECURRING_PRICE))
    assert Alert.objects.filter(recipient=owner, kind=Alert.Kind.RECURRING_PRICE).count() == 1
    assert keys[member.pk].startswith("recurring:bill:")


@pytest.mark.django_db
def test_a_dismissal_on_another_members_copy_holds_for_a_copy_confirmed_later():
    owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    risen = make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    )
    add_member(series, risen)
    today = date(2026, 10, 13)
    dismiss_price_change(member, series.pk)
    own = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for item in series.members.all():
        add_member(own, item.transaction)

    _upcoming, changes, _missed, _cancelled = build_recurring_review(member, [own], today=today)

    assert changes == []
    assert [item.series.pk for item in build_recurring_review(owner, [series], today=today)[1]] == [series.pk]


@pytest.mark.django_db
def test_a_bill_alerted_while_shared_is_not_alerted_again_once_its_account_is_private():
    from finance.lifecycle_services import unshare_account
    from finance.recurring_services import _raise_review_alerts

    owner, _member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    add_member(series, make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    ))
    today = date(2026, 11, 25)
    _raise_review_alerts(owner, today=today)
    before = sorted(Alert.objects.filter(recipient=owner).values_list("kind", "dedupe_key"))
    assert {kind for kind, _key in before} == {Alert.Kind.RECURRING_PRICE, Alert.Kind.RECURRING_MISSED}
    assert all(key.startswith("recurring:bill:") for _kind, key in before)

    unshare_account(owner, shared.pk)
    _raise_review_alerts(owner, today=today)

    assert sorted(Alert.objects.filter(recipient=owner).values_list("kind", "dedupe_key")) == before


@pytest.mark.django_db
def test_a_dismissal_holds_on_a_copy_linked_to_it_only_through_another_members_copy():
    owner, member, _outsider, dismissed = _shared_bill()
    shared = dismissed.members.first().transaction.account

    def charge(day, amount_minor):
        return make_transaction(
            owner, shared, transaction_date=day, amount_minor=amount_minor, description="Synthetic Internet"
        )

    add_member(dismissed, charge(date(2026, 10, 12), -9000))
    today = date(2026, 10, 13)
    dismiss_price_change(member, dismissed.pk)
    own = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for month in (4, 5, 6):
        add_member(own, charge(date(2026, month, 12), -6000))
    add_member(own, charge(date(2026, 10, 13), -9000))
    assert [item.series.pk for item in build_recurring_review(member, [own], today=today)[1]] == [own.pk]

    linker = make_series(owner, name="Synthetic Internet Link", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    add_member(linker, own.members.order_by("transaction__transaction_date").last().transaction)
    add_member(linker, dismissed.members.order_by("transaction__transaction_date").last().transaction)

    assert build_recurring_review(member, [own], today=today)[1] == []


@pytest.mark.django_db
def test_a_dismissal_does_not_spread_through_a_series_with_private_charges():
    from finance.recurring_services import _raise_review_alerts

    owner, member, _outsider, bill = _shared_bill()
    shared = bill.members.first().transaction.account
    add_member(bill, make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    ))
    today = date(2026, 10, 14)
    dismiss_price_change(member, bill.pk)
    private = make_account(member, name="Synthetic Own Card")
    mixed = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for item in bill.members.order_by("transaction__transaction_date")[:2]:
        add_member(mixed, item.transaction)
    for day, amount_minor in ((date(2026, 9, 13), -6000), (date(2026, 10, 13), -9000)):
        add_member(mixed, make_transaction(
            member, private, transaction_date=day, amount_minor=amount_minor, description="Synthetic Internet"
        ))

    assert [item.series.pk for item in build_recurring_review(member, [mixed], today=today)[1]] == [mixed.pk]
    _raise_review_alerts(member, today=today)
    assert _review_alerts(Alert.Kind.RECURRING_PRICE) == [(member.pk, f"recurring:{mixed.pk}:-9000")]


@pytest.mark.django_db
def test_a_dismissal_holds_after_the_copy_confirmed_later_turns_private():
    from finance.lifecycle_services import unshare_account
    from finance.recurring_services import _raise_review_alerts

    owner, member, _outsider, original = _shared_bill()
    shared = original.members.first().transaction.account
    add_member(original, make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    ))
    others = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    charges = [item.transaction for item in original.members.all()]
    for txn in charges:
        add_member(others, txn)
    original.delete()
    today = date(2026, 10, 13)
    dismiss_price_change(owner, others.pk)
    own = make_series(owner, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for txn in charges:
        add_member(own, txn)

    unshare_account(owner, shared.pk)
    _raise_review_alerts(owner, today=today)

    assert build_recurring_review(owner, [own], today=today)[1] == []
    assert not Alert.objects.filter(recipient=owner, kind=Alert.Kind.RECURRING_PRICE).exists()


@pytest.mark.django_db
def test_a_dismissal_links_through_the_viewers_series_outside_the_rows_shown():
    from finance.recurring_services import _raise_review_alerts

    owner, member, _outsider, dismissed = _shared_bill()
    shared = dismissed.members.first().transaction.account

    def charge(day, amount_minor):
        return make_transaction(
            owner, shared, transaction_date=day, amount_minor=amount_minor, description="Synthetic Internet"
        )

    add_member(dismissed, charge(date(2026, 10, 12), -9000))
    dismiss_price_change(member, dismissed.pk)
    older = [charge(date(2026, month, 12), -6000) for month in (4, 5, 6)]
    history = make_series(member, name="Synthetic Internet Old", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for txn in [*older, dismissed.members.order_by("transaction__transaction_date").first().transaction]:
        add_member(history, txn)
    later = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for txn in [*older, charge(date(2026, 10, 13), -9000)]:
        add_member(later, txn)

    assert acknowledged_amounts(member, [later]) == {later.pk: {-9000}}
    _raise_review_alerts(member, today=date(2026, 10, 14))
    assert not Alert.objects.filter(recipient=member, kind=Alert.Kind.RECURRING_PRICE).exists()


@pytest.mark.django_db
def test_an_older_charge_at_the_new_price_joining_the_bill_does_not_alert_again():
    owner, member, _outsider, bill = _shared_bill()
    shared = bill.members.first().transaction.account

    def charge(day):
        return make_transaction(owner, shared, transaction_date=day, amount_minor=-9000, description="Synthetic Internet")

    missing = charge(date(2026, 9, 20))
    risen = charge(date(2026, 10, 12))
    add_member(bill, risen)
    today = date(2026, 10, 14)
    _run_both_passes(owner, member, today)
    before = _review_alerts(Alert.Kind.RECURRING_PRICE)
    assert [key for _recipient, key in before] == [f"recurring:bill:{risen.pk}:-9000"] * 2

    copy = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for txn in [*(item.transaction for item in bill.members.all()), missing]:
        add_member(copy, txn)
    _run_both_passes(owner, member, today)

    assert _review_alerts(Alert.Kind.RECURRING_PRICE) == before


@pytest.mark.django_db
def test_dismissing_a_mixed_series_private_charge_leaves_a_household_bills_flag():
    owner, member, _outsider, bill = _shared_bill()
    shared = bill.members.first().transaction.account
    household_rise = make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    )
    add_member(bill, household_rise)
    private = make_account(member, name="Synthetic Own Card")
    mixed = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for item in bill.members.order_by("transaction__transaction_date")[:2]:
        add_member(mixed, item.transaction)
    add_member(mixed, household_rise)
    add_member(mixed, make_transaction(
        member, private, transaction_date=date(2026, 10, 13), amount_minor=-9000, description="Synthetic Internet"
    ))
    today = date(2026, 10, 14)
    dismiss_price_change(member, mixed.pk)

    assert acknowledged_amounts(member, [bill]) == {}
    assert [item.series.pk for item in build_recurring_review(member, [bill], today=today)[1]] == [bill.pk]


@pytest.mark.django_db
def test_an_archived_private_charge_still_keeps_a_series_out_of_household_dismissals():
    from django.db.models import Prefetch

    owner, member, _outsider, bill = _shared_bill()
    shared = bill.members.first().transaction.account
    add_member(bill, make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    ))
    dismiss_price_change(member, bill.pk)
    private = make_account(member, name="Synthetic Own Card")
    undone = make_transaction(
        member, private, transaction_date=date(2026, 9, 20), amount_minor=-6000, description="Synthetic Internet"
    )
    mixed = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for item in bill.members.order_by("transaction__transaction_date")[:3]:
        add_member(mixed, item.transaction)
    add_member(mixed, undone)
    add_member(mixed, make_transaction(
        owner, shared, transaction_date=date(2026, 10, 13), amount_minor=-9000, description="Synthetic Internet"
    ))
    Transaction.objects.filter(pk=undone.pk).update(status=Transaction.Status.ARCHIVED, archived_at=timezone.now())
    # As the weekly digest loads it: only the still-active charges.
    shown = RecurringSeries.objects.prefetch_related(
        Prefetch(
            "members",
            queryset=RecurringSeriesMember.objects.filter(transaction__status=Transaction.Status.ACTIVE)
            .select_related("transaction__account"),
        )
    ).get(pk=mixed.pk)

    assert acknowledged_amounts(member, [shown]) == {}


@pytest.mark.django_db
def test_a_dismissal_on_a_merged_away_copy_moves_to_the_surviving_series():
    from finance.recurring_services import _raise_review_alerts, merge_recurring_series

    owner, member, _outsider, series = _shared_bill()
    shared = series.members.first().transaction.account
    risen = make_transaction(
        owner, shared, transaction_date=date(2026, 10, 12), amount_minor=-9000, description="Synthetic Internet"
    )
    add_member(series, risen)
    today = date(2026, 10, 13)
    dismiss_price_change(member, series.pk)
    own = make_series(member, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000)
    for item in series.members.all():
        add_member(own, item.transaction)
    target = make_series(
        owner, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000,
        fingerprint="d" * 64,
    )
    add_member(target, make_transaction(
        owner, shared, transaction_date=date(2026, 6, 12), amount_minor=-6000, description="Synthetic Internet"
    ))

    merge_recurring_series(owner, series.pk, target.pk)
    _raise_review_alerts(member, today=today)

    assert acknowledged_amounts(member, [own]) == {own.pk: {-9000}}
    assert build_recurring_review(member, [own], today=today)[1] == []
    assert not Alert.objects.filter(kind=Alert.Kind.RECURRING_PRICE, recipient=member).exists()


@pytest.mark.django_db
def test_merging_keeps_each_members_latest_dismissal_when_both_series_had_one():
    from finance.models import RecurringPriceAcknowledgement
    from finance.recurring_services import merge_recurring_series

    owner, member, _outsider, series = _shared_bill()
    older, newer = series.members.order_by("transaction__transaction_date")[:2]
    target = make_series(
        owner, name="Synthetic Internet", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-6000,
        fingerprint="d" * 64,
    )
    add_member(target, older.transaction)
    stale = timezone.now() - timedelta(days=30)
    for person, series_row, txn in (
        (member, target, older.transaction),
        (member, series, newer.transaction),
        (owner, series, older.transaction),
        (owner, target, newer.transaction),
    ):
        RecurringPriceAcknowledgement.objects.create(
            person=person, series=series_row, amount_minor=txn.amount_minor, transaction=txn
        )
    RecurringPriceAcknowledgement.objects.filter(
        Q(person=member, series=target) | Q(person=owner, series=series)
    ).update(updated_at=stale)

    merge_recurring_series(owner, series.pk, target.pk)

    assert sorted(RecurringPriceAcknowledgement.objects.values_list("person_id", "series_id", "transaction_id")) == sorted(
        [(member.pk, target.pk, newer.transaction_id), (owner.pk, target.pk, newer.transaction_id)]
    )


def _confirmed_row(html, series):
    start = html.index(f'<tr id="series-{series.pk}">')
    return html[start:html.index("</tr>", start)]


def _upcoming_section(html):
    start = html.index('aria-labelledby="recurring-upcoming"')
    return html[start:html.index("</section>", start)]


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_confirmed_rows_show_the_next_charge_date_past_the_upcoming_horizon(_refresh_today, _view_today):
    from django.template.defaultfilters import date as date_filter

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    rows = {}
    for name, cadence, last_on in (
        ("Synthetic Annual Renewal", RecurringSeries.Cadence.ANNUAL, date(2025, 12, 10)),
        ("Synthetic Monthly Stream", RecurringSeries.Cadence.MONTHLY, date(2026, 9, 15)),
        ("Synthetic Late Gym", RecurringSeries.Cadence.MONTHLY, date(2026, 9, 1)),
        ("Synthetic Lost Club", RecurringSeries.Cadence.MONTHLY, date(2026, 8, 1)),
    ):
        rows[name] = make_series(owner, name=name, cadence=cadence)
        add_member(rows[name], make_transaction(owner, account, transaction_date=last_on, description=name))
    # A charge so late that the next one would fall past the end of the calendar: no expected date.
    rows["Synthetic Empty"] = make_series(owner, name="Synthetic Empty", cadence=RecurringSeries.Cadence.ANNUAL)
    add_member(
        rows["Synthetic Empty"],
        make_transaction(owner, account, transaction_date=date(9999, 6, 1), description="Synthetic Empty"),
    )

    client = Client()
    client.force_login(owner.user)
    html = client.get(reverse("recurring-review")).content.decode()
    upcoming = _upcoming_section(html)

    annual = _confirmed_row(html, rows["Synthetic Annual Renewal"])
    assert f"Next charge {date_filter(date(2026, 12, 10))}" in annual  # 68 days out
    assert "Synthetic Annual Renewal" not in upcoming
    monthly = _confirmed_row(html, rows["Synthetic Monthly Stream"])
    assert f"Next charge {date_filter(date(2026, 10, 15))}" in monthly
    assert "Synthetic Monthly Stream" in upcoming
    assert "Next charge —" in _confirmed_row(html, rows["Synthetic Empty"])
    # Late inside the tolerance reads as due, as in Upcoming; past it, as missed.
    assert f"Due, expected {date_filter(date(2026, 10, 1))}" in _confirmed_row(html, rows["Synthetic Late Gym"])
    lost = _confirmed_row(html, rows["Synthetic Lost Club"])
    assert "Missed" in lost and f"expected {date_filter(date(2026, 9, 1))}" in lost
    assert "Next charge" not in lost
    # Phones read the annual cost on the stacked line; the Annual column is hidden there.
    flat = " ".join(annual.split())
    assert f"annual {render_amount(rows['Synthetic Annual Renewal'].annual_display)}" in flat


def render_amount(display):
    from django.template.loader import render_to_string

    return " ".join(render_to_string("finance/_amount.html", {"value": display, "tone": "out"}).split())


@pytest.mark.django_db
@patch("finance.recurring_views.timezone.localdate", return_value=TODAY)
@patch("finance.recurring_services.timezone.localdate", return_value=TODAY)
def test_a_shared_bill_row_shows_the_date_the_upcoming_list_uses(_refresh, _view):
    _owner, member, _outsider, series = _shared_bill()
    client = Client()
    client.force_login(member.user)
    page = client.get(reverse("recurring-review"))
    [item] = page.context["upcoming"]
    assert item.series.pk == series.pk
    [row] = page.context["confirmed"]
    assert row.next_charge.expected_on == item.expected_on == date(2026, 10, 12)
    assert "Next charge Oct. 12, 2026" in _confirmed_row(page.content.decode(), series)


def _needs_attention(page):
    html = page.content.decode()
    return html[html.index('id="recurring-attention"'):html.index('id="recurring-upcoming"')]


def _cancel_button(series):
    return f'aria-label="Mark cancelled: {series.display_name}"'


def _post_cancel(person, series):
    client = Client()
    client.force_login(person.user)
    return client.post(reverse("recurring-review"), {"series_id": series.pk, "action": "cancel"})


@pytest.mark.django_db
def test_a_missed_card_offers_mark_cancelled_and_cancelling_drops_it_from_missed_and_totals():
    owner, member, _outsider, series = _shared_bill()
    late = date(2026, 11, 20)  # September's charge was the last; October 12 never came.

    for viewer in (owner, member):
        page = _page(viewer, today=late)
        assert [item.series.pk for item in page.context["missed_charges"]] == [series.pk]
        assert page.context["monthly_minor"] > 0
        card = _needs_attention(page)
        assert _cancel_button(series) in card
        assert f'name="series_id" value="{series.pk}"' in card
        assert 'name="action" value="cancel"' in card

    assert _post_cancel(member, series).status_code == 302
    series.refresh_from_db()
    assert series.cancelled_at is not None

    after = _page(member, today=late)
    assert after.context["missed_charges"] == []
    assert after.context["monthly_minor"] == 0
    assert after.context["annual_minor"] == 0
    assert _cancel_button(series) not in _needs_attention(after)
    # The same undo as the row menu: the series waits in Cancelled with Undo cancel.
    assert [item.series.pk for item in after.context["cancelled_series"]] == [series.pk]
    assert 'name="action" value="undo_cancel"' in after.content.decode()


@pytest.mark.django_db
def test_a_missed_card_hides_mark_cancelled_from_a_member_who_may_not_cancel_the_series():
    owner, member, _outsider, shared_series = _shared_bill()
    # A series holding a private charge stays with its owner (#335).
    private = make_account(owner, name="Owner Private")
    mixed = make_series(owner, name="Synthetic Mixed", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-3000)
    add_member(mixed, make_transaction(owner, private, transaction_date=date(2026, 8, 20), amount_minor=-3000, description="Synthetic Mixed"))
    add_member(mixed, make_transaction(owner, shared_series.members.first().transaction.account, transaction_date=date(2026, 9, 20), amount_minor=-3000, description="Synthetic Mixed"))
    late = date(2026, 11, 25)

    owner_page = _page(owner, today=late)
    assert mixed.pk in [item.series.pk for item in owner_page.context["missed_charges"]]
    assert _cancel_button(mixed) in _needs_attention(owner_page)

    member_page = _page(member, today=late)
    assert [item.series.pk for item in member_page.context["missed_charges"]] == [shared_series.pk]
    assert _cancel_button(shared_series) in _needs_attention(member_page)
    assert _cancel_button(mixed) not in member_page.content.decode()
    assert f'name="series_id" value="{mixed.pk}"' not in member_page.content.decode()
    assert _post_cancel(member, mixed).status_code == 404
    mixed.refresh_from_db()
    assert mixed.cancelled_at is None


@pytest.mark.django_db
@pytest.mark.parametrize(("days_overdue", "ended"), [(35, False), (59, False), (60, True), (70, True)])
def test_a_monthly_series_two_periods_overdue_may_have_ended(days_overdue, ended):
    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name="Synthetic Stream", cadence=RecurringSeries.Cadence.MONTHLY)
    add_member(series, make_transaction(owner, account, transaction_date=date(2026, 8, 15), description="Synthetic Stream"))
    expected = date(2026, 9, 15)
    today = expected + timedelta(days=days_overdue)

    missed = missed_charge(series, owner, today=today)
    assert missed is not None
    assert missed.expected_on == expected
    assert missed.may_have_ended is ended

    card = _needs_attention(_page(owner, today=today))
    assert "Expected Sept. 15, 2026, not seen" in card
    assert ("May have ended" in card) is ended


@pytest.mark.django_db
def test_a_missed_card_for_a_series_the_viewer_may_not_cancel_renders_without_the_cancel_form():
    from django.template.loader import render_to_string
    from django.test import RequestFactory

    from finance.recurring_review import cancellable_series_ids

    owner, member, _outsider, shared_series = _shared_bill()
    # The Recurring page never lists a series its viewer may not cancel, so
    # render the card itself for one: a series holding a private charge (#335).
    private = make_account(owner, name="Owner Private")
    mixed = make_series(owner, name="Synthetic Mixed", cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-3000)
    add_member(mixed, make_transaction(owner, private, transaction_date=date(2026, 8, 20), amount_minor=-3000, description="Synthetic Mixed"))
    item = missed_charge(mixed, owner, today=date(2026, 11, 25))
    assert item is not None and item.may_have_ended

    def card(viewer):
        request = RequestFactory().get("/recurring/")
        request.user = viewer.user
        context = {"item": item, "cancellable_ids": cancellable_series_ids(viewer, [mixed, shared_series])}
        return render_to_string("finance/_recurring_missed_card.html", context, request=request)

    for_owner = card(owner)
    assert "Synthetic Mixed" in for_owner
    assert _cancel_button(mixed) in for_owner
    assert 'name="action" value="cancel"' in for_owner

    for_member = card(member)
    assert "Synthetic Mixed" in for_member
    assert "May have ended" in for_member
    assert "<form" not in for_member
    assert _cancel_button(mixed) not in for_member
    assert cancellable_series_ids(member, [mixed, shared_series]) == {shared_series.pk}


# A missed charge on an import-only account waits for the month's import (#964).

STREAMING = "Synthetic Streaming"
MONTH_ENDS = {8: date(2026, 8, 31), 9: date(2026, 9, 30), 10: date(2026, 10, 31), 11: date(2026, 11, 30)}
BEFORE_IMPORT = date(2026, 11, 14)  # November 3 is missed; November is not imported yet.
AFTER_IMPORT = date(2026, 12, 2)


def _imported_months(owner, account, series_list):
    """August to October charges, each imported with a statement for its month."""
    for month in (8, 9, 10):
        txn = make_transaction(
            owner, account, transaction_date=date(2026, month, 3), amount_minor=-1500, description=STREAMING,
            range_start=date(2026, month, 1), range_end=MONTH_ENDS[month],
        )
        for series in series_list:
            add_member(series, txn)
    return txn


def _import_statement(owner, account, start, end, **fields):
    """A statement for start..end that holds no charge for the bill."""
    return ImportBatch.objects.create(
        account=account, imported_by=owner, source_file_sha256=sha256(f"{account.pk}-{start}-{end}".encode()).hexdigest(),
        date_range_start=start, date_range_end=end, **{"source": ImportBatch.Source.HUNTINGTON, **fields},
    )


def _missed_alerts():
    return sorted(Alert.objects.filter(kind=Alert.Kind.RECURRING_MISSED).values_list("recipient_id", "dedupe_key"))


def _link(owner, account, mode):
    from finance.models import AccountLink, SimpleFinConnection

    connection = SimpleFinConnection.objects.create(owner=owner, encrypted_access_url=b"synthetic")
    return AccountLink.objects.create(
        connection=connection, account=account, simplefin_account_id="CON-1:sf-synthetic",
        cutover_date=date(2026, 8, 1), mode=mode,
    )


@pytest.mark.django_db
def test_no_missed_alert_while_the_expected_month_is_not_imported():
    from finance.recurring_services import _raise_review_alerts

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    _imported_months(owner, account, [series])

    _raise_review_alerts(owner, today=BEFORE_IMPORT)

    assert _missed_alerts() == []


@pytest.mark.django_db
def test_a_statement_covering_the_expected_date_without_the_charge_raises_the_alert_once():
    from finance.recurring_services import _raise_review_alerts

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    _imported_months(owner, account, [series])
    _raise_review_alerts(owner, today=BEFORE_IMPORT)

    _import_statement(owner, account, date(2026, 11, 1), MONTH_ENDS[11])
    _raise_review_alerts(owner, today=AFTER_IMPORT)
    _raise_review_alerts(owner, today=AFTER_IMPORT + timedelta(days=1))

    assert _missed_alerts() == [(owner.pk, f"recurring:{series.pk}:missed:2026-11-03")]
    assert Alert.objects.get(kind=Alert.Kind.RECURRING_MISSED).title == (
        f"{STREAMING} was expected on 2026-11-03 and was not seen"
    )


@pytest.mark.django_db
def test_a_shared_bill_waits_for_the_import_and_then_alerts_each_member_once():
    owner = make_person("owner")
    member = make_person("member")
    household = make_household(owner, member)
    shared = make_account(owner, name="Synthetic Joint", scope=Account.Scope.HOUSEHOLD, household=household)
    series = make_series(owner, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    copy = make_series(member, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    latest = _imported_months(owner, shared, [series, copy])

    _run_both_passes(owner, member, BEFORE_IMPORT)
    assert _missed_alerts() == []

    _import_statement(member, shared, date(2026, 11, 1), MONTH_ENDS[11])
    _run_both_passes(owner, member, AFTER_IMPORT)
    _run_both_passes(owner, member, AFTER_IMPORT + timedelta(days=1))

    key = f"recurring:bill:{latest.pk}:missed:2026-11-03"
    assert _missed_alerts() == sorted([(owner.pk, key), (member.pk, key)])


@pytest.mark.django_db
def test_a_balances_only_link_does_not_count_as_the_months_import():
    """Its sync batches run through today with no transactions, as import-due reads them (#428)."""
    from finance.models import AccountLink
    from finance.recurring_services import _raise_review_alerts

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    link = _link(owner, account, AccountLink.Mode.BALANCES_ONLY)
    series = make_series(owner, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    _imported_months(owner, account, [series])
    _import_statement(
        owner, account, date(2026, 8, 1), BEFORE_IMPORT,
        source=ImportBatch.Source.SIMPLEFIN, simplefin_account_id=link.simplefin_account_id,
    )

    _raise_review_alerts(owner, today=BEFORE_IMPORT)

    assert _missed_alerts() == []


@pytest.mark.django_db
def test_a_synced_account_alerts_as_before_even_when_its_sync_is_behind():
    from finance.models import AccountLink
    from finance.recurring_services import _raise_review_alerts

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    link = _link(owner, account, AccountLink.Mode.TRANSACTIONS)
    series = make_series(owner, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    _imported_months(owner, account, [series])
    # Sync-shaped batches: SimpleFIN, the link's remote id, ending October 31.
    ImportBatch.objects.filter(account=account).update(
        source=ImportBatch.Source.SIMPLEFIN, simplefin_account_id=link.simplefin_account_id
    )

    _raise_review_alerts(owner, today=BEFORE_IMPORT)

    assert _missed_alerts() == [(owner.pk, f"recurring:{series.pk}:missed:2026-11-03")]


@pytest.mark.django_db
def test_an_account_never_imported_from_a_statement_alerts_as_before():
    """Import-due never prompts for it, so the alert is the only signal."""
    from finance.recurring_services import _raise_review_alerts

    owner = make_person("owner")
    make_household(owner)
    account = make_account(owner)
    series = make_series(owner, name=STREAMING, cadence=RecurringSeries.Cadence.MONTHLY, typical_minor=-1500)
    _imported_months(owner, account, [series])
    ImportBatch.objects.filter(account=account).update(source=ImportBatch.Source.MANUAL)

    _raise_review_alerts(owner, today=BEFORE_IMPORT)

    assert _missed_alerts() == [(owner.pk, f"recurring:{series.pk}:missed:2026-11-03")]
