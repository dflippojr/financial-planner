from __future__ import annotations

import base64
import hashlib
import logging
from datetime import date, datetime, timedelta, UTC
from types import SimpleNamespace
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from finance.alert_email import notify_after_alert_run
from finance.csv_import.fingerprint import transaction_fingerprint
from finance.csv_import.parser import parse_posted_date
from finance.csv_import.profiles import POSTED_DATE_MAPPINGS
from finance.date_bounds import activity_date_error
from finance.encryption import check_encryption_key, decrypt_access_url, encrypt_access_url
from finance.households import current_household
from finance.audit_services import append_event
from finance.audit_operations import execution, operation, outcome, member_operation
from finance.lifecycle_services import create_account, lock_actor_household
from finance.access import DENIED, require_person
from finance.models import (
    Account,
    AuditEvent,
    AccountLink,
    BalanceSnapshot,
    ImportBatch,
    Membership,
    SimpleFinClaim,
    SimpleFinConnection,
    Transaction,
)
from finance.fx_rates import APP_CURRENCY, RateBook, RateUnavailable, currency_code, to_usd_minor
from finance.simplefin_budget import reserve_request
from finance.simplefin_client import CLAIM_DEADLINE_SECONDS, claim_access_url, fetch_accounts
from finance.imported_values import imported_days
from finance.provisional_flags import settle_provisional_rows, settle_unlinked_accounts
from finance.provisional_rows import retire_matched_provisional_rows
from finance.simplefin_earlier_ids import (
    EarlierIdOverlaps,
    earlier_id_counts,
    overlap_with_earlier_ids,
    sent_key,
    simplefin_rows,
)
from finance.simplefin_file_days import file_owned_through, latest_file_day
from finance.simplefin_health import read_record, schedule_health_push, stored_read
from finance.simplefin_errors import (
    SimpleFinAlreadyClaimed,
    SimpleFinError,
    SimpleFinRateLimited,
    capped_window_days,
    clean_text,
    is_api_usage_notice,
    provider_errors,
    remote_account_key,
)

logger = logging.getLogger(__name__)

MAX_BIGINT = 2**63 - 1
# Ids are stored in 255-character columns; descriptions are capped so one
# provider row cannot bloat every page that lists it.
MAX_ID_CHARS = 255
from .input_limits import MAX_DESCRIPTION_CHARS
from .account_locks import refund_dependency_transaction, lock_accounts, lock_refund_dependency_accounts
# Minor units of a signed 64-bit column have at most 19 digits, so an amount
# with a larger exponent is rejected before any arithmetic.
MAX_AMOUNT_ADJUSTED_EXPONENT = 18
NO_CURRENCY = "SimpleFIN did not report a usable currency for it."
UNSTORABLE_AMOUNT = "SimpleFIN sent an amount that could not be stored."
INVALID_TOKEN = "That setup token is not a valid SimpleFIN token."  # noqa: S105 - not a secret
UNSTORABLE_ID = "SimpleFIN sent a transaction id that could not be stored."
KEY_NOT_CONFIGURED = (
    "The server's encryption key is not configured, so your setup token was not used. "
    "Ask whoever runs this server to set FIELD_ENCRYPTION_KEY, then connect again with the same token."
)
ALREADY_CONNECTED = "Disconnect the existing SimpleFIN connection before adding another."
CLAIM_IN_PROGRESS = (
    "That setup token is already being claimed. Your connection appears here once SimpleFIN answers. "
    "If it does not, create a new setup token."
)
# A claim left by a process that stopped mid-request no longer blocks a retry
# once every claim that started with it has passed its deadline.
STALE_CLAIM_SECONDS = 2 * CLAIM_DEADLINE_SECONDS
RATE_LIMITED = "Wait 15 minutes between Sync now requests."
LINKS_CHANGED = "Account links changed while SimpleFIN was syncing. Sync again."
UNEXPECTED_FAILURE = "The sync could not be completed. It will be retried on the next scheduled run."


def _latest_posted_date(active):
    """The latest posted date a card export recorded for one of `active` rows, or None (#568)."""
    latest = None
    rows = active.filter(import_batch__source__in=POSTED_DATE_MAPPINGS).values_list(
        "import_batch__source", "original_fields"
    )
    for source, original_fields in rows.iterator():
        mapping = POSTED_DATE_MAPPINGS[source]
        cell = (original_fields or {}).get(mapping.posted_date_column)
        posted = parse_posted_date(cell, mapping.date_format) if isinstance(cell, str) else None
        if posted is not None and (latest is None or posted > latest):
            latest = posted
    return latest


def default_cutover_date(account) -> date:
    """The day after the latest active row, compared by the date SimpleFIN would give it.

    A redated row counts by the day it was imported with (#1031): SimpleFIN
    still sends the transaction on that day.
    """
    active = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
    span = imported_days(active)
    if span is None:
        return timezone.localdate()
    latest = span[1]
    posted = _latest_posted_date(active)
    if posted is not None and posted > latest:
        latest = posted
    return latest + timedelta(days=1)


def decode_setup_token(token: str) -> str:
    compact = (token or "").strip()
    if not compact:
        raise SimpleFinError("Paste a SimpleFIN setup token.")
    padding = "=" * ((4 - len(compact) % 4) % 4)
    try:
        decoded = base64.b64decode(compact + padding, validate=False).decode("utf-8").strip()
    except ValueError:
        raise SimpleFinError(INVALID_TOKEN) from None
    parts = urlsplit(decoded)
    if parts.scheme != "https" or not parts.netloc:
        raise SimpleFinError(INVALID_TOKEN)
    return decoded


def _mode_for_account_type(account_type: str) -> str:
    if account_type in (Account.Type.INVESTMENT, Account.Type.LOAN):
        return AccountLink.Mode.BALANCES_ONLY
    return AccountLink.Mode.TRANSACTIONS


class AccountSkipped(Exception):
    """One linked account cannot sync now; the rest of its connection still does."""


def _finite_amount(value: str) -> Decimal:
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError) as exc:
        raise SimpleFinError(UNSTORABLE_AMOUNT) from exc
    if not amount.is_finite() or amount.adjusted() > MAX_AMOUNT_ADJUSTED_EXPONENT:
        raise SimpleFinError(UNSTORABLE_AMOUNT)
    return amount


def decimal_to_minor(value: str) -> int:
    amount = _finite_amount(value)
    with localcontext() as context:
        context.traps[Inexact] = True
        try:
            minor = amount.scaleb(2)
        except Inexact:
            raise SimpleFinError(UNSTORABLE_AMOUNT) from None
    if minor != minor.to_integral_value():
        raise SimpleFinError(UNSTORABLE_AMOUNT)
    minor_int = int(minor)
    if abs(minor_int) > MAX_BIGINT:
        raise SimpleFinError(UNSTORABLE_AMOUNT)
    return minor_int


def _posted_stamp(posted) -> int | None:
    """A positive epoch-seconds value, or None when missing or malformed."""
    if isinstance(posted, bool):
        return None
    try:
        stamp = int(posted)
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp if stamp > 0 else None


def posted_date(posted) -> date | None:
    """The local date of a SimpleFIN timestamp, or None when it is unusable or implausible."""
    stamp = _posted_stamp(posted)
    if stamp is None:
        return None
    try:
        day = timezone.localtime(datetime.fromtimestamp(stamp, tz=UTC)).date()
    except (OverflowError, OSError, ValueError):
        return None
    return None if activity_date_error(day) else day


UNREADABLE_CONNECTION = (
    "This connection can no longer be read with the current encryption key. "
    "Disconnect it and connect SimpleFIN again."
)


def _readable_access_url(connection) -> str:
    """Decrypt the access URL, turning a key mismatch into a safe, actionable error."""
    try:
        return decrypt_access_url(connection.encrypted_access_url)
    except ImproperlyConfigured:
        raise SimpleFinError(UNREADABLE_CONNECTION) from None


def _connection_name_by_id(payload: dict) -> dict[str, str]:
    names = {}
    for item in payload.get("connections") or []:
        if isinstance(item, dict) and item.get("conn_id"):
            names[clean_text(item["conn_id"])] = clean_text(item.get("name") or "")[:200]
    return names


def _remote_accounts(payload: dict):
    """(key, item) for each usable account; one whose key cannot be stored is left out."""
    for item in payload.get("accounts") or []:
        if isinstance(item, dict) and item.get("id"):
            key = remote_account_key(item)
            if len(key) <= MAX_ID_CHARS:
                yield key, item


def _account_row(key: str, item: dict, names: dict[str, str]) -> dict:
    conn_id = clean_text(item.get("conn_id") or "")
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    reported_type = extra.get("type") or extra.get("account-type") or ""
    if not isinstance(reported_type, str):
        reported_type = ""
    return {
        "id": key,
        "name": clean_text(item.get("name") or "Account")[:200],
        "institution": names.get(conn_id) or clean_text(item.get("conn_name") or "")[:200],
        "type": clean_text(reported_type)[:80] or "Not provided by SimpleFIN",
        "currency": clean_text(item.get("currency") or "").strip()[:10],
    }


def listed_accounts(payload: dict) -> list[dict]:
    names = _connection_name_by_id(payload)
    return [_account_row(key, item, names) for key, item in _remote_accounts(payload)]


def claim_connection(principal, setup_token: str) -> SimpleFinConnection:
    """Claim a setup token and store the encrypted Access URL.

    The outbound claim runs before any transaction or row lock, so a slow
    provider never holds up other household members' writes. A setup token
    works once, so a second request with the same token (a double-clicked
    Connect) is refused before it reaches SimpleFIN. Otherwise SimpleFIN would
    answer 403 and the member would be told to treat the token as compromised.
    The encryption key is checked first for the same reason: SimpleFIN mints
    the Access URL when the token is claimed, so one the app cannot store
    would be lost and the token spent.
    """
    person = require_person(principal)
    if SimpleFinConnection.objects.filter(owner=person).exists():
        raise SimpleFinAlreadyClaimed(ALREADY_CONNECTED)
    claim_url = decode_setup_token(setup_token)
    try:
        check_encryption_key()
    except ImproperlyConfigured:
        raise SimpleFinError(KEY_NOT_CONFIGURED) from None
    claim = _start_claim(person, claim_url)
    try:
        # The other request stores its connection before it ends its claim.
        if SimpleFinConnection.objects.filter(owner=person).exists():
            raise SimpleFinAlreadyClaimed(ALREADY_CONNECTED)
        access_url = claim_access_url(claim_url)
        return _store_claimed_connection(person, access_url)
    finally:
        SimpleFinClaim.objects.filter(pk=claim.pk).delete()


def _start_claim(person, claim_url: str) -> SimpleFinClaim:
    digest = hashlib.sha256(claim_url.encode("utf-8")).hexdigest()
    stale_before = timezone.now() - timedelta(seconds=STALE_CLAIM_SECONDS)
    SimpleFinClaim.objects.filter(owner=person, started_at__lt=stale_before).delete()
    try:
        with transaction.atomic():
            return SimpleFinClaim.objects.create(owner=person, claim_url_sha256=digest)
    except IntegrityError:
        raise SimpleFinAlreadyClaimed(CLAIM_IN_PROGRESS) from None


@transaction.atomic
def _store_claimed_connection(person, access_url: str) -> SimpleFinConnection:
    lock_actor_household(person)
    if SimpleFinConnection.objects.filter(owner=person).exists():
        raise SimpleFinAlreadyClaimed(ALREADY_CONNECTED)
    connection = SimpleFinConnection.objects.create(
        owner=person,
        encrypted_access_url=encrypt_access_url(access_url),
    )
    append_event(action=AuditEvent.Action.SIMPLEFIN_CONNECTED, actor=person, target_id=connection.pk)
    return connection


def load_remote_accounts(connection: SimpleFinConnection) -> tuple[list[dict], list[str]]:
    """Read the account list (balances only) and store it with each bank's health.

    Counts against the connection's daily request budget like any sync.
    """
    access_url = _readable_access_url(connection)
    reserve_request(connection.pk, scheduled=False)
    payload = fetch_accounts(access_url, balances_only=True)
    listing = listed_accounts(payload)
    store_read(connection.pk, payload, listing, timezone.now())
    return listing, provider_errors(payload)


def store_read(connection_id, payload: dict, listing: list[dict], now) -> dict:
    """Keep what one /accounts read saw, then push any bank health change after commit."""
    record = read_record(payload, listing, now)
    SimpleFinConnection.objects.filter(pk=connection_id).update(last_read=record)
    schedule_health_push(connection_id)
    return record


def stored_listing(connection: SimpleFinConnection) -> list[dict] | None:
    """The account rows from the newest read, or None before the first read."""
    read = stored_read(connection)
    accounts = read.get("accounts")
    if not isinstance(accounts, list):
        return None
    return [row for row in accounts if isinstance(row, dict) and isinstance(row.get("id"), str)]


def _visible_linkable_account(person, account_id):
    account = (
        Account.objects.visible_to(person)
        .filter(pk=account_id, status=Account.Status.ACTIVE, archived_at__isnull=True)
        .first()
    )
    if account is None:
        raise PermissionDenied(DENIED)
    return account


def _create_linked_account(person, *, name, account_type, sharing):
    membership = Membership.objects.filter(person=person, ended_at__isnull=True).first()
    if sharing == Account.Scope.HOUSEHOLD:
        if membership is None:
            raise PermissionDenied(DENIED)
        # Shared accounts need a mode (#30); co-owned matches how sharing
        # behaved before modes existed.
        return create_account(person, name=name, account_type=account_type,
                              household=membership.household, share_mode=Account.ShareMode.CO_OWNED)
    return create_account(person, name=name, account_type=account_type)


def check_cutover(
    account, simplefin_account_id: str, cutover: date, mode: str, *, owned_from: date | None = None
) -> None:
    """Refuse a cut-over that would let a file import and a sync both supply a day (#671).

    A sync skips rows before the cut-over. So the cut-over must fall after
    every active file-imported row, and no later than the earliest active row
    `simplefin_account_id` supplied, or one transaction could be stored once
    from each source.

    Rows an earlier SimpleFIN id left on the account bound it neither way
    (#837). On or after the cut-over the sync matches them, and before it a
    file import does (classify_overlap).

    `owned_from` is the cut-over the link already has. File rows from it
    through the days file imports own (#743) are the gap a file filled while
    the link was failing: the sync skips those days, so they are measured
    neither way, and "after every file row" counts only the rows before it.

    Every row is measured by the day it was imported with, not a corrected
    date (#1031), since its other copy still carries that day.
    """
    if mode != AccountLink.Mode.TRANSACTIONS:
        return
    active = Transaction.objects.filter(account=account, status=Transaction.Status.ACTIVE)
    owned_through = file_owned_through(account, owned_from) if owned_from is not None else None
    owned = (owned_from, owned_through) if owned_from is not None and owned_through is not None else None
    latest_file = latest_file_day(active, owned=owned)
    if latest_file is not None and cutover <= latest_file:
        raise SimpleFinError(
            f"Choose a cut-over date after {latest_file.isoformat()} for {account.name}: file imports "
            "already cover the days up to then, so SimpleFIN would count those transactions twice. "
            "Undo those imports first to start SimpleFIN earlier."
        )
    synced = imported_days(simplefin_rows(account).filter(import_batch__simplefin_account_id=simplefin_account_id))
    earliest_synced = synced[0] if synced is not None else None
    if earliest_synced is not None and cutover > earliest_synced:
        raise SimpleFinError(
            f"Choose a cut-over date on or before {earliest_synced.isoformat()} for {account.name}: "
            "SimpleFIN already imported transactions from then, and a later cut-over would let a file "
            "import count them twice. Undo those SimpleFIN imports first to move it later."
        )


def _save_link(connection, simplefin_account_id, account, cutover, mode):
    """Create or change one link. Every cut-over a link gets passes through check_cutover."""
    # The account row lock is the one a CSV import holds while it reads the
    # cut-over and writes rows, so an import cannot land between the check
    # below and the save.
    lock_accounts((account.pk,), pks_only=True)
    existing = (
        AccountLink.objects.filter(connection=connection, simplefin_account_id=simplefin_account_id)
        .values_list("account_id", "cutover_date", "mode")
        .first()
    )
    unchanged = existing == (account.pk, cutover, mode)
    # An unchanged row is re-saved by every form submit; checking it would trap
    # a link saved before this check existed, and it moves no boundary.
    if not unchanged:
        # The same account keeps its gap rows owned (#743); a newly chosen account has none.
        owned_from = existing[1] if existing is not None and existing[0] == account.pk else None
        check_cutover(account, simplefin_account_id, cutover, mode, owned_from=owned_from)
    link, _created = AccountLink.objects.update_or_create(
        connection=connection,
        simplefin_account_id=simplefin_account_id,
        defaults={"account": account, "cutover_date": cutover, "mode": mode},
    )
    if not unchanged:
        settle_provisional_rows(account, cutover if mode == AccountLink.Mode.TRANSACTIONS else None)
    return link


def _link_existing(person, connection, choice, simplefin_account_id):
    if not choice.get("account_id"):
        raise SimpleFinError("Choose an account to link.")
    account = _visible_linkable_account(person, choice["account_id"])
    if not account.accepts_simplefin():
        raise SimpleFinError("Physical asset accounts are valued manually, not through SimpleFIN.")
    if (
        AccountLink.objects.filter(account=account)
        .exclude(connection=connection, simplefin_account_id=simplefin_account_id)
        .exists()
    ):
        raise SimpleFinError("That account is already linked.")
    cutover = choice.get("cutover_date")
    if not cutover:
        # A blank date on a link that already points here keeps its cut-over;
        # the default would move it past the rows the link already synced.
        current = AccountLink.objects.filter(
            connection=connection, simplefin_account_id=simplefin_account_id, account=account
        ).values_list("cutover_date", flat=True).first()
        cutover = current or default_cutover_date(account)
    return _save_link(connection, simplefin_account_id, account, cutover, _mode_for_account_type(account.account_type))


def _create_and_link(person, connection, choice, simplefin_account_id):
    account_type = choice.get("account_type")
    if account_type not in Account.SIMPLEFIN_TYPES:
        raise SimpleFinError("Choose a valid account type.")
    name = (choice.get("name") or "").strip()
    if not name:
        raise SimpleFinError("Name the new account.")
    sharing = choice.get("sharing") or Account.Scope.PRIVATE
    account = _create_linked_account(person, name=name, account_type=account_type, sharing=sharing)
    # A row that is already linked is re-pointed at the new account. The
    # previously linked account keeps the data it already imported.
    cutover = choice.get("cutover_date") or timezone.localdate()
    return _save_link(connection, simplefin_account_id, account, cutover, _mode_for_account_type(account_type))


def _refuse_overlaps(links):
    found = {}
    for link in links:
        overlap = overlap_with_earlier_ids(link.account, link.simplefin_account_id, link.cutover_date)
        if overlap is not None:
            found[link.simplefin_account_id] = overlap
    if found:
        raise EarlierIdOverlaps(found)


@transaction.atomic
def save_account_links(principal, connection_id, choices: list[dict], *, ask_overlaps=False) -> list[AccountLink]:
    """Apply the member's choice for each SimpleFIN account.

    With `ask_overlaps`, a new or moved link that would read days again whose
    rows an earlier SimpleFIN id supplied raises EarlierIdOverlaps and saves
    nothing (#837). Every other refusal comes first.
    """
    person = require_person(principal)
    lock_actor_household(person)
    connection = (
        SimpleFinConnection.objects.select_for_update().filter(pk=connection_id, owner=person).first()
    )
    if connection is None:
        raise PermissionDenied(DENIED)
    created = []
    link_state = _link_state(connection)
    for choice in choices:
        action = choice.get("action")
        simplefin_account_id = str(choice.get("simplefin_account_id") or "")
        if not simplefin_account_id:
            continue
        if action == "keep":
            # The linked account is archived or no longer visible to this
            # person, so the form cannot show it; leave the link as it is.
            continue
        if action == "ignore":
            # Ignoring an account that is already linked unlinks it, so syncs
            # stop. Data already imported into the app account stays.
            AccountLink.objects.filter(connection=connection, simplefin_account_id=simplefin_account_id).delete()
            continue
        if action == "link":
            created.append(_link_existing(person, connection, choice, simplefin_account_id))
            continue
        if action == "create":
            created.append(_create_and_link(person, connection, choice, simplefin_account_id))
            continue
        raise SimpleFinError("Choose how to use each SimpleFIN account.")
    if ask_overlaps:
        _refuse_overlaps(link for link in created if (
            link.mode == AccountLink.Mode.TRANSACTIONS
            and link_state.get(link.simplefin_account_id) != (link.account_id, link.cutover_date)
        ))
    settle_unlinked_accounts(account_id for account_id, _cutover in link_state.values())
    after = _link_state(connection)
    changed = []
    if {key: value[0] for key, value in link_state.items()} != {key: value[0] for key, value in after.items()}:
        changed.append("account_links")
    if any(key in link_state and link_state[key][1] != value[1] for key, value in after.items()):
        changed.append("cutover")
    if changed:
        append_event(action=AuditEvent.Action.SIMPLEFIN_LINKS_CHANGED, actor=person, target_id=connection.pk,
                     changed_fields=changed)
    return created


def _link_state(connection):
    return {
        row["simplefin_account_id"]: (row["account_id"], row["cutover_date"])
        for row in AccountLink.objects.filter(connection=connection).values(
            "simplefin_account_id", "account_id", "cutover_date")
    }


def _sync_interval():
    return timedelta(seconds=max(1, int(settings.SIMPLEFIN_SYNC_MIN_INTERVAL_SECONDS)))


def _rate_limited(connection: SimpleFinConnection, *, ignore_rate_limit: bool) -> bool:
    if ignore_rate_limit or connection.last_sync_at is None:
        return False
    return timezone.now() < connection.last_sync_at + _sync_interval()


def _batch_hash(connection_id, account_id, synced_at, start) -> str:
    payload = f"simplefin\n{connection_id}\n{account_id}\n{synced_at.isoformat()}\n{start.isoformat()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_pending(item: dict) -> bool:
    return item.get("pending") is True or _posted_stamp(item.get("posted")) is None


def _accounts_by_simplefin_id(payload: dict) -> dict[str, dict]:
    return dict(_remote_accounts(payload))


class _Conversion:
    """One non-USD account's amounts in USD, at the ECB rate for each date (#441)."""

    def __init__(self, currency: str, rates: RateBook):
        self.currency = currency
        self._rates = rates

    def convert(self, value, day: date) -> SimpleNamespace:
        amount = _finite_amount(value)
        try:
            rate = self._rates.rate_on(self.currency, day)
        except RateUnavailable as exc:
            raise AccountSkipped(str(exc)) from None
        minor = to_usd_minor(amount, rate.value)
        if abs(minor) > MAX_BIGINT:
            raise SimpleFinError(UNSTORABLE_AMOUNT)
        return SimpleNamespace(minor=minor, amount=amount, currency=self.currency, rate=rate)


def _remote_currency(remote: dict) -> str | None:
    """USD, another ISO 4217-shaped code, or None when the provider sent something unusable.

    A missing or blank currency is taken as USD (owner decision, #627): SimpleFIN
    sends "" for Vanguard accounts, and skipping them would repeat on every sync.
    """
    raw = remote.get("currency")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return APP_CURRENCY
    return currency_code(raw)


def _conversion_for(remote: dict, rates: RateBook) -> _Conversion | None:
    """None for a USD account; a converter for any other; AccountSkipped when the currency is unusable."""
    currency = _remote_currency(remote)
    if currency is None:
        raise AccountSkipped(NO_CURRENCY)
    return None if currency == APP_CURRENCY else _Conversion(currency, rates)


def _balance_in_usd(remote: dict, balance_date: date, conversion: _Conversion | None) -> dict:
    """The snapshot fields for the account's reported balance."""
    value = remote.get("balance")
    if conversion is None:
        return {"amount_minor": decimal_to_minor(str(value)), "currency": APP_CURRENCY}
    converted = conversion.convert(str(value), balance_date)
    return {
        "amount_minor": converted.minor,
        "currency": APP_CURRENCY,
        "original_amount": converted.amount,
        "original_currency": converted.currency,
        "fx_rate": converted.rate.value,
        "fx_rate_date": converted.rate.rate_date,
    }


def _has_balance(remote: dict) -> bool:
    """False when the provider left the balance out, null or blank.

    The protocol requires it, but Bridge has sent "" for other required
    fields (#627), so a blank balance skips the snapshot rather than the sync (#672).
    """
    value = remote.get("balance")
    return value is not None and not (isinstance(value, str) and not value.strip())


def _record_balance(account, remote, balance_date, conversion, *, batch):
    """Store the reported balance for the day, or keep what is there when none was sent."""
    if not _has_balance(remote):
        return
    _upsert_snapshot(
        account,
        snapshot_date=balance_date,
        fields=_balance_in_usd(remote, balance_date, conversion),
        batch=batch,
    )


def _upsert_snapshot(account, *, snapshot_date, fields, batch):
    # A snapshot stays tied to the sync that first recorded its date, so
    # undoing a later batch never deletes an earlier day's balance.
    fields = {"original_amount": None, "original_currency": "", "fx_rate": None, "fx_rate_date": None, **fields}
    BalanceSnapshot.objects.update_or_create(
        account=account,
        snapshot_date=snapshot_date,
        source=BalanceSnapshot.Source.SIMPLEFIN,
        defaults=fields,
        create_defaults={**fields, "import_batch": batch},
    )


def _before_cutover(item, cutover: date) -> bool:
    """True for a posted row dated before the cut-over, which the import never stores (#791)."""
    if not isinstance(item, dict):
        return False
    day = posted_date(item.get("posted"))
    return day is not None and day < cutover


def _posted_source_id(item) -> str:
    """The id of a posted (not pending) transaction item, or "" to skip it."""
    if not isinstance(item, dict) or _is_pending(item):
        return ""
    source_id = clean_text(item.get("id") or "")
    if len(source_id) > MAX_ID_CHARS:
        raise SimpleFinError(UNSTORABLE_ID)
    return source_id


def _new_transaction(account, link, item, source_id, *, row_number, conversion=None, owned_through=None):
    txn_date = posted_date(item.get("posted"))
    if txn_date is None or txn_date < link.cutover_date:
        return None
    if owned_through is not None and txn_date <= owned_through:
        # A file import already supplied this day (#743).
        return None
    if conversion is None:
        amount_minor = decimal_to_minor(str(item.get("amount")))
        fx = None
    else:
        converted = conversion.convert(str(item.get("amount")), txn_date)
        amount_minor = converted.minor
        fx = {
            "currency": converted.currency,
            "rate": str(converted.rate.value),
            "rate_date": converted.rate.rate_date.isoformat(),
        }
    description = clean_text(item.get("description") or "")[:MAX_DESCRIPTION_CHARS] or "SimpleFIN transaction"
    pending = item.get("pending")
    original = {
        "id": source_id,
        "posted": _posted_stamp(item.get("posted")),
        "amount": clean_text(item.get("amount"))[:100],
        "description": description,
        "pending": pending if isinstance(pending, bool) else None,
    }
    if fx is not None:
        # "amount" above stays what the provider sent, in the original currency.
        original["fx"] = fx
    return Transaction(
        account=account,
        transaction_date=txn_date,
        amount_minor=amount_minor,
        currency="USD",
        description=description,
        kind=Transaction.Kind.CASH_FLOW,
        source_row_number=row_number,
        source_transaction_id=source_id,
        fingerprint=transaction_fingerprint(account.pk, txn_date, amount_minor, description),
        original_fields=original,
    )


def _import_transactions(person, account, link, remote, batches, conversion=None) -> int:
    """Import new posted rows, each into the batch whose range covers its date.

    A row an earlier SimpleFIN id of the account already supplied is skipped
    on every sync (#837): it is not stored under this id, so only the match
    tells it apart from a new one.

    Each new row then retires one matching provisional file row (#923).
    """
    existing_ids = set(
        Transaction.objects.filter(
            account=account,
            status=Transaction.Status.ACTIVE,
            import_batch__source=ImportBatch.Source.SIMPLEFIN,
            import_batch__simplefin_account_id=link.simplefin_account_id,
        )
        .exclude(source_transaction_id="")
        .values_list("source_transaction_id", flat=True)
    )
    # The days file imports own (#743), read once: only a file import moves
    # them, and it first takes the household or connection lock this sync holds
    # (lifecycle_services.lock_ledger_writer).
    owned_through = file_owned_through(account, link.cutover_date)
    earlier = None
    created = []
    next_row = {}
    for item in remote.get("transactions") or []:
        if _before_cutover(item, link.cutover_date):
            # Dropped by date in _new_transaction, so it is never validated:
            # an unstorable id here must not skip the whole account (#791).
            continue
        source_id = _posted_source_id(item)
        if not source_id or source_id in existing_ids:
            continue
        txn = _new_transaction(account, link, item, source_id, row_number=1, conversion=conversion,
                               owned_through=owned_through)
        if txn is None:
            continue
        existing_ids.add(source_id)
        if earlier is None:
            earlier = earlier_id_counts(account, link.simplefin_account_id)
        key = sent_key(txn.fingerprint, txn.transaction_date, txn.original_fields)
        if earlier[key] > 0:
            earlier[key] -= 1
            continue
        batch = _batch_covering(batches, txn.transaction_date)
        if batch.pk not in next_row:
            last = batch.transactions.aggregate(Max("source_row_number"))["source_row_number__max"] or 0
            next_row[batch.pk] = last + 1
        txn.import_batch = batch
        txn.source_row_number = next_row[batch.pk]
        next_row[batch.pk] += 1
        created.append(txn)
    if created:
        Transaction.objects.bulk_create(created)
        retire_matched_provisional_rows(person, account, created)
    return len(created)


def _batch_covering(batches, day):
    """The batch whose range holds day; a later day falls to the newest range."""
    for batch in batches:
        if batch.date_range_start <= day <= batch.date_range_end:
            return batch
    return max(batches, key=lambda batch: (batch.date_range_end, batch.pk))


def _active_link_batches(account, link):
    return ImportBatch.objects.filter(
        account=account,
        source=ImportBatch.Source.SIMPLEFIN,
        simplefin_account_id=link.simplefin_account_id,
        status=ImportBatch.Status.ACTIVE,
        archived_at__isnull=True,
    )


def _uncovered_ranges(account, link, end):
    """Date ranges from the cut-over through end that no active batch covers.

    A sync creates one batch per gap, so batches never overlap: undoing any
    one of them uncovers exactly its own dates and brings back the
    missing-import warning there.
    """
    gaps = []
    cursor = link.cutover_date
    ranges = (
        _active_link_batches(account, link)
        .filter(date_range_end__gte=cursor, date_range_start__lte=end)
        .order_by("date_range_start")
        .values_list("date_range_start", "date_range_end")
    )
    for range_start, range_end in ranges:
        if range_start > cursor:
            gaps.append((cursor, range_start - timedelta(days=1)))
        cursor = max(cursor, range_end + timedelta(days=1))
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def _fetched_parts(gaps, fetched_from):
    """Each uncovered range trimmed to the days Bridge sent, as (start, end, requested_from).

    When Bridge capped the window, a batch never claims a day before
    fetched_from, the first day it sent (#640). A trimmed batch keeps the day
    its range was asked from, so the missing-import warning still counts the
    account's history from there; a range wholly before fetched_from gets no batch.
    """
    for start, end in gaps:
        if fetched_from is None or start >= fetched_from:
            yield start, end, None
        elif end >= fetched_from:
            yield fetched_from, end, start


def _ensure_batch(person, account, connection, link, synced_at, start, end, requested_from=None):
    return ImportBatch.objects.create(
        account=account,
        imported_by=person,
        source=ImportBatch.Source.SIMPLEFIN,
        source_file_sha256=_batch_hash(connection.pk, account.pk, synced_at, start),
        simplefin_account_id=link.simplefin_account_id,
        date_range_start=start,
        date_range_end=end,
        requested_from=requested_from,
        # Its follow-up, _refresh_after_sync, runs in this same sync
        # transaction, so the batch never waits for a later pass (#954).
        followup_finished_at=synced_at,
    )


def _error_applies_to_remote(item: dict, remote: dict) -> bool:
    account_id = str(remote.get("id") or "")
    keyed = remote_account_key(remote)
    err_acct = str(item.get("account_id") or "")
    err_conn = str(item.get("conn_id") or "")
    conn_id = str(remote.get("conn_id") or "")
    if err_acct:
        if err_acct == keyed:
            return True
        # A bare account id is only unique within its connection.
        return err_acct == account_id and (not err_conn or err_conn == conn_id)
    return bool(err_conn and conn_id and err_conn == conn_id)


def _transactions_unreliable(remote: dict, payload: dict) -> bool:
    if "transactions" not in remote or remote.get("transactions") is None:
        return True
    for item in payload.get("errlist") or []:
        if is_api_usage_notice(item):
            continue
        if not isinstance(item, dict) or not (item.get("account_id") or item.get("conn_id")):
            # An error naming no account or connection may affect any of them.
            return True
        if _error_applies_to_remote(item, remote):
            return True
    return False


def _first_fetched_day(payload, now) -> date | None:
    """The first whole day a capped window holds, or None when Bridge did not cap it (#640).

    Bridge counts its limit back from the end of the request, one second after
    now. The day the cap falls in was at most partly sent, so it is left out.
    """
    days = capped_window_days(payload)
    if days is None:
        return None
    cap = timezone.localtime(now + timedelta(seconds=1) - timedelta(days=days))
    return cap.date() + timedelta(days=1)


def _start_link_at_fetched_day(person, connection, link, fetched_from):
    """Move a link's cut-over up to fetched_from when its first sync was capped (#640).

    Bridge never sent the days before fetched_from. With the cut-over there, a
    CSV import may supply them, the sync still skips them, and with no batch
    covering them the missing-import warning shows the gap. Only a link whose
    cut-over no active batch covers yet moves: one that already synced from its
    cut-over keeps it. The move goes through _save_link, so check_cutover
    (#671) still applies; if it refuses, the cut-over stays as it was.
    Returns the link as saved, or None when it did not move.
    """
    if link.mode != AccountLink.Mode.TRANSACTIONS or link.cutover_date >= fetched_from:
        return None
    covered = _active_link_batches(link.account, link).filter(
        date_range_start__lte=link.cutover_date, date_range_end__gte=link.cutover_date
    )
    if covered.exists():
        return None
    try:
        saved = _save_link(connection, link.simplefin_account_id, link.account, fetched_from, link.mode)
    except SimpleFinError:
        return None
    append_event(action=AuditEvent.Action.SIMPLEFIN_LINKS_CHANGED, actor=person, target_id=connection.pk,
                 changed_fields=["cutover"])
    return saved


def _sync_one_link(person, connection, link, remote, synced_at, payload, rates, fetched_from=None):
    """Apply one linked account. Returns (new rows imported, whether its cut-over moved).

    A row this account sent that cannot be stored skips the account, not the
    whole connection (#673): the error is one of the fixed messages above,
    never provider text, so it is safe to show.
    """
    try:
        return _apply_one_link(person, connection, link, remote, synced_at, payload, rates, fetched_from)
    except SimpleFinError as exc:
        raise AccountSkipped(str(exc)) from None


def _apply_one_link(person, connection, link, remote, synced_at, payload, rates, fetched_from):
    account = link.account
    conversion = _conversion_for(remote, rates)
    balance_date = posted_date(remote.get("balance-date")) or timezone.localdate()
    if link.mode == AccountLink.Mode.TRANSACTIONS and _transactions_unreliable(remote, payload):
        _record_balance(account, remote, balance_date, conversion, batch=None)
        return 0, False
    end = max(link.cutover_date, balance_date, timezone.localdate())
    # What the link asks for, read before a capped first sync moves its cut-over.
    gaps = _uncovered_ranges(account, link, end)
    moved = None
    if fetched_from is not None:
        moved = _start_link_at_fetched_day(person, connection, link, fetched_from)
        link = moved or link
    new_batches = [
        _ensure_batch(person, account, connection, link, synced_at, start, gap_end, requested_from)
        for start, gap_end, requested_from in _fetched_parts(gaps, fetched_from)
    ]
    new_ids = [batch.pk for batch in new_batches]
    batches = new_batches + list(_active_link_batches(account, link).exclude(pk__in=new_ids))
    imported = 0
    if link.mode == AccountLink.Mode.TRANSACTIONS:
        imported = _import_transactions(person, account, link, remote, batches, conversion)
    batch = _batch_covering(batches, balance_date) if batches else None
    _record_balance(account, remote, balance_date, conversion, batch=batch)
    return imported, moved is not None


def _refresh_calculated(person, account_ids):
    """Recalculate saved calculated balances after a sync has committed (#641).

    Late rows dated on or before the anchor change them. Each account gets its
    own short transaction that locks only that account: the sync itself holds
    no account locks while transfer matching locks counterpart accounts in
    primary-key order, so neither can deadlock the other. The plain lock comes
    first, so the refresh's own query starts after any concurrent Save
    calculated balances has committed.
    """
    from finance.calculated_balances import refresh_calculated_balances

    for account_id in sorted(account_ids):
        with transaction.atomic():
            lock_accounts((account_id,), pks_only=True)
            refresh_calculated_balances(person, account_id)


@member_operation
@notify_after_alert_run
def sync_connection(principal, connection_id, *, ignore_rate_limit=False, scheduled=None) -> dict:
    """Sync one connection. A setup, fetch or import failure is recorded, then raised.

    Every sync takes one request from the connection's daily budget
    (finance.simplefin_budget). A scheduled sync is recorded but never
    refused; any other sync is refused once the member's share is used.
    scheduled defaults to ignore_rate_limit, which only scheduled callers set,
    except the Fix and Add checks: they skip the 15-minute Sync now wait but
    still draw on the member's share.

    The fetch runs before the transaction and household lock, so a slow
    provider never holds up other members' writes. The results are then
    applied under the lock after re-checking the connection and its links.
    A failure record commits on its own, and the error is raised after it.
    """
    person = require_person(principal)
    try:
        plan = _plan_sync(person, connection_id, ignore_rate_limit=ignore_rate_limit)
    except SimpleFinRateLimited:
        raise
    except SimpleFinError as exc:
        # A setup failure, such as an access URL the current key cannot
        # decrypt, is recorded like a fetch failure so the owner is alerted.
        _record_failure(person, connection_id, timezone.now(), str(exc), failure="provider_error")
        raise
    # Not recorded as a sync failure: nothing was sent, and the next scheduled sync still runs.
    reserve_request(connection_id, scheduled=ignore_rate_limit if scheduled is None else scheduled)
    try:
        payload = fetch_accounts(plan.access_url, start_date=plan.start_epoch, end_date=int(plan.now.timestamp()) + 1)
    except SimpleFinError as exc:
        failure = "access_denied" if exc.access_denied else "provider_error"
        # Only revoked access stops scheduled syncs; a transient failure is
        # retried on the next run.
        _record_failure(person, connection_id, plan.now, str(exc), failure=failure, disabled=exc.access_denied)
        raise
    # Like the fetch, rate lookups run before the transaction and household lock.
    rates = _load_rates(plan.links, payload)
    result, failure = _apply_sync(person, connection_id, plan, payload, rates, ignore_rate_limit=ignore_rate_limit)
    if failure is not None or result is None:
        raise failure or SimpleFinError(UNEXPECTED_FAILURE)
    _refresh_calculated(person, result.pop("_synced_account_ids"))
    # The daily pass that follows a scheduled sync refreshes every active member once. Only a
    # caller that says scheduled=True has that pass; ignore_rate_limit alone does not promise it.
    _refresh_recurring(person, daily_pass_follows=bool(scheduled))
    return result


def _refresh_recurring(person, *, daily_pass_follows):
    """Bring the recurring series of everyone in the member's household in line with the synced charges (#958, #1084).

    A sync can replace every charge that the members' copies of a bill share,
    and a copy not yet refreshed then shares none with the refreshed ones, so
    an answer to those misses it. The syncing member comes first. Runs after
    the sync's commit, so detection holds none of its locks. One member's
    failure stops neither the sync nor the others: their next page view or
    daily pass sees that the charges changed and refreshes.
    """
    from finance.alert_services import current_household_members
    from finance.recurring_services import refresh_recurring_series

    others = [member for member in current_household_members(current_household(person)) if member.pk != person.pk]
    for member in (person, *others):
        if daily_pass_follows and member.user.is_active:
            continue
        try:
            refresh_recurring_series(member, only_if_changed=True)
        except Exception as exc:  # The sync's result must stand, whatever went wrong here.
            logger.error(
                "Recurring refresh for member %s after a SimpleFIN sync failed (%s).", member.pk, type(exc).__name__
            )


def _start_epoch(cutover_dates):
    if not cutover_dates:
        return None
    start_local = timezone.make_aware(
        datetime.combine(min(cutover_dates), datetime.min.time()),
        timezone.get_current_timezone(),
    )
    return int(start_local.timestamp())


def _plan_sync(person, connection_id, *, ignore_rate_limit):
    """Everything the outbound fetch needs, read without taking locks."""
    connection = SimpleFinConnection.objects.filter(pk=connection_id, owner=person).first()
    if connection is None:
        raise PermissionDenied(DENIED)
    if _rate_limited(connection, ignore_rate_limit=ignore_rate_limit):
        raise SimpleFinRateLimited(RATE_LIMITED)
    links = list(AccountLink.objects.filter(connection=connection))
    return SimpleNamespace(
        now=timezone.now(),
        access_url=_readable_access_url(connection),
        start_epoch=_start_epoch([link.cutover_date for link in links]),
        links=links,
    )


def _days_to_convert(link, remote) -> list[date]:
    """The dates whose amounts a sync of this link may convert: its balance and new posted rows."""
    days = [posted_date(remote.get("balance-date")) or timezone.localdate()]
    transactions = remote.get("transactions")
    if link.mode == AccountLink.Mode.TRANSACTIONS and isinstance(transactions, list):
        for item in transactions:
            if isinstance(item, dict) and not _is_pending(item):
                day = posted_date(item.get("posted"))
                if day is not None and day >= link.cutover_date:
                    days.append(day)
    return days


def _load_rates(links, payload) -> RateBook:
    """One ECB request per foreign currency, spanning every date its linked accounts need."""
    remote_accounts = _accounts_by_simplefin_id(payload)
    spans: dict[str, list[date]] = {}
    for link in links:
        remote = remote_accounts.get(link.simplefin_account_id)
        currency = _remote_currency(remote) if remote is not None else None
        if currency is None or currency == APP_CURRENCY:
            continue
        spans.setdefault(currency, []).extend(_days_to_convert(link, remote))
    rates = RateBook()
    for currency, days in spans.items():
        rates.load(currency, min(days), max(days))
    return rates


@transaction.atomic
def _record_failure(person, connection_id, now, message, *, failure, disabled=None):
    lock_actor_household(person)
    connection = SimpleFinConnection.objects.select_for_update().filter(pk=connection_id, owner=person).first()
    if connection is None:
        return
    _save_failure(person, connection, now, message, failure=failure, disabled=disabled)


def _save_failure(person, connection, now, message, *, failure, disabled=None):
    from finance.alert_services import raise_sync_alert

    connection.last_sync_at = now
    connection.last_sync_result = message[:500]
    fields = ["last_sync_at", "last_sync_result"]
    if disabled is not None:
        connection.disabled = disabled
        fields.append("disabled")
    connection.save(update_fields=fields)
    raise_sync_alert(connection)
    outcome(person, "simplefin_sync", connection.pk, phase="failed",
            metadata={"connection_id": connection.pk, "failure": failure})


def _locked_connection(person, connection_id, plan, *, ignore_rate_limit):
    """Lock the household and connection, then re-check what the fetch assumed."""
    lock_actor_household(person)
    connection = (
        SimpleFinConnection.objects.select_for_update().filter(pk=connection_id, owner=person).first()
    )
    if connection is None:
        raise PermissionDenied(DENIED)
    if _rate_limited(connection, ignore_rate_limit=ignore_rate_limit):
        # Another sync finished while this one was fetching.
        raise SimpleFinRateLimited(RATE_LIMITED)
    # Link order fixes the order of skip messages, so it must not depend on row storage.
    links = list(AccountLink.objects.select_related("account").filter(connection=connection).order_by("pk"))
    start_epoch = _start_epoch([link.cutover_date for link in links])
    if start_epoch is not None and (plan.start_epoch is None or start_epoch < plan.start_epoch):
        # A link with an earlier cut-over was saved after the fetch began, so
        # the fetched history may not cover it.
        raise SimpleFinError(LINKS_CHANGED)
    return connection, links


def _skip_message(link, remote, reason) -> str:
    code = _remote_currency(remote)
    label = f"{link.account.name} ({code})" if code and code != APP_CURRENCY else link.account.name
    return f"Skipped {label}: {reason} It will be retried on the next sync."


def _import_links(person, connection, links, syncable_ids, payload, now, rates, fetched_from=None):
    """Apply each linked account.

    Returns (imported, skipped, unconverted messages, names of accounts whose
    cut-over moved to fetched_from).
    """
    remote_accounts = _accounts_by_simplefin_id(payload)
    imported = 0
    skipped = 0
    unconverted = []
    moved = []
    for link in links:
        if link.account_id not in syncable_ids:
            # Archived, or no longer visible to the connection owner
            # (for example a shared account made private by its owner).
            skipped += 1
            continue
        remote = remote_accounts.get(link.simplefin_account_id)
        if remote is None:
            continue
        try:
            # A savepoint per account: one that cannot convert leaves no half-written rows.
            with transaction.atomic():
                count, cutover_moved = _sync_one_link(
                    person, connection, link, remote, now, payload, rates, fetched_from
                )
        except AccountSkipped as exc:
            unconverted.append(_skip_message(link, remote, str(exc)))
            continue
        imported += count
        if cutover_moved:
            moved.append(link.account.name)
    return imported, skipped, unconverted, moved


def _moved_cutover_note(moved, fetched_from, days) -> str:
    return (
        f"SimpleFIN returned only the last {days} days, so SimpleFIN now starts on "
        f"{fetched_from.isoformat()} for {', '.join(moved)}. Import a file for the days before it."
    )


def _fit_summary(head, unconverted, tail, limit) -> str:
    """Join the result, dropping whole skip messages from the end so it fits, and count the dropped ones."""
    for shown in range(len(unconverted), -1, -1):
        hidden = len(unconverted) - shown
        more = [f"... and {hidden} more skipped account(s), {len(unconverted)} in all."] if hidden else []
        summary = " ".join([head, *unconverted[:shown], *more, *tail])
        if len(summary) <= limit:
            return summary
    return summary[:limit]


@refund_dependency_transaction
def _apply_sync(person, connection_id, plan, payload, rates, *, ignore_rate_limit):
    connection, links = _locked_connection(person, connection_id, plan, ignore_rate_limit=ignore_rate_limit)
    now = plan.now
    errors = provider_errors(payload)
    # Kept even when the import below fails: the read itself was good.
    connection.last_read = store_read(connection.pk, payload, listed_accounts(payload), now)
    syncable_ids = set(
        Account.objects.visible_to(person)
        .filter(pk__in=[link.account_id for link in links], status=Account.Status.ACTIVE, archived_at__isnull=True)
        .values_list("pk", flat=True)
    )
    lock_refund_dependency_accounts(syncable_ids)
    fetched_from = _first_fetched_day(payload, now)
    try:
        # A savepoint: a failure part-way undoes this run's imports while the
        # failure record below still commits.
        with transaction.atomic():
            imported, skipped, unconverted, moved = _import_links(
                person, connection, links, syncable_ids, payload, now, rates, fetched_from
            )
    except SimpleFinError as exc:
        _save_failure(person, connection, now, str(exc), failure="import_failed")
        return None, exc
    synced = _refresh_after_sync(person, syncable_ids, now)
    head = f"Synced {imported} new transaction(s)."
    if moved:
        head = f"{head} {_moved_cutover_note(moved, fetched_from, capped_window_days(payload))}"
    if skipped:
        head = f"{head} Skipped {skipped} linked account(s) that are archived or no longer available to you."
    tail = errors[:1]
    connection.last_sync_at = now
    connection.last_sync_result = _fit_summary(
        head, unconverted, tail, SimpleFinConnection._meta.get_field("last_sync_result").max_length
    )
    connection.disabled = False
    connection.save(update_fields=("last_sync_at", "last_sync_result", "disabled"))
    from finance.alert_services import schedule_after_new_transactions

    schedule_after_new_transactions(synced)
    details = {"connection_id": connection.pk, "new_count": imported}
    if errors:
        details["failure"] = "provider_error"
    outcome(person, "simplefin_sync", connection.pk, phase="failed" if errors else "succeeded", metadata=details)
    return {
        "imported": imported,
        "errors": errors,
        "unconverted": unconverted,
        # The page that ran the sync shows every skipped account in full.
        "result": " ".join([head, *unconverted, *tail]),
        # Popped by sync_connection, which refreshes calculated balances once this commits.
        "_synced_account_ids": syncable_ids,
    }, None


def _refresh_after_sync(person, syncable_ids, now):
    from finance.transfer_pairing import refresh_transfer_pairs
    from finance.category_suggestion_services import queue_category_suggestions_for
    from finance.rule_services import apply_enabled_rules_to_transactions

    synced = list(
        Transaction.objects.filter(
            account_id__in=syncable_ids,
            import_batch__source=ImportBatch.Source.SIMPLEFIN,
            created_at__gte=now,
        )
    )
    refresh_transfer_pairs(person, transaction_ids=[row.pk for row in synced])
    apply_enabled_rules_to_transactions(person, synced)
    queue_category_suggestions_for(person, synced)
    return synced


@transaction.atomic
def disconnect_connection(principal, connection_id) -> None:
    person = require_person(principal)
    lock_actor_household(person)
    connection = (
        SimpleFinConnection.objects.select_for_update().filter(pk=connection_id, owner=person).first()
    )
    if connection is None:
        raise PermissionDenied(DENIED)
    connection_id = connection.pk
    linked_account_ids = list(AccountLink.objects.filter(connection=connection).values_list("account_id", flat=True))
    connection.delete()
    settle_unlinked_accounts(linked_account_ids)
    append_event(action=AuditEvent.Action.SIMPLEFIN_DISCONNECTED, actor=person, target_id=connection_id)


def _sync_scheduled(connection):
    if execution.get() is None:
        with operation():
            sync_connection(connection.owner, connection.pk, ignore_rate_limit=True, scheduled=True)
    else:
        sync_connection(connection.owner, connection.pk, ignore_rate_limit=True, scheduled=True)


def _record_unexpected_failure(connection):
    try:
        _record_failure(connection.owner, connection.pk, timezone.now(), UNEXPECTED_FAILURE, failure="import_failed")
    except Exception:  # The daily pass must reach every connection and the alert pass.
        logger.error("Could not record the failed SimpleFIN sync for connection %s.", connection.pk)


def sync_all_connections() -> int:
    """Daily job: sync every enabled connection. Returns the number attempted.

    One connection's failure, expected or not, is recorded and the pass moves
    on, so later connections still sync. Logs name the error type only: an
    exception message could quote provider data.
    """
    count = 0
    for connection in SimpleFinConnection.objects.filter(disabled=False).select_related("owner"):
        try:
            _sync_scheduled(connection)
        except SimpleFinError:
            pass
        except Exception as exc:  # The daily pass must reach every connection and the alert pass.
            logger.error(
                "Scheduled SimpleFIN sync for connection %s failed unexpectedly (%s).",
                connection.pk,
                type(exc).__name__,
            )
            _record_unexpected_failure(connection)
        count += 1
    return count
