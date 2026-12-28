"""How saves of goals, planned items and budgets check the editor and start from the row as stored."""

from django.core.exceptions import PermissionDenied

from .access import DENIED
from .households import current_household


def check_can_edit(person, obj):
    """Allow the owner of a private row and a current member of a household row's household."""
    if obj.scope == obj.Scope.HOUSEHOLD:
        household = current_household(person)
        if household is None or obj.household_id != household.pk:
            raise PermissionDenied(DENIED)
    elif obj.owner_id != person.pk:
        raise PermissionDenied(DENIED)


def load_stored(row, locked):
    """Lock the row through the queryset `locked` and load the stored values into `row`.

    Call it inside the transaction that saves, after lock_actor_household: the
    memberships are locked before the row (finance.lifecycle_services).
    """
    try:
        row.refresh_from_db(from_queryset=locked)
    except type(row).DoesNotExist as exc:
        raise PermissionDenied(DENIED) from exc


def _column(row, name):
    """The stored form of one field, a foreign key as its id, without a query."""
    return getattr(row, row._meta.get_field(name).attname)


def shown_values(row, groups):
    """What the caller's copy holds for the fields of `groups`; read it before load_stored."""
    return {name: _column(row, name) for group in groups for name in group}


def hidden_links(row, offered):
    """The names in `offered` whose linked record the edit form cannot offer this editor.

    `offered` maps a field to the records its form offers. Call it right after the
    request read `row`: a blank in such a field is no choice, whatever changes later.
    """
    return {
        name for name, records in offered.items()
        if _column(row, name) is not None and not records.filter(pk=_column(row, name)).exists()
    }


def without_hidden_blanks(payload, hidden) -> dict:
    """The payload without the blanks for `hidden_links`, which the editor could not fill in."""
    return {name: value for name, value in payload.items() if value is not None or name not in hidden}


def changes_on_stored(payload, shown, row, groups):
    """The payload without the values that equal the ones in `shown`, where the stored row has another.

    `shown` is the record as the request read it before the locks (see shown_values),
    and a value counts as changed when it differs from that. A key the payload omits
    stays as it is stored. The fields of one group belong together (an amount and its
    date), so a group is taken whole, from the payload when one of them changed there
    and from the row otherwise.
    """
    result = dict(payload)
    for group in groups:
        names = [name for name in group if name in result]
        if any(getattr(result[name], "pk", result[name]) != shown[name] for name in names):
            continue
        if any(_column(row, name) != shown[name] for name in names):
            for name in names:
                del result[name]
    return result


def stored_choice(offered, chosen, current_id):
    """The linked record a form chose, read again as stored; the one the row already has is no new choice."""
    if chosen is None or chosen.pk == current_id:
        return chosen
    stored = offered.filter(pk=chosen.pk).first()
    if stored is None:
        raise PermissionDenied(DENIED)
    return stored


def stored_columns(row):
    """Every column of the row as loaded, for save_changed_columns."""
    return {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}


def save_changed_columns(row, stored):
    """Write only the columns that differ from `stored`, and updated_at."""
    changed = [name for name, value in stored_columns(row).items() if value != stored[name]]
    row.save(update_fields=[*changed, "updated_at"])
