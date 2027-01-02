from typing import Any, TypedDict, cast

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from acl.models import ACLBase
from airone.lib.acl import ACLObjType, ACLType
from airone.lib.drf import IncorrectTypeError, ObjectNotExistsError
from category.models import Category
from entity.models import Entity, EntityAttr
from entry.models import Attribute, Entry
from role.models import HistoricalPermission, Role
from user.models import User


def history_cache_key(history: Any) -> str:
    """Build a prev_record cache key that is unique across historical models.

    ``history_id`` is only unique within a single historical table, so keys must
    be qualified by the model. Otherwise HistoricalEntity and HistoricalEntityAttr
    records that share a ``history_id`` overwrite each other in the cache and
    diff_against() ends up being called with mismatched types.
    """
    return "%s_%s" % (history.__class__.__name__, history.history_id)


class ACLParentType(TypedDict):
    id: int
    name: str
    is_public: bool


class ACLRoleType(TypedDict):
    id: int
    name: str
    description: str
    current_permission: int


class ACLRoleSerializer(serializers.Serializer[ACLRoleType]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    description = serializers.CharField()
    current_permission = serializers.IntegerField()


class ACLRoleListSerializer(serializers.ListSerializer[ACLRoleType]):
    child = ACLRoleSerializer()


class ACLSettingType(TypedDict):
    member_id: int
    value: int


class ACLSettingSerializer(serializers.Serializer[ACLSettingType]):
    member_id = serializers.IntegerField()
    value = serializers.IntegerField()


class ACLSerializer(serializers.ModelSerializer[ACLBase]):
    @extend_schema_field(
        {
            "type": "integer",
            "enum": [k.value for k in ACLObjType],
            "x-enum-varnames": [k.name for k in ACLObjType],
        }
    )
    class ObjTypeField(serializers.IntegerField):
        pass

    # "parent" shadows BaseSerializer.parent (which holds the nested parent
    # serializer). The Any annotation is required to satisfy mypy here.
    parent: Any = serializers.SerializerMethodField(method_name="get_parent", read_only=True)
    roles = serializers.SerializerMethodField(method_name="get_roles", read_only=True)
    # TODO better name?
    # acl = serializers.ListField(write_only=True, required=False)
    acl_settings = ACLSettingSerializer(write_only=True, required=False, many=True)
    objtype = ObjTypeField(read_only=True)

    class Meta:
        model = ACLBase
        fields = [
            "id",
            "name",
            "is_public",
            "default_permission",
            "objtype",
            "acl_settings",
            "roles",
            "parent",
        ]

        extra_kwargs = {
            "name": {"read_only": True},
        }

    def get_parent(self, obj: ACLBase) -> ACLParentType | None:
        airone_model = obj.get_subclass_object()
        if isinstance(airone_model, Entry):
            return {
                "id": airone_model.schema.id,
                "name": airone_model.schema.name,
                "is_public": airone_model.schema.is_public,
            }
        if isinstance(airone_model, Attribute):
            return {
                "id": airone_model.parent_entry.id,
                "name": airone_model.parent_entry.name,
                "is_public": airone_model.parent_entry.is_public,
            }
        elif isinstance(airone_model, EntityAttr):
            return {
                "id": airone_model.parent_entity.id,
                "name": airone_model.parent_entity.name,
                "is_public": airone_model.parent_entity.is_public,
            }
        else:
            return None

    @extend_schema_field(ACLRoleListSerializer)
    def get_roles(self, obj: ACLBase) -> list[ACLRoleType]:
        user = self.context["request"].user

        return [
            {
                "id": x.id,
                "name": x.name,
                "description": x.description,
                "current_permission": x.get_current_permission(obj),
            }
            for x in Role.objects.filter(is_active=True)
            if user.is_superuser or x.is_belonged_to(user)
        ]

    def validate_default_permission(self, default_permission: int) -> int:
        if default_permission not in ACLType.all():
            raise IncorrectTypeError("invalid default_permission parameter")
        return default_permission

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # validate acl_settings parameter
        member_ids = [s["member_id"] for s in attrs.get("acl_settings", [])]
        if Role.objects.filter(id__in=member_ids).count() != len(member_ids):
            raise ObjectNotExistsError("Invalid member_id of Role instance is specified")

        acl = cast(ACLBase, self.instance)
        user = cast(User, self.context["request"].user)
        if not user.is_permitted_to_change(
            acl,
            ACLType.Full,
            **{
                "will_be_public": attrs.get("is_public", acl.is_public),
                "default_permission": attrs.get("default_permission", acl.default_permission),
                "acl_settings": [
                    {
                        "role": Role.objects.filter(id=x["member_id"], is_active=True).first(),
                        "value": int(x["value"]),
                    }
                    for x in attrs.get("acl_settings", [])
                ],
            },
        ):
            raise PermissionDenied(
                "Inadmissible setting. By this change you will never change this ACL"
            )

        return attrs

    def update(self, instance: ACLBase, validated_data: dict[str, Any]) -> ACLBase:
        obj = instance.get_subclass_object()
        if "is_public" in validated_data and validated_data["is_public"] != obj.is_public:
            obj.is_public = validated_data["is_public"]

        if (
            "default_permission" in validated_data
            and validated_data["default_permission"] != obj.default_permission
        ):
            obj.default_permission = validated_data["default_permission"]

        obj.save()

        permissions: dict[str, HistoricalPermission] = {
            "full": cast(
                HistoricalPermission,
                HistoricalPermission.objects.get(codename="%s.%d" % (instance.id, ACLType.Full.id)),
            ),
            "writable": cast(
                HistoricalPermission,
                HistoricalPermission.objects.get(
                    codename="%s.%d" % (instance.id, ACLType.Writable.id)
                ),
            ),
            "readable": cast(
                HistoricalPermission,
                HistoricalPermission.objects.get(
                    codename="%s.%d" % (instance.id, ACLType.Readable.id)
                ),
            ),
        }

        for item in [x for x in validated_data.get("acl_settings", []) if x["value"]]:
            role = Role.objects.get(id=item["member_id"])
            acl_type = [x for x in ACLType.all() if x == int(item["value"])][0]

            # update permissios for the target ACLBased object
            self._set_permission(role, instance, permissions, acl_type)

        # Search documents carry an is_readable flag derived from is_public and
        # default_permission of the Item and its Attributes, and advanced search
        # trusts that flag without re-checking the ACL. Re-index the Item even when
        # those look unchanged, so that saving the ACL again repairs an index left
        # behind by an earlier failure. The Item is re-read to index the latest ACL.
        item = obj.parent_entry if isinstance(obj, Attribute) else obj
        if isinstance(item, Entry):
            item.refresh_from_db()
            if item.is_active:
                item.register_es()

        return instance

    @staticmethod
    def _get_acl_model(object_id: int) -> type[ACLBase]:
        match int(object_id):
            case ACLObjType.Entity:
                return Entity
            case ACLObjType.Entry:
                return Entry
            case ACLObjType.EntityAttr:
                return EntityAttr
            case ACLObjType.EntryAttr:
                return Attribute
            case ACLObjType.Category:
                return Category
            case _:
                return ACLBase

    @staticmethod
    def _set_permission(
        role: Role,
        acl_obj: ACLBase,
        permissions: dict[str, HistoricalPermission],
        acl_type: ACLType,
    ) -> None:
        # clear unset permissions of target ACLbased object
        permission: HistoricalPermission
        for permission in role.permissions.filter(codename__startswith="%s." % acl_obj.id):
            if acl_type == ACLType.Nothing:
                permission.roles.remove(role)
            if acl_type.name != permission.name:
                permission.roles.remove(role)

        # set new permission to be specified except for 'Nothing' permission
        if acl_type != ACLType.Nothing:
            permission = permissions[acl_type.name]
            permission.roles.add(role)


class ACLHistoryUserType(TypedDict):
    id: int
    username: str


class ACLHistoryUserSerializer(serializers.Serializer[ACLHistoryUserType]):
    id = serializers.IntegerField()
    username = serializers.CharField()


class ACLHistoryChangeSerializer(serializers.Serializer[Any]):
    # unkwnon | create | update | delete
    action = serializers.CharField()
    # is_public | default_permission | <role name>
    target = serializers.CharField()
    before = serializers.SerializerMethodField(required=False)
    after = serializers.SerializerMethodField(required=False)

    def get_before(self, change: Any) -> Any:
        return change.before

    def get_after(self, change: Any) -> Any:
        return change.after


class ACLHistorySerializer(serializers.Serializer[Any]):
    user = ACLHistoryUserSerializer(source="history_user")
    time = serializers.DateTimeField(source="history_date")
    name = serializers.SerializerMethodField()
    changes = serializers.SerializerMethodField()

    @extend_schema_field(str)
    def get_name(self, history: Any) -> str:
        if history.__class__.__name__ == "HistoricalHistoricalPermission":
            # Use cached ACLBase data to avoid duplicate queries
            acl_base_cache = self.context.get("acl_base_cache", {})
            acl_id = history.codename.split(".")[0]

            if acl_id in acl_base_cache:
                cached_name: str = acl_base_cache[acl_id]
                return cached_name
            else:
                # Fallback to database query if not in cache
                obj = ACLBase.objects.filter(id=acl_id).first()
                return obj.name if obj else ""
        else:
            name: str = history.name
            return name

    @extend_schema_field(ACLHistoryChangeSerializer(many=True))
    def get_changes(self, history: Any) -> list[dict[str, Any]]:
        if history.__class__.__name__ == "HistoricalHistoricalPermission":
            # Use cached prev_record to avoid DB queries
            prev_record_cache = self.context.get("prev_record_cache", {})
            prev_record = prev_record_cache.get(history_cache_key(history))

            if prev_record:
                delta = history.diff_against(prev_record, excluded_fields=["status"])
                if "roles" not in delta.changed_fields:
                    return []

                before = {r.id: r for r in prev_record.roles.all()}
                after = {r.id: r for r in history.roles.all()}
                return [
                    {
                        "action": "delete",
                        "target": before[key].role.name,
                        "before": self._acl_id(history.codename),
                        "after": ACLType.Nothing.id,
                    }
                    for key in set(before.keys()) - set(after.keys())
                ] + [
                    {
                        "action": "create",
                        "target": after[key].role.name,
                        "before": ACLType.Nothing.id,
                        "after": self._acl_id(history.codename),
                    }
                    for key in set(after.keys()) - set(before.keys())
                ]
            else:
                return []
        else:
            # For regular historical records, use cached prev_record if available
            prev_record_cache = self.context.get("prev_record_cache", {})
            prev_record = prev_record_cache.get(history_cache_key(history))

            # Fallback to original method if not in cache, or if the cached entry
            # belongs to another historical model (diff_against() requires the
            # same type)
            if prev_record is None or prev_record.__class__ is not history.__class__:
                prev_record = history.prev_record

            if prev_record:
                delta = history.diff_against(prev_record, excluded_fields=["status"])
                return [
                    {
                        "action": "update",
                        "target": change.field,
                        "before": change.old,
                        "after": change.new,
                    }
                    for change in delta.changes
                    if change.field in ["is_public", "default_permission"]
                ]
            else:
                return [
                    {
                        "action": "create",
                        "target": field,
                        "before": None,
                        "after": getattr(history, field),
                    }
                    for field in ["is_public", "default_permission"]
                    if hasattr(history, field)
                ]

    def _acl_id(self, codename: str) -> int:
        return int(codename.split(".")[1])
