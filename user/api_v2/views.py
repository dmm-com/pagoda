from datetime import datetime, timedelta
from typing import Any, cast

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMultiAlternatives
from django.db.models import QuerySet
from django.template import loader
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import filters, generics, status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import get_object_or_404
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer, Serializer
from rest_framework.views import APIView

from airone.exceptions import ImportDataError
from airone.exceptions.model import UnexpectedAttributeType
from airone.lib.acl import ACLType
from airone.lib.canonical import get_canonical_url_parts
from airone.lib.configuration_export import ConfigurationExportAPI
from airone.lib.drf import EnvelopeYAMLParser, IsSuperuser
from airone.lib.text import normalize_search_text
from airone.lib.types import AttrType
from entry.models import AttributeValue, Entry
from user.api_v2.serializers import (
    PasswordResetConfirmSerializer,
    PasswordResetSerializer,
    UserActivitySerializer,
    UserAuthSerializer,
    UserCreateSerializer,
    UserImportSerializer,
    UserListSerializer,
    UserMeSerializer,
    UserPasswordBySuperuserSerializer,
    UserPasswordSerializer,
    UserRetrieveSerializer,
    UserTokenSerializer,
    UserUpdateSerializer,
)
from user.import_service import import_users
from user.models import User


def _entry_ref(entry: Any) -> dict[str, Any]:
    return {
        "id": entry.id,
        "name": entry.name,
        "model": {"id": entry.schema.id, "name": entry.schema.name},
    }


def _get_attr_value(
    attr_type: int, attr_val: AttributeValue
) -> dict[str, Any] | list[Any] | float | int | str | bool | None:
    match attr_type:
        case AttrType.STRING | AttrType.TEXT:
            return attr_val.value
        case AttrType.BOOLEAN:
            return attr_val.boolean
        case AttrType.NUMBER:
            return float(attr_val.value) if attr_val.value and attr_val.value.strip() else None
        case AttrType.DATE:
            return str(attr_val.date) if attr_val.date else None
        case AttrType.DATETIME:
            return attr_val.datetime.isoformat() if attr_val.datetime else None
        case AttrType.OBJECT:
            return (
                _entry_ref(attr_val.referral.entry)
                if attr_val.referral_id is not None and attr_val.referral is not None
                else None
            )
        case AttrType.NAMED_OBJECT:
            obj = (
                _entry_ref(attr_val.referral.entry)
                if attr_val.referral_id is not None and attr_val.referral is not None
                else None
            )
            return {"name": attr_val.value, "object": obj}
        case AttrType.GROUP:
            return (
                {"id": attr_val.group.id, "name": attr_val.group.name}
                if attr_val.group_id and attr_val.group is not None
                else None
            )
        case AttrType.ROLE:
            return (
                {"id": attr_val.role.id, "name": attr_val.role.name}
                if attr_val.role_id and attr_val.role is not None
                else None
            )
        case AttrType.ARRAY_STRING:
            return [x.value for x in attr_val.data_array.all()]
        case AttrType.ARRAY_NUMBER:
            return [
                float(x.value) if x.value and x.value.strip() else None
                for x in attr_val.data_array.all()
            ]
        case AttrType.ARRAY_OBJECT:
            return [
                _entry_ref(x.referral.entry)
                for x in attr_val.data_array.all()
                if x.referral_id is not None and x.referral is not None
            ]
        case AttrType.ARRAY_NAMED_OBJECT | AttrType.ARRAY_NAMED_OBJECT_BOOLEAN:
            return [
                {
                    "name": x.value,
                    "object": (
                        _entry_ref(x.referral.entry)
                        if x.referral_id is not None and x.referral is not None
                        else None
                    ),
                }
                for x in attr_val.data_array.all()
            ]
        case AttrType.ARRAY_GROUP:
            return [
                {"id": x.group.id, "name": x.group.name}
                for x in attr_val.data_array.all()
                if x.group_id and x.group is not None
            ]
        case AttrType.ARRAY_ROLE:
            return [
                {"id": x.role.id, "name": x.role.name}
                for x in attr_val.data_array.all()
                if x.role_id and x.role is not None
            ]
        case _:
            raise UnexpectedAttributeType(f"Unexpected attribute type: {attr_type}")


class UserPermission(BasePermission):
    def has_permission(self, request: Request, view: Any) -> bool:
        # A read-only user must not create users: a non-read-only child would
        # let it gain write access by logging in as that child.
        user = cast(User, request.user)
        if view.action == "create" and user.is_readonly and not user.is_superuser:
            return False
        return True

    def has_object_permission(self, request: Request, view: Any, obj: User) -> bool:
        current_user = cast(User, request.user)
        permisson = {
            "retrieve": current_user.is_superuser
            or current_user == obj
            or current_user == obj.parent_user,
            "destroy": current_user.is_superuser or current_user == obj.parent_user,
            # The update covers token_lifetime, which can revive an expired token, and
            # email, which receives the password reset link.
            "update": current_user.can_use_credentials_of(obj),
        }
        return permisson.get(view.action, False)


class SuperuserPermission(BasePermission):
    def has_object_permission(self, request: Request, view: Any, obj: User) -> bool:
        return request.user.is_superuser


class UserActivityAPI(viewsets.GenericViewSet[User]):
    queryset = User.objects.none()
    serializer_class = UserActivitySerializer
    LIMIT_RECORDS = 10
    LIMIT_DAYS = 60

    def _get_activity_for_creating_item(
        self,
        user: User,
        requesting_user: User,
        since: datetime | None = None,
        since_from: datetime | None = None,
    ) -> list[dict[str, Any]]:
        qs = (
            Entry.objects.filter(created_user=user)
            .select_related("schema")
            .order_by("-created_time")
        )
        if since_from is not None or since is not None:
            qs_filter = {}
            if since_from is not None:
                qs_filter["created_time__gte"] = since_from
            if since is not None:
                qs_filter["created_time__lte"] = since
            qs = qs.filter(**qs_filter)
        else:
            qs = qs[: self.LIMIT_RECORDS]
        return [
            {
                "action_type": "create",
                "target_type": "item",
                "target": {
                    "item_id": entry.id,
                    "name": entry.name,
                    "model": {"id": entry.schema.id, "name": entry.schema.name},
                },
                "timestamp": entry.created_time,
            }
            for entry in qs
            if requesting_user.has_permission(entry, ACLType.Readable)
        ]

    def _get_activity_for_updating_item(
        self,
        user: User,
        requesting_user: User,
        since: datetime | None = None,
        since_from: datetime | None = None,
    ) -> list[dict[str, Any]]:
        qs = (
            AttributeValue.objects.filter(created_user=user, parent_attrv__isnull=True)
            .select_related(
                "parent_attr__schema",
                "parent_attr__parent_entry__schema",
                "created_user",
                "referral__entry__schema",
                "group",
                "role",
                "prev_value__created_user",
                "prev_value__referral__entry__schema",
                "prev_value__group",
                "prev_value__role",
            )
            .prefetch_related(
                "data_array",
                "data_array__referral__entry__schema",
                "data_array__group",
                "data_array__role",
                "prev_value__data_array",
                "prev_value__data_array__referral__entry__schema",
                "prev_value__data_array__group",
                "prev_value__data_array__role",
            )
            .order_by("-created_time")
        )
        if since_from is not None or since is not None:
            qs_filter: dict[str, Any] = {}
            if since_from is not None:
                qs_filter["created_time__gte"] = since_from
            if since is not None:
                qs_filter["created_time__lte"] = since
                qs_filter["is_latest"] = True
            qs = qs.filter(**qs_filter)
        else:
            qs = qs[: self.LIMIT_RECORDS]
        return [
            {
                "action_type": "update",
                "target_type": "item",
                "target": {
                    "item_id": entry.id,
                    "item_name": entry.name,
                    "attr": {
                        "attribute_id": attr_schema.id,
                        "attribute_name": attr_schema.name,
                        "type": attr_schema.type,
                        "curr_value": {
                            "attribute_value_id": attr_val.id,
                            "value": _get_attr_value(attr_schema.type, attr_val),
                            "user": {
                                "user_id": attr_val.created_user.id,
                                "username": attr_val.created_user.username,
                            },
                        },
                        "prev_value": {
                            "attribute_value_id": attr_val.prev_value.id,
                            "value": _get_attr_value(attr_schema.type, attr_val.prev_value),
                            "user": {
                                "user_id": attr_val.prev_value.created_user.id,
                                "username": attr_val.prev_value.created_user.username,
                            },
                        }
                        if attr_val.prev_value
                        else None,
                    },
                    "model": {"model_id": entry.schema.id, "model_name": entry.schema.name},
                },
                "timestamp": attr_val.created_time,
            }
            for attr_val in qs
            if requesting_user.has_permission(
                (entry := attr_val.parent_attr.parent_entry), ACLType.Readable
            )
            and requesting_user.has_permission(
                (attr_schema := attr_val.parent_attr.schema), ACLType.Readable
            )
            and requesting_user.has_permission(attr_val.parent_attr, ACLType.Readable)
        ]

    def _get_activity_for_deleting_item(
        self,
        user: User,
        requesting_user: User,
        since: datetime | None = None,
        since_from: datetime | None = None,
    ) -> list[dict[str, Any]]:
        qs = (
            Entry.objects.filter(deleted_user=user, is_active=False)
            .select_related("schema")
            .order_by("-deleted_time")
        )
        if since_from is not None or since is not None:
            qs_filter = {}
            if since_from is not None:
                qs_filter["deleted_time__gte"] = since_from
            if since is not None:
                qs_filter["deleted_time__lte"] = since
            qs = qs.filter(**qs_filter)
        else:
            qs = qs[: self.LIMIT_RECORDS]
        return [
            {
                "action_type": "delete",
                "target_type": "item",
                "target": {
                    "item_id": entry.id,
                    "name": entry.name,
                    "model": {"id": entry.schema.id, "name": entry.schema.name},
                },
                "timestamp": entry.deleted_time,
            }
            for entry in qs
            if requesting_user.has_permission(entry.schema, ACLType.Readable)
        ]

    def retrieve(self, request: Request, pk: int) -> Response:
        user = get_object_or_404(User, pk=pk, is_active=True)

        since: datetime | None = None
        since_param = request.query_params.get("since")
        if since_param is not None:
            try:
                since = datetime.fromisoformat(since_param.replace("Z", "+00:00").replace(" ", "+"))
            except ValueError:
                return Response(
                    {"since": "Must be an ISO 8601 datetime string."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        to: datetime | None = None
        to_param = request.query_params.get("to")
        if to_param is not None:
            try:
                to = datetime.fromisoformat(to_param.replace("Z", "+00:00").replace(" ", "+"))
            except ValueError:
                return Response(
                    {"to": "Must be an ISO 8601 datetime string."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            effective_since = since if since is not None else timezone.now()
            if to > effective_since:
                return Response(
                    {"to": "Must be earlier than or equal to 'since'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if effective_since - to >= timedelta(days=self.LIMIT_DAYS):
                return Response(
                    {
                        "to": "The interval between 'since' and 'to' must be less than %s days."
                        % self.LIMIT_DAYS
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        since_from: datetime | None = None
        within_minutes_param = request.query_params.get("within_minutes")
        if within_minutes_param is not None:
            try:
                within_minutes = int(within_minutes_param)
                if within_minutes <= 0:
                    return Response(
                        {"within_minutes": "Must be a positive integer."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                since_from = (since if since is not None else timezone.now()) - timedelta(
                    minutes=within_minutes
                )
            except ValueError:
                return Response(
                    {"within_minutes": "Must be a positive integer."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if to is not None:
            since_from = to

        requesting_user = cast(User, request.user)
        activities: list[dict[str, Any]] = []
        activities += self._get_activity_for_creating_item(
            user, requesting_user, since=since, since_from=since_from
        )
        activities += self._get_activity_for_updating_item(
            user, requesting_user, since=since, since_from=since_from
        )
        activities += self._get_activity_for_deleting_item(
            user, requesting_user, since=since, since_from=since_from
        )

        activities.sort(key=lambda x: x["timestamp"], reverse=True)
        return Response(activities)


class UserSearchFilter(filters.SearchFilter):
    def filter_queryset(self, request: Request, queryset: Any, view: APIView) -> Any:
        terms = self.get_search_terms(request)
        if not terms:
            return queryset

        normalized_terms = [normalize_search_text(term) for term in terms]
        return [
            user
            for user in queryset
            if all(term in normalize_search_text(user.username) for term in normalized_terms)
        ]


class UserAPI(viewsets.ModelViewSet[User]):
    queryset = User.objects.filter(is_active=True)
    permission_classes = [IsAuthenticated & UserPermission]
    pagination_class = PageNumberPagination
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, UserSearchFilter]
    ordering = ["username"]
    search_fields = ["username"]

    def get_serializer_class(self) -> type[Serializer[Any]]:
        serializer = {
            "create": UserCreateSerializer,
            "update": UserUpdateSerializer,
            "list": UserListSerializer,
        }
        return serializer.get(self.action, UserRetrieveSerializer)

    def get_queryset(self) -> "QuerySet[User]":
        queryset = super().get_queryset()
        if self.action == "retrieve":
            # UserRetrieveSerializer resolves belonging groups of the user
            queryset = queryset.prefetch_related("groups")
        return queryset

    def destroy(self, request: Request, pk: int) -> Response:
        user: User = self.get_object()
        user.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class UserMeAPI(generics.RetrieveAPIView[User]):
    serializer_class = UserMeSerializer
    permission_classes = [IsAuthenticated]

    def retrieve(self, request: Request) -> Response:
        serializer = self.get_serializer(request.user)
        return Response(serializer.data)


class UserTokenAPI(viewsets.ModelViewSet[Token]):
    serializer_class = UserTokenSerializer

    def retrieve(self, request: Request) -> Response:
        current_user = cast(User, request.user)
        instance = get_object_or_404(Token.objects.filter(user=current_user))
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @extend_schema(operation_id="user_api_v2_token_refresh")
    def refresh(self, request: Request) -> Response:
        current_user = cast(User, request.user)
        Token.objects.filter(user=current_user).delete()
        instance = Token.objects.create(user=current_user)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @extend_schema(operation_id="user_api_v2_co_user_token_refresh")
    def co_user_refresh(self, request: Request, pk: int) -> Response:
        """Allow a parent user to refresh the token of their co-user."""

        co_user = get_object_or_404(User, pk=pk, is_active=True)
        current_user = cast(User, request.user)
        if co_user.parent_user != current_user or not current_user.can_use_credentials_of(co_user):
            return Response(status=status.HTTP_403_FORBIDDEN)
        Token.objects.filter(user=co_user).delete()
        instance = Token.objects.create(user=co_user)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)


class UserImportAPI(generics.GenericAPIView[Any]):
    parser_classes = [EnvelopeYAMLParser]
    serializer_class = UserImportSerializer
    permission_classes = [IsAuthenticated & IsSuperuser]

    @extend_schema(responses={200: None})
    def post(self, request: Request) -> Response:
        import_datas = cast(list[dict[str, Any]], request.data)
        serializer = UserImportSerializer(data=import_datas)
        serializer.is_valid(raise_exception=True)

        try:
            import_users(import_datas)
        except ImportDataError as e:
            return Response(str(e), status=status.HTTP_400_BAD_REQUEST)

        return Response()


@extend_schema_view(post=extend_schema(operation_id="user_api_v2_export_create"))
class UserExportAPI(ConfigurationExportAPI):
    export_kind = "user"


class UserPasswordAPI(generics.UpdateAPIView[User]):
    queryset = User.objects.filter(is_active=True)
    serializer_class = UserPasswordSerializer

    def get_serializer_context(self) -> dict[str, Any]:
        context = dict(super().get_serializer_context())
        context["user"] = self.get_object()
        return context

    def put(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(
            "Unsupported. Use PATCH alternatively", status=status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def patch(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer: BaseSerializer[Any] = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({})


class UserPasswordBySuperuserAPI(generics.UpdateAPIView[User]):
    queryset = User.objects.filter(is_active=True)
    serializer_class = UserPasswordBySuperuserSerializer
    permission_classes = [IsAuthenticated & SuperuserPermission]

    def get_serializer_context(self) -> dict[str, Any]:
        context = dict(super().get_serializer_context())
        context["user"] = self.get_object()
        return context

    def put(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(
            "Unsupported. Use PATCH alternatively", status=status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def patch(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer: BaseSerializer[Any] = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({})


class PasswordResetAPI(viewsets.GenericViewSet[Any]):
    serializer_class = PasswordResetSerializer
    permission_classes: list[type] = []

    def reset(self, request: Request) -> Response:
        serializer = PasswordResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # TODO may be better to implement it in serializer
        username = serializer.validated_data.get("username")
        user = self._get_user(username)
        if not user:
            return Response("user %s not found" % username, status=status.HTTP_400_BAD_REQUEST)

        UserModelClass = get_user_model()
        user_email = getattr(user, UserModelClass.get_email_field_name())
        # Build the reset link from settings-derived parts instead of the
        # client-controlled Host header (reset-link poisoning, CWE-640).
        token_generator = default_token_generator
        url_parts = get_canonical_url_parts(request)
        context = {
            "email": user_email,
            "uid": urlsafe_base64_encode(force_bytes(user.pk)),
            "user": user,
            "domain": url_parts["domain"],
            "site_name": url_parts["site_name"],
            "token": token_generator.make_token(user),
            "protocol": url_parts["protocol"],
        }
        self._send_mail(
            subject_template_name="registration/password_reset_subject.txt",
            email_template_name="registration/ui/password_reset_email.html",
            context=context,
            from_email=None,
            to_email=user_email,
            html_email_template_name=None,
        )

        return Response(serializer.validated_data)

    def _get_user(self, username: str) -> User | None:
        """
        Given a username, return matching user who should receive a reset or None.
        """
        UserModelClass = get_user_model()
        active_users = UserModelClass._default_manager.filter(
            **{
                "%s__iexact" % UserModelClass.USERNAME_FIELD: username,
                "is_active": True,
            }
        )
        if len(active_users) == 1 and active_users[0].can_reset_password:
            return active_users[0]
        else:
            return None

    def _send_mail(
        self,
        subject_template_name: str,
        email_template_name: str,
        context: dict[str, Any],
        from_email: str | None,
        to_email: str,
        html_email_template_name: str | None = None,
    ) -> None:
        """
        Sends a django.core.mail.EmailMultiAlternatives to `to_email`.
        """
        subject: str = loader.render_to_string(subject_template_name, context)
        # Email subject *must not* contain newlines
        subject = "".join(subject.splitlines())
        body = loader.render_to_string(email_template_name, context)

        email_message = EmailMultiAlternatives(subject, body, from_email, [to_email])
        if html_email_template_name is not None:
            html_email = loader.render_to_string(html_email_template_name, context)
            email_message.attach_alternative(html_email, "text/html")

        email_message.send()


class PasswordResetConfirmAPI(viewsets.GenericViewSet[Any]):
    serializer_class = PasswordResetConfirmSerializer
    permission_classes: list[type] = []

    def confirm(self, request: Request) -> Response:
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.validated_data)


class UserAuthAPI(generics.UpdateAPIView[User]):
    queryset = User.objects.filter(is_active=True)
    serializer_class = UserAuthSerializer

    def get_serializer_context(self) -> dict[str, Any]:
        context = dict(super().get_serializer_context())
        context["user"] = self.get_object()
        return context

    def put(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(
            "Unsupported. Use PATCH alternatively", status=status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def patch(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        target: User = self.get_object()

        # Switching the authentication type of another account hands that account
        # over whenever the caller knows an LDAP password bound to the same
        # username, so it is limited to the owner or a superuser.
        if target.id != request.user.id and not request.user.is_superuser:
            raise PermissionDenied(
                "You don't have permission to change the authentication type of this user"
            )

        serializer: BaseSerializer[Any] = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({})
