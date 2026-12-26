"""Refund links: link or unlink a refund, inherit its original's category, and drop or restore links.

A link lasts only while its original counts (#570): archiving the original
deletes it, and marking the original as a transfer leg drops it for the
viewers who see both legs until the pair is unmarked. Marking the original as an
untracked transfer deletes it too; undoing a bulk mark restores it (#797).
"""

import re
from contextlib import contextmanager
from contextvars import ContextVar

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, F, OuterRef, Q, Subquery

from .access import DENIED
from .access import require_person
from .access import visible_rows
from .account_locks import refund_dependency_transaction, lock_refund_dependency_accounts
from .alert_services import schedule_after_category_change
from .ledger_counting import editing_exclusion_exists_for, refund_exclusion_exists_for
from .ledger_edits import (
    account_viewer_ids,
    CategoryBoundary,
    every_viewer_always_sees_legs,
    legs_seeing_viewers,
    lock_accounts_and_transactions,
    record_member_history,
    record_text_history,
    refund_counterpart_account_ids,
)
from .lifecycle_services import lock_actor_household
from .models import (
    Account,
    Category,
    DeletedRefundLink,
    Membership,
    Person,
    RefundLink,
    RefundLinkDrop,
    Transaction,
    TransactionCorrectionHistory,
    TransactionSplit,
    TransferPair,
)


REFUND_LINK_RULE = (
    "A refund must be a positive amount linked to a negative original purchase of the same kind."
)
REFUND_NOT_LINKED = "There is no refund link here to undo. It may have been unlinked already."
REFUND_LINK_STANDS = "Another member's link for this refund still stands, so it can't be relinked here."
SPLIT_PART_REQUIRED = "Choose a split part for each linked refund."
SPLIT_PART_MISMATCH = "A refund linked to a split purchase must use a part of that purchase."
# History for a saved drop that undoing a bulk mark does not restore (#797, owner decision on #809).
SAVED_DROP_LABEL = "Left out for a transfer pair"
DROP_SKIPPED_MEMBER = "Not restored after undo: the member it was left out for is no longer here"
DROP_SKIPPED_PAIR = "Not restored after undo: the transfer pair no longer leaves its legs out"


def _refund_viewers_see_original():
    """Every member who can see the refund can also see its original.

    A private refund needs an original its owner sees: one of their own private
    accounts, or a household account of the household they belong to now. A
    household refund needs an original in an account of the same household.
    """
    original_account = "refund_link__original__account__"
    owner_sees_original = Q(
        **{f"{original_account}scope": Account.Scope.PRIVATE, f"{original_account}owner_id": F("account__owner_id")}
    ) | Q(
        Exists(
            Membership.objects.filter(
                person_id=OuterRef("account__owner_id"),
                household_id=OuterRef(f"{original_account}household_id"),
                ended_at__isnull=True,
            )
        ),
        **{f"{original_account}scope": Account.Scope.HOUSEHOLD},
    )
    same_household = Q(
        account__household_id__isnull=False,
        **{
            f"{original_account}scope": Account.Scope.HOUSEHOLD,
            f"{original_account}household_id": F("account__household_id"),
        },
    )
    return Q(owner_sees_original, account__scope=Account.Scope.PRIVATE) | Q(
        same_household, account__scope=Account.Scope.HOUSEHOLD
    )


def refunds_following_originals(actor, refunds):
    """Narrow a queryset of linked refunds to those that may copy their original's category.

    Every path that copies an original's category onto its refunds goes through
    here (#567). A refund follows only while every member who sees it also sees
    the original, and only when `actor` sees the refund. Others keep their
    category and get no correction history; their link still counts as before.
    `actor` is None only for operator maintenance, which no viewer drives.
    """
    following = refunds.filter(_refund_viewers_see_original())
    if actor is not None:
        visible = Transaction.objects.visible_to(actor)  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for every Transaction.objects.visible_to in the baseline
        following = following.filter(pk__in=visible.values("pk"))
    return following


def linked_refunds_for_originals(actor, originals):
    ids = [txn.pk for txn in originals]
    if not ids:
        return []
    return list(
        refunds_following_originals(
            actor,
            Transaction.objects.filter(
                refund_link__original_id__in=ids,
                status=Transaction.Status.ACTIVE,
            ),
        )
        .select_related("account", "category")
        .prefetch_related("tags")
        .order_by("pk")
    )


def transaction_is_linked_refund(txn):
    return hasattr(txn, "refund_link")


def apply_inherited_category(person, refund, category, record_history=record_text_history, *, boundary=None):
    """Make a linked refund follow its original's category, through the actor's category boundary.

    A category the actor cannot see is refused: the refund keeps its own. One that
    was given to the refund itself and is replaced here goes to the link, for the
    unlink to put back (#1091). Returns whether the refund now holds `category`.
    """
    boundary = boundary or CategoryBoundary(person)
    own = None if refund.category_source == Transaction.CategorySource.INHERITED else _own_category(refund)
    written = boundary.write(refund, category, Transaction.CategorySource.INHERITED, record_history)
    if written and own is not None:
        RefundLink.objects.filter(refund=refund).update(**own)
    return written


def locked_refund_links(original_ids):
    original_ids = sorted(set(original_ids))
    if not original_ids:
        return []
    return list(
        RefundLink.objects.select_for_update(of=("self",))
        .select_related("refund__account")
        .filter(original_id__in=original_ids)
        .order_by("pk")
    )


_tracked_refunds = ContextVar("tracked_deleted_refunds", default=frozenset())


@contextmanager
def track_deleted_refund_counting(original_ids, actor, record_history=None):
    """Signal every change to an already deleted link's neutral counting state.

    Live links/drops already write refund history. Deleted links need the same
    signal when their original's mark or lifecycle changes, including when a
    counterpart leg disappears. Call inside the writer's transaction and locks.
    A batch writer passes `record_history` to place each signal itself.
    """
    record_history = record_history or record_text_history
    ids = set(original_ids)
    for left, right in _marked_pairs_touching(ids).values_list("leg_a_id", "leg_b_id"):
        ids.update((left, right))
    signal = TransactionCorrectionHistory.objects.filter(
        transaction_id=OuterRef("pk"), field_name=TransactionCorrectionHistory.Field.REFUND_LINK,
        only_for__isnull=True,
    ).order_by("-pk").values("pk")[:1]
    before = {
        row["pk"]: row
        for row in Transaction.objects.filter(
            deleted_refund_link__original_id__in=ids, refund_link__isnull=True,
            status=Transaction.Status.ACTIVE, account__status=Account.Status.ACTIVE,
        ).exclude(pk__in=_tracked_refunds.get())
        .annotate(_neutral=refund_exclusion_exists_for(None, household_only=True), _signal=Subquery(signal))
        .values("pk", "account_id", "deleted_refund_link__original_id", "_neutral", "_signal")
    }
    token = _tracked_refunds.set(_tracked_refunds.get() | before.keys())
    try:
        yield
        after = Transaction.objects.filter(
            pk__in=before, status=Transaction.Status.ACTIVE, account__status=Account.Status.ACTIVE,
        ).annotate(_neutral=refund_exclusion_exists_for(None, household_only=True), _signal=Subquery(signal))
        for refund_id, neutral, last_signal in after.values_list("pk", "_neutral", "_signal"):
            previous = before[refund_id]
            # Nested lifecycle/pair operations may already have signalled this
            # change. Reuse that row instead of appending a duplicate signal.
            if neutral != previous["_neutral"] and last_signal == previous["_signal"]:
                # The identity is metadata only, never a private name/ID in display
                # text. Preserve the older classification rows and use the existing
                # live-deletion signal; do not fabricate a restored link.
                record_history(
                    Transaction(pk=refund_id, account_id=previous["account_id"]), actor,
                    TransactionCorrectionHistory.Field.REFUND_LINK, "linked", "unlinked",
                    refund_original_id=previous["deleted_refund_link__original_id"],
                )
    finally:
        _tracked_refunds.reset(token)


def _delete_refund_links(links, actor):
    for link in links:
        DeletedRefundLink.objects.update_or_create(refund=link.refund, defaults={"original_id": link.original_id})
    RefundLink.objects.filter(pk__in=[link.pk for link in links]).delete()
    for link in links:
        record_text_history(
            link.refund, actor, TransactionCorrectionHistory.Field.REFUND_LINK, "linked", "unlinked",
            refund_original_id=link.original_id,
        )


def drop_refund_links_to_originals(original_ids, actor):
    """Delete the refund links of archived originals (#570).

    An original stops counting for every viewer when it is archived (an undone
    import, a deleted manual entry, an archived account). Its refunds then count
    as ordinary income and keep their category. Each gets "linked" -> "unlinked"
    history whoever can see it; the audit event is skipped for a refund the
    actor cannot see. The caller holds the originals' row locks, so no link can
    be added to them meanwhile.
    """
    links = locked_refund_links(original_ids)
    if links:
        _delete_refund_links(links, actor)


def _record_member_link_history(refund, actor, person_id, previous, new):
    record_member_history(refund, actor, person_id, TransactionCorrectionHistory.Field.REFUND_LINK, previous, new)


def drop_refund_links_for_pair(links, pair, legs, actor):
    """Drop locked refund links whose original is a leg of a marked pair (#570).

    A marked pair is excluded only for viewers who see both legs
    (`exclusion_exists_for`), so a link stops counting only for those viewers of
    its refund. When every viewer of the refund sees both legs, now and after any
    member joins (a private refund whose owner sees them, or a household refund
    whose legs are both in that household), the link is deleted as for an
    archived original. Otherwise each such viewer gets a `RefundLinkDrop` for
    this pair and, unless another pair already dropped the link for them, a
    history row `only_for` them, with no audit event, so members who cannot
    see a leg keep their link, totals and history unchanged.
    """
    if not links:
        return
    leg_accounts = [leg.account for leg in legs]
    see_both_legs = legs_seeing_viewers(leg_accounts)
    deleted = []
    for link in links:
        refund_account = link.refund.account
        seeing = account_viewer_ids(refund_account) & see_both_legs
        if every_viewer_always_sees_legs(refund_account, leg_accounts, see_both_legs):
            deleted.append(link)
            continue
        drops = list(link.drops.values_list("person_id", "pair_id"))
        dropped_for = {person_id for person_id, _pair_id in drops}
        held_by_pair = {person_id for person_id, pair_id in drops if pair_id == pair.pk}
        for person_id in sorted(seeing - held_by_pair):
            if person_id not in dropped_for:
                _record_member_link_history(link.refund, actor, person_id, "linked", "unlinked")
            RefundLinkDrop.objects.create(link=link, person_id=person_id, pair=pair)
    if deleted:
        _delete_refund_links(deleted, actor)


def _marked_pairs_touching_account(account_id):
    marked = TransferPair.objects.excluding_income_and_spending()  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other excluding_income_and_spending calls in the baseline
    refunded_originals = RefundLink.objects.filter(refund__account_id=account_id).values("original_id")
    return marked.filter(
        Q(leg_a__account_id=account_id) | Q(leg_b__account_id=account_id)
        | Q(leg_a_id__in=refunded_originals) | Q(leg_b_id__in=refunded_originals)
    )


def account_ids_for_refund_link_rule(account_id):
    """Accounts `reapply_refund_link_drops_for_account` reads or writes for this account.

    Both legs' accounts, and the accounts of all refunds linked to either leg.
    The starting account can hold a leg or just a refund of a leg (#620).
    """
    legs = set()
    for leg_ids in _marked_pairs_touching_account(account_id).values_list("leg_a_id", "leg_b_id"):
        legs.update(leg_ids)
    if not legs:
        return set()
    legs_and_refunds = Q(pk__in=legs) | Q(refund_link__original_id__in=legs)
    return set(Transaction.objects.filter(legs_and_refunds).values_list("account_id", flat=True))


def reapply_refund_link_drops_for_account(account_id, actor):
    """Run the drop rule for marked pairs reached through a leg or its refund (#579, #620).

    Sharing a leg's account, or changing its share mode, can make the pair
    excluded for more members, so a link standing for them no longer has a
    counted original. Sharing a refund's account can expose that refund to a
    member who already sees both legs (#620, owner decision 2026-11-24).
    Only sharing and share-mode changes run it during normal use.
    Unsharing and leaving do not, so they neither delete a link nor touch a
    `RefundLinkDrop`. The caller has saved the account and holds the locks of
    `account_ids_for_refund_link_rule`; legs are read here so that their accounts
    show the new scope.
    """
    pairs = (
        _marked_pairs_touching_account(account_id)
        .select_for_update(of=("self",))
        .select_related("leg_a__account", "leg_b__account")
        .order_by("pk")
    )
    for pair in pairs:
        links = locked_refund_links((pair.leg_a_id, pair.leg_b_id))
        drop_refund_links_for_pair(links, pair, (pair.leg_a, pair.leg_b), actor)


@refund_dependency_transaction
def repair_shared_account_refund_links():
    """Repair earlier shares using today's visibility, without impersonating a member.

    Operator maintenance locks current memberships, then all accounts, each in
    pk order, before reading the affected pairs or writing refund history. This
    includes private counterparts and refunds outside a shared account's
    household. Run in a maintenance window; the broad locks serialize ledger
    writers for the duration. Repeating the rule adds no duplicate drops or
    history, and never restores a deleted link or clears an existing drop.
    """
    list(Membership.objects.select_for_update().filter(ended_at__isnull=True).order_by("pk"))
    graph = lock_refund_dependency_accounts(Account.objects.values_list("pk", flat=True))
    accounts = Account.objects.filter(pk__in=graph.account_ids).order_by("pk")
    for account in accounts:
        if account.scope == Account.Scope.HOUSEHOLD:
            reapply_refund_link_drops_for_account(account.pk, None)
    untracked_originals = Transaction.objects.filter(
        untracked_transfer=True, status=Transaction.Status.ACTIVE,
        account__status=Account.Status.ACTIVE, refunds__isnull=False,
    ).values_list("pk", flat=True).distinct()
    drop_refund_links_to_originals(untracked_originals, None)
    return _repair_historical_deleted_links()


def _repair_historical_deleted_links():
    """Classify old deletions only by their last global history and named original.

    Old history without an explicit original identity is ambiguous. A missing
    named original is a deletion, not a transfer. Neither amount/category
    similarity nor a member-only drop can stand in for a global deletion.
    Caller holds all account locks inside the maintenance transaction.
    """
    changes = TransactionCorrectionHistory.objects.filter(
        transaction_id=OuterRef("pk"), field_name=TransactionCorrectionHistory.Field.REFUND_LINK,
    )
    latest = changes.filter(only_for__isnull=True).order_by("-recorded_at", "-pk")
    candidates = Transaction.objects.filter(
        Exists(changes.filter(previous_description__startswith="linked", new_description="unlinked")),
        refund_link__isnull=True, deleted_refund_link__isnull=True,
        status=Transaction.Status.ACTIVE, amount_minor__gt=0,
    ).annotate(
        _previous=Subquery(latest.values("previous_description")[:1]),
        _new=Subquery(latest.values("new_description")[:1]),
        _original_id=Subquery(latest.values("refund_original_id")[:1]),
    ).order_by("pk").values("pk", "_previous", "_new", "_original_id")
    marked = TransferPair.objects.excluding_income_and_spending()  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, matching the other marked-pair queries
    marked_ids = set(marked.values_list("leg_a_id", flat=True)) | set(marked.values_list("leg_b_id", flat=True))
    ambiguous = 0
    for refund in candidates:
        original_id = _named_deleted_original(refund["_previous"], refund["_new"], refund["_original_id"])
        if original_id is None:
            ambiguous += 1
            continue
        original = Transaction.objects.select_related("account").only(
            "pk", "status", "untracked_transfer", "account__status",
        ).filter(pk=original_id).first()
        classification = _deleted_original_kind(original, refund, marked_ids)
        if classification == "transfer":
            provenance = DeletedRefundLink.objects.create(refund_id=refund["pk"], original=original)
            # Reuse live deletion's refund-link history signal so saved reviews
            # notice the changed totals. Append rather than replace the facts
            # that classified it; retain any explicit original label as well.
            record_text_history(
                provenance.refund, None, TransactionCorrectionHistory.Field.REFUND_LINK,
                refund["_previous"], "unlinked", refund_original_id=original_id,
            )
        elif classification == "ambiguous":
            ambiguous += 1
    return ambiguous


def _named_deleted_original(previous, new, original_id):
    """Accept explicit identities only; ordinary old 'linked' labels name none.

    A history label may explicitly name a transaction with the exact spelling
    'linked (original transaction #N)'. Free text, account names, amounts and
    conflicting identities are never matched. New writes use the ID column.
    """
    if new != "unlinked":
        return None
    if previous == "linked":
        return original_id if original_id is not None and 0 < original_id <= 9223372036854775807 else None
    match = re.fullmatch(r"linked \(original transaction #([1-9][0-9]{0,18})\)", previous or "")
    if match is None:
        return None
    named = int(match[1])
    return named if named <= 9223372036854775807 and original_id in (None, named) else None


def _deleted_original_kind(original, refund, marked_ids):
    if original is None:
        return "archive"  # A named original that no longer exists was deleted.
    if original.status != Transaction.Status.ACTIVE or original.account.status != Account.Status.ACTIVE:
        return "archive"
    if original.pk == refund["pk"]:
        return "ambiguous"
    if original.untracked_transfer or original.pk in marked_ids:
        return "transfer"
    return "ambiguous"


def restore_refund_links_for_pair(pair, actor):
    """Clear the drops an unmarked pair made, so those links count again (#570).

    Owner decision 2026-10-23, option (a): a drop never outlives the pair that
    caused it. A member whose link no other marked pair still drops gets an
    "unlinked" -> "linked" history row `only_for` them, with no audit event.
    The caller holds the legs' and the pair's row locks; the links are locked
    here in pk order, as the mark path does.
    """
    links = {link.pk: link for link in locked_refund_links((pair.leg_a_id, pair.leg_b_id))}
    drops = RefundLinkDrop.objects.filter(pair=pair, link_id__in=links)
    cleared = list(drops.order_by("pk").values_list("link_id", "person_id"))
    if not cleared:
        return
    drops.delete()
    still_dropped = set(RefundLinkDrop.objects.filter(link_id__in=links).values_list("link_id", "person_id"))
    for link_id, person_id in cleared:
        if (link_id, person_id) not in still_dropped:
            _record_member_link_history(links[link_id].refund, actor, person_id, "unlinked", "linked")


def _marked_pairs_touching(transaction_ids):
    marked = TransferPair.objects.excluding_income_and_spending()  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other excluding_income_and_spending calls in the baseline
    return marked.filter(Q(leg_a_id__in=transaction_ids) | Q(leg_b_id__in=transaction_ids))


def dropped_refund_links(original_ids):
    """The links of these originals, as `restore_dropped_refund_links` takes them back.

    Read under the originals' row locks, before the mark drops them (#797).
    Each link keeps its `RefundLinkDrop` rows exactly as they stand, for undo to
    put back verbatim, and the marked pairs that touch its original or refund,
    so undo can tell a pair that came later from one that was already there.
    """
    links = list(
        RefundLink.objects.filter(original_id__in=original_ids)
        .order_by("pk")
        .values(
            "pk", "refund_id", "original_part_id", "original_id",
            "category_id_before_link", "category_source_before_link",
        )
    )
    drops = {}
    for link_id, person_id, pair_id in (
        RefundLinkDrop.objects.filter(link_id__in=[link["pk"] for link in links])
        .order_by("link_id", "person_id", "pair_id")
        .values_list("link_id", "person_id", "pair_id")
    ):
        drops.setdefault(link_id, []).append([person_id, pair_id])
    for link in links:
        link_id = link.pop("pk")
        original_id = link.pop("original_id")
        link["drops"] = drops.get(link_id, [])
        touching = _marked_pairs_touching((original_id, link["refund_id"]))
        link["marked_pair_ids"] = sorted(touching.values_list("pk", flat=True))
    return links


def lock_saved_drop_rows(saved_links):
    """Lock the members and pairs that saved drops name, and return those that still exist.

    Review r4 on #809: the caller already holds the household and row locks,
    and takes these next, in pk order, before anything checks them. A
    concurrent member deletion or pair delete then either committed first, so
    the row is gone here and its drop is skipped visibly, or waits for the undo.
    Returns (existing person ids, {pair id: pair}).
    """
    drops = [drop for item in saved_links for drop in item.get("drops", [])]
    if not drops:
        return set(), {}
    person_ids = sorted({person_id for person_id, _pair_id in drops})
    pair_ids = sorted({pair_id for _person_id, pair_id in drops})
    people = set(
        Person.objects.select_for_update().filter(pk__in=person_ids).order_by("pk").values_list("pk", flat=True)
    )
    pairs = {
        pair.pk: pair
        for pair in TransferPair.objects.select_for_update(of=("self",))
        .select_related("leg_a__account", "leg_b__account")
        .filter(pk__in=pair_ids)
        .order_by("pk")
    }
    return people, pairs


def _skipped_drop_readers(link, person_id, pair, person_exists):
    """Who is told that a saved drop was not restored: the remaining member, never anyone new.

    The member the drop was for, while they exist. Otherwise each current viewer
    of the refund who sees both legs of the pair, or, once the pair is gone too,
    who sees the purchase, so no one learns of a pair they could not see.
    """
    if person_exists:
        return [person_id]
    readers = account_viewer_ids(link.refund.account)
    if pair is not None:
        readers &= legs_seeing_viewers([pair.leg_a.account, pair.leg_b.account])
    else:
        readers &= account_viewer_ids(link.original.account)
    return sorted(readers)


def _restore_drops(link, saved_drops, locked_rows, actor):
    """Put back each saved drop whose member and pair exist and whose pair is still marked.

    Owner decisions on #809: the drops come back as they were, never re-derived
    under today's viewer rules, and a drop that cannot come back is skipped
    visibly. A member given a drop back gets a "linked" -> "unlinked" history
    row `only_for` them after the restore's "unlinked" -> "linked" row, as the
    pair rule writes it. A skipped drop gets a `SAVED_DROP_LABEL` row naming the
    class of reason, `only_for` each reader `_skipped_drop_readers` picks, with
    no audit event.
    """
    if not saved_drops:
        return
    existing_people, pairs = locked_rows
    pair_ids = {pair_id for _person_id, pair_id in saved_drops}
    still_marked = set(_marked_pairs_touching((link.original_id,)).filter(pk__in=pair_ids).values_list("pk", flat=True))
    restored_for = set()
    told = set()
    for person_id, pair_id in saved_drops:
        person_exists = person_id in existing_people
        if person_exists and pair_id in still_marked:
            RefundLinkDrop.objects.create(link=link, person_id=person_id, pair_id=pair_id)
            if person_id not in restored_for:
                restored_for.add(person_id)
                _record_member_link_history(link.refund, actor, person_id, "linked", "unlinked")
            continue
        reason = DROP_SKIPPED_PAIR if person_exists else DROP_SKIPPED_MEMBER
        for reader in _skipped_drop_readers(link, person_id, pairs.get(pair_id), person_exists):
            if (reader, reason) not in told:
                told.add((reader, reason))
                _record_member_link_history(link.refund, actor, reader, SAVED_DROP_LABEL, reason)


def restore_dropped_refund_links(original, saved_links, refunds_by_id, locked_drop_rows, actor):
    """Link refunds back to `original` after a bulk mark is undone (#797).

    Owner decision on #679: undoing a bulk untracked-transfer mark is a full
    undo. `saved_links` are the links the mark dropped, each with the refund's
    `updated_at` read after the drop, its `RefundLinkDrop` rows and the marked
    pairs touching either row then. A link comes back only when nothing has
    moved since: the refund is still active, unlinked and unedited, a split part
    still exists, and no marked pair touches either row that did not touch it at
    the mark. Any other link is skipped; its refund follows the shared counting rule,
    and the undo goes on: a refusal would tell the actor that a row they may not
    see has changed. A restored link gets its stored drops back verbatim
    (`_restore_drops`). The caller holds the row locks of `original` and of
    every refund in `refunds_by_id`, passes what `lock_saved_drop_rows`
    returned for every saved link, and has already unmarked `original`.
    Returns the number of links restored.
    """
    if not saved_links:
        return 0
    refund_ids = [item["refund_id"] for item in saved_links]
    linked = set(RefundLink.objects.filter(refund_id__in=refund_ids).values_list("refund_id", flat=True))
    part_ids = set(TransactionSplit.objects.filter(transaction=original).values_list("pk", flat=True))
    restored = 0
    for item in saved_links:
        refund = refunds_by_id.get(item["refund_id"])
        part_id = item["original_part_id"]
        if (
            refund is None
            or refund.status != Transaction.Status.ACTIVE
            or refund.updated_at.isoformat() != item["refund_updated_at"]
            or refund.pk in linked
            or (part_id is not None and part_id not in part_ids)
            or set(_marked_pairs_touching((original.pk, refund.pk)).values_list("pk", flat=True))
            - set(item.get("marked_pair_ids", []))
        ):
            continue
        # A link saved before #1091 has no earlier category: unknown, as on the link itself.
        link = RefundLink.objects.create(
            refund=refund, original=original, original_part_id=part_id,
            category_id_before_link=item.get("category_id_before_link"),
            category_source_before_link=item.get("category_source_before_link"),
        )
        DeletedRefundLink.objects.filter(refund=refund).delete()
        record_text_history(refund, actor, TransactionCorrectionHistory.Field.REFUND_LINK, "unlinked", "linked")
        _restore_drops(link, item.get("drops", []), locked_drop_rows, actor)
        restored += 1
    if restored:
        restore_refund_categories(original, actor)
    return restored


def restore_refund_categories(original, actor, record_history=record_text_history, *, copies_only=False):
    """Keep linked refunds in their original's category, as assign_category does.

    A refund linked to a part of a split original follows that part, since a
    split original's own category is empty. A refund already there is untouched,
    and with `copies_only` so is one that was given its own category since.
    """
    refunds = (
        refunds_following_originals(
            actor,
            Transaction.objects.filter(refund_link__original=original, status=Transaction.Status.ACTIVE),
        )
        .select_for_update(of=("self",))
        .select_related("account", "category")
        .order_by("pk")
    )
    links = RefundLink.objects.filter(original=original).select_related("refund", "original_part__category")
    parts = {link.refund.pk: link.original_part for link in links}
    whole_category = None if original.category_id is None else Category.objects.get(pk=original.category_id)
    boundary = CategoryBoundary(actor)
    for refund in refunds:
        if copies_only and refund.category_source != Transaction.CategorySource.INHERITED:
            continue
        part = parts.get(refund.pk)
        new_category = whole_category if part is None else part.category
        if refund.category != new_category:
            apply_inherited_category(actor, refund, new_category, record_history, boundary=boundary)


def refunds_following_each(original_ids, actor):
    """What restore_refund_categories reads, for many originals at once.

    `{original id: [(refund, original part or None), ...]}`, each list in refund
    order. The caller decides each refund's category as restore_refund_categories
    does: the part's category when the link names a part, else the original's.
    The caller already holds the refunds' row locks (rule reversal locks every
    live linked refund of its rows with them), so this read takes none.
    """
    original_ids = sorted(set(original_ids))
    if not original_ids:
        return {}
    refunds = (
        refunds_following_originals(
            actor,
            Transaction.objects.filter(refund_link__original_id__in=original_ids, status=Transaction.Status.ACTIVE),
        )
        .select_related("account", "category")
        .order_by("pk")
    )
    links = {
        refund_id: (original_id, part)
        for refund_id, original_id, part in (
            (link.refund_id, link.original_id, link.original_part)  # pyright: ignore[reportAttributeAccessIssue] - runtime FK id attributes
            for link in RefundLink.objects.filter(original_id__in=original_ids).select_related("original_part__category")
        )
    }
    following = {}
    for refund in refunds:
        original_id, part = links[refund.pk]
        following.setdefault(original_id, []).append((refund, part))
    return following


def refund_rows_touching(transaction_ids):
    if not transaction_ids:
        return []
    return list(
        RefundLink.objects.filter(Q(refund_id__in=transaction_ids) | Q(original_id__in=transaction_ids)).values_list(
            "pk", "refund_id", "original_id"
        )
    )


def account_ids_in_refunds_touching_transactions(transaction_ids):
    """Account pks for every side of refund links that include any of these transactions."""
    return refund_counterpart_account_ids(transaction_ids)


def _own_category(refund):
    """The category a refund has of its own, as its link stores it for the unlink.

    A copy that an ended link left behind (an archived purchase, a transfer
    mark) is not the refund's own, so it is stored as none.
    """
    if refund.category_source == Transaction.CategorySource.INHERITED:
        return {"category_id_before_link": None, "category_source_before_link": Transaction.CategorySource.UNSET}
    return {"category_id_before_link": refund.category_id, "category_source_before_link": refund.category_source}


@refund_dependency_transaction
def link_refund(principal, refund_id, original_id, original_part_id=None):
    person = require_person(principal)
    if refund_id == original_id:
        raise PermissionDenied(DENIED)
    refund = (
        visible_rows(Transaction, person)
        .filter(pk=refund_id, status=Transaction.Status.ACTIVE)
        .select_related("account", "category")
        .first()
    )
    original = (
        visible_rows(Transaction, person)
        .filter(pk=original_id, status=Transaction.Status.ACTIVE)
        .select_related("account", "category")
        .first()
    )
    if refund is None or original is None:
        raise PermissionDenied(DENIED)
    locked = lock_accounts_and_transactions(person, [refund, original])
    by_id = {item.pk: item for item in locked}
    refund = by_id[refund_id]
    original = by_id[original_id]
    existing = RefundLink.objects.filter(refund=refund).first()
    if existing is not None:
        # Owner decision 2026-10-23, option (c): a link dropped for this member
        # alone still stands for another, so they cannot relink beside it.
        if RefundLinkDrop.objects.filter(link=existing, person=person).exists():
            raise ValidationError(REFUND_LINK_STANDS)
        raise PermissionDenied(DENIED)
    if (
        refund.amount_minor <= 0
        or original.amount_minor >= 0
        or refund.kind != original.kind
        # Excluded legs were never counted, so a refund cannot offset one.
        # The check sees only pairs whose legs are both visible to this person.
        or Transaction.objects.filter(pk__in=(refund.pk, original.pk))
        .filter(editing_exclusion_exists_for(person))
        .exists()
    ):
        raise ValidationError(REFUND_LINK_RULE)
    inherited = original.category
    original_part = None
    if original.category_source == Transaction.CategorySource.SPLIT:
        if original_part_id is None:
            raise ValidationError(SPLIT_PART_REQUIRED)
        original_part = (
            TransactionSplit.objects.filter(transaction=original, pk=original_part_id).select_related("category").first()
        )
        if original_part is None:
            raise ValidationError(SPLIT_PART_MISMATCH)
        inherited = original_part.category
    elif original_part_id is not None:
        raise ValidationError(SPLIT_PART_MISMATCH)
    link = RefundLink.objects.create(
        refund=refund, original=original, original_part=original_part, **_own_category(refund)
    )
    DeletedRefundLink.objects.filter(refund=refund).delete()
    record_text_history(
        refund,
        person,
        TransactionCorrectionHistory.Field.REFUND_LINK,
        "unlinked",
        "linked",
    )
    # The original may be a marked leg for another viewer of the refund, as for
    # a link made before the pairing; that viewer's link is dropped the same way.
    marked = TransferPair.objects.excluding_income_and_spending()  # pyright: ignore[reportAttributeAccessIssue] - QuerySet.as_manager() is untyped, as for the other excluding_income_and_spending calls in the baseline
    for pair in marked.filter(Q(leg_a=original) | Q(leg_b=original)).select_related("leg_a__account", "leg_b__account"):
        drop_refund_links_for_pair([link], pair, (pair.leg_a, pair.leg_b), person)
    # The refund follows its original's category only when this member can see
    # it; otherwise it keeps its own, and the link still counts.
    apply_inherited_category(person, refund, inherited)
    return refund


def _visible_refund_link(person, refund_id):
    """The refund's link while this member may undo it: they see both rows and the link counts for them."""
    return visible_rows(RefundLink, person).filter(refund_id=refund_id).select_related("refund", "original").first()


@refund_dependency_transaction
def unlink_refund(principal, refund_id):
    """Undo one refund link, for a member who could make it (#1071).

    The refund counts for every viewer as if it had never been linked, and the
    original's other refunds stay linked. A drop caused by a transfer keeps its
    refund neutral through `DeletedRefundLink`; a member's unlink says the two
    rows never belonged together, so it stores no such provenance and its
    history names no original, which `repair_refund_links` would classify.

    A link that is gone, whose purchase this member cannot see, or that was
    dropped for them alone gets the same refusal, so none reveals the others.

    Returns whether the refund lost the split it had before the link, because
    its parts no longer fit the row.
    """
    from .transfer_pairing import household_pairing_account_ids, refresh_household_transfer_pairs

    person = require_person(principal)
    if not visible_rows(Transaction, person).filter(pk=refund_id, status=Transaction.Status.ACTIVE).exists():
        raise PermissionDenied(DENIED)
    link = _visible_refund_link(person, refund_id)
    if link is None:
        raise ValidationError(REFUND_NOT_LINKED)
    if link.category_source_before_link == Transaction.CategorySource.SPLIT:
        # The pair refresh below reads these accounts, as in split_transaction.
        lock_actor_household(person)
        lock_refund_dependency_accounts(household_pairing_account_ids(person))
    # The locks and order of link_refund (household, accounts, both rows), then also the original's links.
    locked = lock_accounts_and_transactions(person, [link.refund, link.original])
    still_linked = {item.pk for item in locked_refund_links([link.original_id])}
    # Read again under the locks: another request may have unlinked or relinked the refund,
    # or marked a pair that dropped the link for this member.
    current = _visible_refund_link(person, refund_id)
    if link.pk not in still_linked or current != link:
        raise ValidationError(REFUND_NOT_LINKED)
    refund = next(item for item in locked if item.pk == refund_id)
    RefundLink.objects.filter(pk=link.pk).delete()
    record_text_history(refund, person, TransactionCorrectionHistory.Field.REFUND_LINK, "linked", "unlinked")
    split_lost = _restore_category_from_before_link(person, refund, current)
    if refund.category_source == Transaction.CategorySource.SPLIT:
        # A split row is no transfer leg: a suggestion, or a pair this member can't see, gives way.
        refresh_household_transfer_pairs(person, [refund.pk])
    schedule_after_category_change([refund.pk])
    return split_lost


def _restore_category_from_before_link(person, refund, link):
    """Give an unlinked refund back the category of its own that the purchase's replaced (#1091); one it holds stays.

    It becomes uncategorized, which rules and suggestions can reach again, when
    it had none, when nothing is stored (a link from before #1091), and when the
    category is deleted or of a household this member has left.

    A split comes back only if the member could make it now: the amount may have
    been corrected and the row marked as a transfer while it was linked, which a
    split row refuses. Parts that no longer count are deleted. Returns whether
    a split was lost that way.
    """
    from .splits import earlier_split_label

    parts = TransactionSplit.objects.filter(transaction=refund)
    if refund.category_source != Transaction.CategorySource.INHERITED:
        # Still a change to the row: undoing an older bulk edit must not relink it.
        refund.save(update_fields=("updated_at",))
        parts.delete()
        return False
    category_id, source = link.category_id_before_link, link.category_source_before_link
    category = Category.objects.filter(pk=category_id).first()
    unset = Transaction.CategorySource.UNSET
    if source is None or (category is None and category_id is not None):
        category, source = None, unset
    boundary = CategoryBoundary(person)
    if source == Transaction.CategorySource.SPLIT:
        split_label = earlier_split_label(person, refund, boundary)
        if split_label is not None:
            def record_split(txn, actor, field_name, previous, _new):
                record_text_history(txn, actor, field_name, previous, split_label)

            boundary.write(refund, None, source, record_split)
            return False
    split_lost = source == Transaction.CategorySource.SPLIT
    if split_lost or not boundary.write(refund, category, source):
        boundary.write(refund, None, unset)
    parts.delete()
    return split_lost
