from datetime import timedelta
from typing import Any, TypedDict

from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoCoreValidationError
from django.utils.http import urlsafe_base64_decode
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied, ValidationError

from airone.auth.ldap import LDAPBackend
from user.models import User


class UserActivitySerializer(serializers.Serializer[Any]):
    action_type = serializers.CharField()
    target_type = serializers.CharField()
    target = serializers.DictField(child=serializers.JSONField())
    timestamp = serializers.DateTimeField()


class UserRetrieveTokenSerializer(serializers.Serializer[Any]):
    value = serializers.CharField()
    lifetime = serializers.IntegerField()
    expire = serializers.CharField()
    created = serializers.CharField()

    class UserTokenTypedDict(TypedDict):
        value: str
        lifetime: int
        expire: str
        created: str


class UserTokenSerializer(serializers.ModelSerializer[Token]):
    class Meta:
        model = Token
        fields = [
            "key",
        ]
        read_only_fields = ["key"]


class UserGroupType(TypedDict):
    id: int
    name: str
    display_name: str
    is_direct: bool


class UserGroupSerializer(serializers.Serializer[UserGroupType]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    display_name = serializers.CharField()
    # False when this user belongs to the group only through its subordinates
    is_direct = serializers.BooleanField()


class UserRoleGroupType(TypedDict):
    id: int
    name: str
    display_name: str


class UserRoleGroupSerializer(serializers.Serializer[UserRoleGroupType]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    display_name = serializers.CharField()


class UserRoleType(TypedDict):
    id: int
    name: str
    is_direct: bool
    is_admin: bool
    via_groups: list[UserRoleGroupType]


class UserRoleSerializer(serializers.Serializer[UserRoleType]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    # True when this user is registered to the role itself (not through a group)
    is_direct = serializers.BooleanField()
    # True when this user has administrative privilege of the role
    is_admin = serializers.BooleanField()
    via_groups = UserRoleGroupSerializer(many=True)


class UserBaseSerializer(serializers.ModelSerializer[User]):
    date_joined = serializers.SerializerMethodField(method_name="get_date_joined")

    class Meta:
        model = User
        fields = ["id", "username", "email", "is_superuser", "date_joined"]

    def get_date_joined(self, obj: User) -> str:
        return obj.date_joined.isoformat()


class UserCreateSerializer(UserBaseSerializer):
    username = serializers.CharField(required=True, write_only=True)

    class Meta:
        model = User
        fields = [
            "username",
            "email",
            "password",
            "is_superuser",
            "is_readonly",
        ]

    def validate_username(self, username: str) -> str:
        """
        superuser can create any user, but non-superuser can only create user
        within a limited namespace of one's own name
        (e.g. (original-username)-NEW_NAME).
        """
        # check specified username has already been used at co-users of login user
        request_user = self.context["request"].user
        if not request_user.is_superuser:
            candidate_name = f"{request_user.username}-{username}"

            if User.objects.filter(username=candidate_name).exists():
                raise ValidationError("A user with that username already exists.")

            return candidate_name

        return username

    def create(self, validate_data: dict[str, Any]) -> User:
        request_user = self.context["request"].user

        # set request_params to create user with validated data and additional parameters
        request_params = validate_data.copy()

        # return HTTP 403 when user trying to create super-user without super-user permissions
        if validate_data.get("is_superuser", False) and not request_user.is_superuser:
            raise PermissionDenied("You don't have permission to create superuser")

        # denied to create user when there is same username user already exists
        if User.objects.filter(username=validate_data["username"]).exists():
            raise ValidationError("User with this username already exists")

        # non-superusers can create co-users, but cannot grant superuser.
        if not request_user.is_superuser:
            request_params["is_superuser"] = False
            request_params["parent_user"] = request_user
            request_params["email"] = request_user.email

        return User.objects.create_user(request_data=request_params)


class UserUpdateSerializer(UserBaseSerializer):
    class Meta:
        model = User
        fields = ["username", "email", "is_superuser", "token_lifetime"]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """
        `is_superuser` is an administrator-only field. It must not be writable
        through this endpoint, otherwise any authenticated user could grant the
        privilege to oneself (mass assignment).

        A non-superuser self-update always submits the current value, which is
        False, so it is silently dropped to keep the ordinary profile update
        working. A truthy value is rejected explicitly.
        """
        request = self.context.get("request")
        if request is not None and not request.user.is_superuser:
            if attrs.get("is_superuser"):
                raise PermissionDenied("You don't have permission to change is_superuser")
            attrs.pop("is_superuser", None)

            # Renaming a user is reserved for administrators (see the legacy
            # do_edit). It also enables squatting a name that an SSO identity
            # will later be linked to. The UI submits the current name, so only
            # an actual change is rejected.
            current_username = getattr(self.instance, "username", None)
            if self.instance is not None and attrs.get("username") not in (
                None,
                current_username,
            ):
                raise PermissionDenied("You don't have permission to change username")
            attrs.pop("username", None)

        return attrs


class UserRetrieveSerializer(UserBaseSerializer):
    @extend_schema_field(
        {
            "type": "integer",
            "enum": User.AuthenticateType.values,
            "x-enum-varnames": User.AuthenticateType.names,
        }
    )
    class AuthenticateTypeField(serializers.IntegerField):
        pass

    token = serializers.SerializerMethodField()
    authenticate_type = AuthenticateTypeField()
    groups = serializers.SerializerMethodField()
    roles = serializers.SerializerMethodField()
    co_users = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "is_superuser",
            "date_joined",
            "token",
            "authenticate_type",
            "parent_user",
            "groups",
            "roles",
            "co_users",
        ]

    @extend_schema_field(UserRetrieveTokenSerializer(required=False))
    def get_token(self, obj: User) -> UserRetrieveTokenSerializer.UserTokenTypedDict | None:
        current_user = self.context["request"].user
        if (
            current_user.id == obj.id
            or current_user.is_superuser
            or current_user == obj.parent_user
        ) and obj.token:
            return {
                "value": str(obj.token),
                "lifetime": obj.token_lifetime,
                "expire": (obj.token.created + timedelta(seconds=obj.token_lifetime)).strftime(
                    "%Y/%m/%d %H:%M:%S"
                ),
                "created": obj.token.created.strftime("%Y/%m/%d %H:%M:%S"),
            }
        else:
            return None

    @extend_schema_field(UserGroupSerializer(many=True))
    def get_groups(self, obj: User) -> list[UserGroupType]:
        direct_group_ids = {g.id for g in obj.airone_groups}
        return [
            {
                "id": g.id,
                "name": g.name,
                "display_name": g.display_name,
                "is_direct": g.id in direct_group_ids,
            }
            for g in sorted(obj.belonging_groups(), key=lambda x: x.name)
        ]

    def get_co_users(self, obj: User) -> list[dict[str, Any]]:
        return [
            {"id": co_user.id, "username": co_user.username}
            for co_user in obj.co_users.filter(is_active=True).order_by("username")
        ]

    @extend_schema_field(UserRoleSerializer(many=True))
    def get_roles(self, obj: User) -> list[UserRoleType]:
        return [
            {
                "id": belonging.role.id,
                "name": belonging.role.name,
                "is_direct": belonging.is_direct,
                "is_admin": belonging.is_admin,
                "via_groups": [
                    {"id": g.id, "name": g.name, "display_name": g.display_name}
                    for g in sorted(belonging.via_groups, key=lambda x: x.name)
                ],
            }
            for belonging in sorted(obj.belonging_roles(), key=lambda x: x.role.name)
        ]


class UserListSerializer(UserBaseSerializer):
    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "is_superuser",
            "date_joined",
            "parent_user",
            "is_readonly",
        ]


class CoUserSerializer(serializers.ModelSerializer[User]):
    user_id = serializers.IntegerField(source="id")

    class Meta:
        model = User
        fields = ["user_id", "username", "email"]


class UserMeSerializer(serializers.ModelSerializer[User]):
    user_id = serializers.IntegerField(source="id")
    co_users = CoUserSerializer(many=True)

    class Meta:
        model = User
        fields = ["user_id", "username", "email", "co_users"]


class UserImportChildSerializer(serializers.ModelSerializer[User]):
    username = serializers.CharField()
    groups = serializers.CharField(required=True, allow_blank=True, write_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "groups",
            "email",
            "is_superuser",
        ]


class UserImportSerializer(serializers.ListSerializer[User]):
    child = UserImportChildSerializer()


class UserExportSerializer(serializers.ModelSerializer[User]):
    groups = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "groups",
            "email",
        ]

    def get_groups(self, obj: User) -> str:
        return ",".join(list(map(lambda x: x.name, obj.groups.filter(group__is_active=True))))


class UserPasswordSerializer(serializers.Serializer[Any]):
    old_passwd = serializers.CharField()
    new_passwd = serializers.CharField()
    chk_passwd = serializers.CharField()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        request = self.context["request"]
        user = self.context["user"]

        # When PASSWORD_RESET_DISABLED is set in the settings.AIRONE
        # request shouldn't be accepted.
        if settings.AIRONE.get("PASSWORD_RESET_DISABLED"):
            raise PermissionDenied("It is not allowed to change password")

        # Only allow to change password of own account or co-user's account for Non-superuser.
        is_couser = user.parent_user == request.user
        if int(request.user.id) != int(user.id) and not is_couser:
            raise ValidationError("You don't have permission to access this object")

        # Accounts authenticated externally (like LDAP) must not get a local password,
        # because ModelBackend would then accept it without the external provider.
        if user.authenticate_type != User.AuthenticateType.AUTH_TYPE_LOCAL:
            raise ValidationError("It is not allowed to change password of non-local account")

        # When not have a password, don't check old password.
        if user.password:
            # Whether recv_data matches the old password
            if not user.check_password(attrs["old_passwd"]):
                raise ValidationError("old password is wrong")

            # Whether the old password and the new password duplicate
            if user.check_password(attrs["new_passwd"]):
                raise ValidationError("old and new password are duplicated")

        # Whether the new password matches the check password
        if attrs["new_passwd"] != attrs["chk_passwd"]:
            raise ValidationError("new and confirm password are not equal")

        return attrs

    def save(self, **kwargs: Any) -> None:
        user = self.context["user"]
        user.set_password(self.validated_data["new_passwd"])
        user.save(update_fields=["password"])


class UserPasswordBySuperuserSerializer(serializers.Serializer[Any]):
    new_passwd = serializers.CharField()
    chk_passwd = serializers.CharField()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        request = self.context["request"]

        if not request.user.is_superuser:
            raise ValidationError("this operation is only allowed for superusers")

        # Whether the new password matches the check password
        if attrs["new_passwd"] != attrs["chk_passwd"]:
            raise ValidationError("new and confirm password are not equal")

        return attrs

    def save(self, **kwargs: Any) -> None:
        user: User = self.context["user"]
        user.set_password(self.validated_data["new_passwd"])
        user.save(update_fields=["password"])


class PasswordResetSerializer(serializers.Serializer[Any]):
    username = serializers.CharField(required=True)


class PasswordResetConfirmSerializer(serializers.Serializer[Any]):
    uidb64 = serializers.CharField()
    token = serializers.CharField()
    password1 = serializers.CharField()
    password2 = serializers.CharField()

    token_generator = default_token_generator

    def _get_user(self) -> User | None:
        try:
            uidb64 = self.initial_data.get("uidb64")
            uid = urlsafe_base64_decode(uidb64).decode()
            user = User.objects.get(pk=uid)
        except (ValueError, TypeError, OverflowError, User.DoesNotExist, ValidationError):
            return None
        return user

    def validate_token(self, value: str) -> str:
        user = self._get_user()
        if not user:
            raise ValidationError("user not found")

        if not self.token_generator.check_token(user=user, token=value):
            raise ValidationError("invalid token given")

        # Only an active local account with a real password may be reset. This
        # keeps the flow away from accounts whose password was never set (LDAP,
        # SSO, imported and service users).
        if not user.can_reset_password:
            raise ValidationError("password reset is not allowed for this user")

        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        password1 = attrs.get("password1")
        password2 = attrs.get("password2")

        if password1 != password2:
            raise ValidationError("passwords do not match")

        if password1 is None:
            raise ValidationError("password is required")

        try:
            password_validation.validate_password(password1)
        except DjangoCoreValidationError as e:
            raise ValidationError("invalid password given. details: %s" % e)

        return attrs

    def create(self, validated_data: dict[str, Any]) -> dict[str, Any]:
        user = self._get_user()
        if not user:
            raise ValidationError("user not found")

        password = validated_data.get("password1")
        user.set_password(password)
        user.save()

        return validated_data


class UserAuthSerializer(serializers.Serializer[Any]):
    ldap_password = serializers.CharField(required=True, allow_blank=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        """Only local to LDAP authentication is allowed."""
        user: User = self.context["user"]

        if user.authenticate_type == User.AuthenticateType.AUTH_TYPE_LDAP:
            raise ValidationError("already authenticated by LDAP")

        ldap_password = attrs.get("ldap_password")
        if ldap_password is None or not LDAPBackend.is_authenticated(user.username, ldap_password):
            raise ValidationError("LDAP authentication was Failed of user %s" % user.username)

        return attrs

    def save(self, **kwargs: Any) -> None:
        user = self.context["user"]
        user.authenticate_type = User.AuthenticateType.AUTH_TYPE_LDAP
        user.save(update_fields=["authenticate_type"])
