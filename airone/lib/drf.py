import os
from collections import OrderedDict
from collections.abc import Mapping
from typing import IO, Any

import yaml
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers
from rest_framework.exceptions import APIException, ErrorDetail, ParseError, ValidationError
from rest_framework.parsers import BaseParser
from rest_framework.permissions import BasePermission
from rest_framework.renderers import BaseRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.serializer_helpers import ReturnDict, ReturnList
from rest_framework.views import APIView, exception_handler
from yaml import SafeDumper

from airone.lib.log import Logger
from common.lib.import_detector import UnknownImportFormatError, unwrap_envelope
from user.models import User

SafeDumper.add_representer(OrderedDict, yaml.representer.SafeRepresenter.represent_dict)
SafeDumper.add_representer(ReturnDict, yaml.representer.SafeRepresenter.represent_dict)
SafeDumper.add_representer(ReturnList, yaml.representer.SafeRepresenter.represent_list)


class YAMLParser(BaseParser):
    """
    Parses JSON-serialized data.
    """

    media_type = "application/yaml"

    def parse(
        self,
        stream: IO[bytes],
        media_type: str | None = None,
        parser_context: "Mapping[str, Any] | None" = None,
    ) -> dict[str, object]:
        """
        Parses the incoming bytestream as YAML and returns the resulting data.
        """
        parser_context = parser_context or {}
        encoding = parser_context.get("encoding", settings.DEFAULT_CHARSET)

        try:
            data = stream.read().decode(encoding)
            loaded: dict[str, object] = yaml.safe_load(data)
            return loaded
        except (ValueError, yaml.parser.ParserError, yaml.scanner.ScannerError) as exc:
            raise ParseError("YAML parse error - %s" % str(exc))


class EnvelopeYAMLParser(YAMLParser):
    """
    Parses an export file and returns only its payload, dropping the import_type envelope.

    Files without the envelope are returned unchanged.
    """

    def parse(
        self,
        stream: IO[bytes],
        media_type: str | None = None,
        parser_context: "Mapping[str, Any] | None" = None,
    ) -> Any:
        loaded = super().parse(stream, media_type, parser_context)
        try:
            _, payload = unwrap_envelope(loaded)
        except UnknownImportFormatError as exc:
            raise ParseError(str(exc))
        return payload


class YAMLRenderer(BaseRenderer):
    """
    Renders JSON-serialized data.
    """

    media_type = "application/yaml"
    format = "yaml"
    charset = "utf-8"

    def render(
        self,
        data: object,
        accepted_media_type: str | None = None,
        renderer_context: "Mapping[str, Any] | None" = None,
    ) -> str:
        return yaml.dump(
            data, Dumper=SafeDumper, stream=None, default_flow_style=False, allow_unicode=True
        )


# error codes:
# https://github.com/dmm-com/airone/wiki/(Blueprint)-AirOne-API-Error-code-mapping


class RequiredParameterError(ValidationError):
    default_code = "AE-113000"


class IncorrectTypeError(ValidationError):
    default_code = "AE-121000"


class ExceedLimitError(ValidationError):
    default_code = "AE-122000"


class DuplicatedObjectExistsError(ValidationError):
    default_code = "AE-220000"


class ObjectNotExistsError(ValidationError):
    default_code = "AE-230000"


class EntryIsNotEmptyError(ValidationError):
    default_code = "AE-240000"


class InvalidValueError(ValidationError):
    default_code = "AE-250000"


class FrequentImportError(ValidationError):
    default_code = "AE-260000"


class JobIsNotDoneError(ValidationError):
    default_code = "AE-270000"


class FileIsNotExistsError(ValidationError):
    default_code = "AE-280000"


class InvalidJobParameterError(ValidationError):
    """A job payload did not satisfy its operation parameter contract."""

    default_code = "AE-121000"


def _as_drf_validation_error(exc: PydanticValidationError) -> InvalidJobParameterError:
    """Translate pydantic field errors into the AirOne API error shape.

    Job parameter contracts (``job/params.py``) raise pydantic errors that the
    default DRF handler does not understand, which would turn a bad request
    into an HTTP 500.  Surface them as a 400 with the offending field path and
    an AirOne error code instead.
    """

    details: dict[str, list[ErrorDetail]] = {}
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ())) or "__root__"
        # A missing field keeps the "required parameter" code; every other
        # contract violation is reported as an incorrect type or value.
        code = "AE-113000" if error.get("type") == "missing" else "AE-121000"
        details.setdefault(location, []).append(
            ErrorDetail(error.get("msg", "Invalid value"), code=code)
        )
    return InvalidJobParameterError(details)


def custom_exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    # Pydantic contract violations are client errors, not server errors.
    if isinstance(exc, PydanticValidationError):
        exc = _as_drf_validation_error(exc)

    def _convert_error_code(detail: Any) -> Any:
        if isinstance(detail, list):
            return [_convert_error_code(item) for item in detail]

        if "code" not in detail:
            return {key: _convert_error_code(value) for key, value in detail.items()}

        if "AE-" in detail["code"]:
            return detail

        error_code = {
            # "django or drf error_code": "airone error_code"
            "authentication_failed": "AE-000000",
            "not_authenticated": "AE-000000",
            "unsupported_media_type": "AE-130000",
            "parse_error": "AE-140000",
            "required": "AE-113000",
            "invalid": "AE-121000",
            "incorrect_type": "AE-121000",
            "not_a_list": "AE-121000",
            "max_value": "AE-122000",
            "max_length": "AE-122000",
            "empty": "AE-123000",
            "permission_denied": "AE-210000",
            "does_not_exist": "AE-230000",
            "not_found": "AE-230000",
        }

        # Convert Django, DRF error codes to for AirOne
        airone_error_code = error_code.get(detail["code"])
        if not airone_error_code:
            airone_error_code = "AE-999999"  # unknown error
            Logger.warning("unknown error(%s) has occurred" % detail)

        detail["code"] = airone_error_code
        return detail

    # Call REST framework's default exception handler first,
    # to get the standard error response.
    response = exception_handler(exc, context)

    if response is not None:
        if isinstance(exc, APIException):
            response.data = exc.get_full_details()
        else:
            response.data = {
                "message": response.data["detail"],
                "code": response.data["detail"].code,
            }

        response.data = _convert_error_code(response.data)

    return response


class IsSuperuser(BasePermission):
    """
    Lets only superusers through. It is for operations that can rewrite any user,
    group or role, such as importing them.
    """

    def has_permission(self, request: Request, view: APIView) -> bool:
        return bool(request.user.is_authenticated and request.user.is_superuser)


class IsBatchUser(BasePermission):
    """Allow only active users listed in BATCH_AUTHORIZED_USER_IDS."""

    @staticmethod
    def is_authorized(user: User | AnonymousUser) -> bool:
        if not user.is_authenticated or not user.is_active:
            return False

        authorized_ids: set[int] = set()
        for value in os.environ.get("BATCH_AUTHORIZED_USER_IDS", "").split(","):
            value = value.strip()
            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            if not value.isascii() or not value.isdecimal():
                return False
            try:
                user_id = int(value)
            except ValueError:
                return False
            if user_id <= 0:
                return False
            authorized_ids.add(user_id)

        return user.pk in authorized_ids

    def has_permission(self, request: Request, view: APIView) -> bool:
        return self.is_authorized(request.user)


class AironeUserDefault(serializers.CurrentUserDefault):
    """
    It enables to get user from the custom field in the context.
    The original CurrentUserDefault fetches it from request context,
    so it fails if the context doesn't have request.
    """

    def __call__(self, serializer_field: serializers.Field[Any, Any, Any, Any]) -> User:
        if "_user" in serializer_field.context:
            user: User = serializer_field.context["_user"]
            return user

        result: User = super().__call__(serializer_field)
        return result


def get_bound_parent(
    field: serializers.Field[Any, Any, Any, Any],
) -> "serializers.BaseSerializer[Any] | None":
    """Return the serializer ``field`` is bound to, or None before bind().

    DRF assigns ``Field.parent = None`` in ``__init__`` and only sets the real parent
    in ``bind()``, but the stubs declare the attribute as always present. Reading it
    through this helper keeps the "not bound yet" case visible to the type checker.
    """
    parent: serializers.BaseSerializer[Any] | None = getattr(field, "parent", None)
    return parent
