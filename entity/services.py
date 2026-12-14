"""Domain services for models."""

from typing import Any, Callable, NamedTuple

from airone.lib.acl import ACLType
from airone.lib.import_preview import PreviewAction, PreviewCollector
from airone.lib.resources import AironeModelResource
from entity.admin import (
    EntityAttrResource,
    EntityResource,
    check_entity_attr_row,
    check_entity_row,
)
from entity.models import Entity, EntityAttr
from user.models import User


class _PreviewField(NamedTuple):
    """One comparable field, read from the file and from the stored object.

    The two sides are rendered as text before they are compared: the file holds
    '1' where the model holds True, and a difference in spelling is not a change.
    """

    name: str
    from_row: Callable[[dict[str, Any]], str]
    from_instance: Callable[[Any], str]


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _bool_text(value: Any) -> str:
    if isinstance(value, str):
        return str(bool(int(value))) if value.isdigit() else str(bool(value))
    return str(bool(value))


ENTITY_FIELDS = [
    _PreviewField("name", lambda row: _text(row.get("name")), lambda x: _text(x.name)),
    _PreviewField("note", lambda row: _text(row.get("note")), lambda x: _text(x.note)),
    _PreviewField(
        "item_name_pattern",
        lambda row: _text(row.get("item_name_pattern")),
        lambda x: _text(x.item_name_pattern),
    ),
    _PreviewField(
        "status",
        lambda row: _text(int(row.get("status") or 0)),
        lambda x: _text(x.status),
    ),
    _PreviewField(
        "created_user",
        lambda row: _text(row.get("created_user")),
        lambda x: _text(x.created_user.username),
    ),
]

ENTITY_ATTR_FIELDS = [
    _PreviewField("name", lambda row: _text(row.get("name")), lambda x: _text(x.name)),
    _PreviewField(
        "is_mandatory",
        lambda row: _bool_text(row.get("is_mandatory")),
        lambda x: _bool_text(x.is_mandatory),
    ),
    _PreviewField(
        "referral",
        lambda row: ",".join(sorted(x for x in _text(row.get("refer")).split(",") if x)),
        lambda x: ",".join(sorted(e.name for e in x.referral.all())),
    ),
    _PreviewField(
        "parent_entity",
        lambda row: _text(row.get("entity")),
        lambda x: _text(x.parent_entity.name),
    ),
    _PreviewField(
        "created_user",
        lambda row: _text(row.get("created_user")),
        lambda x: _text(x.created_user.username),
    ),
]


class _RowOutcome(NamedTuple):
    action: PreviewAction
    reason: str | None
    changes: list[dict[str, str | None]]


class EntityImportPreviewService:
    """Reports what a model import file would change, without changing anything.

    Building this by running the real import inside a transaction and rolling it
    back would report the same thing, but it would take write locks on rows a
    user had only asked to look at, and would leave the changes behind if the
    rollback ever failed to run. A preview is a read, so it reads.

    Staying read-only means the rules the importer enforces are checked here
    rather than observed. To keep the two from drifting, the rules themselves
    live in entity.admin and are called from both.
    """

    @classmethod
    def build(
        kls,
        user: User,
        validated_data: dict[str, Any],
        on_progress: Callable[[int, int], None] | None = None,
        is_canceled: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Return the preview payload, or None when the job was canceled."""
        return _build(user, validated_data, on_progress, is_canceled)


def _build(
    user: User,
    validated_data: dict[str, Any],
    on_progress: Callable[[int, int], None] | None,
    is_canceled: Callable[[], bool] | None,
) -> dict[str, Any] | None:
    entities: list[dict[str, Any]] = validated_data["Entity"]
    entity_attrs: list[dict[str, Any]] = validated_data["EntityAttr"]

    collector = PreviewCollector()
    total = len(entities) + len(entity_attrs)

    # Models this very file would create count as existing for the attribute rows
    # that follow, exactly as they do when the file is imported for real.
    created_entity_names: set[str] = set()

    for row in entities:
        if is_canceled is not None and is_canceled():
            return None
        if on_progress is not None:
            on_progress(collector.summary["total"] + 1, total)

        outcome = _preview_entity_row(user, row)
        if outcome.action == "create":
            created_entity_names.add(_text(row.get("name")))
        collector.add(
            kind="Entity",
            name=_text(row.get("name")),
            action=outcome.action,
            reason=outcome.reason,
            changes=outcome.changes,
        )

    for row in entity_attrs:
        if is_canceled is not None and is_canceled():
            return None
        if on_progress is not None:
            on_progress(collector.summary["total"] + 1, total)

        outcome = _preview_entity_attr_row(user, row, created_entity_names)
        collector.add(
            kind="EntityAttr",
            name=_text(row.get("name")),
            action=outcome.action,
            reason=outcome.reason,
            changes=outcome.changes,
        )

    return collector.payload()


def _preview_entity_row(user: User, row: dict[str, Any]) -> _RowOutcome:
    try:
        EntityResource.validate_import_row(row)
    except RuntimeError as e:
        return _RowOutcome("error", str(e), [])

    # From here on the row is shaped the way the importer sees it, so that the
    # shared checks read the same keys they read during an import.
    row = EntityResource.normalize_import_row(row)

    try:
        check_entity_row(row)
    except RuntimeError as e:
        return _RowOutcome("error", str(e), [])

    if "created_user" in row and not User.objects.filter(username=row["created_user"]).exists():
        return _RowOutcome("error", "created_user does not exist", [])

    instance = Entity.objects.filter(id=row["id"]).first() if row.get("id") else None
    fields = [
        field for field in ENTITY_FIELDS if field.name in row or field.name != "item_name_pattern"
    ]
    return _compare(user, EntityResource, fields, row, instance)


def _preview_entity_attr_row(
    user: User, row: dict[str, Any], created_entity_names: set[str]
) -> _RowOutcome:
    try:
        EntityAttrResource.validate_import_row(row)
    except RuntimeError as e:
        return _RowOutcome("error", str(e), [])

    row = EntityAttrResource.normalize_import_row(row)
    instance = EntityAttr.objects.filter(id=row["id"]).first() if row.get("id") else None

    try:
        check_entity_attr_row(
            row,
            is_new=instance is None,
            known_entity_names=created_entity_names,
        )
    except RuntimeError as e:
        return _RowOutcome("error", str(e), [])

    if "created_user" in row and not User.objects.filter(username=row["created_user"]).exists():
        return _RowOutcome("error", "created_user does not exist", [])

    # A new attribute is written into its model, which AironeModelResource.skip_row()
    # checks after the spoofing check that _compare() mirrors. A model that the same
    # file creates does not exist yet and is the user's own.
    if instance is None and row.get("created_user", user.username) == user.username:
        parent_entity = Entity.objects.filter(name=row["entity"]).first()
        if parent_entity and not user.has_permission(parent_entity, ACLType.Writable):
            return _RowOutcome("skip", "permission_denied", [])

    return _compare(user, EntityAttrResource, ENTITY_ATTR_FIELDS, row, instance)


def _compare(
    user: User,
    resource: type[AironeModelResource],
    fields: list[_PreviewField],
    row: dict[str, Any],
    instance: Any | None,
) -> _RowOutcome:
    if instance is None:
        row = {"created_user": user.username, **row}
        # Inhibits the spoofing, as AironeModelResource.skip_row() does.
        if _text(row.get("created_user")) != user.username:
            return _RowOutcome("skip", "spoofing", [])
        return _RowOutcome(
            "create",
            None,
            [
                {"field": f.name, "before": None, "after": f.from_row(row)}
                for f in fields
                if f.from_row(row)
            ],
        )

    changes: list[dict[str, str | None]] = [
        {"field": f.name, "before": f.from_instance(instance), "after": f.from_row(row)}
        for f in fields
        if (f.name != "created_user" or f.name in row)
        and f.from_instance(instance) != f.from_row(row)
    ]
    if not changes:
        return _RowOutcome("unchanged", None, [])

    if not user.has_permission(instance, ACLType.Writable):
        return _RowOutcome("skip", "permission_denied", [])

    changed_fields = {change["field"] for change in changes}
    if changed_fields & set(resource.DISALLOW_UPDATE_KEYS):
        return _RowOutcome("skip", "disallow_update", [])

    return _RowOutcome("update", None, changes)
