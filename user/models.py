from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from importlib import import_module
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.db.models import QuerySet
from rest_framework.authtoken.models import Token

from airone.lib.acl import ACLType
from group.models import Group
from role.models import Role

if TYPE_CHECKING:
    from acl.models import ACLBase


@dataclass
class BelongingRole:
    """This describes a Role that a User belongs to, and how it is reached.

    A User can belong to a Role through four paths (being a member or an
    administrator of it, either directly or through a Group). This aggregates
    all of them into a single entry per Role while keeping the provenance, so
    that callers can distinguish direct membership from an inherited one.
    """

    role: Role
    # True when the User is registered to the Role itself (not through a Group)
    is_direct: bool = False
    # True when any of the paths grants administrative privilege of the Role
    is_admin: bool = False
    # Groups that grant this Role to the User (empty when it's only direct)
    via_groups: list[Group] = field(default_factory=list)


class UserManager(BaseUserManager["User"]):
    def create_user(self, request_data: dict[str, Any], **kwargs: Any) -> "User":
        # username / email are required keys; callers (e.g. UserCreateSerializer)
        # validate them. Use direct indexing so a missing key surfaces a clear
        # KeyError instead of silently creating a user with an empty string.
        user = User(
            username=request_data["username"],
            email=request_data["email"],
            is_superuser=request_data.get("is_superuser", False),
            is_readonly=request_data.get("is_readonly", False),
            parent_user=request_data.get("parent_user"),
        )
        user.set_password(request_data.get("password"))
        user.save()

        return user


class User(AbstractUser):
    class AuthenticateType(models.IntegerChoices):
        AUTH_TYPE_LOCAL = 1 << 0, "AUTH_TYPE_LOCAL"
        AUTH_TYPE_LDAP = 1 << 1, "AUTH_TYPE_LDAP"

    objects = UserManager()  # type: ignore[assignment, misc]

    MAXIMUM_TOKEN_LIFETIME = 10**8
    TOKEN_LIFETIME = 86400

    authenticate_type = models.IntegerField(
        default=AuthenticateType.AUTH_TYPE_LOCAL, choices=AuthenticateType.choices
    )
    authorized_type = models.IntegerField(default=0)
    token_lifetime = models.IntegerField(default=TOKEN_LIFETIME)

    # This indicates co-users that have inferior permissions.
    parent_user = models.ForeignKey(
        "User", null=True, related_name="co_users", on_delete=models.SET_NULL
    )
    is_readonly = models.BooleanField(default=False)

    @property
    def airone_groups(self) -> "QuerySet[Group]":
        """
        This returns groups that current user just belongs to
        (not include hierarchical parent groups)
        """
        # Group subclasses django.contrib.auth.models.Group; django-stubs picks
        # up the parent Manager's generic, so we widen with ignore[return-value].
        return Group.objects.filter(
            id__in=[g.id for g in self.groups.all()],
            is_active=True,
        )

    # to make a polymorphism between the Group model
    @property
    def permissions(self) -> "models.Manager[Any]":
        return self.user_permissions

    @property
    def token(self) -> Token | None:
        return Token.objects.filter(user=self).first()

    def can_use_credentials_of(self, target: "User") -> bool:
        """Whether this user may read, reissue or extend the credentials of target.

        A parent user may use its co-users' credentials, unless doing so would lift
        the parent's own read-only restriction (e.g. the co-user was created before
        the parent became read-only).
        """
        if self.is_superuser or self.id == target.id:
            return True
        if target.parent_user_id != self.id:
            return False
        return not self.is_readonly or (target.is_readonly and not target.is_superuser)

    @property
    def can_reset_password(self) -> bool:
        """Whether this account may go through the password reset flow.

        Only an active local account with a real, usable password may be reset.
        Accounts without a local password (LDAP, SSO, imported and service
        users) are ineligible. Django's has_usable_password() reports an empty
        password as usable, hence the explicit emptiness check.
        """
        return (
            self.is_active
            and self.authenticate_type == User.AuthenticateType.AUTH_TYPE_LOCAL
            and bool(self.password)
            and self.has_usable_password()
        )

    def belonging_groups(self, is_direct_belonging: bool = False) -> Iterable[Group]:
        """This returns groups that include hierarchical superior groups"""

        def _scan_superior_groups(group: Group, parent_groups: list[Group]) -> None:
            if group.parent_group and group.parent_group not in parent_groups:
                parent_groups.append(group.parent_group)
                _scan_superior_groups(group.parent_group, parent_groups)

        if is_direct_belonging:
            return self.airone_groups
        else:
            parent_groups: list[Group] = []
            for group in self.airone_groups:
                _scan_superior_groups(group, parent_groups)

            return set(list(self.airone_groups) + parent_groups)

    def belonging_roles(self, is_direct_belonging: bool = False) -> list[BelongingRole]:
        """This returns active Roles that this user belongs to.

        Roles are collected from all the four paths (see BelongingRole) and
        aggregated into one entry per Role.

        * Params:
            - is_direct_belonging: when True, Roles that are reached only through
              hierarchical superior Groups are excluded. Roles that are registered
              to this user directly are always returned regardless of this value.
        """
        belonging: dict[int, BelongingRole] = {}

        def _register(role: Role, is_admin: bool, via_group: Group | None) -> None:
            info = belonging.setdefault(role.id, BelongingRole(role=role))
            info.is_admin = info.is_admin or is_admin
            if via_group is None:
                info.is_direct = True
            elif via_group.id not in [g.id for g in info.via_groups]:
                info.via_groups.append(via_group)

        for role in self.role.filter(is_active=True):
            _register(role, False, None)
        for role in self.admin_role.filter(is_active=True):
            _register(role, True, None)

        groups = {g.id: g for g in self.belonging_groups(is_direct_belonging)}
        if groups:
            # Resolve Roles of every belonging Group at once. Querying them per
            # Group would issue queries proportional to the number of Groups,
            # which matters because has_permission() calls this on a hot path.
            member_roles = Role.objects.filter(is_active=True, groups__id__in=groups.keys())
            for role in member_roles.prefetch_related("groups").distinct():
                for group in role.groups.all():
                    if group.id in groups:
                        _register(role, False, groups[group.id])

            admin_roles = Role.objects.filter(is_active=True, admin_groups__id__in=groups.keys())
            for role in admin_roles.prefetch_related("admin_groups").distinct():
                for group in role.admin_groups.all():
                    if group.id in groups:
                        _register(role, True, groups[group.id])

        return list(belonging.values())

    def has_permission(
        self,
        target_obj: "ACLBase",
        permission_level: ACLType | int | None,
        *,
        role_permissions: Callable[[], dict[str, int]] | None = None,
    ) -> bool:
        """Check the full ACL hierarchy, optionally using a request-local role snapshot."""
        # A bypass processing to rapidly return.
        # This condition is effective when the public objects are majority.
        if self.is_superuser:
            return True

        # This try-catch syntax is needed because the 'issubclass' may occur a
        # TypeError exception when permission_level is not object.
        try:
            if not isinstance(permission_level, ACLType):
                return False
        except TypeError:
            return False

        # This condition is effective when the number of read-only users is majority.
        if self.is_readonly and permission_level > ACLType.Readable:
            return False

        # doesn't permit, access to the children's objects are also not permitted.
        if (
            isinstance(target_obj, import_module("entry.models").Entry)
        ) and not self.has_permission(
            target_obj.schema, permission_level, role_permissions=role_permissions
        ):
            return False

        # This also checks Entity permission if object is EntityAttr
        if (
            isinstance(target_obj, import_module("entity.models").EntityAttr)
        ) and not self.has_permission(
            target_obj.parent_entity, permission_level, role_permissions=role_permissions
        ):
            return False

        # Check all superior object's permission if object is Attribute
        if (isinstance(target_obj, import_module("entry.models").Attribute)) and (
            not self.has_permission(
                target_obj.schema, permission_level, role_permissions=role_permissions
            )
            or not self.has_permission(
                target_obj.schema.parent_entity, permission_level, role_permissions=role_permissions
            )
            or not self.has_permission(
                target_obj.parent_entry, permission_level, role_permissions=role_permissions
            )
        ):
            return False

        # This check processing must be set after checking superior data structure's check
        if target_obj.is_public:
            return True

        # Checks that the default permission permits to access, or not
        if permission_level <= target_obj.default_permission:
            return True

        if role_permissions is not None:
            return permission_level.id <= role_permissions().get(str(target_obj.id), 0)

        # This checks Roles that this user and groups, which this user belongs to,
        # have permission of specified permission_level
        for belonging in self.belonging_roles():
            if belonging.role.is_permitted(target_obj, permission_level):
                return True

        return False

    def is_permitted_to_change(
        self,
        target_obj: "ACLBase",
        expected_permission: ACLType,
        will_be_public: bool,
        default_permission: int,
        acl_settings: list[dict[str, Any]],
    ) -> bool:
        """
        This checks specified permission settings have expected_permission for this user.

        * Params:
            - acl_settings[dict]: it must have following members
                - role [Role]: Role instance to set ACL
                - value [ACLType]: An ACLType value to set

        * Return value:
            - True: user has expected_permission
            - False: user doesn't have expected_permission

        * Use-case:
            This method is called only when ACL configuration is changed of it and decide
            whether current user has "expected" permission to the target_obj.
        """
        # These are obvious cases when current user has permission to operate target_obj
        if self.is_superuser or will_be_public or expected_permission <= default_permission:
            return True

        for acl_info in acl_settings:
            role = acl_info.get("role")
            if not (role and role.is_belonged_to(self)):
                return False

        # This checks there are any administrative roles that can control this object left
        def _tobe_admin(role: Role) -> bool:
            for r_info in acl_settings:
                if r_info["role"].id == role.id and r_info["value"] != ACLType.Full.id:
                    return False

            # This means specified "role" has full-control permission to the acl_obj
            return True

        admin_roles = Role.objects.filter(
            permissions__codename=f"{target_obj.id}.{ACLType.Full.id}"
        )
        if (
            len(
                [r for r in admin_roles if _tobe_admin(r)]
                + [r for r in acl_settings if r["value"] == ACLType.Full.id]
            )
            == 0
        ):
            return False

        return True

    def save(self, *args: Any, **kwargs: Any) -> None:
        """
        Override Model.save method of Django
        """
        max_users: int | None = settings.MAX_USERS
        if max_users and User.objects.count() >= max_users:
            raise RuntimeError("The number of users is over the limit")
        return super(User, self).save(*args, **kwargs)

    def delete(self) -> None:  # type: ignore[override]
        """
        Override Model.delete method of Django
        """
        self.is_active = False
        current_username: str = self.username
        self.username = f"{current_username}_deleted_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        current_email: str = self.email
        self.email = "deleted__%s" % (current_email)
        for social_auth in self.social_auth.all():  # type: ignore[attr-defined]
            social_auth.delete()
        self.save()

    # operations for registering History
    def seth_entity_add(self, target: "ACLBase") -> "History":
        return History.register(self, target, History.ADD_ENTITY)

    def seth_entity_mod(self, target: "ACLBase") -> "History":
        return History.register(self, target, History.MOD_ENTITY)

    def seth_entity_del(self, target: "ACLBase") -> "History":
        return History.register(self, target, History.DEL_ENTITY)

    def seth_entry_del(self, target: "ACLBase") -> "History":
        return History.register(self, target, History.DEL_ENTRY)


class History(models.Model):
    """
    These constants describe operations of History and bit-map construct following
    * The last 3-bits (0000xxx)[2]: describe operation flag
      - 001 : ADD
      - 010 : MOD
      - 100 : DEL
    * The last 4-bit or later (xxxx000)[2] describe operation target
      - 001 : Entity
      - 010 : EntityAttr
      - 100 : Entry
    """

    OP_ADD = 1 << 0
    OP_MOD = 1 << 1
    OP_DEL = 1 << 2

    TARGET_ENTITY = 1 << 3
    TARGET_ATTR = 1 << 4
    TARGET_ENTRY = 1 << 5

    ADD_ENTITY = OP_ADD + TARGET_ENTITY
    ADD_ATTR = OP_ADD + TARGET_ATTR
    MOD_ENTITY = OP_MOD + TARGET_ENTITY
    MOD_ATTR = OP_MOD + TARGET_ATTR
    DEL_ENTITY = OP_DEL + TARGET_ENTITY
    DEL_ATTR = OP_DEL + TARGET_ATTR
    DEL_ENTRY = OP_DEL + TARGET_ENTRY

    target_obj = models.ForeignKey(
        import_module("acl.models").ACLBase,
        related_name="referred_target_obj",
        on_delete=models.DO_NOTHING,
    )
    time = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(User, on_delete=models.DO_NOTHING)
    operation = models.IntegerField(default=0)
    text = models.CharField(max_length=512)
    is_detail = models.BooleanField(default=False)

    # This parameter is needed to record related operation histories
    details = models.ManyToManyField("History")  # type: ignore[var-annotated]

    def add_attr(self, target: "ACLBase", text: str = "") -> None:
        detail = History.register(
            target=target,
            operation=History.ADD_ATTR,
            user=self.user,
            text=text,
            is_detail=True,
        )
        self.details.add(detail)

    def mod_attr(self, target: "ACLBase", text: str = "") -> None:
        detail = History.register(
            target=target,
            operation=History.MOD_ATTR,
            user=self.user,
            text=text,
            is_detail=True,
        )
        self.details.add(detail)

    def del_attr(self, target: "ACLBase", text: str = "") -> None:
        detail = History.register(
            target=target,
            operation=History.DEL_ATTR,
            user=self.user,
            text=text,
            is_detail=True,
        )
        self.details.add(detail)

    def mod_entity(self, target: "ACLBase", text: str = "") -> None:
        detail = History.register(
            target=target,
            operation=History.MOD_ENTITY,
            user=self.user,
            text=text,
            is_detail=True,
        )
        self.details.add(detail)

    @classmethod
    def register(
        kls,
        user: "User",
        target: "ACLBase",
        operation: int,
        is_detail: bool = False,
        text: str = "",
    ) -> "History":
        if kls._type_check(target, operation):
            return kls.objects.create(
                target_obj=target,
                user=user,
                operation=operation,
                text=text,
                is_detail=is_detail,
            )
        else:
            raise TypeError("Couldn't register history '%s' because of invalid type" % str(target))

    @classmethod
    def _type_check(kls, target: "ACLBase", operation: int) -> bool:
        if (
            operation & kls.TARGET_ENTITY
            and isinstance(target, import_module("entity.models").Entity)
            or (
                operation & kls.TARGET_ATTR
                and isinstance(target, import_module("entity.models").EntityAttr)
            )
            or (
                operation & kls.TARGET_ENTRY
                and isinstance(target, import_module("entry.models").Entry)
            )
        ):
            return True
        else:
            return False
