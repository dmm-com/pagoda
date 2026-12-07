from __future__ import annotations

import collections
import json
import math
import re
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any, List, Optional, Self, TypedDict, cast

if TYPE_CHECKING:
    from airone.lib.resources import AironeModelResource
    from isolation.models import IsolationCondition

import requests
from django.conf import settings
from django.core.validators import URLValidator
from django.db import transaction
from drf_spectacular.utils import extend_schema_field
from pydantic import BaseModel, model_validator
from pydantic import ValidationError as PydanticValidationError
from requests.exceptions import ConnectionError
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from acl.models import ACLBase
from airone.lib import custom_view, drf
from airone.lib.acl import ACLType, get_permission_level
from airone.lib.drf import (
    DuplicatedObjectExistsError,
    ObjectNotExistsError,
    RequiredParameterError,
    get_bound_parent,
)
from airone.lib.log import Logger
from airone.lib.types import AttrType, AttrTypeValue
from entity.admin import EntityAttrResource, EntityResource
from entity.models import Entity, EntityAttr, ItemNameType, ModelRule, ModelRuleAttribute
from entity.services import EntityImportPreviewService
from isolation.models import IsolationAction as _IsolationAction
from isolation.models import IsolationCondition as _IsolationCondition
from isolation.models import IsolationParent as _IsolationParent
from job.models import Job
from user.models import History, User
from webhook.models import Webhook


# Enhanced TypedDict definitions
class EntityData(TypedDict):
    """Type definition for Entity data"""

    id: int
    name: str


class EntityAttrReferralData(TypedDict):
    """Type definition for EntityAttr referral data"""

    id: int
    name: str


class EntityDetailAttribute(TypedDict):
    """Enhanced type definition for Entity detail attributes"""

    id: int
    index: int
    name: str
    type: int
    is_mandatory: bool
    is_delete_in_chain: bool
    is_summarized: bool
    is_writable: bool
    referral: list[EntityAttrReferralData]
    note: str
    default_value: Any
    choices: Any
    choices_in_use: List[str]
    name_order: int
    name_prefix: str
    name_postfix: str
    display_attr: str


# Pydantic models for request validation
class ChoiceItem(BaseModel):
    """A single SELECT / MULTI_SELECT choice entry.

    `value` is an internal identifier auto-assigned on save; it may be omitted
    on new choices (caller only specifies a label) and is preserved verbatim
    when present (referring to an existing choice).
    """

    value: str | None = None
    label: str

    @model_validator(mode="after")
    def validate_nonempty(self) -> Self:
        if self.value is not None and not self.value:
            raise ValueError("choice 'value' must be a non-empty string when given")
        if not self.label:
            raise ValueError("choice 'label' must be a non-empty string")
        return self


class EntityAttrCreateRequest(BaseModel):
    """Pydantic model for entity attribute creation with default_value validation."""

    name: str
    type: int
    is_mandatory: bool = False
    is_delete_in_chain: bool = False
    is_summarized: bool = False
    referral: list[int] = []
    note: str = ""
    default_value: Any = None
    choices: list[ChoiceItem] | None = None
    index: int | None = None
    display_attr: str = ""

    @model_validator(mode="after")
    def validate_choices_for_type(self) -> Self:
        """SELECT / MULTI_SELECT must carry a non-empty unique-label choices list."""
        is_select = self.type in (AttrType.SELECT, AttrType.MULTI_SELECT)
        if is_select:
            if not self.choices:
                raise ValueError("SELECT type requires a non-empty choices list")
            labels = [c.label for c in self.choices]
            present_values = [c.value for c in self.choices if c.value]
            if len(set(labels)) != len(labels):
                raise ValueError("choices 'label' must be unique")
            if len(set(present_values)) != len(present_values):
                raise ValueError("choices 'value' must be unique")
        elif self.choices is not None:
            # Silently drop choices for non-SELECT types to keep the API forgiving.
            self.choices = None
        return self

    @model_validator(mode="after")
    def validate_default_value_for_type(self) -> Self:
        """Validate that default_value is appropriate for the attribute type."""
        if self.default_value is None:
            return self

        if self.type not in EntityAttr.CUSTOM_DEFAULT_VALUE_TYPES:
            # Clear default_value for unsupported types
            self.default_value = None
            return self

        # String and Text types
        if self.type in [AttrType.STRING, AttrType.TEXT]:
            if not isinstance(self.default_value, str):
                raise ValueError(
                    f"Default value must be a string for this attribute type, "
                    f"got {type(self.default_value).__name__}"
                )

        # Boolean type
        elif self.type == AttrType.BOOLEAN:
            if not isinstance(self.default_value, bool):
                raise ValueError(
                    f"Default value must be a boolean for BOOLEAN type, "
                    f"got {type(self.default_value).__name__}"
                )

        # Number type
        elif self.type == AttrType.NUMBER:
            if not isinstance(self.default_value, int | float) or isinstance(
                self.default_value, bool
            ):
                raise ValueError(
                    f"Default value must be a number for NUMBER type, "
                    f"got {type(self.default_value).__name__}"
                )
            if math.isnan(self.default_value) or math.isinf(self.default_value):
                raise ValueError("Default value cannot be NaN or Infinity for NUMBER type")

        elif self.type == AttrType.OBJECT:
            if (
                not isinstance(self.default_value, int)
                or isinstance(self.default_value, bool)
                or self.default_value <= 0
            ):
                raise ValueError("Default value must be a positive entry ID for OBJECT type")

        elif self.type == AttrType.ARRAY_OBJECT:
            if not isinstance(self.default_value, list) or not all(
                isinstance(item, int) and not isinstance(item, bool) and item > 0
                for item in self.default_value
            ):
                raise ValueError(
                    "Default value must be a list of positive entry IDs for ARRAY_OBJECT type"
                )
            if len(self.default_value) != len(set(self.default_value)):
                raise ValueError("Default value entry IDs must be unique for ARRAY_OBJECT type")
            if not self.default_value:
                self.default_value = None

        return self


class WebhookHeadersSerializer(serializers.Serializer[dict[str, Any]]):
    header_key = serializers.CharField()
    header_value = serializers.CharField()


class WebhookSerializer(serializers.ModelSerializer[Webhook]):
    headers = serializers.ListField(child=WebhookHeadersSerializer(), required=False)
    is_deleted = serializers.BooleanField(required=False, default=False, write_only=True)
    url = serializers.CharField(required=False, max_length=200, allow_blank=True)

    class Meta:
        model = Webhook
        fields = [
            "id",
            "label",
            "url",
            "is_enabled",
            "is_verified",
            "verification_error_details",
            "headers",
            "is_deleted",
        ]
        read_only_fields = ["is_verified", "verification_error_details"]


class WebhookCreateUpdateSerializer(serializers.ModelSerializer[Webhook]):
    id = serializers.IntegerField(required=False)
    url = serializers.CharField(required=False, max_length=200, allow_blank=True)
    headers = serializers.ListField(child=WebhookHeadersSerializer(), required=False)
    is_deleted = serializers.BooleanField(required=False, default=False)

    class Meta:
        model = Webhook
        fields = ["id", "label", "url", "is_enabled", "is_verified", "headers", "is_deleted"]
        read_only_fields = ["is_verified"]
        extra_kwargs = {"url": {"required": False}}

    def validate_id(self, id: Optional[int]) -> Optional[int]:
        # Used as a nested serializer under a list -> parent serializer;
        # both parents must be present with an Entity instance bound.
        parent = get_bound_parent(self)
        grandparent = get_bound_parent(parent) if parent is not None else None
        assert grandparent is not None
        entity = grandparent.instance
        assert isinstance(entity, Entity)
        if id is not None and not entity.webhooks.filter(id=id).exists():
            raise ObjectNotExistsError("Invalid id(%s) object does not exist" % id)

        return id

    def validate(self, webhook: dict[str, Any]) -> dict[str, Any]:
        # case create Webhook
        if "id" not in webhook and "url" not in webhook:
            raise RequiredParameterError("id or url field is required")

        if not webhook.get("is_deleted"):
            validator = URLValidator()
            validator(webhook.get("url"))

        return webhook


class EntityAttrCreateSerializer(serializers.ModelSerializer[EntityAttr]):
    created_user = serializers.HiddenField(default=drf.AironeUserDefault())
    name_prefix = serializers.CharField(
        required=False, max_length=20, allow_blank=True, trim_whitespace=False
    )
    name_postfix = serializers.CharField(
        required=False, max_length=20, allow_blank=True, trim_whitespace=False
    )
    choices = serializers.JSONField(required=False, allow_null=True, default=None)

    class Meta:
        model = EntityAttr
        fields = [
            "name",
            "type",
            "is_mandatory",
            "referral",
            "index",
            "is_summarized",
            "is_delete_in_chain",
            "created_user",
            "note",
            "default_value",
            "choices",
            "name_order",
            "name_prefix",
            "name_postfix",
            "display_attr",
        ]
        # Pin int32 bounds explicitly; DB-derived bounds are absent on 64-bit SQLite
        extra_kwargs = {"index": {"min_value": -(2**31), "max_value": 2**31 - 1}}

    def validate_type(self, type: int | None) -> int | None:
        if type is not None and type not in AttrTypeValue.values():
            raise ObjectNotExistsError("attrs type(%s) does not exist" % type)

        return type

    def _validate_default_value_for_type(self, attr_type: int, default_value: Any) -> Any:
        """
        Validates that the default_value is appropriate for the given attribute type.
        Returns the validated (and potentially converted) default value.
        """
        if default_value is None:
            return None

        # String and Text types
        if attr_type in [AttrType.STRING, AttrType.TEXT]:
            if not isinstance(default_value, str):
                raise ValidationError(
                    f"Default value must be a string for this attribute type, "
                    f"got {type(default_value).__name__}"
                )
            return default_value

        # Boolean type
        elif attr_type == AttrType.BOOLEAN:
            if isinstance(default_value, bool):
                return default_value
            raise ValidationError(
                f"Default value must be a boolean for BOOLEAN type, "
                f"got {type(default_value).__name__}"
            )

        # Number type
        elif attr_type == AttrType.NUMBER:
            if isinstance(default_value, int | float) and not isinstance(default_value, bool):
                if math.isnan(default_value) or math.isinf(default_value):
                    raise ValidationError("Default value cannot be NaN or Infinity for NUMBER type")
                return default_value
            raise ValidationError(
                f"Default value must be a number for NUMBER type, "
                f"got {type(default_value).__name__}"
            )

        elif attr_type == AttrType.OBJECT:
            if isinstance(default_value, int) and not isinstance(default_value, bool):
                if default_value > 0:
                    return default_value
            raise ValidationError("Default value must be a positive entry ID for OBJECT type")

        elif attr_type == AttrType.ARRAY_OBJECT:
            if isinstance(default_value, list) and all(
                isinstance(item, int) and not isinstance(item, bool) and item > 0
                for item in default_value
            ):
                if len(default_value) != len(set(default_value)):
                    raise ValidationError(
                        "Default value entry IDs must be unique for ARRAY_OBJECT type"
                    )
                return default_value or None
            raise ValidationError(
                "Default value must be a list of positive entry IDs for ARRAY_OBJECT type"
            )

        return default_value

    def validate(self, attr: dict[str, Any]) -> dict[str, Any]:
        # Use Pydantic model for comprehensive validation
        # Prepare data for Pydantic validation
        pydantic_data = attr.copy()

        # Convert referral from QuerySet/list of objects to list of IDs if needed
        if "referral" in pydantic_data:
            referral = pydantic_data["referral"]
            if hasattr(referral, "values_list"):
                # It's a QuerySet
                pydantic_data["referral"] = list(referral.values_list("id", flat=True))
            elif isinstance(referral, list) and referral and hasattr(referral[0], "id"):
                # It's a list of model instances
                pydantic_data["referral"] = [obj.id for obj in referral]

        try:
            validated = EntityAttrCreateRequest(**pydantic_data)
            # Update attr with validated values (including cleared default_value if needed)
            attr["default_value"] = validated.default_value
            if validated.choices:
                attr["choices"] = EntityAttr.normalize_choices(
                    [c.model_dump() for c in validated.choices]
                )
            else:
                attr["choices"] = None
        except PydanticValidationError as e:
            # Convert Pydantic validation errors to DRF validation errors
            errors = []
            for error in e.errors():
                field = ".".join(str(loc) for loc in error["loc"])
                # Clean up Pydantic error message format (remove "Value error, " prefix)
                msg = error["msg"]
                if msg.startswith("Value error, "):
                    msg = msg.replace("Value error, ", "", 1)
                # Add field name only if it's not empty
                if field:
                    errors.append(f"{field}: {msg}")
                else:
                    errors.append(msg)
            raise ValidationError("; ".join(errors))

        # Additional validation for referral field (after Pydantic validation)
        if "type" in attr:
            referral = attr.get("referral", [])
            if attr["type"] & AttrType.OBJECT and not len(referral):
                raise RequiredParameterError(
                    "When specified object type, referral field is required"
                )
            if attr.get("default_value") is not None and attr["type"] in (
                AttrType.OBJECT,
                AttrType.ARRAY_OBJECT,
            ):
                referral_ids = [getattr(item, "id", item) for item in referral]
                try:
                    EntityAttr.validate_default_object_referrals(
                        attr["type"], attr["default_value"], referral_ids
                    )
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc

        name_order = attr.get("name_order", 0)
        if name_order > 0 and attr.get("type") not in Entity.ITEM_NAME_SELECTABLE_TYPES:
            raise ValidationError("This attribute type is not supported for autoname configuration")

        return attr


class EntityAttrUpdateSerializer(serializers.ModelSerializer[EntityAttr]):
    id = serializers.IntegerField(required=False)
    is_deleted = serializers.BooleanField(required=False, default=False)
    name_prefix = serializers.CharField(
        required=False, max_length=20, allow_blank=True, trim_whitespace=False
    )
    name_postfix = serializers.CharField(
        required=False, max_length=20, allow_blank=True, trim_whitespace=False
    )
    choices = serializers.JSONField(required=False, allow_null=True)

    class Meta:
        model = EntityAttr
        fields = [
            "id",
            "name",
            "type",
            "is_mandatory",
            "referral",
            "index",
            "is_summarized",
            "is_delete_in_chain",
            "is_deleted",
            "note",
            "default_value",
            "choices",
            "name_order",
            "name_prefix",
            "name_postfix",
            "display_attr",
        ]
        extra_kwargs = {
            "name": {"required": False},
            "type": {"required": False},
            # Pin int32 bounds explicitly; DB-derived bounds are absent on 64-bit SQLite
            "index": {"min_value": -(2**31), "max_value": 2**31 - 1},
        }

    def validate_id(self, id: int) -> int:
        # Handle case when serializer is used directly (e.g., in tests)
        parent = get_bound_parent(self)
        grandparent = get_bound_parent(parent) if parent is not None else None
        if grandparent is None or not hasattr(grandparent, "instance"):
            # When used directly, try to get the entity from the EntityAttr
            entity_attr: EntityAttr | None = EntityAttr.objects.filter(
                id=id, is_active=True
            ).first()
            if not entity_attr:
                raise ObjectNotExistsError("Invalid id(%s) object does not exist" % id)
            return id

        # Normal case when used as nested serializer
        entity = grandparent.instance
        assert isinstance(entity, Entity)
        nested_entity_attr: Optional[EntityAttr] = entity.attrs.filter(
            id=id, is_active=True
        ).first()
        if not nested_entity_attr:
            raise ObjectNotExistsError("Invalid id(%s) object does not exist" % id)

        return id

    def validate_type(self, type: int | None) -> int | None:
        # FIX ME:Handle special case for ARRAY_NAMED_OBJECT_BOOLEAN
        # type to maintain backward compatibility
        if type == AttrType.ARRAY_NAMED_OBJECT_BOOLEAN:
            type = AttrType.ARRAY_NAMED_OBJECT
        if type is not None and type not in AttrTypeValue.values():
            raise ObjectNotExistsError("attrs type(%s) does not exist" % type)

        return type

    def _validate_default_value_for_type(self, attr_type: int, default_value: Any) -> Any:
        """
        Validates that the default_value is appropriate for the given attribute type.
        Returns the validated (and potentially converted) default value.
        """
        if default_value is None:
            return None

        # String and Text types
        if attr_type in [AttrType.STRING, AttrType.TEXT]:
            if not isinstance(default_value, str):
                raise ValidationError(
                    f"Default value must be a string for this attribute type, "
                    f"got {type(default_value).__name__}"
                )
            return default_value

        # Boolean type
        elif attr_type == AttrType.BOOLEAN:
            if isinstance(default_value, bool):
                return default_value
            raise ValidationError(
                f"Default value must be a boolean for BOOLEAN type, "
                f"got {type(default_value).__name__}"
            )

        # Number type
        elif attr_type == AttrType.NUMBER:
            if isinstance(default_value, int | float) and not isinstance(default_value, bool):
                if math.isnan(default_value) or math.isinf(default_value):
                    raise ValidationError("Default value cannot be NaN or Infinity for NUMBER type")
                return default_value
            raise ValidationError(
                f"Default value must be a number for NUMBER type, "
                f"got {type(default_value).__name__}"
            )

        elif attr_type == AttrType.OBJECT:
            if isinstance(default_value, int) and not isinstance(default_value, bool):
                if default_value > 0:
                    return default_value
            raise ValidationError("Default value must be a positive entry ID for OBJECT type")

        elif attr_type == AttrType.ARRAY_OBJECT:
            if isinstance(default_value, list) and all(
                isinstance(item, int) and not isinstance(item, bool) and item > 0
                for item in default_value
            ):
                if len(default_value) != len(set(default_value)):
                    raise ValidationError(
                        "Default value entry IDs must be unique for ARRAY_OBJECT type"
                    )
                return default_value or None
            raise ValidationError(
                "Default value must be a list of positive entry IDs for ARRAY_OBJECT type"
            )

        return default_value

    def validate(self, attr: dict[str, Any]) -> dict[str, Any]:
        # case update EntityAttr
        if "id" in attr:
            entity_attr = EntityAttr.objects.get(id=attr["id"])
            if "type" in attr and attr["type"] != entity_attr.type:
                raise ValidationError("type cannot be changed")

            user: User = self.context.get("_user") or self.context["request"].user
            if attr["is_deleted"] and not user.has_permission(entity_attr, ACLType.Full):
                raise PermissionDenied("Does not have permission to delete")
            if not attr["is_deleted"] and not user.has_permission(entity_attr, ACLType.Writable):
                raise PermissionDenied("Does not have permission to update")

            name_order = attr.get("name_order")
            if name_order is not None and name_order > 0:
                if entity_attr.type not in Entity.ITEM_NAME_SELECTABLE_TYPES:
                    raise ValidationError(
                        "This attribute type is not supported for autoname configuration"
                    )

        # case create EntityAttr
        else:
            if "name" not in attr or "type" not in attr:
                raise RequiredParameterError("id or (name and type) field is required")

            referral = attr.get("referral", [])
            if attr["type"] & AttrType.OBJECT and not len(referral):
                raise RequiredParameterError(
                    "When specified object type, referral field is required"
                )

            name_order = attr.get("name_order", 0)
            if name_order > 0 and attr["type"] not in Entity.ITEM_NAME_SELECTABLE_TYPES:
                raise ValidationError(
                    "This attribute type is not supported for autoname configuration"
                )

        # Validate and preserve custom defaults supported by the attribute type.
        attr_type = attr.get("type")
        default_value = attr.get("default_value")

        # Fetch the existing EntityAttr once for updates so downstream branches reuse it.
        existing_attr: EntityAttr | None = None
        if "id" in attr:
            existing_attr = EntityAttr.objects.get(id=attr["id"])
            if attr_type is None:
                attr_type = existing_attr.type

        is_select = attr_type in (AttrType.SELECT, AttrType.MULTI_SELECT)
        new_choices = attr.get("choices")

        if is_select:
            # New SELECT attr created via update payload: no existing record to
            # diff, but choices must still satisfy the model invariant.
            if existing_attr is None:
                try:
                    EntityAttr.validate_choices(new_choices)
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc
                attr["choices"] = EntityAttr.normalize_choices(
                    cast(list[dict[str, Any]], new_choices)
                )
            elif "choices" in attr:
                try:
                    EntityAttr.validate_choices(new_choices)
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc

                # Auto-assign value for new entries while preserving existing ids.
                normalized = EntityAttr.normalize_choices(cast(list[dict[str, Any]], new_choices))

                # Reject removal of choice values still referenced by existing entries.
                old_values = {
                    c.get("value") for c in (existing_attr.choices or []) if isinstance(c, dict)
                }
                new_values = {c.get("value") for c in normalized}
                removed = old_values - new_values
                if removed:
                    in_use = existing_attr.get_choices_in_use() & removed
                    if in_use:
                        raise ValidationError(
                            "choices in use cannot be removed: %s" % ", ".join(sorted(in_use))
                        )
                attr["choices"] = normalized
        elif new_choices is not None:
            # Drop choices silently for non-SELECT attributes
            attr["choices"] = None

        if default_value is not None and attr_type is not None:
            if attr_type not in EntityAttr.CUSTOM_DEFAULT_VALUE_TYPES:
                # Clear default_value for unsupported types (incl. SELECT/MULTI_SELECT
                # whose choice ids are auto-assigned, making static default storage
                # ambiguous; deferred to a follow-up).
                attr["default_value"] = None
            else:
                attr["default_value"] = self._validate_default_value_for_type(
                    attr_type, default_value
                )

        effective_default_value = attr.get(
            "default_value",
            existing_attr.default_value if existing_attr is not None else None,
        )
        if effective_default_value is not None and attr_type in (
            AttrType.OBJECT,
            AttrType.ARRAY_OBJECT,
        ):
            referral = attr.get("referral")
            if referral is None and existing_attr is not None:
                referral_ids = list(existing_attr.referral.values_list("id", flat=True))
            else:
                referral_ids = [getattr(item, "id", item) for item in (referral or [])]
            try:
                EntityAttr.validate_default_object_referrals(
                    attr_type, effective_default_value, referral_ids
                )
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

        return attr


class EntityAttrSerializer(serializers.ModelSerializer[EntityAttr]):
    type = serializers.IntegerField(required=False, read_only=True)

    class Meta:
        model = EntityAttr
        fields = ("id", "name", "type")


class IsolationConditionSerializer(serializers.ModelSerializer[_IsolationCondition]):
    attr = EntityAttrSerializer(read_only=True)
    ref_cond = serializers.SerializerMethodField()

    class Meta:
        model = _IsolationCondition
        fields = ["id", "attr", "str_cond", "ref_cond", "bool_cond", "is_unmatch"]

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_ref_cond(self, obj: IsolationCondition) -> dict[str, Any] | None:
        if obj.ref_cond:
            return {
                "id": obj.ref_cond.id,
                "name": obj.ref_cond.name,
                "schema": {
                    "id": obj.ref_cond.schema.id,
                    "name": obj.ref_cond.schema.name,
                },
            }
        return None


class IsolationActionModelSerializer(serializers.ModelSerializer[Entity]):
    class Meta:
        model = Entity
        fields = ["id", "name"]


class IsolationActionSerializer(serializers.ModelSerializer[_IsolationAction]):
    prevent_from = IsolationActionModelSerializer(read_only=True)

    class Meta:
        model = _IsolationAction
        fields = ["id", "prevent_from", "is_prevent_all"]


class IsolationParentSerializer(serializers.ModelSerializer[_IsolationParent]):
    conditions = IsolationConditionSerializer(many=True, read_only=True)
    action = IsolationActionSerializer(read_only=True)

    class Meta:
        model = _IsolationParent
        fields = ["id", "conditions", "action"]


class IsolationConditionCreateUpdateSerializer(serializers.Serializer[dict[str, Any]]):
    attr_id = serializers.IntegerField()
    str_cond = serializers.CharField(required=False, allow_blank=True, default="")
    ref_cond_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    bool_cond = serializers.BooleanField(required=False, default=False)
    is_unmatch = serializers.BooleanField(required=False, default=False)


class IsolationActionCreateUpdateSerializer(serializers.Serializer[dict[str, Any]]):
    is_prevent_all = serializers.BooleanField(required=False, default=False)
    prevent_from_id = serializers.IntegerField(required=False, allow_null=True, default=None)


class IsolationParentCreateUpdateSerializer(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField(required=False)
    is_deleted = serializers.BooleanField(required=False, default=False)
    conditions = IsolationConditionCreateUpdateSerializer(many=True, default=[])
    action = IsolationActionCreateUpdateSerializer(default={})

    def validate_id(self, id: int | None) -> int | None:
        if id is None:
            return id

        # Isolation rule ids have to belong to the entity that is being edited.
        # Resolving them globally let a user rewrite another entity's isolation
        # policy by supplying its rule id (IDOR). This mirrors the rule that
        # WebhookCreateUpdateSerializer.validate_id already applies. `instance`
        # is None when this serializer is used to create a new entity, where an
        # explicit rule id makes no sense and is therefore rejected.
        parent = get_bound_parent(self)
        grandparent = get_bound_parent(parent) if parent is not None else None
        entity = grandparent.instance if grandparent is not None else None
        if not isinstance(entity, Entity) or not entity.isolation_rules.filter(id=id).exists():
            raise ObjectNotExistsError("Invalid id(%s) object does not exist" % id)

        return id


class EntityCreateData(TypedDict, total=False):
    name: str
    note: str
    item_name_pattern: str
    item_name_type: str
    is_toplevel: bool
    # nested lists carry deserialized dicts, not Serializer instances
    attrs: list[dict[str, Any]]
    webhooks: list[dict[str, Any]]
    isolation_rules: list[dict[str, Any]]
    delete_chain_exclude_entities: list[int]
    rules: list[int]
    created_user: User


class EntityUpdateData(TypedDict, total=False):
    id: int
    name: str
    note: str
    item_name_pattern: str
    item_name_type: str
    is_toplevel: bool
    bulk_operations_readonly: bool
    # nested lists carry deserialized dicts, not Serializer instances
    attrs: list[dict[str, Any]]
    webhooks: list[dict[str, Any]]
    isolation_rules: list[dict[str, Any]]
    delete_chain_exclude_entities: list[int]
    rules: list[int]


class EntitySerializer(serializers.ModelSerializer[Entity]):
    permission = serializers.SerializerMethodField()

    class Meta:
        model = Entity
        fields = ["id", "name", "is_public", "permission"]

    @extend_schema_field(serializers.IntegerField(read_only=True))
    def get_permission(self, obj: Entity) -> int:
        # Handle case when obj is a dict (already serialized or nested data)
        if isinstance(obj, dict):
            return ACLType.Nothing.value

        request = self.context.get("request")
        if request:
            return get_permission_level(request.user, obj)
        return ACLType.Nothing.value

    def validate_item_name_pattern(self, item_name_pattern: str) -> str:
        try:
            re.compile(item_name_pattern)
        except Exception:
            raise ValidationError("Invalid regex pattern")

        return item_name_pattern

    def validate_item_name_type(self, item_name_type: str) -> str:
        if item_name_type not in ItemNameType.values:
            raise ValidationError("Invalid item_name_type was specified")

        return item_name_type

    def _validate_and_convert_default_value(self, attr_type: int, default_value: Any) -> Any:
        """
        Helper method to validate and convert default_value based on attribute type.
        This implements the same logic as EntityAttrCreateSerializer.
        """
        if default_value is None:
            return None

        if attr_type not in EntityAttr.CUSTOM_DEFAULT_VALUE_TYPES:
            return None

        # String and Text types
        if attr_type in [AttrType.STRING, AttrType.TEXT]:
            if not isinstance(default_value, str):
                raise ValidationError(
                    f"Default value must be a string for this attribute type, "
                    f"got {type(default_value).__name__}"
                )
            return default_value

        # Boolean type
        elif attr_type == AttrType.BOOLEAN:
            if isinstance(default_value, bool):
                return default_value
            raise ValidationError(
                f"Default value must be a boolean for BOOLEAN type, "
                f"got {type(default_value).__name__}"
            )

        # Number type
        elif attr_type == AttrType.NUMBER:
            if isinstance(default_value, int | float) and not isinstance(default_value, bool):
                if math.isnan(default_value) or math.isinf(default_value):
                    raise ValidationError("Default value cannot be NaN or Infinity for NUMBER type")
                return default_value
            raise ValidationError(
                f"Default value must be a number for NUMBER type, "
                f"got {type(default_value).__name__}"
            )

        elif attr_type == AttrType.OBJECT:
            if isinstance(default_value, int) and not isinstance(default_value, bool):
                if default_value > 0:
                    return default_value
            raise ValidationError("Default value must be a positive entry ID for OBJECT type")

        elif attr_type == AttrType.ARRAY_OBJECT:
            if isinstance(default_value, list) and all(
                isinstance(item, int) and not isinstance(item, bool) and item > 0
                for item in default_value
            ):
                if len(default_value) != len(set(default_value)):
                    raise ValidationError(
                        "Default value entry IDs must be unique for ARRAY_OBJECT type"
                    )
                return default_value or None
            raise ValidationError(
                "Default value must be a list of positive entry IDs for ARRAY_OBJECT type"
            )

        return default_value

    @transaction.atomic
    def _save_attribute(
        self,
        user: User,
        entity: Entity,
        attr_data: dict[str, Any],
        referrals: list[Any] | None,
    ) -> tuple[EntityAttr, bool, bool]:
        """Save only real changes and record the complete attribute state once."""
        attr_id = attr_data.get("id")
        values = {key: value for key, value in attr_data.items() if key != "id"}
        is_created = attr_id is None
        if attr_id is None:
            attr = EntityAttr.objects.create(parent_entity=entity, created_user=user, **values)
            fields_changed = False
        else:
            attr = EntityAttr.objects.select_for_update().get(id=attr_id, parent_entity=entity)
            fields_changed = any(getattr(attr, key) != value for key, value in values.items())
            for key, value in values.items():
                setattr(attr, key, value)

        referrals_changed = False
        if attr.type & AttrType.OBJECT and referrals is not None:
            referral_ids = {getattr(ref, "pk", ref) for ref in referrals}
            referrals_changed = set(attr.referral.values_list("id", flat=True)) != referral_ids
            if referrals_changed:
                # M2M remove/add signals would otherwise record intermediate states.
                attr.skip_history_when_saving = True
                try:
                    attr.referral.set(referral_ids)
                finally:
                    del attr.skip_history_when_saving

        changed = fields_changed or referrals_changed
        if changed:
            attr.save()
        return attr, is_created, changed

    def _update_or_create(
        self,
        user: User,
        entity: Entity,
        is_create_mode: bool,
        validated_data: EntityCreateData | EntityUpdateData,
    ) -> Entity:
        attrs_data: list[Any] = validated_data.get("attrs", [])
        webhooks_data: list[Any] = validated_data.get("webhooks", [])
        isolation_rules_data: list[Any] = validated_data.get("isolation_rules", [])
        exclude_entity_ids: list[int] | None = validated_data.get(
            "delete_chain_exclude_entities", None
        )
        if exclude_entity_ids is not None:
            entity.delete_chain_exclude_entities.set(
                Entity.objects.filter(id__in=exclude_entity_ids)
            )

        # register history to create, update Entity
        history: History
        if is_create_mode:
            history = user.seth_entity_add(entity)
        else:
            history = user.seth_entity_mod(entity)

        # SELECT label changes require ES reindex; collect across the loop and
        # fire a single job per Entity at the end (labels are physically
        # materialised in ES, so the whole entity's entries must be refreshed).
        needs_reindex_for_label = False

        # create EntityAttr instances in associated with specifying data
        for attr_data in attrs_data:
            # Apply type-specific validation and conversion for default_value
            attr_type = attr_data.get("type")
            default_value = attr_data.get("default_value")

            if default_value is not None and attr_type is not None:
                # Apply the same validation logic as in the serializer
                try:
                    converted_value = self._validate_and_convert_default_value(
                        attr_type, default_value
                    )
                    attr_data["default_value"] = converted_value
                except Exception:
                    # If conversion fails, keep the original value
                    pass

            # This is necessary not to pass invalid parameter to DRF DB-register
            attr_referrals = attr_data.pop("referral", None)

            # delete EntityAttr if necessary
            attr_id = attr_data.get("id", None)
            is_deleted = attr_data.pop("is_deleted", False)
            if is_deleted:
                if attr_id:
                    entity_attr: EntityAttr = EntityAttr.objects.get(id=attr_data["id"])
                    entity_attr.delete()
                    # register history data to delete EntityAttr
                    history.del_attr(entity_attr)
                continue

            # Capture previous choices to detect SELECT label changes that require
            # ES reindex of existing entries (labels are physically materialised in ES).
            # `choices` is a JSONField; its stored shape isn't statically
            # guaranteed to be list[dict], hence the isinstance filter below.
            prev_choices: list[Any] | None = None
            if attr_id and "choices" in attr_data:
                prev_choices = EntityAttr.objects.get(id=attr_id).choices

            # Guarantee choices carry a backend-assigned `value`. The async
            # create job bypasses serializer.validate, so the same normalization
            # we apply on the synchronous path must run here as well.
            attr_type_now = attr_data.get("type")
            if attr_type_now is None and attr_id:
                attr_type_now = EntityAttr.objects.get(id=attr_id).type
            if attr_type_now in (AttrType.SELECT, AttrType.MULTI_SELECT) and isinstance(
                attr_data.get("choices"), list
            ):
                attr_data["choices"] = EntityAttr.normalize_choices(attr_data["choices"])

            # create, update EntityAttr instance with user specified params
            entity_attr, is_created_attr, is_changed_attr = self._save_attribute(
                user, entity, attr_data, attr_referrals
            )

            # If SELECT label(s) changed for the same value(s), mark for batched reindex.
            if (
                not is_created_attr
                and entity_attr.type in (AttrType.SELECT, AttrType.MULTI_SELECT)
                and prev_choices is not None
            ):
                old_map = {
                    c.get("value"): c.get("label")
                    for c in (prev_choices or [])
                    if isinstance(c, dict)
                }
                new_map = {
                    c.get("value"): c.get("label")
                    for c in (entity_attr.choices or [])
                    if isinstance(c, dict)
                }
                if any(v in old_map and new_map.get(v) != old_map.get(v) for v in new_map):
                    needs_reindex_for_label = True

            # Register a detail only when this attribute was created or changed.
            if is_created_attr:
                history.add_attr(entity_attr)
            elif is_changed_attr:
                history.mod_attr(entity_attr)

        # Fire a single reindex job per entity if any SELECT label changed.
        # Wrap in on_commit so the worker reads the freshly-committed
        # EntityAttr.choices instead of racing the pending transaction.
        if needs_reindex_for_label:
            transaction.on_commit(
                lambda: Job.new_update_documents(
                    target=entity,
                    params={"is_update": True},
                ).run()
            )

        # register webhook
        for webhook_data in webhooks_data:
            # delete Webhook if necessary
            webhook_id = webhook_data.get("id")
            is_deleted = webhook_data.pop("is_deleted", False)

            webhook: Webhook
            if is_deleted:
                if webhook_id:
                    webhook = Webhook.objects.get(id=webhook_id)
                    webhook.delete()
                continue

            webhook, is_created_webhook = Webhook.objects.update_or_create(
                id=webhook_data.get("id", None), defaults={**webhook_data}
            )
            entity.webhooks.add(webhook)

            try:
                resp = requests.post(
                    webhook.url,
                    json.dumps({}),
                    headers={x["header_key"]: x["header_value"] for x in webhook.headers},
                    verify=False,
                )
                # The is_verified parameter will be set True,
                # when requests received HTTP 200 from specifying endpoint.
                if resp.ok:
                    webhook.is_verified = True
                    webhook.verification_error_details = None
                else:
                    webhook.is_verified = False
                    webhook.verification_error_details = resp.reason
            except ConnectionError as e:
                webhook.is_verified = False
                webhook.verification_error_details = str(e)

            webhook.save(update_fields=["is_verified", "verification_error_details"])

        # register isolation rules
        from isolation.models import IsolationAction, IsolationParent

        for rule_data in isolation_rules_data:
            rule_id = rule_data.get("id")
            is_deleted = rule_data.get("is_deleted", False)

            if is_deleted:
                if rule_id:
                    IsolationParent.objects.filter(id=rule_id, entity=entity).delete()
                continue

            if rule_id:
                # validate_id() already rejected ids of other entities. Resolve
                # through the entity as well so that a race cannot attach a
                # foreign rule, and so that a missing rule is a 400 rather than
                # the IntegrityError a bare get_or_create(id=..., entity=...)
                # would raise.
                parent = IsolationParent.objects.filter(id=rule_id, entity=entity).first()
                if parent is None:
                    raise ObjectNotExistsError("Invalid id(%s) object does not exist" % rule_id)
            else:
                parent = IsolationParent.objects.create(entity=entity)
            parent.clear()
            parent.save_conditions(rule_data.get("conditions", []))

            action_data = rule_data.get("action", {})
            IsolationAction.objects.create(
                parent=parent,
                is_prevent_all=action_data.get("is_prevent_all", False),
                prevent_from_id=action_data.get("prevent_from_id"),
            )

        # unset Editing MODE
        if is_create_mode:
            entity.del_status(Entity.STATUS_CREATING)
            if custom_view.is_custom("after_create_entity_v2"):
                custom_view.call_custom("after_create_entity_v2", None, user, entity)
        else:
            entity.del_status(Entity.STATUS_EDITING)
            if custom_view.is_custom("after_update_entity_v2"):
                custom_view.call_custom("after_update_entity_v2", None, user, entity)

        return entity


class ModelRuleAttributeSerializer(serializers.ModelSerializer[ModelRuleAttribute]):
    referral = serializers.PrimaryKeyRelatedField(
        queryset=Entity.objects.filter(is_active=True),
        many=True,
        required=False,
        default=[],
    )

    class Meta:
        model = ModelRuleAttribute
        fields = ["id", "name", "type", "referral", "default_value"]

    def validate_type(self, type: int) -> int:
        if type not in AttrTypeValue.values():
            raise ObjectNotExistsError("attrs type(%s) does not exist" % type)

        return type

    def validate(self, attr: dict[str, Any]) -> dict[str, Any]:
        attr_type: int = attr["type"]
        referral_ids = [ref.id for ref in attr.get("referral", [])]

        if attr_type & AttrType.OBJECT and not referral_ids:
            raise RequiredParameterError("When specified object type, referral field is required")

        default_value = attr.get("default_value")
        if default_value is not None:
            if not EntityAttr(type=attr_type).validate_default_value(default_value):
                raise ValidationError("default_value is invalid for the attribute type")
            try:
                EntityAttr.validate_default_object_referrals(attr_type, default_value, referral_ids)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

        return attr


class ModelRuleSerializer(serializers.ModelSerializer[ModelRule]):
    attributes = ModelRuleAttributeSerializer(many=True, required=False, default=[])

    class Meta:
        model = ModelRule
        fields = ["id", "name", "note", "is_active", "attributes"]
        extra_kwargs = {"is_active": {"read_only": True}}

    def validate_name(self, name: str) -> str:
        duplicated = ModelRule.objects.filter(name=name)
        if self.instance is not None:
            duplicated = duplicated.exclude(pk=self.instance.pk)
        if duplicated.exists():
            raise DuplicatedObjectExistsError("Duplication error. There is same named model rule")

        return name

    def validate_attributes(self, attributes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        counter = collections.Counter([attr["name"] for attr in attributes])
        if len([v for v, count in counter.items() if count > 1]):
            raise DuplicatedObjectExistsError("Duplicated attribute names are not allowed")

        return attributes

    def _current_user(self) -> User:
        request = self.context.get("request")
        if request is None:
            raise RequiredParameterError("user is required")
        return cast(User, request.user)

    def _sync_attributes(
        self, rule: ModelRule, attributes_data: list[dict[str, Any]], user: User
    ) -> None:
        existing = {attr.name: attr for attr in rule.attributes.all()}
        incoming_names = {attr_data["name"] for attr_data in attributes_data}

        for name, rule_attr in existing.items():
            if name not in incoming_names:
                rule_attr._history_user = user
                rule_attr.delete()

        # The submitted order is the order of the attributes in the rule
        for position, attr_data in enumerate(attributes_data):
            referral = attr_data.pop("referral", [])
            found = existing.get(attr_data["name"])
            rule_attr = found if found is not None else ModelRuleAttribute(rule=rule)
            for key, value in attr_data.items():
                setattr(rule_attr, key, value)
            rule_attr.index = position
            rule_attr._history_user = user
            rule_attr.save()
            rule_attr.referral.set(referral)

    def create(self, validated_data: dict[str, Any]) -> ModelRule:
        user = self._current_user()
        attributes_data: list[dict[str, Any]] = validated_data.pop("attributes", [])

        with transaction.atomic():
            rule = ModelRule(created_user=user, **validated_data)
            rule._history_user = user
            rule.save()
            self._sync_attributes(rule, attributes_data, user)

        return rule

    def update(self, instance: ModelRule, validated_data: dict[str, Any]) -> ModelRule:
        user = self._current_user()
        attributes_data: list[dict[str, Any]] | None = validated_data.pop("attributes", None)

        with transaction.atomic():
            for key, value in validated_data.items():
                setattr(instance, key, value)
            instance._history_user = user
            instance.save()
            if attributes_data is not None:
                self._sync_attributes(instance, attributes_data, user)

        return instance


class ModelRuleAttributeTemplate(TypedDict):
    """Attribute definition taken from a ModelRule, applied to an Entity"""

    name: str
    type: int
    referral: list[int]
    default_value: Any


def resolve_model_rules(rule_ids: list[int]) -> list[ModelRule]:
    """Fetches the active ModelRules; raises 400 when any of the IDs is unknown or inactive"""
    unique_ids = sorted(set(rule_ids))
    rules = list(
        ModelRule.objects.filter(id__in=unique_ids, is_active=True).prefetch_related(
            "attributes__referral"
        )
    )
    found = {rule.id for rule in rules}
    missing = [str(rule_id) for rule_id in unique_ids if rule_id not in found]
    if missing:
        raise ValidationError({"rules": ["Model rule(s) not found: " + ", ".join(missing)]})

    return rules


def build_rule_templates(rules: list[ModelRule]) -> dict[str, ModelRuleAttributeTemplate]:
    """Merges the attribute definitions of the rules by name.

    Only name, type and referral are compared across rules; default_value is not.
    """
    templates: dict[str, ModelRuleAttributeTemplate] = {}
    for rule in rules:
        for rule_attr in rule.attributes.all():
            referral_ids = sorted(ref.id for ref in rule_attr.referral.all())
            template = templates.get(rule_attr.name)
            if template is None:
                templates[rule_attr.name] = ModelRuleAttributeTemplate(
                    name=rule_attr.name,
                    type=rule_attr.type,
                    referral=referral_ids,
                    default_value=rule_attr.default_value,
                )
            elif template["type"] != rule_attr.type or template["referral"] != referral_ids:
                raise ValidationError(
                    "Model rules conflict on attribute '%s' (type or referral differs)"
                    % rule_attr.name
                )

    return templates


def check_attr_against_templates(
    templates: dict[str, ModelRuleAttributeTemplate],
    name: str,
    attr_type: int | None,
    referral_ids: list[int] | None,
) -> None:
    """Raises 400 when an attribute with a rule-defined name differs in type or referral.

    A None value means the caller did not send that field, so it is not compared.
    """
    template = templates.get(name)
    if template is None:
        return

    if attr_type is not None and attr_type != template["type"]:
        raise ValidationError(
            "Attribute '%s' is defined by a model rule with a different type" % name
        )
    if referral_ids is not None and sorted(referral_ids) != template["referral"]:
        raise ValidationError(
            "Attribute '%s' is defined by a model rule with a different referral" % name
        )


def template_to_attr_data(template: ModelRuleAttributeTemplate) -> dict[str, Any]:
    return {
        "name": template["name"],
        "type": template["type"],
        "referral": list(template["referral"]),
        "default_value": template["default_value"],
    }


class EntityCreateSerializer(EntitySerializer):
    is_toplevel = serializers.BooleanField(write_only=True, required=False, default=False)
    attrs = serializers.ListField(
        child=EntityAttrCreateSerializer(), write_only=True, required=False, default=[]
    )
    webhooks = WebhookCreateUpdateSerializer(many=True, write_only=True, required=False, default=[])
    isolation_rules = IsolationParentCreateUpdateSerializer(
        many=True, write_only=True, required=False, default=[]
    )
    delete_chain_exclude_entities = serializers.ListField(
        child=serializers.IntegerField(), write_only=True, required=False, default=[]
    )
    # No default: the key is absent from validated_data when not sent, so the payload
    # seen by custom-view hooks stays unchanged for requests without rules
    rules = serializers.ListField(child=serializers.IntegerField(), write_only=True, required=False)

    class Meta:
        model = Entity
        fields = [
            "id",
            "name",
            "note",
            "item_name_pattern",
            "item_name_type",
            "is_toplevel",
            "attrs",
            "webhooks",
            "isolation_rules",
            "delete_chain_exclude_entities",
            "rules",
        ]
        extra_kwargs = {"note": {"write_only": True}}

    def validate_name(self, name: str) -> str:
        if Entity.objects.filter(name=name, is_active=True).exists():
            raise DuplicatedObjectExistsError("Duplication error. There is same named Entity")

        return name

    def validate_attrs(self, attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # duplication checks
        counter = collections.Counter([attr["name"] for attr in attrs])
        if len([v for v, count in counter.items() if count > 1]):
            raise DuplicatedObjectExistsError("Duplicated attribute names are not allowed")

        return attrs

    def validate_webhooks(self, webhooks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # deny webhooks if its disabled
        if not settings.AIRONE_FLAGS["WEBHOOK"] and len(webhooks) > 0:
            raise ValidationError("webhook is disabled")

        return webhooks

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        rule_ids: list[int] = data.get("rules", [])
        if not rule_ids:
            return data

        # Attributes from the rules are merged into "attrs" here, so the asynchronous
        # job (which receives these validated params) creates them as well.
        # Merging is name-based, so re-validation by the job does not duplicate them.
        templates = build_rule_templates(resolve_model_rules(rule_ids))
        attrs: list[dict[str, Any]] = data.get("attrs", [])
        for attr in attrs:
            referral_ids = [getattr(ref, "pk", ref) for ref in attr.get("referral", [])]
            check_attr_against_templates(templates, attr["name"], attr["type"], referral_ids)

        given_names = {attr["name"] for attr in attrs}
        data["attrs"] = attrs + [
            template_to_attr_data(template)
            for template in templates.values()
            if template["name"] not in given_names
        ]
        return data

    def create(self, validated_data: EntityCreateData) -> Entity:
        user: User | None = None
        if "request" in self.context:
            user = self.context["request"].user
        if "_user" in self.context:
            user = self.context["_user"]
        if user is None:
            raise RequiredParameterError("user is required")

        validated_data["created_user"] = user
        if custom_view.is_custom("before_create_entity_V2"):
            validated_data = custom_view.call_custom(
                "before_create_entity_v2", None, user, validated_data
            )

        # `name` and `created_user` are required by the DRF field definitions, so DRF
        # rejects requests missing them before we get here. TypedDict is total=False,
        # so index into it directly (rather than .get()) to preserve the non-None type.
        entity = Entity.objects.create(
            name=validated_data["name"],
            note=validated_data.get("note", ""),
            item_name_pattern=validated_data.get("item_name_pattern", ""),
            item_name_type=validated_data.get("item_name_type", ""),
            created_user=validated_data["created_user"],
        )

        # set status parameters
        if validated_data.get("is_toplevel", False):
            entity.set_status(Entity.STATUS_TOP_LEVEL)
        entity.set_status(Entity.STATUS_CREATING)

        rule_ids = validated_data.get("rules", [])
        if rule_ids:
            entity.rules.set(ModelRule.objects.filter(id__in=rule_ids, is_active=True))

        return entity

    def create_remaining(self, entity: Entity, validated_data: EntityCreateData) -> Entity:
        user: User | None = None
        if "request" in self.context:
            user = self.context["request"].user
        if "_user" in self.context:
            user = self.context["_user"]
        if user is None:
            raise RequiredParameterError("user is required")

        return self._update_or_create(user, entity, True, validated_data)


class EntityUpdateSerializer(EntitySerializer):
    is_toplevel = serializers.BooleanField(write_only=True, required=False)
    bulk_operations_readonly = serializers.BooleanField(write_only=True, required=False)
    attrs = serializers.ListField(
        child=EntityAttrUpdateSerializer(), write_only=True, required=False, default=[]
    )
    webhooks = WebhookCreateUpdateSerializer(many=True, write_only=True, required=False, default=[])
    isolation_rules = IsolationParentCreateUpdateSerializer(
        many=True, write_only=True, required=False, default=[]
    )
    delete_chain_exclude_entities = serializers.ListField(
        child=serializers.IntegerField(), write_only=True, required=False, default=[]
    )
    # No default: when omitted, the rules already applied to the Entity are kept
    rules = serializers.ListField(child=serializers.IntegerField(), write_only=True, required=False)

    class Meta:
        model = Entity
        fields = [
            "id",
            "name",
            "note",
            "item_name_pattern",
            "item_name_type",
            "is_toplevel",
            "bulk_operations_readonly",
            "attrs",
            "webhooks",
            "isolation_rules",
            "delete_chain_exclude_entities",
            "rules",
        ]
        extra_kwargs = {"name": {"required": False}, "note": {"write_only": True}}

    def validate_name(self, name: str) -> str:
        # EntityUpdateSerializer is always constructed with an existing Entity instance.
        assert isinstance(self.instance, Entity)
        if self.instance.name != name and Entity.objects.filter(name=name, is_active=True).exists():
            raise DuplicatedObjectExistsError("Duplication error. There is same named Entity")

        return name

    def validate_attrs(self, attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entity = self.instance
        assert isinstance(entity, Entity)

        # duplication checks
        attr_names = {}
        for current_attr in entity.attrs.filter(is_active=True):
            attr_names[current_attr.id] = current_attr.name

        for update_attr in attrs:
            if "id" in update_attr:
                if "name" in update_attr:
                    attr_names[update_attr["id"]] = update_attr["name"]
                if update_attr["is_deleted"]:
                    attr_names.pop(int(update_attr["id"]))

        counter = collections.Counter(
            [x for x in attr_names.values()] + [attr["name"] for attr in attrs if "id" not in attr]
        )
        if len([v for v, count in counter.items() if count > 1]):
            raise DuplicatedObjectExistsError("Duplicated attribute names are not allowed")

        return attrs

    def validate_webhooks(self, webhooks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entity = self.instance
        assert isinstance(entity, Entity)

        # deny changing webhooks if its disabled
        if not settings.AIRONE_FLAGS["WEBHOOK"]:
            if len(webhooks) != entity.webhooks.count():
                raise ValidationError("webhook is disabled")

        return webhooks

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        entity = self.instance
        assert isinstance(entity, Entity)

        if "rules" in data:
            rules = resolve_model_rules(data["rules"])
        else:
            rules = list(entity.get_active_rules().prefetch_related("attributes__referral"))

        templates = build_rule_templates(rules)
        if not templates:
            return data

        attrs: list[dict[str, Any]] = data.get("attrs", [])
        payload_ids = {int(attr["id"]) for attr in attrs if "id" in attr}

        for attr in attrs:
            if attr.get("is_deleted"):
                attr_name = (
                    entity.attrs.filter(id=attr["id"]).values_list("name", flat=True).first()
                )
                if attr_name in templates:
                    raise ValidationError(
                        "Attribute '%s' is defined by a model rule and cannot be deleted"
                        % attr_name
                    )
                continue

            attr_name = attr.get("name")
            if attr_name is None and "id" in attr:
                attr_name = (
                    entity.attrs.filter(id=attr["id"]).values_list("name", flat=True).first()
                )
            if attr_name is None:
                continue
            referral_ids = (
                [getattr(ref, "pk", ref) for ref in attr["referral"]]
                if "referral" in attr
                else None
            )
            check_attr_against_templates(templates, attr_name, attr.get("type"), referral_ids)

        # Attributes that are not part of this request are checked against the stored state
        existing_names: set[str] = set()
        unchanged_attrs = entity.attrs.filter(is_active=True).exclude(id__in=payload_ids)
        for existing in unchanged_attrs.prefetch_related("referral"):
            existing_names.add(existing.name)
            check_attr_against_templates(
                templates,
                existing.name,
                existing.type,
                [ref.id for ref in existing.referral.all()],
            )

        given_names = {
            attr["name"] for attr in attrs if "name" in attr and not attr.get("is_deleted")
        }
        names = existing_names | given_names
        data["attrs"] = attrs + [
            template_to_attr_data(template)
            for template in templates.values()
            if template["name"] not in names
        ]
        return data

    def update(self, entity: Entity, validated_data: EntityUpdateData) -> Entity:
        user: User | None = None
        if "request" in self.context:
            user = self.context["request"].user
        if "_user" in self.context:
            user = self.context["_user"]

        if user is None:
            raise RequiredParameterError("user is required")

        if custom_view.is_custom("before_update_entity_v2"):
            validated_data = custom_view.call_custom(
                "before_update_entity_v2", None, user, validated_data, entity
            )

        # record history for specific fields on update
        # TypedDict is total=False, but the "in" check guarantees the key is present,
        # so index into the dict directly to keep the concrete non-None value type.
        updated_fields: list[str] = []
        if "name" in validated_data and entity.name != validated_data["name"]:
            entity.name = validated_data["name"]
            updated_fields.append("name")
        if "note" in validated_data and entity.note != validated_data["note"]:
            entity.note = validated_data["note"]
            updated_fields.append("note")
        if (
            "item_name_pattern" in validated_data
            and entity.item_name_pattern != validated_data["item_name_pattern"]
        ):
            entity.item_name_pattern = validated_data["item_name_pattern"]
            updated_fields.append("item_name_pattern")

        if (
            "item_name_type" in validated_data
            and entity.item_name_type != validated_data["item_name_type"]
        ):
            entity.item_name_type = validated_data["item_name_type"]
            updated_fields.append("item_name_type")
        if (
            "bulk_operations_readonly" in validated_data
            and entity.bulk_operations_readonly != validated_data["bulk_operations_readonly"]
        ):
            entity.bulk_operations_readonly = validated_data["bulk_operations_readonly"]
            updated_fields.append("bulk_operations_readonly")
        if len(updated_fields) > 0:
            entity._history_user = user
            entity.save(update_fields=updated_fields)
        else:
            entity.save_without_historical_record()

        # set status parameters
        if validated_data.pop("is_toplevel", (entity.status & Entity.STATUS_TOP_LEVEL) != 0):
            entity.set_status(Entity.STATUS_TOP_LEVEL)
        else:
            entity.del_status(Entity.STATUS_TOP_LEVEL)
        entity.set_status(Entity.STATUS_EDITING)

        if "rules" in validated_data:
            entity.rules.set(
                ModelRule.objects.filter(id__in=validated_data["rules"], is_active=True)
            )

        return entity

    def update_remaining(self, entity: Entity, validated_data: EntityUpdateData) -> Entity:
        user: User | None = None
        if "request" in self.context:
            user = self.context["request"].user
        if "_user" in self.context:
            user = self.context["_user"]
        if user is None:
            raise RequiredParameterError("user is required")

        return self._update_or_create(user, entity, False, validated_data)


class EntityListSerializer(EntitySerializer):
    is_toplevel = serializers.SerializerMethodField(method_name="get_is_toplevel")
    permission = serializers.SerializerMethodField()

    class Meta:
        model = Entity
        fields = [
            "id",
            "name",
            "note",
            "item_name_pattern",
            "item_name_type",
            "status",
            "is_toplevel",
            "permission",
        ]

    def get_is_toplevel(self, obj: Entity) -> bool:
        return (obj.status & Entity.STATUS_TOP_LEVEL) != 0

    def get_permission(self, obj: Entity) -> int:
        user = self.context["request"].user
        return get_permission_level(user, obj)


class EntityDetailAttributeSerializer(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField()
    index = serializers.IntegerField()
    name = serializers.CharField()
    type = serializers.IntegerField()
    is_mandatory = serializers.BooleanField()
    is_delete_in_chain = serializers.BooleanField()
    is_summarized = serializers.BooleanField()
    is_writable = serializers.BooleanField()
    referral = serializers.ListField(child=serializers.DictField())
    note = serializers.CharField()
    default_value = serializers.JSONField(required=False, allow_null=True)
    choices = serializers.JSONField(required=False, allow_null=True)
    choices_in_use = serializers.ListField(child=serializers.CharField(), required=False)
    name_order = serializers.IntegerField(default=0)
    name_prefix = serializers.CharField(default="")
    name_postfix = serializers.CharField(default="")
    display_attr = serializers.CharField(default="")


class EntityDetailSerializer(EntityListSerializer):
    bulk_operations_readonly = serializers.BooleanField(read_only=True)
    attrs = serializers.SerializerMethodField(method_name="get_attrs")
    webhooks = WebhookSerializer(many=True)
    isolation_rules = IsolationParentSerializer(many=True, read_only=True)
    has_ongoing_changes = serializers.SerializerMethodField()
    delete_chain_exclude_entities = serializers.SerializerMethodField()
    rules = serializers.SerializerMethodField()

    class Meta:
        model = Entity
        fields = [
            "id",
            "name",
            "note",
            "item_name_pattern",
            "item_name_type",
            "status",
            "is_toplevel",
            "bulk_operations_readonly",
            "attrs",
            "webhooks",
            "isolation_rules",
            "is_public",
            "has_ongoing_changes",
            "permission",
            "delete_chain_exclude_entities",
            "rules",
        ]

    @extend_schema_field(serializers.ListField(child=EntityDetailAttributeSerializer()))
    def get_attrs(self, obj: Entity) -> list[EntityDetailAttribute]:
        user = User.objects.get(id=self.context["request"].user.id)

        attrinfo: list[EntityDetailAttribute] = [
            {
                "id": x.id,
                "index": x.index,
                "name": x.name,
                "type": x.type,
                "is_mandatory": x.is_mandatory,
                "is_delete_in_chain": x.is_delete_in_chain,
                "is_summarized": x.is_summarized,
                "is_writable": user.has_permission(x, ACLType.Writable),
                "referral": [
                    EntityAttrReferralData(
                        {
                            "id": r.id,
                            "name": r.name,
                        }
                    )
                    for r in x.referral.all()
                ],
                "note": x.note,
                "default_value": x.default_value,
                "choices": x.choices,
                "choices_in_use": sorted(x.get_choices_in_use())
                if x.type in (AttrType.SELECT, AttrType.MULTI_SELECT)
                else [],
                "name_order": x.name_order,
                "name_prefix": x.name_prefix,
                "name_postfix": x.name_postfix,
                "display_attr": x.display_attr,
            }
            for x in obj.attrs.filter(is_active=True).prefetch_related("referral").order_by("index")
        ]

        # add and remove attributes depending on entity
        if custom_view.is_custom("get_entity_attr", obj.name):
            attrinfo = custom_view.call_custom("get_entity_attr", obj.name, obj, attrinfo)

        return attrinfo

    def get_has_ongoing_changes(self, obj: Entity) -> bool:
        return (obj.status & Entity.STATUS_CREATING) > 0 or (obj.status & Entity.STATUS_EDITING) > 0

    def get_delete_chain_exclude_entities(self, obj: Entity) -> list[EntityData]:
        return [{"id": e.id, "name": e.name} for e in obj.delete_chain_exclude_entities.all()]

    def get_rules(self, obj: Entity) -> list[dict[str, Any]]:
        return [{"id": rule.id, "name": rule.name} for rule in obj.get_active_rules()]


class EntityHistoryChangeSerializer(serializers.Serializer[dict[str, Any]]):
    """Serializer for individual change items in entity history."""

    action = serializers.CharField()
    target = serializers.CharField()
    before = serializers.JSONField(allow_null=True)
    after = serializers.JSONField(allow_null=True)


class EntityHistorySerializer(serializers.ModelSerializer[History]):
    """Extended serializer with simple-history changes for entity history."""

    username = serializers.SerializerMethodField()
    target_obj = serializers.CharField(source="target_obj.name")
    changes = serializers.SerializerMethodField()

    class Meta:
        model = History
        fields = ["operation", "time", "username", "text", "target_obj", "is_detail", "changes"]
        read_only_fields = [
            "operation",
            "time",
            "username",
            "text",
            "target_obj",
            "is_detail",
            "changes",
        ]

    def get_username(self, obj: History) -> str:
        return obj.user.username

    @extend_schema_field(EntityHistoryChangeSerializer(many=True))
    def get_changes(self, obj: History) -> list[dict[str, Any]]:
        """
        Get changes from simple-history records.

        Uses cached historical records passed from view to avoid N+1 queries.
        """
        historical_cache = self.context.get("historical_cache", {})
        prev_record_cache = self.context.get("prev_record_cache", {})

        target_obj_id = obj.target_obj_id
        operation = obj.operation
        history_time = obj.time

        # Determine which historical record to use based on operation type
        if operation & History.TARGET_ENTITY:
            return self._get_entity_changes(
                target_obj_id, history_time, operation, historical_cache, prev_record_cache
            )
        elif operation & History.TARGET_ATTR:
            return self._get_attr_changes(
                target_obj_id, history_time, operation, historical_cache, prev_record_cache
            )

        return []

    def _get_entity_changes(
        self,
        entity_id: int,
        history_time: datetime,
        operation: int,
        historical_cache: dict[str, list[Any]],
        prev_record_cache: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Get changes for Entity operations."""
        cache_key = f"entity_{entity_id}"
        historicals = historical_cache.get(cache_key, [])

        if not historicals:
            return []

        # Find the historical record closest to the History time
        historical = self._find_closest_historical(historicals, history_time)
        if not historical:
            return []

        # A save without model changes reuses the last historical snapshot.
        # Do not attribute that older snapshot's delta to a later parent event.
        previous_time = self.context.get("previous_entity_history_times", {}).get(history_time)
        if (
            operation == History.MOD_ENTITY
            and previous_time is not None
            and historical.history_date <= previous_time
        ):
            return []

        # For create operation (ADD_ENTITY)
        if operation == History.ADD_ENTITY:
            return [
                {
                    "action": "create",
                    "target": field,
                    "before": None,
                    "after": getattr(historical, field, ""),
                }
                for field in ["name", "note"]
                if getattr(historical, field, None)
            ]

        # For update/delete operations, find the previous record
        prev_record = self._find_prev_record(historicals, historical)
        if prev_record:
            delta = historical.diff_against(prev_record, excluded_fields=["status", "updated_time"])
            action = "delete" if operation == History.DEL_ENTITY else "update"
            return [
                {
                    "action": action,
                    "target": change.field,
                    "before": change.old,
                    "after": change.new,
                }
                for change in delta.changes
            ]

        return []

    def _get_attr_changes(
        self,
        attr_id: int,
        history_time: datetime,
        operation: int,
        historical_cache: dict[str, list[Any]],
        prev_record_cache: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Get changes for EntityAttr operations."""
        cache_key = f"attr_{attr_id}"
        historicals = historical_cache.get(cache_key, [])

        if not historicals:
            return []

        # Find the historical record closest to the History time
        historical = self._find_closest_historical(historicals, history_time)
        if not historical:
            return []

        # For create operation (ADD_ATTR)
        if operation == History.ADD_ATTR:
            changes = [
                {
                    "action": "create",
                    "target": field,
                    "before": None,
                    "after": getattr(historical, field, ""),
                }
                for field in ["name", "type", "is_mandatory", "note"]
                if getattr(historical, field, None) is not None
            ]

            referrals = list(historical.referral.values("aclbase"))
            if referrals:
                _, names = self._get_referral_names([], referrals)
                changes.append(
                    {"action": "create", "target": "referral", "before": None, "after": names}
                )
            return changes

        # For update/delete operations, find the previous record
        prev_record = self._find_prev_record(historicals, historical)
        if prev_record:
            delta = historical.diff_against(prev_record, excluded_fields=["status", "updated_time"])
            action = "delete" if operation == History.DEL_ATTR else "update"
            changes = []
            for change in delta.changes:
                before, after = change.old, change.new
                if change.field == "referral":
                    before, after = self._get_referral_names(before, after)
                changes.append(
                    {"action": action, "target": change.field, "before": before, "after": after}
                )
            return changes

        return []

    @cached_property
    def _referral_names(self) -> dict[int, str]:
        return {}

    def _get_referral_names(
        self, before: list[dict[str, Any]], after: list[dict[str, Any]]
    ) -> tuple[list[str], list[str]]:
        """Resolve historical M2M rows without exposing their internal relation IDs."""
        names = self._referral_names
        referral_ids = {row["aclbase"] for row in before + after}
        missing_ids = referral_ids - names.keys()
        if missing_ids:
            objects = ACLBase.objects.in_bulk(missing_ids)
            names.update(
                {
                    pk: re.sub(r"_deleted_[0-9_]*$", "", objects[pk].name)
                    if pk in objects
                    else f"Deleted object (ID: {pk})"
                    for pk in missing_ids
                }
            )
        return (
            [names[row["aclbase"]] for row in before],
            [names[row["aclbase"]] for row in after],
        )

    def _find_closest_historical(self, historicals: list[Any], target_time: datetime) -> Any | None:
        """Find the historical record closest to the target time."""
        if not historicals:
            return None

        # historicals are ordered by -history_date (newest first)
        # Find the first record that is <= target_time
        for h in historicals:
            if h.history_date <= target_time:
                return h

        # If all records are after target_time, return the oldest one
        return historicals[-1] if historicals else None

    def _find_prev_record(self, historicals: list[Any], current: Any) -> Any | None:
        """Find the previous record in the historical list."""
        try:
            idx = historicals.index(current)
            if idx + 1 < len(historicals):
                return historicals[idx + 1]
        except ValueError:
            pass
        return None


"""
class EntityHistorySerializer(serializers.Serializer):
    # we need diff values, not a snapshot
    user = serializers.SerializerMethodField()
    time = serializers.SerializerMethodField()
    changes = serializers.SerializerMethodField(method_name="get_entity_changes")

    def get_user(self, history):
        if not history.history_user:
            return {}

        return {
            "id": history.history_user.id,
            "username": history.history_user.username,
        }

    def get_time(self, history):
        return history.history_date

    def get_entity_changes(self, history):
        if history.prev_record:
            delta = history.diff_against(history.prev_record)
            return [
                {
                    "action": "update",
                    "target": change.field,
                    "old": change.old,
                    "new": change.new,
                }
                for change in delta.changes
            ]
        else:
            return [
                {"action": "create", "target": field, "old": "", "new": getattr(history, field)}
                for field in ["name", "note"]
            ]
"""


# The format keeps compatibility with entity.views and dashboard.views
class EntityAttrImportExportSerializer(serializers.ModelSerializer[EntityAttr]):
    id = serializers.IntegerField(required=False)
    name = serializers.CharField(required=False)
    type = serializers.IntegerField(required=False)
    entity = serializers.CharField(required=False)
    created_user = serializers.CharField(required=False)
    refer = serializers.CharField(allow_blank=True)

    class Meta:
        model = EntityAttr
        fields = ["id", "name", "type", "entity", "is_mandatory", "created_user", "refer"]

    def to_representation(self, instance: EntityAttr) -> dict[str, Any]:
        return {
            "created_user": instance.created_user.username,
            "entity": instance.parent_entity.name,
            "id": instance.id,
            "is_mandatory": instance.is_mandatory,
            "name": instance.name,
            "refer": ",".join(
                list(map(lambda x: x.name, instance.referral.filter(is_active=True)))
            ),
            "type": instance.type,
        }


# The format keeps compatibility with entity.views and dashboard.views
class EntityImportExportSerializer(serializers.ModelSerializer[Entity]):
    id = serializers.IntegerField(required=False)
    name = serializers.CharField(required=False)
    created_user = serializers.CharField(required=False)

    class Meta:
        model = Entity
        fields = ["id", "name", "note", "item_name_pattern", "status", "created_user"]

    def to_representation(self, instance: Entity) -> dict[str, Any]:
        ret = super().to_representation(instance)
        ret["created_user"] = instance.created_user.username
        return ret


# The format keeps compatibility with entity.views and dashboard.views
class EntityImportExportRootSerializer(serializers.Serializer[dict[str, Any]]):
    Entity = EntityImportExportSerializer(many=True)
    EntityAttr = EntityAttrImportExportSerializer(many=True)

    def save(self, **kwargs: object) -> None:  # type: ignore[override]
        # Overrides BaseSerializer.save (which returns the created/updated instance):
        # this serializer only runs importers for side effects and has no natural
        # return value.
        request = self.context.get("request")
        assert request is not None, "EntityImportExportRootSerializer requires 'request' context"
        user: User = request.user

        def _do_import(
            resource: type[AironeModelResource], iter_data: list[dict[str, Any]]
        ) -> None:
            results: list[dict[str, Any]] = []
            for data in iter_data:
                try:
                    result = resource.import_data_from_request(data, user)
                    results.append({"result": result, "data": data})
                except RuntimeError as e:
                    Logger.warning(("(%s) %s " % (resource, data)) + str(e))
            if results:
                resource.after_import_completion(results)

        _do_import(EntityResource, self.validated_data["Entity"])
        _do_import(EntityAttrResource, self.validated_data["EntityAttr"])

    def build_preview(self, job: "Job | None" = None) -> dict[str, Any] | None:
        """Report what save() would change, without touching anything.

        The preview is read-only. Building it by running the real import inside a
        transaction and rolling back would report the same thing, but it would
        take write locks on rows the user only asked to look at, and would leave
        the changes behind if the rollback ever failed to run.

        When a job is given, its text reports progress and its cancellation stops
        the walk: this runs on a worker, and a preview of a large file takes as
        long as the import it is previewing.
        """
        request = self.context.get("request")
        assert request is not None, "EntityImportExportRootSerializer requires 'request' context"
        user: User = request.user

        def _on_progress(done: int, total: int) -> None:
            if job is None:
                return
            job.text = "Now previewing... (progress: [%5d/%5d])" % (done, total)
            job.save(update_fields=["text"])

        return EntityImportPreviewService.build(
            user,
            self.validated_data,
            on_progress=_on_progress,
            is_canceled=(job.is_canceled if job is not None else None),
        )


class EntityAttrIDandNameSerializer(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    type = serializers.IntegerField()


class EntityAttrNameSerializer(serializers.ListSerializer[dict[str, Any]]):
    child = EntityAttrIDandNameSerializer()


class EntityDiffQuerySerializer(serializers.Serializer[Any]):
    model = serializers.CharField(help_text="Name of the Entity (model) to compare")
    attr = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text="Name of the attribute to compare. Specify multiple times to compare several",
    )
    t0 = serializers.DateTimeField(help_text="Earlier point in time")
    t1 = serializers.DateTimeField(help_text="Later point in time")


class EntityDiffAttributeSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    type = serializers.IntegerField()
    value_t0 = serializers.JSONField(allow_null=True)
    value_t1 = serializers.JSONField(allow_null=True)


class EntityDiffItemSerializer(serializers.Serializer[Any]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    attrs = EntityDiffAttributeSerializer(many=True)


class EntityDiffSerializer(serializers.Serializer[Any]):
    count = serializers.IntegerField()
    items = EntityDiffItemSerializer(many=True)
