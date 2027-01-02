import json
import logging
import re
from collections import Counter, defaultdict
from copy import deepcopy
from typing import TYPE_CHECKING, Any, cast

from django.db.models import OuterRef, Prefetch, Q, QuerySet, Subquery, prefetch_related_objects
from drf_spectacular.helpers import forced_singular_serializer
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import generics, status, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer

from airone.exceptions import ElasticsearchException
from airone.lib import custom_view
from airone.lib.acl import ACLReader, ACLType
from airone.lib.drf import (
    DuplicatedObjectExistsError,
    EnvelopeYAMLParser,
    IncorrectTypeError,
    InvalidValueError,
    ObjectNotExistsError,
    RequiredParameterError,
)
from airone.lib.elasticsearch import (
    ENTRY_NAME_SORT_TARGET,
    AdvancedSearchResultRecord,
    AdvancedSearchResultRecordAttr,
    AdvancedSearchResults,
    AttrHint,
    EntryHint,
    FilterKey,
)
from airone.lib.http import timestamped_filename
from airone.lib.multidb import db_readonly
from airone.lib.plugin_dispatch import PluginOverrideMixin
from airone.lib.text import normalize_search_text
from airone.lib.types import AttrType, is_sortable_attr_type
from api_v1.entry.serializer import EntrySearchChainSerializer
from entity.models import Entity, EntityAttr
from entry.api_v2.pagination import EntryReferralPagination
from entry.api_v2.serializers import (
    AdvancedSearchJoinAttrInfoList,
    AdvancedSearchResultExportSerializer,
    AdvancedSearchResultSerializer,
    AdvancedSearchSerializer,
    BulkRollbackCheckSerializer,
    BulkRollbackJobSerializer,
    BulkRollbackRequestSerializer,
    EntryAliasSerializer,
    EntryAttributeValueRestoreSerializer,
    EntryBaseSerializer,
    EntryBulkUpdateSerializer,
    EntryCopySerializer,
    EntryExportSerializer,
    EntryHistoryAttributeValueSerializer,
    EntryImportSerializer,
    EntryNetworkSearchResponseSerializer,
    EntryRetrieveSerializer,
    EntrySearchSerializer,
    EntrySelfHistoryRestoreSerializer,
    EntrySelfHistorySerializer,
    EntryUpdateSerializer,
    ExportTaskParams,
    GetEntryAttrReferralListSerializer,
    GetEntryAttrReferralSerializer,
    ItemRollbackSerializer,
    _make_display_attr_prefetch,
)
from entry.import_service import start_entry_import_jobs, start_entry_import_previews
from entry.models import AliasEntry, Attribute, AttributeValue, Entry
from entry.services import AdvancedSearchService
from entry.settings import CONFIG
from entry.settings import CONFIG as ENTRY_CONFIG
from group.models import Group
from isolation.models import IsolationParent
from job.api_v2.serializers import ImportPreviewJobsSerializer
from job.models import Job, JobOperation, JobStatus
from job.params import BulkEditParams, BulkEditRollbackParams
from role.models import Role

if TYPE_CHECKING:
    from user.models import User

logger = logging.getLogger(__name__)


class EntryAliasPermission(BasePermission):
    """Reserve/remove alias names only for users who can write the entry.

    ``create`` and ``bulk_create`` never reach object permissions, so the
    per-entry check for those actions lives in ``EntryAliasSerializer.validate``.
    """

    def has_permission(self, request: Request, view: Any) -> bool:
        user = cast("User", request.user)
        if view.action in ("create", "bulk_create"):
            return not user.is_readonly

        return True

    def has_object_permission(self, request: Request, view: Any, obj: AliasEntry) -> bool:
        user = cast("User", request.user)
        if view.action == "destroy":
            return not user.is_readonly and bool(user.has_permission(obj.entry, ACLType.Writable))

        return bool(user.has_permission(obj.entry, ACLType.Readable))


class EntryPermission(BasePermission):
    def has_object_permission(self, request: Request, view: Any, obj: Any) -> bool:
        user = cast("User", request.user)

        permisson = {
            "retrieve": ACLType.Readable,
            "update": ACLType.Writable,
            "destroy": ACLType.Writable,
            "restore": ACLType.Writable,
            "copy": ACLType.Writable,
            "list_histories": ACLType.Readable,
            "list_alias": ACLType.Readable,
            "list_self_histories": ACLType.Readable,
            "restore_self_history": ACLType.Writable,
        }

        if not user.has_permission(obj, permisson.get(view.action)):
            return False

        return True


class EntryAPI(PluginOverrideMixin, viewsets.ModelViewSet[Entry]):
    """Entry API ViewSet with plugin override support.

    Plugin overrides are automatically handled by PluginOverrideMixin.
    Configure overrides via BACKEND_PLUGIN_ENTITY_OVERRIDES environment variable.
    """

    queryset = Entry.objects.all()
    permission_classes = [IsAuthenticated & EntryPermission]
    pagination_class = LimitOffsetPagination

    def get_serializer_class(self) -> type[BaseSerializer[Any]]:
        serializer: dict[str, type[BaseSerializer[Any]]] = {
            "retrieve": EntryRetrieveSerializer,
            "update": EntryUpdateSerializer,
            "copy": EntryCopySerializer,
            "list_histories": EntryHistoryAttributeValueSerializer,
            "list_alias": EntryAliasSerializer,
            "list_self_histories": EntrySelfHistorySerializer,
            "restore_self_history": EntrySelfHistoryRestoreSerializer,
        }
        return serializer.get(self.action, EntryBaseSerializer)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        entry: Entry = self.get_object()
        response = self._dispatch_override(
            request, "retrieve", entry.schema.id, entry.schema, entry
        )
        if response is not None:
            return response

        serializer = self.get_serializer(entry)
        return Response(serializer.data)

    @extend_schema(request=EntryUpdateSerializer, responses={202: None})
    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        entry: Entry = self.get_object()
        response = self._dispatch_override(request, "update", entry.schema.id, entry.schema, entry)
        if response is not None:
            return response

        user = cast("User", request.user)

        serializer = EntryUpdateSerializer(
            instance=entry, data=request.data, context={"_user": user}
        )
        serializer.is_valid(raise_exception=True)

        # Mark the entry as being edited before dispatching the async job.
        # This keeps the ongoing-changes indicator visible while the worker
        # is unavailable or the job is waiting in the queue.
        entry.set_status(Entry.STATUS_EDITING)
        job = Job.new_edit_entry_v2(user, entry, params=request.data)
        job.run()

        return Response(status=status.HTTP_202_ACCEPTED)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        entry: Entry = self.get_object()
        response = self._dispatch_override(request, "delete", entry.schema.id, entry.schema, entry)
        if response is not None:
            return response

        if not entry.is_active:
            raise ObjectNotExistsError("specified entry has already been deleted")

        user = cast("User", request.user)

        if custom_view.is_custom("before_delete_entry_v2", entry.schema.name):
            custom_view.call_custom("before_delete_entry_v2", entry.schema.name, user, entry)

        job: Job = Job.new_delete_entry_v2(user, entry)
        job.run()

        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={201: None})
    def restore(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        entry: Entry = self.get_object()

        if entry.is_active:
            raise ObjectNotExistsError("specified entry has not deleted")

        # checks that a same name entry corresponding to the entity is existed, or not.
        if Entry.objects.filter(
            schema=entry.schema, name=re.sub(r"_deleted_[0-9_]*$", "", entry.name), is_active=True
        ).exists():
            raise DuplicatedObjectExistsError("specified entry has already exist other")

        if not entry.schema.is_available(re.sub(r"_deleted_[0-9_]*$", "", entry.name)):
            raise DuplicatedObjectExistsError("specified entry has already exist alias")

        user = cast("User", request.user)

        if custom_view.is_custom("before_restore_entry_v2", entry.schema.name):
            custom_view.call_custom("before_restore_entry_v2", entry.schema.name, user, entry)

        entry.set_status(Entry.STATUS_CREATING)

        # restore entry
        entry.restore(user=user)

        if custom_view.is_custom("after_restore_entry_v2", entry.schema.name):
            custom_view.call_custom("after_restore_entry_v2", entry.schema.name, user, entry)

        # remove status flag which is set before calling this
        entry.del_status(Entry.STATUS_CREATING)

        # Send notification to the webhook URL
        job_notify_event = Job.new_notify_create_entry(user, entry)
        job_notify_event.run()

        return Response({}, status=status.HTTP_201_CREATED)

    def copy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        src_entry: Entry = self.get_object()
        user = cast("User", request.user)

        if not src_entry.is_active:
            raise ObjectNotExistsError("specified entry is not active")

        # validate post parameter
        serializer = self.get_serializer(src_entry, data=request.data)
        serializer.is_valid(raise_exception=True)

        # TODO Conversion to support the old UI
        params = {
            "new_name_list": request.data["copy_entry_names"],
            "post_data": request.data,
        }

        # run copy job
        job = Job.new_copy(user, src_entry, text="Preparing to copy entry", params=params)
        job.run()

        return Response({}, status=status.HTTP_200_OK)

    @extend_schema(responses=EntryAliasSerializer(many=True))
    def list_alias(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        entry: Entry = self.get_object()

        self.queryset = AliasEntry.objects.filter(  # type: ignore[assignment]
            entry=entry, entry__is_active=True
        )

        return super().list(request, *args, **kwargs)

    @extend_schema(responses=EntryHistoryAttributeValueSerializer(many=True))
    def list_histories(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        user = cast("User", self.request.user)
        entry: Entry = self.get_object()

        # check permission for attribute
        target_attrs = []
        for attr in entry.attrs.filter(schema__is_active=True):
            if user.has_permission(attr, ACLType.Readable):
                target_attrs.append(attr)

        # If any of the currently-visible attrs has a display_attr configured,
        # extend the prefetch chain so `_resolve_display_label` never falls
        # through to per-row DB queries in the history serializer.
        display_attr_names: set[str] = {
            a.schema.display_attr for a in target_attrs if a.schema.display_attr
        }
        display_prefetches: list[Prefetch[Any]] = []
        data_array_extra: list[Prefetch[Any]] = []
        if display_attr_names:
            display_prefetches.append(_make_display_attr_prefetch(display_attr_names))
            data_array_extra.append(_make_display_attr_prefetch(display_attr_names))

        self.queryset = (
            AttributeValue.objects.filter(  # type: ignore[assignment]
                parent_attr__in=target_attrs,
                parent_attrv__isnull=True,
            )
            .order_by("-created_time")
            .select_related(
                "parent_attr__schema", "created_user", "referral", "referral__entry__schema"
            )
            .prefetch_related(
                Prefetch(
                    "data_array",
                    queryset=AttributeValue.objects.select_related(
                        "referral__entry__schema"
                    ).prefetch_related(*data_array_extra),
                ),
                *display_prefetches,
            )
        )

        return super().list(request, *args, **kwargs)

    @extend_schema(responses=EntrySelfHistorySerializer(many=True))
    def list_self_histories(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """List entry self history records"""
        entry: Entry = self.get_object()

        # Keep the initial/baseline row and display later rows only when the
        # entry name differs from the immediately preceding state. The initial
        # row has no preceding history row, so filtering out NULL previous_name
        # would incorrectly hide it.
        history_model = entry.history.model
        previous_name = (
            history_model.objects.filter(
                id=OuterRef("id"),
                history_date__lt=OuterRef("history_date"),
            )
            .order_by("-history_date", "-history_id")
            .values("name")[:1]
        )
        self.queryset = (
            entry.history.all()
            .annotate(previous_name=Subquery(previous_name))
            .filter(Q(previous_name__isnull=True) | ~Q(name=Subquery(previous_name)))
            .order_by("-history_date")
            .select_related("history_user")
        )

        return super().list(request, *args, **kwargs)

    @extend_schema(request=EntrySelfHistoryRestoreSerializer)
    def restore_self_history(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Restore entry to a previous state from history"""
        entry: Entry = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        history_id = serializer.validated_data["history_id"]

        # Find the historical record
        try:
            historical_record = entry.history.get(history_id=history_id)
        except entry.history.model.DoesNotExist:
            raise ObjectNotExistsError("指定された履歴が見つかりません")

        # Update entry name to the historical value
        old_name = entry.name
        entry.name = historical_record.name

        # Check if name is available (not used by other active entries or aliases)
        if entry.name != old_name:
            if (
                Entry.objects.filter(schema=entry.schema, name=entry.name, is_active=True)
                .exclude(id=entry.id)
                .exists()
            ):
                raise DuplicatedObjectExistsError(
                    f"エントリ名 '{entry.name}' は既に使用されています"
                )

            if not entry.schema.is_available(entry.name):
                raise DuplicatedObjectExistsError(
                    f"エントリ名 '{entry.name}' はエイリアスで使用されています"
                )

        entry.save()

        return Response(
            {
                "message": f"エントリ名を '{historical_record.name}' に復旧しました",
                "restored_name": historical_record.name,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    parameters=[
        OpenApiParameter("query", OpenApiTypes.STR, OpenApiParameter.QUERY),
        OpenApiParameter("limit", OpenApiTypes.INT, OpenApiParameter.QUERY),
        OpenApiParameter("offset", OpenApiTypes.INT, OpenApiParameter.QUERY),
    ],
)
class searchAPI(viewsets.ReadOnlyModelViewSet[Any]):
    serializer_class = EntrySearchSerializer

    def get_queryset(self) -> list[Any]:  # type: ignore[override]  # ES results, not a QuerySet
        queryset: list[Any] = []
        query = self.request.query_params.get("query", None)

        if not query:
            return queryset

        try:
            offset = max(int(self.request.query_params.get("offset", "0")), 0)
        except ValueError:
            offset = 0
        try:
            requested_limit = int(
                self.request.query_params.get("limit", str(ENTRY_CONFIG.MAX_SEARCH_ENTRIES))
            )
        except ValueError:
            requested_limit = ENTRY_CONFIG.MAX_SEARCH_ENTRIES
        limit = min(max(requested_limit, 1), ENTRY_CONFIG.MAX_SEARCH_ENTRIES + 1)
        results = AdvancedSearchService.search_entries_for_simple(
            query,
            limit=limit,
            offset=offset,
        )

        # Elasticsearch does not store the requesting user's ACL. Drop hits whose
        # model or item the user cannot read. Filtering happens after offset/limit
        # are applied, so a page may hold fewer items than requested.
        reader = ACLReader(cast("User", self.request.user))
        entries = Entry.objects.filter(
            id__in=[int(result["id"]) for result in results["ret_values"]],
            is_active=True,
            schema__is_active=True,
        ).select_related("schema")
        readable_schemas: dict[int, bool] = {}
        readable_ids: set[int] = set()
        for entry in entries:
            if entry.schema_id not in readable_schemas:
                readable_schemas[entry.schema_id] = reader.has_permission(
                    entry.schema, ACLType.Readable
                )
            if readable_schemas[entry.schema_id] and reader.has_permission(entry, ACLType.Readable):
                readable_ids.add(entry.id)

        return [result for result in results["ret_values"] if int(result["id"]) in readable_ids]


class EntryNetworkSearchAPI(generics.GenericAPIView[Any]):
    serializer_class = EntryNetworkSearchResponseSerializer

    @extend_schema(
        operation_id="entry_api_v2_search_attribute_matches_list",
        parameters=[
            OpenApiParameter("query", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True),
            OpenApiParameter("limit", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("offset", OpenApiTypes.INT, OpenApiParameter.QUERY),
        ],
        responses=EntryNetworkSearchResponseSerializer,
    )
    def get(self, request: Request) -> Response:
        query = request.query_params.get("query", "")
        try:
            offset = max(int(request.query_params.get("offset", "0")), 0)
        except ValueError:
            offset = 0
        try:
            page_size = int(request.query_params.get("limit", str(ENTRY_CONFIG.MAX_SEARCH_ENTRIES)))
        except ValueError:
            page_size = ENTRY_CONFIG.MAX_SEARCH_ENTRIES
        page_size = min(max(page_size, 1), ENTRY_CONFIG.MAX_SEARCH_ENTRIES)

        results = (
            AdvancedSearchService.search_entries_for_simple(
                query,
                limit=page_size + 1,
                offset=offset,
                include_matches=True,
            )
            if query
            else {"ret_count": 0, "ret_values": []}
        )

        total_hits = results["ret_count"]
        has_more = len(results["ret_values"]) > page_size
        entries_to_check = results["ret_values"][:page_size]
        user = cast("User", request.user)

        # Elasticsearch does not store the requesting user's ACL. Check both
        # entry and attribute permissions before returning matched values.
        entries = {
            entry.id: entry
            for entry in Entry.objects.filter(
                id__in=[int(result["id"]) for result in entries_to_check],
                is_active=True,
                schema__is_active=True,
            ).select_related("schema")
        }
        attrs = {
            (attr.parent_entry_id, attr.schema.name): attr
            for attr in Attribute.objects.filter(
                parent_entry_id__in=entries,
                is_active=True,
                schema__is_active=True,
            ).select_related("schema")
        }
        readable_results = []
        for result in entries_to_check:
            entry = entries.get(int(result["id"]))
            if entry is None or not (
                user.has_permission(entry.schema, ACLType.Readable)
                and user.has_permission(entry, ACLType.Readable)
            ):
                continue
            result["matches"] = [
                match
                for match in result.get("matches", [])
                if (attr := attrs.get((entry.id, match["name"]))) is not None
                and user.has_permission(attr.schema, ACLType.Readable)
                and user.has_permission(attr, ACLType.Readable)
            ]
            readable_results.append(result)

        response_data = {
            "results": readable_results,
            "has_more": has_more,
            "total_hits": total_hits,
        }
        return Response(self.get_serializer(response_data).data)


@db_readonly
class AdvancedSearchAPI(generics.GenericAPIView[Any]):
    serializer_class = AdvancedSearchSerializer
    """
    NOTE for now it's just copied from /api/v1/entry/search, but it should be
    rewritten with DRF components.

    Join Attrs implementation notes:
    - Pagination is applied at root level first, then join & filter operations
    - This may result in fewer items than requested limit
    - Each join triggers a new ES query (N+1 pattern)
    """

    @extend_schema(
        request=AdvancedSearchSerializer,
        responses=AdvancedSearchResultSerializer,
    )
    def post(self, request: Request) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = cast("User", request.user)

        hint_entry = serializer.validated_data.get("hint_entry")
        if hint_entry and (hint_entry.get("filter_key") is not None or hint_entry.get("keyword")):
            hint_entry = EntryHint(
                keyword=hint_entry.get("keyword"),
                filter_key=hint_entry.get("filter_key"),
            )

        hint_entities = serializer.validated_data["entities"]
        hint_attrs = [
            AttrHint(
                name=x["name"],
                keyword=x.get("keyword"),
                filter_key=x.get("filter_key"),
                exact_match=x.get("exact_match"),
            )
            for x in serializer.validated_data["attrinfo"]
        ]
        hint_referral = serializer.validated_data.get("referral_name")
        has_referral = serializer.validated_data.get("has_referral")
        is_output_all = serializer.validated_data["is_output_all"]
        is_all_entities = serializer.validated_data["is_all_entities"]
        entry_limit = serializer.validated_data["entry_limit"]
        entry_offset = serializer.validated_data["entry_offset"]
        join_attrs = AdvancedSearchJoinAttrInfoList.model_validate(
            serializer.validated_data.get("join_attrs", [])
        ).root
        exclude_referrals = serializer.validated_data["exclude_referrals"]
        include_referrals = serializer.validated_data["include_referrals"]

        if not has_referral:
            hint_referral = None

        if is_all_entities:
            attr_names = [x.name for x in hint_attrs]
            hint_entities = list(
                EntityAttr.objects.filter(
                    name__in=attr_names, is_active=True, parent_entity__is_active=True
                )
                .order_by("parent_entity__name")
                .values_list("parent_entity__id", flat=True)
                .distinct()
            )
            if not hint_entities:
                return Response("Invalid value for attribute parameter", status=400)

        hint_entity_ids = []
        for hint_entity in hint_entities:
            entity = None
            if isinstance(hint_entity, int):
                entity = Entity.objects.filter(id=hint_entity, is_active=True).first()
            elif isinstance(hint_entity, str):
                if hint_entity.isnumeric():
                    entity = Entity.objects.filter(
                        Q(id=hint_entity) | Q(name=hint_entity), Q(is_active=True)
                    ).first()
                else:
                    entity = Entity.objects.filter(name=hint_entity, is_active=True).first()

            if entity and user.has_permission(entity, ACLType.Readable):
                hint_entity_ids.append(entity.id)

        search_entity_ids = [str(entity_id) for entity_id in hint_entity_ids]

        # Validate sort parameter.
        sort_input = serializer.validated_data.get("sort")
        sort_target_attrname: str | None = None
        sort_order: str = "asc"
        sort_target_attr_type: int | None = None
        if sort_input:
            sort_target_attrname = sort_input["target_attrname"]
            sort_order = sort_input.get("order", "asc")
            if sort_target_attrname != ENTRY_NAME_SORT_TARGET:
                if sort_target_attrname not in [a.name for a in hint_attrs]:
                    return Response("sort target_attrname is not included in attrinfo", status=400)
                matching_attr_types = set(
                    EntityAttr.objects.filter(
                        parent_entity_id__in=hint_entity_ids,
                        name=sort_target_attrname,
                        is_active=True,
                    ).values_list("type", flat=True)
                )
                if not matching_attr_types:
                    return Response("sort target attribute not found", status=400)
                if len(matching_attr_types) > 1:
                    return Response(
                        "sort target has inconsistent attribute types across entities",
                        status=400,
                    )
                attr_type = matching_attr_types.pop()
                if not is_sortable_attr_type(attr_type):
                    return Response("sort target attribute type is not sortable", status=400)
                sort_target_attr_type = attr_type

        if not join_attrs:
            resp = AdvancedSearchService.search_entries(
                user,
                search_entity_ids,
                hint_attrs,
                entry_limit,
                None,  # don't use in APIv2
                hint_referral,
                is_output_all,
                offset=entry_offset,
                hint_entry=hint_entry,
                allow_missing_attributes=True,
                exclude_referrals=exclude_referrals,
                include_referrals=include_referrals,
                sort_target_attrname=sort_target_attrname,
                sort_order=sort_order,
                sort_target_attr_type=sort_target_attr_type,
            )
            total_count = deepcopy(resp.ret_count)
            resp = AdvancedSearchService.apply_join_attrs(
                user, resp, join_attrs, expand_arrays=False
            )
        else:
            # Join filters are applied after the initial ES search. Continue
            # scanning candidates until the requested page is full.
            joined_values: list[AdvancedSearchResultRecord] = []
            candidate_offset = 0
            target_end = entry_offset + entry_limit
            total_count = 0
            exhausted = False
            while len(joined_values) < target_end:
                candidate_resp = AdvancedSearchService.search_entries(
                    user,
                    search_entity_ids,
                    hint_attrs,
                    entry_limit,
                    None,
                    hint_referral,
                    is_output_all,
                    offset=candidate_offset,
                    hint_entry=hint_entry,
                    allow_missing_attributes=True,
                    exclude_referrals=exclude_referrals,
                    include_referrals=include_referrals,
                    sort_target_attrname=sort_target_attrname,
                    sort_order=sort_order,
                    sort_target_attr_type=sort_target_attr_type,
                )
                total_count = candidate_resp.ret_count
                if not candidate_resp.ret_values:
                    exhausted = True
                    break
                joined_resp = AdvancedSearchService.apply_join_attrs(
                    user, candidate_resp, join_attrs, expand_arrays=False
                )
                joined_values.extend(joined_resp.ret_values)
                candidate_count = len(candidate_resp.ret_values)
                candidate_offset += candidate_count
                if candidate_count < entry_limit:
                    exhausted = True
                    break

            if exhausted:
                total_count = len(joined_values)
            page_values = joined_values[entry_offset : entry_offset + entry_limit]
            resp = AdvancedSearchResults(
                ret_count=len(page_values),
                ret_values=page_values,
            )

        # convert field values to fit entry retrieve API data type, as a workaround.
        # FIXME should be replaced with DRF serializer etc
        def convert_attr(attr: AdvancedSearchResultRecordAttr) -> AdvancedSearchResultRecordAttr:
            def _get_typed_value(type: int) -> str:
                if type & AttrType._ARRAY:
                    if type & AttrType.STRING:
                        return "as_array_string"
                    elif type & AttrType._NAMED:
                        return "as_array_named_object"
                    elif type & AttrType.OBJECT:
                        return "as_array_object"
                    elif type & AttrType.GROUP:
                        return "as_array_group"
                    elif type & AttrType.ROLE:
                        return "as_array_role"
                    elif type & AttrType.NUMBER:
                        return "as_array_number"
                    elif type & AttrType.SELECT:
                        return "as_multi_select"
                elif type & AttrType.STRING or type & AttrType.TEXT:
                    return "as_string"
                elif type & AttrType.NUMBER:
                    return "as_number"
                elif type & AttrType._NAMED:
                    return "as_named_object"
                elif type & AttrType.OBJECT:
                    return "as_object"
                elif type & AttrType.BOOLEAN:
                    return "as_boolean"
                elif type & AttrType.DATE:
                    return "as_string"
                elif type & AttrType.GROUP:
                    return "as_group"
                elif type & AttrType.ROLE:
                    return "as_role"
                elif type & AttrType.DATETIME:
                    return "as_string"
                elif type & AttrType.SELECT:
                    return "as_select"
                raise IncorrectTypeError(f"unexpected type: {type}")

            # An attribute the user cannot read carries no value, and a placeholder
            # would not fit the type that clients expect of each attribute type.
            if "value" not in attr:
                return {"is_readable": attr["is_readable"], "type": attr["type"], "value": None}

            converted: AdvancedSearchResultRecordAttr = {
                "is_readable": attr["is_readable"],
                "type": attr["type"],
                "value": {
                    _get_typed_value(attr["type"]): attr["value"],
                },
            }

            # "asString" is a string type and does not allow None
            if (
                _get_typed_value(attr["type"]) == "as_string"
                and converted["value"]["as_string"] is None
            ):
                converted["value"]["as_string"] = ""

            # "asNamedObject", "as_array_named_object" converts types
            if _get_typed_value(attr["type"]) == "as_named_object":
                value = converted["value"]["as_named_object"]
                converted["value"]["as_named_object"] = {
                    "name": list(value.keys())[0],
                    "object": list(value.values())[0],
                }

            if _get_typed_value(attr["type"]) == "as_array_named_object":
                values = converted["value"]["as_array_named_object"]
                converted["value"]["as_array_named_object"] = [
                    {
                        "name": list(value.keys())[0],
                        "object": list(value.values())[0],
                    }
                    for value in values
                ]

            return converted

        readable_entity_ids = {entry.entity["id"] for entry in resp.ret_values if entry.is_readable}
        attrs_by_entity: dict[int, dict[str, AdvancedSearchResultRecordAttr]] = defaultdict(dict)
        if readable_entity_ids and (is_output_all or hint_attrs):
            entity_attrs = EntityAttr.objects.filter(
                parent_entity_id__in=readable_entity_ids, is_active=True
            ).select_related("parent_entity")
            if not is_output_all:
                entity_attrs = entity_attrs.filter(name__in=[attr.name for attr in hint_attrs])

            for attr in entity_attrs:
                attrs_by_entity[attr.parent_entity_id][attr.name] = {
                    "type": attr.type,
                    "is_readable": user.has_permission(attr, ACLType.Readable),
                    "value": None,
                }

        for entry in resp.ret_values:
            entry.attrs = {name: convert_attr(attr) for name, attr in entry.attrs.items()}
            if entry.is_readable:
                for name, result_attr in attrs_by_entity.get(entry.entity["id"], {}).items():
                    entry.attrs.setdefault(name, result_attr)
            entry.joined_attrs = {
                name: {"values": [convert_attr(attr) for attr in attrs["values"]]}
                for name, attrs in entry.joined_attrs.items()
            }

        serializer = AdvancedSearchResultSerializer(
            data={
                "count": resp.ret_count,
                "values": [x.model_dump() for x in resp.ret_values],
                "total_count": total_count,
            }
        )

        # TODO validate response data strictly, like below.
        # it'll fail because the data format will be different with EntryAttributeValueSerializer
        # serializer.is_valid(raise_exception=True)
        # return Response(serializer.validated_data)

        return Response(serializer.initial_data)


@db_readonly
class AdvancedSearchChainAPI(generics.GenericAPIView[Any]):
    serializer_class = EntrySearchChainSerializer
    """
    NOTE For now, it's just copied from /api/v1/entry/search_chain.
    And the AttributeValue is missing from the response.
    """

    @extend_schema(
        request=EntrySearchChainSerializer,
        responses=EntryBaseSerializer(many=True),
    )
    def post(self, request: Request) -> Response:
        serializer = EntrySearchChainSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            (_, ret_data) = serializer.search_entries(request.user)
        except ElasticsearchException:
            return Response(
                {
                    "reason": (
                        "Data overflow was happened. Please narrow down intermediate conditions"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        entries = Entry.objects.filter(id__in=[x["id"] for x in ret_data])

        return Response(EntryBaseSerializer(entries, many=True).data)


class AdvancedSearchResultAPI(generics.GenericAPIView[Any]):
    serializer_class = AdvancedSearchResultExportSerializer

    def post(self, request: Request) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.validated_data)


@extend_schema(
    parameters=[
        OpenApiParameter("keyword", OpenApiTypes.STR, OpenApiParameter.QUERY),
    ],
)
class EntryReferralAPI(viewsets.ReadOnlyModelViewSet[Entry]):
    serializer_class = EntryBaseSerializer
    pagination_class = EntryReferralPagination

    def get_queryset(self) -> QuerySet[Entry, Entry]:
        entry_id = self.kwargs["pk"]
        keyword = self.request.query_params.get("keyword", None)

        entry = Entry.objects.filter(pk=entry_id).first()
        if not entry:
            return Entry.objects.none()

        ids = AttributeValue.objects.filter(
            Q(referral=entry, is_latest=True) | Q(referral=entry, parent_attrv__is_latest=True)
        ).values_list("parent_attr__parent_entry", flat=True)

        # if entity_name param exists, add schema name to reduce filter execution time
        query = Q(pk__in=ids, is_active=True)
        if keyword:
            query &= Q(name__iregex=r"%s" % keyword)

        return Entry.objects.filter(query).select_related("schema")


class EntryExportAPI(generics.GenericAPIView[Any]):
    serializer_class = EntryExportSerializer

    def post(self, request: Request, entity_id: int) -> Response:
        user = cast("User", request.user)

        if not Entity.objects.filter(id=entity_id).exists():
            return Response(
                "Failed to get entity of specified id", status=status.HTTP_400_BAD_REQUEST
            )

        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                "Parameters in post body is invalid", status=status.HTTP_400_BAD_REQUEST
            )

        job_params = ExportTaskParams(
            export_format=serializer.validated_data["format"],
            target_id=entity_id,
            join_attrs=serializer.validated_data.get("join_attrs", []),
        )

        # check whether same job is sent
        job_status_not_finished = [JobStatus.PREPARING, JobStatus.PROCESSING]
        if (
            Job.get_job_with_params(
                user,
                JobOperation.EXPORT_ENTRY_V2,
                job_params.model_dump(mode="json"),
            )
            .filter(status__in=job_status_not_finished)
            .exists()
        ):
            return Response(
                "Same export processing is under execution", status=status.HTTP_400_BAD_REQUEST
            )

        entity = Entity.objects.get(id=entity_id)
        if not user.has_permission(entity, ACLType.Readable):
            return Response(
                'Permission denied to _value "%s"' % entity.name, status=status.HTTP_400_BAD_REQUEST
            )

        # create a job to export search result and run it
        job = Job.new_export_v2(
            user,
            target=entity,
            text=timestamped_filename("entry_%s.%s" % (entity.name, str(job_params.export_format))),
            params=job_params.model_dump(mode="json"),
        )
        job.run()

        return Response(
            {"result": "Succeed in registering export processing. " + "Please check Job list."},
            status=status.HTTP_200_OK,
        )


class EntryAttrReferralsAPI(viewsets.ReadOnlyModelViewSet[Any]):
    serializer_class = GetEntryAttrReferralSerializer

    def _resolve_entity_attr(self) -> EntityAttr:
        # DRF calls both get_serializer_context() and get_queryset() per
        # request; cache the resolved EntityAttr on self to avoid a duplicate
        # Attribute + EntityAttr lookup on every autocomplete keystroke.
        cached: EntityAttr | None = getattr(self, "_entity_attr_cache", None)
        if cached is not None:
            return cached
        attr_id = self.kwargs["attr_id"]
        attr = Attribute.objects.filter(id=attr_id).first()
        entity_attr: EntityAttr | None
        if attr:
            entity_attr = attr.schema
        else:
            entity_attr = EntityAttr.objects.filter(id=attr_id).first()
        if not entity_attr:
            raise NotFound(f"not found matched attribute or entity attr: {attr_id}")
        self._entity_attr_cache = entity_attr
        return entity_attr

    def get_serializer_context(self) -> dict[str, Any]:
        context = dict(super().get_serializer_context())
        # Skip resolution for actions like get_schema where kwargs is empty.
        if "attr_id" in self.kwargs:
            entity_attr = self._resolve_entity_attr()
            if entity_attr.type & AttrType.OBJECT:
                context["display_attr_name"] = entity_attr.display_attr
        return context

    def get_queryset(self) -> QuerySet[Any]:
        keyword = self.request.query_params.get("keyword", None)
        entity_attr = self._resolve_entity_attr()

        conditions = {"is_active": True}
        normalized_keyword: str | None = None
        if keyword:
            normalized_keyword = normalize_search_text(keyword)

        # TODO support natural sort?
        if entity_attr.type & AttrType.OBJECT:
            user = cast("User", self.request.user)
            referral_models = list(entity_attr.referral.all())
            readable_model_ids = {
                model.id
                for model in referral_models
                if user.has_permission(model, ACLType.Readable)
            }
            self._has_restricted_items = len(readable_model_ids) != len(referral_models)
            candidates = Entry.objects.filter(
                **conditions, schema_id__in=readable_model_ids
            ).order_by("name")
            entries = self._collect_readable_entries(
                candidates, normalized_keyword, entity_attr.parent_entity
            )
            # Resolve display_label only for the few entries that are returned
            if entity_attr.display_attr:
                display_attrv_prefetch = Prefetch(
                    "values",
                    queryset=AttributeValue.objects.filter(is_latest=True).select_related(
                        "referral__entry__schema"
                    ),
                    to_attr="_display_attrv_list",
                )
                display_attr_prefetch = Prefetch(
                    "attrs",
                    queryset=Attribute.objects.filter(
                        is_active=True, schema__name=entity_attr.display_attr
                    )
                    .select_related("schema__parent_entity", "parent_entry__schema")
                    .prefetch_related(display_attrv_prefetch),
                    to_attr="_display_attr_list",
                )
                prefetch_related_objects(entries, display_attr_prefetch)
            return cast(QuerySet[Any], entries)
        elif entity_attr.type & AttrType.GROUP:
            groups: list[Group] = cast(
                list[Group], list(Group.objects.filter(**conditions).order_by("name"))
            )
            if keyword:
                assert normalized_keyword is not None
                groups = [
                    group
                    for group in groups
                    if normalized_keyword in normalize_search_text(group.name)
                ]
            return cast(QuerySet[Any], groups[: CONFIG.MAX_LIST_REFERRALS])
        elif entity_attr.type & AttrType.ROLE:
            roles = list(Role.objects.filter(**conditions).order_by("name"))
            if keyword:
                assert normalized_keyword is not None
                roles = [
                    role for role in roles if normalized_keyword in normalize_search_text(role.name)
                ]
            return cast(QuerySet[Any], roles[: CONFIG.MAX_LIST_REFERRALS])
        else:
            raise IncorrectTypeError(f"unsupported attr type: {entity_attr.type}")

    def _collect_readable_entries(
        self,
        candidates: QuerySet[Entry],
        normalized_keyword: str | None,
        requesting_entity: Entity,
    ) -> list[Entry]:
        """Returns up to MAX_LIST_REFERRALS readable entries, scanning in name order.

        Only (id, name) is loaded while scanning. Entries are loaded, isolation-checked and
        permission-checked in batches, and scanning stops once the limit is reached, so the
        cost follows the number of scanned entries instead of the size of the referred model.
        """
        user = cast("User", self.request.user)
        reader = ACLReader(user)
        limit = CONFIG.MAX_LIST_REFERRALS
        result: list[Entry] = []
        batch: list[int] = []

        for entry_id, name in candidates.values_list("id", "name").iterator():
            if normalized_keyword is not None and normalized_keyword not in (
                normalize_search_text(name)
            ):
                continue
            batch.append(entry_id)
            if len(batch) == limit:
                result.extend(self._readable_entries_in_batch(batch, requesting_entity, reader))
                batch = []
                if len(result) >= limit:
                    return result[:limit]

        if batch:
            result.extend(self._readable_entries_in_batch(batch, requesting_entity, reader))
        return result[:limit]

    def _readable_entries_in_batch(
        self, entry_ids: list[int], requesting_entity: Entity, reader: ACLReader
    ) -> list[Entry]:
        entries_by_id = {
            entry.id: entry
            for entry in Entry.objects.filter(id__in=entry_ids).select_related("schema")
        }
        ordered = [entries_by_id[entry_id] for entry_id in entry_ids if entry_id in entries_by_id]
        isolated_ids = IsolationParent.get_isolated_entry_ids(
            Entry.objects.filter(id__in=entry_ids), requesting_entity
        )

        readable: list[Entry] = []
        for entry in ordered:
            if entry.id in isolated_ids:
                continue
            if not reader.has_permission(entry, ACLType.Readable):
                self._has_restricted_items = True
                continue
            readable.append(entry)
        return readable

    @extend_schema(
        methods=["GET"],
        parameters=[
            OpenApiParameter("keyword", OpenApiTypes.STR, OpenApiParameter.QUERY),
        ],
        responses={
            200: OpenApiResponse(
                response=forced_singular_serializer(  # type: ignore[no-untyped-call]
                    GetEntryAttrReferralListSerializer
                ),
            ),
        },
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response(
            {
                "has_restricted_items": getattr(self, "_has_restricted_items", False),
                "results": serializer.data,
            }
        )


class EntryImportAPI(generics.GenericAPIView[Entity]):
    parser_classes = [EnvelopeYAMLParser]
    serializer_class = EntryImportSerializer

    def get_queryset(self) -> QuerySet[Entity]:
        import_data = cast("list[dict[str, Any]]", self.request.data)
        entity_names = [d["entity"] for d in import_data]
        return Entity.objects.filter(name__in=entity_names, is_active=True)

    @extend_schema(
        parameters=[
            OpenApiParameter("force", OpenApiTypes.BOOL, OpenApiParameter.QUERY, default=False),
            OpenApiParameter(
                "preview_job_id",
                OpenApiTypes.INT,
                OpenApiParameter.QUERY,
                description=(
                    "The preview this import was approved from. Items changed by "
                    "someone else since then are left alone and reported."
                ),
            ),
        ],
        responses={
            200: None,
        },
    )
    def post(self, request: Request) -> Response:
        user = cast("User", request.user)
        if user.is_readonly:
            return Response(status=status.HTTP_403_FORBIDDEN)

        preview_job_id = _preview_job_id_param(request)
        serializer = EntryImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        job_ids, error_list = start_entry_import_jobs(
            user,
            serializer.validated_data,
            force=request.query_params.get("force", "") in ["true", "True"],
            preview_job_id=preview_job_id,
        )

        return Response(
            {"result": {"job_ids": job_ids, "error": error_list}}, status=status.HTTP_200_OK
        )


def _preview_job_id_param(request: Request) -> int | None:
    """Read the approved preview's job id, or None when the import has no preview.

    A query parameter is whatever the client sent, so it is checked here rather
    than handed to int() where a typo would surface as a server error.
    """
    raw = request.query_params.get("preview_job_id")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise InvalidValueError("'preview_job_id' must be an integer")


class EntryImportPreviewAPI(generics.GenericAPIView[Any]):
    """Start a job that reports what an item import file would change.

    Nothing is written: applying an item import also reindexes Elasticsearch and
    queues webhook and trigger jobs, so the preview runs the import's decisions
    (the same serializers, the same change detection) and stops before the write.

    One job is started per model in the file, mirroring the import itself. The
    preview is optional -- posting to ``EntryImportAPI`` imports straight away.
    """

    parser_classes = [EnvelopeYAMLParser]
    serializer_class = ImportPreviewJobsSerializer

    @extend_schema(
        request=EntryImportSerializer,
        responses={202: ImportPreviewJobsSerializer},
    )
    def post(self, request: Request) -> Response:
        user = cast("User", request.user)
        if user.is_readonly:
            return Response(status=status.HTTP_403_FORBIDDEN)

        import_datas = cast("list[dict[str, Any]]", request.data)
        serializer = EntryImportSerializer(data=import_datas)
        serializer.is_valid(raise_exception=True)

        jobs, error_list = start_entry_import_previews(user, import_datas)

        return Response(
            {"result": {"jobs": jobs, "error": error_list}}, status=status.HTTP_202_ACCEPTED
        )


class EntryAttributeValueRestoreAPI(generics.UpdateAPIView[AttributeValue]):
    queryset = AttributeValue.objects.all()
    serializer_class = EntryAttributeValueRestoreSerializer

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        user = cast("User", request.user)
        if user.is_readonly:
            return Response(status=status.HTTP_403_FORBIDDEN)
        return super().update(request, *args, **kwargs)


class EntryBulkUpdateAPI(generics.UpdateAPIView[Any]):
    serializer_class = EntryBulkUpdateSerializer

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        user = cast("User", request.user)

        serializer = EntryBulkUpdateSerializer(data=request.data, context={"_user": user})
        serializer.is_valid(raise_exception=True)

        modelid = cast("str | int | None", request.data.get("modelid"))
        model = (
            Entity.objects.filter(id=modelid, is_active=True).first()
            if modelid is not None
            else None
        )
        if not model:
            return Response("There is no model that is specified by modelid.", status=400)
        if model.bulk_operations_readonly:
            raise PermissionDenied("Bulk updates are disabled for this model.")

        target_attr = model.attrs.filter(id=serializer.validated_data["value"]["id"]).first()
        if target_attr is None:
            return Response("The attribute does not belong to the specified model.", status=400)

        # Store only the keys the request may set. Other job params, such as the change
        # record that rollback trusts, are written by the task alone.
        params = {key: value for key, value in request.data.items() if key in serializer.fields}
        job = Job.new_bulk_edit_entry_v2(user, model, params=params)
        job.run()

        return Response({"job_id": job.id}, status=status.HTTP_202_ACCEPTED)


def _get_bulk_edit_job_for_rollback(
    user: "User", job_id: int, require_finished: bool
) -> "Job | Response":
    """Return the bulk edit job the user may roll back (or inspect), else an error response."""
    job = Job.objects.filter(id=job_id).first()
    if job is None:
        return Response("The job does not exist.", status=status.HTTP_404_NOT_FOUND)
    if job.user != user:
        return Response("Cannot roll back another user's job.", status=status.HTTP_403_FORBIDDEN)
    if job.operation != JobOperation.BULK_EDIT_ENTRY:
        return Response("The job is not a bulk edit job.", status=status.HTTP_400_BAD_REQUEST)
    if require_finished and job.status not in (
        JobStatus.DONE,
        JobStatus.ERROR,
        JobStatus.CANCELED,
    ):
        return Response(
            "The bulk edit job has not finished yet.", status=status.HTTP_400_BAD_REQUEST
        )
    if job.get_typed_params(BulkEditParams).changes is None:
        return Response(
            "The job has no change record, so it cannot be rolled back.",
            status=status.HTTP_400_BAD_REQUEST,
        )
    return job


class EntryBulkUpdateRollbackAPI(generics.GenericAPIView[Any]):
    serializer_class = BulkRollbackJobSerializer

    @extend_schema(
        request=BulkRollbackRequestSerializer,
        responses={202: BulkRollbackJobSerializer},
    )
    def post(self, request: Request, job_id: int, *args: Any, **kwargs: Any) -> Response:
        user = cast("User", request.user)
        if user.is_readonly:
            return Response(status=status.HTTP_403_FORBIDDEN)

        result = _get_bulk_edit_job_for_rollback(user, job_id, require_finished=True)
        if isinstance(result, Response):
            return result
        job = result

        request_serializer = BulkRollbackRequestSerializer(data=request.data or {})
        if not request_serializer.is_valid():
            return Response(request_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        skip_updated = request_serializer.validated_data["skip_updated"]

        already_rolled_back = any(
            rollback.get_typed_params(BulkEditRollbackParams).job_id == job.id
            for rollback in Job.objects.filter(
                operation=JobOperation.ROLLBACK_BULK_EDIT_ENTRY, target=job.target
            )
        )
        if already_rolled_back:
            return Response(
                "The bulk edit job has already been rolled back.",
                status=status.HTTP_400_BAD_REQUEST,
            )

        rollback_job = Job.new_rollback_bulk_edit_entry(
            user,
            cast("Entity", job.target),
            params={"job_id": job.id, "skip_updated": skip_updated},
        )
        rollback_job.run()

        return Response({"job_id": rollback_job.id}, status=status.HTTP_202_ACCEPTED)


def _render_bulk_rollback_value(attrv: AttributeValue | None) -> dict[str, Any] | None:
    if attrv is None:
        return None
    return {
        "value": attrv.get_value(serialize=True),
        "created_time": attrv.created_time,
        "created_user": attrv.created_user.username,
    }


def _get_recorded_value(
    values: dict[int, AttributeValue], value_id: int | None, attr: Attribute
) -> AttributeValue | None:
    """Return a recorded value only if it is a top-level value of the given attribute."""
    value = values.get(value_id) if value_id is not None else None
    if value is None or value.parent_attr_id != attr.id or value.parent_attrv_id is not None:
        return None
    return value


class EntryBulkUpdateRollbackCheckAPI(generics.GenericAPIView[Any]):
    """Show what a bulk edit job changed and what the values are now, before rolling back."""

    serializer_class = BulkRollbackCheckSerializer

    @extend_schema(
        request=None,
        responses={200: BulkRollbackCheckSerializer},
    )
    def get(self, request: Request, job_id: int, *args: Any, **kwargs: Any) -> Response:
        user = cast("User", request.user)

        result = _get_bulk_edit_job_for_rollback(user, job_id, require_finished=False)
        if isinstance(result, Response):
            return result
        job = result

        changes = job.get_typed_params(BulkEditParams).changes or []
        entries = {
            entry.id: entry
            for entry in Entry.objects.filter(
                id__in={change.entry_id for change in changes}, is_active=True
            )
        }
        attrs = {
            attr.id: attr
            for attr in Attribute.objects.filter(
                id__in={change.attr_id for change in changes}, is_active=True
            ).select_related("schema")
        }

        value_ids = {change.new_attrv_id for change in changes} | {
            change.old_attrv_id for change in changes if change.old_attrv_id is not None
        }
        value_qs = AttributeValue.objects.select_related(
            "created_user", "parent_attr__schema", "referral", "group", "role"
        ).prefetch_related("data_array__referral", "data_array__group", "data_array__role")
        values = {v.id: v for v in value_qs.filter(id__in=value_ids)}

        # Latest top-level value per attribute, fetched in one query.
        current_by_attr: dict[int, AttributeValue] = {}
        current_qs = value_qs.filter(
            parent_attr_id__in=set(attrs.keys()), parent_attrv__isnull=True, is_latest=True
        ).order_by("-id")
        for current_value in current_qs:
            current_by_attr.setdefault(current_value.parent_attr_id, current_value)

        items: list[dict[str, Any]] = []
        for change in changes:
            entry = entries.get(change.entry_id)
            attr = attrs.get(change.attr_id)
            if entry is None or attr is None or attr.parent_entry_id != entry.id:
                continue
            if not (
                user.has_permission(entry, ACLType.Readable)
                and user.has_permission(attr, ACLType.Readable)
            ):
                continue

            before = _get_recorded_value(values, change.old_attrv_id, attr)
            after = _get_recorded_value(values, change.new_attrv_id, attr)
            current = current_by_attr.get(attr.id)
            items.append(
                {
                    "entry_id": entry.id,
                    "entry_name": entry.name,
                    "attr_id": attr.id,
                    "attr_name": attr.schema.name,
                    "before": _render_bulk_rollback_value(before),
                    "after": _render_bulk_rollback_value(after),
                    "current": _render_bulk_rollback_value(current),
                    "rollbackable": (
                        before is not None
                        and current is not None
                        and after is not None
                        and current.id == after.id
                    ),
                }
            )

        payload = {
            "job_id": job.id,
            "executed_at": job.created_at,
            "executed_user": job.user.username,
            "items": items,
            "has_already_been_rolled_back": any(
                rollback.get_typed_params(BulkEditRollbackParams).job_id == job.id
                for rollback in Job.objects.filter(
                    operation=JobOperation.ROLLBACK_BULK_EDIT_ENTRY, target=job.target
                )
            ),
        }
        return Response(BulkRollbackCheckSerializer(payload).data, status=status.HTTP_200_OK)


class ItemRollbackAPI(generics.GenericAPIView[Any]):
    serializer_class = ItemRollbackSerializer

    @extend_schema(request=ItemRollbackSerializer)
    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        user = cast("User", request.user)
        if user.is_readonly:
            return Response(status=status.HTTP_403_FORBIDDEN)

        serializer = ItemRollbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        targets: list[int] = serializer.validated_data["targets"]
        at = serializer.validated_data["at"]

        for entry_id in targets:
            entry = Entry.objects.filter(id=entry_id, is_active=True).first()
            if entry is None or not user.has_permission(entry, ACLType.Writable):
                continue

            for attr in entry.attrs.filter(is_active=True, schema__is_active=True):
                if not user.has_permission(attr, ACLType.Writable):
                    continue

                # Find the oldest AttributeValue created strictly after `at`
                v_first_after = (
                    AttributeValue.objects.filter(
                        parent_attr=attr,
                        parent_attrv__isnull=True,
                        created_time__gt=at,
                    )
                    .order_by("created_time")
                    .first()
                )
                if v_first_after is None:
                    # No changes since `at`; nothing to roll back for this attribute
                    continue

                # Find the value that was active just before that first change
                v_before = (
                    AttributeValue.objects.filter(
                        parent_attr=attr,
                        parent_attrv__isnull=True,
                        created_time__lt=v_first_after.created_time,
                    )
                    .prefetch_related("data_array")
                    .order_by("-created_time")
                    .first()
                )
                if v_before is None:
                    # Attribute had no value before `at`; skip
                    continue

                # Skip if another user made any change between v_before and the current value
                if (
                    AttributeValue.objects.filter(
                        parent_attr=attr,
                        parent_attrv__isnull=True,
                        created_time__gt=v_before.created_time,
                    )
                    .exclude(created_user_id=user.id)
                    .exists()
                ):
                    continue

                value: Any = v_before.to_input_value()

                attr.add_value(user, value)

            entry.register_es()
            job = Job.new_notify_update_entry(user, entry)
            job.run()

        return Response(status=status.HTTP_200_OK)


@extend_schema(
    parameters=[
        OpenApiParameter(
            "ids", {"type": "array", "items": {"type": "number"}}, OpenApiParameter.QUERY
        ),
        OpenApiParameter("isAll", OpenApiTypes.BOOL, OpenApiParameter.QUERY),
        OpenApiParameter("attrinfo", OpenApiTypes.STR, OpenApiParameter.QUERY),
    ],
)
class EntryBulkDeleteAPI(generics.DestroyAPIView[Any]):
    # (Execuse)
    # Specifying serializer_class is necessary for passing processing
    # of npm run generate
    serializer_class = EntryUpdateSerializer
    internal_limit = 10000

    def _validate_attrinfo(self) -> list[dict[str, Any]]:
        attrinfo_raw = self.request.query_params.get("attrinfo", "[]")
        try:
            json_loaded_value = json.loads(attrinfo_raw)
            for info in json_loaded_value:
                if not any(x in info for x in ["name", "filterKey", "keyword"]):
                    raise RequiredParameterError("(00)Invalid attrinfo was specified")
                if not FilterKey.isin(int(info["filterKey"])):
                    raise RequiredParameterError("(01)Invalid attrinfo was specified")
        except Exception as e:
            raise RequiredParameterError(str(e))

        return cast("list[dict[str, Any]]", json_loaded_value)

    def delete(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # validate "attrinfo" parameter and save it before deleting item processing
        attrinfo = self._validate_attrinfo()

        ids: list[str] = self.request.query_params.getlist("ids", [])
        if len(ids) == 0 or not all([id.isdecimal() for id in ids]):
            raise RequiredParameterError("some ids are invalid")

        entries = Entry.objects.filter(id__in=ids, is_active=True)
        if len(ids) != entries.count():
            raise NotFound("some specified entries don't exist")

        user = cast("User", request.user)
        if not all([user.has_permission(e, ACLType.Writable) for e in entries]):
            raise PermissionDenied("deleting some entries is not allowed")
        if entries.filter(schema_id__in=Entity.bulk_readonly_models().values("id")).exists():
            raise PermissionDenied("Bulk deletion is disabled for one or more selected models.")

        # Run jobs that delete user specified Items
        first_entry = entries.first()
        target_model = first_entry.schema if first_entry else None
        for entry in entries:
            job: Job = Job.new_delete_entry_v2(user, entry, params={"is_bulk": True})
            job.run()

        # Run jobs that delete rest of Items of same Model
        isAll: bool | str = self.request.query_params.get("isAll", False)
        if isinstance(isAll, str):
            isAll = isAll.lower() == "true"

        if isAll and target_model is not None:
            results = AdvancedSearchService.search_entries(
                user,
                hint_entity_ids=list(set([str(e.schema.id) for e in entries])),
                hint_attrs=[
                    AttrHint(
                        **{
                            "name": x["name"],
                            "filter_key": FilterKey(int(x["filterKey"])),
                            "keyword": x["keyword"],
                        }
                    )
                    for x in attrinfo
                ],
                limit=self.internal_limit,
            )

            entries = (
                Entry.objects.filter(
                    id__in=[x.entry["id"] for x in results.ret_values],
                    schema=target_model,
                    is_active=True,
                )
                .exclude(id__in=ids)
                .select_related("schema")
            )
            # The search can match items the user cannot write (or even read). Those are
            # skipped rather than rejected: unlike explicit ids, this set was not chosen
            # item by item, and the explicitly selected items are already being deleted.
            acl_reader = ACLReader(user)
            for entry in entries:
                if not acl_reader.has_permission(entry, ACLType.Writable):
                    continue
                another_job: Job = Job.new_delete_entry_v2(user, entry, params={"is_bulk": True})
                another_job.run()

        return Response(status=status.HTTP_204_NO_CONTENT)


class EntryAliasAPI(viewsets.ModelViewSet[AliasEntry]):
    pagination_class = LimitOffsetPagination
    serializer_class = EntryAliasSerializer
    queryset = AliasEntry.objects.filter(entry__is_active=True)
    permission_classes = [IsAuthenticated & EntryAliasPermission]

    def bulk_create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # refuse input that has duplicated name
        bulk_data = cast("list[dict[str, Any]]", request.data)
        counter = Counter([x["name"] for x in bulk_data])
        if any([c > 1 for c in counter.values()]):
            raise DuplicatedObjectExistsError(
                "Duplicated names(%s) were specified"
                % (str([name for (name, count) in counter.items() if count > 1]))
            )

        serializer = self.get_serializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)
