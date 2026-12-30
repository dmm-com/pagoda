from typing import Any, TypedDict

from django.db import transaction
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from airone.lib.acl import ACLType
from airone.lib.drf import (
    InvalidValueError,
)
from entity.api_v2.serializers import (
    EntityAttrSerializer,
    EntitySerializer,
)
from entity.models import Entity, EntityAttr
from entry.api_v2.serializers import (
    EntryAttributeValueObject,
)
from trigger.models import (
    TriggerAction,
    TriggerActionValue,
    TriggerCondition,
    TriggerParent,
)


class TriggerActionValueSerializer(serializers.ModelSerializer[TriggerActionValue]):
    ref_cond = serializers.SerializerMethodField()

    class Meta:
        model = TriggerActionValue
        fields = [
            "id",
            "str_cond",
            "ref_cond",
            "bool_cond",
        ]

    def get_ref_cond(self, obj: TriggerActionValue) -> EntryAttributeValueObject | None:
        if obj.ref_cond:
            return {
                "id": obj.ref_cond.id,
                "name": obj.ref_cond.name,
                "schema": {
                    "id": obj.ref_cond.schema.id,
                    "name": obj.ref_cond.schema.name,
                },
            }
        else:
            return None


class TriggerActionSerializer(serializers.ModelSerializer[TriggerAction]):
    attr = EntityAttrSerializer(read_only=True)
    values = TriggerActionValueSerializer(many=True)

    class Meta:
        model = TriggerAction
        fields = [
            "id",
            "attr",
            "values",
        ]


class TriggerConditionSerializer(serializers.ModelSerializer[TriggerCondition]):
    attr = EntityAttrSerializer(read_only=True)
    ref_cond = serializers.SerializerMethodField()

    class Meta:
        model = TriggerCondition
        fields = [
            "id",
            "attr",
            "str_cond",
            "ref_cond",
            "bool_cond",
            "is_unmatch",
        ]

    def get_ref_cond(self, obj: TriggerCondition) -> EntryAttributeValueObject | None:
        if obj.ref_cond:
            return {
                "id": obj.ref_cond.id,
                "name": obj.ref_cond.name,
                "schema": {
                    "id": obj.ref_cond.schema.id,
                    "name": obj.ref_cond.schema.name,
                },
            }
        else:
            return None


class TriggerParentSerializer(serializers.ModelSerializer[TriggerParent]):
    entity = EntitySerializer(read_only=True)
    actions = TriggerActionSerializer(many=True)
    conditions = TriggerConditionSerializer(many=True)

    class Meta:
        model = TriggerParent
        fields = [
            "id",
            "entity",
            "actions",
            "conditions",
        ]


class ConditionUpdateData(TypedDict):
    attr_id: int
    cond: Any


class ActionUpdateData(TypedDict):
    attr_id: int
    values: Any


class TriggerParentUpdateData(TypedDict):
    entity_id: int
    conditions: list[ConditionUpdateData]
    actions: list[ActionUpdateData]


class TriggerConditionUpdateSerializer(serializers.Serializer[Any]):
    attr_id = serializers.IntegerField(required=True)
    cond = serializers.CharField(required=False, allow_blank=True)
    hint = serializers.CharField(required=False, allow_blank=True)
    is_unmatch = serializers.BooleanField(required=False)


@extend_schema_field(OpenApiTypes.ANY)
class AnyField(serializers.Field[Any, Any, Any, Any]):
    def to_internal_value(self, data: Any) -> Any:
        return data

    def to_representation(self, value: Any) -> Any:
        return value


class TriggerActionUpdateSerializer(serializers.Serializer[Any]):
    attr_id = serializers.IntegerField(required=True)
    values = serializers.ListField(child=AnyField(allow_null=True), required=False)
    value = AnyField(allow_null=True, required=False)


class TriggerParentBaseSerializer(serializers.ModelSerializer[TriggerParent]):
    entity_id = serializers.IntegerField(write_only=True, required=False)
    conditions = serializers.ListField(
        child=TriggerConditionUpdateSerializer(), write_only=True, required=False
    )
    actions = serializers.ListField(
        child=TriggerActionUpdateSerializer(), write_only=True, required=False
    )

    class Meta:
        model = TriggerParent
        fields = ["id", "entity_id", "conditions", "actions"]

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        entity = Entity.objects.filter(id=data["entity_id"], is_active=True).first()
        if not entity:
            raise ValidationError("Invalid entity_id(%s) was specified" % data["entity_id"])

        # An existing trigger stays on its Entity; its attrs are checked against it below.
        if self.instance is not None and self.instance.entity_id != entity.id:
            raise ValidationError("entity_id cannot be changed on an existing trigger")

        # A trigger rewrites entries of its Entity, so it requires the same permission
        # as changing the Entity itself (EntityAPI update).
        user = self.context["request"].user
        if not user.has_permission(entity, ACLType.Writable):
            raise PermissionDenied("Does not have permission to configure triggers of this entity")

        # Element in conditions and actions is necessary at least one
        if not data["conditions"] or not data["actions"]:
            raise InvalidValueError(
                "Configuration of condotions or actions is required at least one"
            )

        # This checks each EntityAttrs in parameters are Entity's one of data["entity_id"]
        for key in ["conditions", "actions"]:
            attr_ids = {x["attr_id"] for x in data[key]}
            owned = EntityAttr.objects.filter(id__in=attr_ids, parent_entity=entity).count()
            if owned != len(attr_ids):
                raise InvalidValueError(
                    "%s.attr_id contains non EntityAttr of specified Entity" % key
                )

        return data


class TriggerParentCreateSerializer(TriggerParentBaseSerializer):
    def create(self, validated_data: TriggerParentUpdateData) -> TriggerParent:
        return TriggerCondition.register(
            entity=Entity.objects.get(id=validated_data["entity_id"]),
            conditions=validated_data["conditions"],
            actions=validated_data["actions"],
        )


class TriggerParentUpdateSerializer(TriggerParentBaseSerializer):
    # Keep clear and re-register all-or-nothing when an input is rejected midway.
    @transaction.atomic
    def update(
        self, parent_condition: TriggerParent, validated_data: dict[str, Any]
    ) -> TriggerParent:
        # clear configurations that have already been registered in this TriggerParent
        parent_condition.clear()

        # update parent_condition's configuration
        parent_condition.update(
            conditions=validated_data["conditions"], actions=validated_data["actions"]
        )

        return parent_condition
