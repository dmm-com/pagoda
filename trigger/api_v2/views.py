from typing import Any, cast

from django.db.models import QuerySet
from rest_framework import serializers, status, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from airone.lib.acl import ACLReader, ACLType
from entity.models import Entity
from trigger.api_v2.serializers import (
    TriggerParentCreateSerializer,
    TriggerParentSerializer,
    TriggerParentUpdateSerializer,
)
from trigger.models import TriggerParent
from user.models import User


class TriggerPermission(BasePermission):
    def has_permission(self, request: Request, view: Any) -> bool:
        user = cast(User, request.user)
        if user.is_readonly and view.action in ["create", "update", "destroy"]:
            return False
        return True

    def has_object_permission(self, request: Request, view: Any, obj: TriggerParent) -> bool:
        # A trigger rewrites entries of its Entity, so changing it needs the same
        # permission as changing the Entity itself (EntityAPI update).
        permissions = {
            "retrieve": ACLType.Readable,
            "update": ACLType.Writable,
            "destroy": ACLType.Writable,
        }
        permission = permissions.get(view.action)
        if not permission:
            return True

        return cast(User, request.user).has_permission(obj.entity, permission)


class TriggerAPI(viewsets.ModelViewSet[TriggerParent]):
    pagination_class = PageNumberPagination
    permission_classes = [IsAuthenticated & TriggerPermission]
    filterset_fields = ["entity__is_active"]

    def get_serializer_class(self) -> type[serializers.Serializer[Any]]:
        serializer: dict[str, type[serializers.Serializer[Any]]] = {
            "update": TriggerParentUpdateSerializer,
            "create": TriggerParentCreateSerializer,
        }
        return serializer.get(self.action, TriggerParentSerializer)

    def get_queryset(self) -> QuerySet[TriggerParent]:
        filters: dict[str, Any] = {
            "entity__is_active": True,
        }

        if "pk" in self.kwargs:
            # Narrow detail routes first so only the target trigger's Entity is checked below.
            filters["pk"] = self.kwargs["pk"]
        else:
            # add parameter to filter specified entity
            filter_entity_id = self.request.query_params.get("entity_id")
            if filter_entity_id:
                filters["entity__id"] = filter_entity_id

        queryset = TriggerParent.objects.filter(**filters)

        # Schema generation calls this without an authenticated user.
        user = self.request.user
        if not isinstance(user, User):
            return queryset.none()
        if user.is_superuser:
            return queryset

        # Only expose triggers whose Entity is readable. Checking the distinct Entities
        # with one role snapshot keeps the cost independent of the number of triggers.
        # A detail route checks a single Entity, so it skips loading the role snapshot.
        has_permission = (
            user.has_permission if "pk" in self.kwargs else ACLReader(user).has_permission
        )
        readable_entity_ids = [
            entity.id
            for entity in Entity.objects.filter(id__in=queryset.values("entity_id"))
            if has_permission(entity, ACLType.Readable)
        ]
        return queryset.filter(entity_id__in=readable_entity_ids)

    def destroy(self, request: Request, pk: int | str) -> Response:
        trigger_parent = self.get_object()

        # delete TriggerConditions, TriggerActions and TriggerActionValues that
        # are related with this TriggerParent
        trigger_parent.clear()

        # delete this TriggerParent
        trigger_parent.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)
