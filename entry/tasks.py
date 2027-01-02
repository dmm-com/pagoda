from __future__ import annotations

import csv
import io
from datetime import date, datetime
from typing import Any, Callable, List, TypeAlias, cast

import yaml
from celery import Task
from django.conf import settings
from rest_framework.exceptions import ValidationError

from acl.models import ACLBase
from airone.celery import app
from airone.lib import custom_view
from airone.lib.acl import ACLType
from airone.lib.elasticsearch import (
    AdvancedSearchResultRecord,
    AdvancedSearchResultRecordAttr,
    AttrHint,
    EntryHint,
)
from airone.lib.event_notification import (
    notify_entry_create,
    notify_entry_delete,
    notify_entry_update,
)
from airone.lib.http import DRFRequest
from airone.lib.job import (
    may_schedule_until_job_is_ready,
    may_schedule_until_job_is_ready_with_handlers,
    register_job_task,
)
from airone.lib.log import Logger
from airone.lib.types import AttrType
from common.lib.import_detector import ImportType, wrap_envelope
from dashboard.tasks import _csv_export, iter_csv_records
from entity.models import Entity, EntityAttr
from entry.api_v2.serializers import (
    AdvancedSearchJoinAttrInfoList,
    AdvancedSearchResultExportSerializer,
    EntryCreateSerializer,
    EntryUpdateSerializer,
    ExportedEntityEntries,
    ExportedEntry,
    ExportedEntryAttribute,
    ExportedEntryAttributePrimitiveValue,
    ExportedEntryAttributeValue,
    ExportedEntryAttributeValueObject,
    ReferralEntry,
)
from entry.models import Attribute, AttributeValue, Entry
from entry.services import (
    AdvancedSearchService,
    EntryImportPreviewService,
    resolve_import_entry_references,
)
from group.models import Group
from job.models import Job, JobOperation, JobStatus, JobTarget
from job.params import (
    BulkEditChange,
    BulkEditParams,
    BulkEditRollbackParams,
    BulkEditRollbackSkip,
    CopyEntryParams,
    CreateEntryV2Params,
    DeleteEntryV2Params,
    DoCopyEntryParams,
    EmptyParams,
    EntryV2Params,
    ExportEntryParams,
    ImportEntryParams,
    LegacyCreateEntryParams,
    LegacyEditEntryParams,
    LegacyImportEntryParams,
    ReferralParams,
    SearchExportParams,
    UpdateDocumentParams,
)
from role.models import Role
from trigger.models import TriggerCondition
from user.models import User

CSV_LINE_SEPARATOR = "\n"

# A single pre-serialization attribute value handed to the YAML exporter: an
# object/named-object dict, a scalar, or None. Array values are unwrapped one
# level up (in _get_attr_value) before reaching the primitive helper.
ExportPrimitiveInput: TypeAlias = dict[str, Any] | str | int | float | date | datetime | bool | None


def _merge_referrals_by_index(
    ref_list: list[dict[str, Any]], name_list: list[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """This is a helper function to set array_named_object value.
    This re-formats data construction with index parameter of argument.
    """

    # pad None to align the length of each lists
    def be_aligned(list1: list[Any], list2: list[Any]) -> None:
        padding_length = len(list2) - len(list1)
        if padding_length > 0:
            list1.extend([None] * padding_length)

    for args in [(ref_list, name_list), (name_list, ref_list)]:
        be_aligned(*args)

    result: dict[int, dict[str, Any]] = {}
    for ref_info, name_info in zip(ref_list, name_list):
        if ref_info:
            index = ref_info["index"]
            if index not in result:
                result[index] = {}
            result[index]["id"] = ref_info["data"]

        if name_info:
            index = name_info["index"]
            if index not in result:
                result[index] = {}
            result[index]["name"] = name_info["data"]

    return result


def _convert_data_value(attr: Attribute, info: dict[str, Any]) -> Any:
    if attr.is_array():
        recv_value: Any = []
        if "value" in info and info["value"]:
            recv_value = [x["data"] for x in info["value"] if "data" in x]

        if attr.schema.type & AttrType._NAMED:
            return _merge_referrals_by_index(info["value"], info["referral_key"]).values()
        else:
            return recv_value

    else:
        recv_value = recv_ref_key = ""

        if "value" in info and info["value"] and "data" in info["value"][0]:
            recv_value = info["value"][0]["data"]
        if "referral_key" in info and info["referral_key"] and "data" in info["referral_key"][0]:
            recv_ref_key = info["referral_key"][0]["data"]

        match attr.schema.type:
            case AttrType.NAMED_OBJECT | AttrType.ARRAY_NAMED_OBJECT:
                return {
                    "name": recv_ref_key,
                    "id": recv_value,
                }
            case AttrType.DATE:
                if recv_value is None or recv_value == "":
                    return None
                else:
                    return datetime.strptime(recv_value, "%Y-%m-%d").date()
            case AttrType.BOOLEAN:
                if recv_value is None or recv_value == "":
                    return False
                else:
                    return recv_value
            case AttrType.DATETIME:
                if recv_value is None or recv_value == "":
                    return None
                else:
                    return datetime.fromisoformat(recv_value)
            case AttrType.NUMBER:
                if recv_value is None or recv_value == "":
                    return None
                else:
                    try:
                        return float(recv_value)
                    except (ValueError, TypeError):
                        return None
            case _:
                return recv_value


def _do_import_entries(job: Job) -> None:
    if job.target is None:
        return
    user: User = job.user
    entity: Entity = Entity.objects.get(id=job.target.id)
    import_data = [
        entry.model_dump(mode="json", by_alias=True, exclude_unset=True)
        for entry in job.get_typed_params(LegacyImportEntryParams).root
    ]

    # get custom_view method to prevent executing check method in every loop processing
    custom_view_handler = None
    if custom_view.is_custom("after_import_entry", entity.name):
        custom_view_handler = "after_import_entry"

    total_count = len(import_data)

    # create or update entry
    for index, entry_data in enumerate(import_data):
        job_notify: Job | None = None
        job.text = "Now importing... (progress: [%5d/%5d] for %s)" % (
            index + 1,
            total_count,
            entity.name,
        )
        job.save(update_fields=["text"])

        # abort processing when job is canceled
        if job.is_canceled():
            return

        entry: Entry | None = Entry.objects.filter(name=entry_data["name"], schema=entity).first()
        if not entry:
            # skip to create Item when another duplicated Alias exists
            if not entity.is_available(entry_data["name"]):
                continue

            entry = Entry(name=entry_data["name"], schema=entity, created_user=user)

            # for history record
            entry._history_user = user

            entry.save()

            # create job to notify create event to the WebHook URL
            job_notify = Job.new_notify_create_entry(user, entry)

        else:
            # for history record
            entry._history_user = user

        if not user.has_permission(entry, ACLType.Writable):
            continue

        entry.complement_attrs(user)
        is_update: bool = False
        for attr_name, value in entry_data["attrs"].items():
            # If user doesn't have readable permission for target Attribute,
            # it won't be created.
            if not entry.attrs.filter(schema__name=attr_name).exists():
                continue

            # There should be only one EntityAttr that is specified by name and Entity.
            # Once there are multiple EntityAttrs, it must be an abnormal situation.
            # In that case, this aborts import processing for this entry and reports it
            # as an error.
            attr_query = entry.attrs.filter(
                schema__name=attr_name,
                is_active=True,
                schema__parent_entity=entry.schema,
            )
            if attr_query.count() > 1:
                Logger.error(
                    "[task.import_entry] Abnormal entry was detected(%s:%d)"
                    % (entry.name, entry.id)
                )
                break

            attr: Attribute | None = attr_query.last()
            if attr is None:
                continue
            if not user.has_permission(attr.schema, ACLType.Writable) or not user.has_permission(
                attr, ACLType.Writable
            ):
                continue

            input_value = attr.convert_value_to_register(value)
            if user.has_permission(attr.schema, ACLType.Writable) and attr.is_updated(input_value):
                try:
                    attr.add_value(user, input_value)
                except TypeError as e:
                    # add_value raises TypeError when the value fails attr-specific
                    # validation (e.g. SELECT choice not in EntityAttr.choices).
                    # Skip this single attribute and continue importing the rest of
                    # the row / file instead of aborting the whole job.
                    Logger.warning(
                        "[task.import_entry] Skipped attr '%s' on entry '%s': %s"
                        % (attr_name, entry.name, e)
                    )
                    continue
                is_update = True

            # call custom-view processing corresponding to import entry
            if custom_view_handler:
                custom_view.call_custom(custom_view_handler, entity.name, user, entry, attr, value)

        # Create job for TriggerAction
        Job.new_invoke_trigger(
            user, entry, entry.get_trigger_params(user, entry_data["attrs"].keys())
        ).run()

        if not job_notify and is_update:
            job_notify = Job.new_notify_update_entry(user, entry)

        if job_notify:
            # register entry to the Elasticsearch
            entry.register_es()

            # run notification job
            job_notify.run()

    job.update(status=JobStatus.DONE, text="")


def _yaml_export_v2(
    job: Job,
    values: list[AdvancedSearchResultRecord],
    recv_data: dict[str, Any],
    has_referral: bool,
) -> io.StringIO | None:
    def _get_attr_primitive_value(
        atype: int, value: ExportPrimitiveInput
    ) -> ExportedEntryAttributePrimitiveValue:
        match atype:
            case AttrType.NAMED_OBJECT | AttrType.NAMED_OBJECT_BOOLEAN:
                assert isinstance(value, dict)
                [(key, val)] = value.items()
                # NAMED_OBJECT_BOOLEAN carries its boolean flag beside the referral
                # info, so export it too in order to keep the value round-trippable.
                boolean_info = (
                    {"boolean": val["boolean"]}
                    if atype == AttrType.NAMED_OBJECT_BOOLEAN
                    and isinstance(val, dict)
                    and "boolean" in val
                    else {}
                )
                entry: Entry | None = (
                    Entry.objects.filter(id=val["id"]).first()
                    if isinstance(val, dict) and isinstance(val.get("id"), int)
                    else None
                )
                if entry:
                    return {
                        key: ExportedEntryAttributeValueObject(
                            entity=entry.schema.name,
                            name=val["name"],
                            **boolean_info,
                        )
                    }
                elif len(key) > 0:
                    return {
                        key: None,
                    }
                else:
                    return {}

            case AttrType.OBJECT:
                assert isinstance(value, dict)
                entry = (
                    Entry.objects.filter(id=value["id"]).first()
                    if isinstance(value.get("id"), int)
                    else None
                )
                if entry:
                    return ExportedEntryAttributeValueObject(
                        entity=entry.schema.name,
                        name=value["name"],
                    )
                else:
                    return None

            case AttrType.GROUP:
                assert isinstance(value, dict)
                if (
                    isinstance(value.get("id"), int)
                    and Group.objects.filter(id=value["id"]).exists()
                ):
                    return cast(str, value["name"])
                else:
                    return None

            case AttrType.ROLE:
                assert isinstance(value, dict)
                if (
                    isinstance(value.get("id"), int)
                    and Role.objects.filter(id=value["id"]).exists()
                ):
                    return cast(str, value["name"])
                else:
                    return None

            case AttrType.SELECT:
                # SELECT value comes as {"value": ..., "label": ...}.
                # Export the immutable `value` (not the label) so re-import is
                # safe across schema label edits.
                if isinstance(value, dict):
                    return value.get("value")
                return value

            case _:
                assert not isinstance(value, dict)
                return value

    def _get_attr_value(
        atype: int, value: ExportPrimitiveInput | list[Any]
    ) -> ExportedEntryAttributeValue:
        match atype:
            case _ if atype & AttrType._ARRAY:
                assert isinstance(value, list)
                return [_get_attr_primitive_value(atype ^ AttrType._ARRAY, x) for x in value]
            case _:
                assert not isinstance(value, list)
                return _get_attr_primitive_value(atype, value)

    resp_data: List[ExportedEntityEntries] = []
    for index, entry_info in enumerate(values):
        data = ExportedEntry(
            id=entry_info.entry["id"],
            name=entry_info.entry["name"],
            attrs=[],
        )

        # Abort processing when job is canceled
        if index % Job.STATUS_CHECK_FREQUENCY == 0 and job.is_canceled():
            return None

        for attrinfo in recv_data["attrinfo"]:
            if attrinfo["name"] in entry_info.attrs:
                _adata = entry_info.attrs[attrinfo["name"]]
                if "value" not in _adata:
                    continue

                data.attrs.append(
                    ExportedEntryAttribute(
                        name=attrinfo["name"],
                        value=_get_attr_value(_adata["type"], _adata["value"]),
                    )
                )

        if has_referral is not False:
            data.referrals = [
                ReferralEntry(
                    entity=x["schema"]["name"],
                    entry=x["name"],
                )
                for x in entry_info.referrals or []
            ]

        found = next(filter(lambda x: x.entity == entry_info.entity["name"], resp_data), None)
        if found:
            found.entries.append(data)
        else:
            resp_data.append(
                ExportedEntityEntries(
                    entity=entry_info.entity["name"],
                    entries=[data],
                )
            )

    output = io.StringIO()
    output.write(
        yaml.dump(
            wrap_envelope(ImportType.ENTRY, [x.model_dump(exclude_unset=True) for x in resp_data]),
            default_flow_style=False,
            allow_unicode=True,
        )
    )

    return output


def _delete_uncommitted_created_entry(job: Job) -> None:
    if job.target is None:
        return
    entry = Entry.objects.filter(id=job.target.id, is_active=True).first()
    if entry is not None:
        entry.delete()


@register_job_task(JobOperation.CREATE_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready_with_handlers(on_cancelled=_delete_uncommitted_created_entry)
def create_entry_attrs(self: Task[Any, Any], job: Job) -> JobStatus | None:
    if job.target is None:
        return JobStatus.CANCELED
    user = User.objects.filter(id=job.user.id).first()
    entry = Entry.objects.filter(id=job.target.id, is_active=True).first()

    if not entry or not user:
        # Abort when specified entry doesn't exist
        return JobStatus.CANCELED

    # for history record
    entry._history_user = user

    params = job.get_typed_params(LegacyCreateEntryParams)
    recv_data = params.model_dump(mode="json", by_alias=True, exclude_unset=True)
    # Create new Attributes objects based on the specified value
    for entity_attr in entry.schema.attrs.filter(is_active=True):
        # This creates Attibute object that contains AttributeValues. When the target Attribute
        # has already been created by another process, add_attribute_from_base returns it.
        attr = entry.add_attribute_from_base(entity_attr, user)

        # skip for unpermitted attributes
        if not user.has_permission(entity_attr, ACLType.Writable):
            continue

        # When job is canceled during this processing, abort it after deleting the created entry
        if job.is_canceled():
            entry.delete()
            return None

        # make an initial AttributeValue object if the initial value is specified
        attr_data = [x for x in recv_data["attrs"] if int(x["id"]) == entity_attr.id]

        if not attr_data:
            continue

        # register new AttributeValue to the "attr"
        try:
            attr.add_value(user, _convert_data_value(attr, attr_data[0]))
        except ValueError as e:
            Logger.warning("(%s) attr_data: %s" % (e, str(attr_data[0])))

    # Delete duplicate attrs because this processing may execute concurrently
    for entity_attr in entry.schema.attrs.filter(is_active=True):
        if entry.attrs.filter(schema=entity_attr, is_active=True).count() > 1:
            query = entry.attrs.filter(schema=entity_attr, is_active=True)
            first_dup = query.first()
            assert first_dup is not None  # count() > 1 above guarantees at least one row
            query.exclude(id=first_dup.id).delete()

    if custom_view.is_custom("after_create_entry", entry.schema.name):
        custom_view.call_custom("after_create_entry", entry.schema.name, recv_data, user, entry)

    # register entry information to Elasticsearch
    entry.register_es()

    # clear flag to specify this entry has been completed to ndcreate
    entry.del_status(Entry.STATUS_CREATING)

    # update job status and save it except for the case that target job is canceled.
    if not job.is_canceled():
        # Send notification to the webhook URL
        job_notify_event = Job.new_notify_create_entry(user, entry)
        job_notify_event.run()

    return JobStatus.DONE


@register_job_task(JobOperation.EDIT_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def edit_entry_attrs(self: Task[Any, Any], job: Job) -> JobStatus:
    if job.target is None:
        return JobStatus.ERROR
    user = User.objects.get(id=job.user.id)
    entry = Entry.objects.get(id=job.target.id)

    # for history record
    entry._history_user = user

    params = job.get_typed_params(LegacyEditEntryParams)
    recv_data = params.model_dump(mode="json", by_alias=True, exclude_unset=True)

    for info in recv_data["attrs"]:
        attr: Attribute
        if info["id"]:
            attr = Attribute.objects.get(id=info["id"])
        else:
            entity_attr = EntityAttr.objects.get(id=info["entity_attr_id"])
            existing_attr = entry.attrs.filter(schema=entity_attr, is_active=True).first()
            if existing_attr is None:
                attr = entry.add_attribute_from_base(entity_attr, user)
            else:
                attr = existing_attr

        # check permission of EntityAttr
        if not user.has_permission(attr, ACLType.Writable):
            continue

        try:
            converted_value = _convert_data_value(attr, info)
        except ValueError as e:
            Logger.warning("(%s) attr_data: %s" % (e, str(info)))
            continue

        # Check a new update value is specified, or not
        if not attr.is_updated(converted_value):
            continue

        # Add new AttributeValue instance to Attribute instnace
        attr.add_value(user, converted_value)

    if custom_view.is_custom("after_edit_entry", entry.schema.name):
        custom_view.call_custom("after_edit_entry", entry.schema.name, recv_data, user, entry)

    # update entry information to Elasticsearch
    entry.register_es()

    # clear flag to specify this entry has been completed to edit
    entry.del_status(Entry.STATUS_EDITING)

    # running job to notify changing entry event
    job_notify_event = Job.new_notify_update_entry(user, entry)
    job_notify_event.run()

    return JobStatus.DONE


@register_job_task(JobOperation.DELETE_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def delete_entry(self: Task[Any, Any], job: Job) -> JobStatus:
    job.get_typed_params(EmptyParams)
    if job.target is None:
        return JobStatus.ERROR
    entry = Entry.objects.get(id=job.target.id)

    # for history record
    entry._history_user = job.user

    entry.delete(deleted_user=job.user)

    for ref_entry, actions in TriggerCondition.get_invoked_actions_on_delete(entry):
        for action in actions:
            action.run(job.user, ref_entry)

    if custom_view.is_custom("after_delete_entry", entry.schema.name):
        custom_view.call_custom("after_delete_entry", entry.schema.name, job.user, entry)

    return JobStatus.DONE


@register_job_task(JobOperation.RESTORE_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def restore_entry(self: Task[Any, Any], job: Job) -> JobStatus:
    job.get_typed_params(EmptyParams)
    if job.target is None:
        return JobStatus.ERROR
    entry = Entry.objects.get(id=job.target.id)

    # for history record
    entry._history_user = job.user

    entry.restore(user=job.user)

    # remove status flag which is set before calling this
    entry.del_status(Entry.STATUS_CREATING)

    # Send notification to the webhook URL
    job_notify = Job.new_notify_create_entry(job.user, entry)
    job_notify.run()

    # calling custom view processing if necessary
    if custom_view.is_custom("after_restore_entry", entry.schema.name):
        custom_view.call_custom("after_restore_entry", entry.schema.name, job.user, entry)

    return JobStatus.DONE


@register_job_task(JobOperation.COPY_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def copy_entry(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, None] | None:
    if job.target is None:
        return None
    src_entry = Entry.objects.get(id=job.target.id)

    params = job.get_typed_params(CopyEntryParams)
    total_count = len(params.new_name_list)
    for index, new_name in enumerate(params.new_name_list):
        # abort processing when job is canceled
        if job.is_canceled():
            job.text = "Copy completed [%5d/%5d]" % (index, total_count)
            job.save(update_fields=["text"])
            return None

        job.text = "Now copying... (progress: [%5d/%5d])" % (index + 1, total_count)
        job.save(update_fields=["text"])

        do_copy_params = {
            **params.model_dump(mode="json", by_alias=True, exclude_unset=True),
            "new_name": new_name,
        }
        job_do_copy_entry = Job.new_do_copy(job.user, src_entry, new_name, do_copy_params)
        job_do_copy_entry.run(will_delay=False)

    # update job status and save it
    return JobStatus.DONE, "Copy completed [%5d/%5d]" % (total_count, total_count), None


@register_job_task(JobOperation.DO_COPY_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def do_copy_entry(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, Entry | None]:
    if job.target is None:
        return JobStatus.ERROR, "Failed to get job.target", None
    src_entry = Entry.objects.get(id=job.target.id)
    params = job.get_typed_params(DoCopyEntryParams)

    # abort this job when there is duplicated Alias exists
    if not src_entry.schema.is_available(params.new_name):
        return (
            JobStatus.ERROR,
            "Duplicated Alias(name=%s) exists in this model" % params.new_name,
            src_entry,
        )

    dest_entry = Entry.objects.filter(schema=src_entry.schema, name=params.new_name).first()
    if not dest_entry:
        dest_entry = src_entry.clone(job.user, name=params.new_name)
        assert dest_entry is not None

        # for updating its name from attribute values
        dest_entry.save_autoname()

        # update item name pj
        dest_entry.register_es()

    if custom_view.is_custom("after_copy_entry", src_entry.schema.name):
        custom_view.call_custom(
            "after_copy_entry",
            src_entry.schema.name,
            job.user,
            src_entry,
            dest_entry,
            params.post_data,
        )

    # create and run event notification job
    job_notify_event = Job.new_notify_create_entry(job.user, dest_entry)
    job_notify_event.run()

    return JobStatus.DONE, "original entry: %s" % src_entry.name, dest_entry


@register_job_task(JobOperation.IMPORT_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def import_entries(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, None] | None:
    try:
        _do_import_entries(job)
    except Exception as e:
        return JobStatus.ERROR, "[task.import] [job:%d] %s" % (job.id, str(e)), None

    return None


def _get_validation_error_messages(detail: Any) -> list[str]:
    if isinstance(detail, dict):
        return [
            message
            for value in detail.values()
            for message in _get_validation_error_messages(value)
        ]
    if isinstance(detail, (list, tuple)):
        return [message for value in detail for message in _get_validation_error_messages(value)]
    return [str(detail)]


@register_job_task(JobOperation.IMPORT_ENTRY_V2)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def import_entries_v2(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, None] | None:
    user: User = job.user
    if job.target is None:
        return JobStatus.ERROR, "Failed to get job.target", None
    entity = Entity.objects.get(id=job.target.id)
    params = job.get_typed_params(ImportEntryParams)
    resolved_entries = resolve_import_entry_references(params)
    context = {"request": DRFRequest(user)}

    total_count = len(resolved_entries)
    err_msg: list[str] = []
    stale: list[str] = []
    denied: list[str] = []
    baselines, refused = EntryImportPreviewService.load_baselines(job)
    for index, entry_data in enumerate(resolved_entries):
        job.text = "Now importing... (progress: [%5d/%5d])" % (index + 1, total_count)
        job.save(update_fields=["text"])

        # abort processing when job is canceled
        if job.is_canceled():
            job.status = JobStatus.CANCELED
            job.save(update_fields=["status"])
            return None

        entry_data["schema"] = entity

        # Identify the Item to be updated
        entry: Entry | None = None
        if entry_data.get("id") is not None:
            entry = Entry.objects.filter(id=entry_data["id"], schema=entity, is_active=True).first()

        if not entry:
            entry = Entry.objects.filter(
                name=entry_data["name"], schema=entity, is_active=True
            ).first()

        if entry and not user.has_permission(entry, ACLType.Writable):
            # The user may write the model but not this Item, so the row must not
            # touch it at all (name, values, triggers). Stored values are not
            # compared to tell a no-op apart, as the user may not read them.
            denied.append(entry_data["name"])
            continue

        if (index, entry_data["name"]) in refused or (
            entry and EntryImportPreviewService.is_stale(entry, entry_data, baselines)
        ):
            # Someone changed this item (or who may write it) after the preview was
            # built, so the preview the user approved no longer describes what
            # would happen.
            stale.append(entry_data["name"])
            continue

        serializer: EntryUpdateSerializer | EntryCreateSerializer
        if entry:
            serializer = EntryUpdateSerializer(instance=entry, data=entry_data, context=context)
        else:
            serializer = EntryCreateSerializer(data=entry_data, context=context)
        try:
            serializer.is_valid(raise_exception=True)
            serializer.save()
        except ValidationError as e:
            messages = _get_validation_error_messages(e.detail)
            err_msg.append("{}: {}".format(entry_data["name"], "; ".join(messages)))
            Logger.warning(
                "failed to validate on entry import v2: entry=%s, error=%s"
                % (entry_data["name"], e)
            )

    success_count = total_count - len(err_msg) - len(stale) - len(denied)
    if err_msg or stale or denied:
        messages = [
            f"Successfully imported: {success_count}, Requested: {total_count}",
            *(f"Failed import Entry: [{message}]" for message in err_msg),
            *(f"Skipped stale Entry: [{name}]" for name in stale),
            *(f"Skipped Entry without permission: [{name}]" for name in denied),
        ]
        return (JobStatus.WARNING, chr(10).join(messages[:6]), None)
    else:
        return (
            JobStatus.DONE,
            f"Successfully imported: {success_count}, Requested: {total_count}",
            None,
        )


@register_job_task(JobOperation.EXPORT_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def export_entries(self: Task[Any, Any], job: Job) -> None:
    user = job.user
    if job.target is None:
        return
    entity = Entity.objects.get(id=job.target.id)
    params = job.get_typed_params(ExportEntryParams)

    exported_data = []

    # This variable is used for job status check. When it's checked at every loop, this might send
    # tons of query to the database. To prevent the sort of tragedy situation, checking status of
    # this job should be skipped some times (which is specified in Job.STATUS_CHECK_FREQUENCY).
    #
    # NOTE:
    #   This doesn't use enumerate() method to count loop. Because when a QuerySet value is
    #   passed to the argument of enumerate() method, Django try to get result at once (this never
    #   do lazy evaluation).
    export_item_counter = 0
    for entry in Entry.objects.filter(schema=entity, is_active=True):
        # abort processing when job is canceled
        if export_item_counter % Job.STATUS_CHECK_FREQUENCY == 0 and job.is_canceled():
            return

        if user.has_permission(entry, ACLType.Readable):
            exported_data.append(entry.export(user))

        # increment loop counter
        export_item_counter += 1

    output = None
    if params.export_format == "csv":
        # newline is blank because csv module performs universal newlines
        # https://docs.python.org/ja/3/library/csv.html#id3
        output = io.StringIO(newline="")
        # Use LF as the row terminator to match the LF used when joining array
        # values; mixing CRLF terminators with bare-LF cell separators makes
        # editors render the row-terminating CR as a stray ^M control character.
        writer = csv.writer(output, lineterminator=CSV_LINE_SEPARATOR)

        entity_attrs = list(entity.attrs.filter(is_active=True))
        attrs = [x.name for x in entity_attrs]
        attr_types = {x.name: x.type for x in entity_attrs}
        writer.writerow(["Name"] + attrs)

        def data2str(data: Any | None, attr_type: int) -> str:
            if not data:
                return ""
            if attr_type == AttrType.SELECT and isinstance(data, dict):
                return str(data.get("label", ""))
            if attr_type == AttrType.MULTI_SELECT and isinstance(data, list):
                return CSV_LINE_SEPARATOR.join(
                    str(item.get("label", "")) for item in data if isinstance(item, dict)
                )
            return str(data)

        for data in exported_data:
            writer.writerow(
                [data["name"]]
                + [data2str(data["attrs"][x], attr_types[x]) for x in attrs if x in data["attrs"]]
            )
    else:
        output = io.StringIO()
        output.write(
            yaml.dump(
                {entity.name: exported_data},
                default_flow_style=False,
                allow_unicode=True,
            )
        )

    if output is not None:
        job.set_cache(output.getvalue())


@register_job_task(JobOperation.EXPORT_ENTRY_V2)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def export_entries_v2(self: Task[Any, Any], job: Job) -> None:
    user = job.user
    if job.target is None:
        return
    entity = Entity.objects.get(id=job.target.id)
    params = job.get_typed_params(ExportEntryParams)
    with_entity = params.export_format != "csv"

    exported_entity: list[ExportedEntityEntries] = []
    exported_entries: list[ExportedEntry] = []

    # This variable is used for job status check. When it's checked at every loop, this might send
    # tons of query to the database. To prevent the sort of tragedy situation, checking status of
    # this job should be skipped some times (which is specified in Job.STATUS_CHECK_FREQUENCY).
    #
    # NOTE:
    #   This doesn't use enumerate() method to count loop. Because when a QuerySet value is
    #   passed to the argument of enumerate() method, Django try to get result at once (this never
    #   do lazy evaluation).
    export_item_counter = 0
    for entry in Entry.objects.filter(schema=entity, is_active=True):
        # abort processing when job is canceled
        if export_item_counter % Job.STATUS_CHECK_FREQUENCY == 0 and job.is_canceled():
            return

        if user.has_permission(entry, ACLType.Readable):
            exported_entries.append(
                ExportedEntry.model_validate(entry.export_v2(user, with_entity=with_entity))
            )

        # increment loop counter
        export_item_counter += 1

    exported_entity.append(ExportedEntityEntries(entity=entity.name, entries=exported_entries))

    output = None
    if params.export_format == "csv":
        # newline is blank because csv module performs universal newlines
        # https://docs.python.org/ja/3/library/csv.html#id3
        output = io.StringIO(newline="")
        # Use LF as the row terminator to match the LF used when joining array
        # values; mixing CRLF terminators with bare-LF cell separators makes
        # editors render the row-terminating CR as a stray ^M control character.
        writer = csv.writer(output, lineterminator=CSV_LINE_SEPARATOR)

        entity_attrs = list(entity.attrs.filter(is_active=True).order_by("index"))
        attrs = [x.name for x in entity_attrs]
        attr_types = {x.name: x.type for x in entity_attrs}
        writer.writerow(["Name"] + attrs)

        def data2str(data: ExportedEntryAttributeValue | None, attr_type: int) -> str:
            if not data:
                return ""
            if attr_type == AttrType.SELECT and isinstance(data, dict):
                return str(data.get("label", ""))
            if attr_type == AttrType.MULTI_SELECT and isinstance(data, list):
                return CSV_LINE_SEPARATOR.join(
                    str(item.get("label", "")) for item in data if isinstance(item, dict)
                )
            return str(data)

        for data in exported_entity[0].entries:
            writer.writerow(
                [data.name]
                + [
                    data2str(x.value, attr_types[x.name])
                    for x in data.attrs
                    if x.name in attr_types
                ]
            )
    else:
        output = io.StringIO()
        output.write(
            yaml.dump(
                wrap_envelope(
                    ImportType.ENTRY, [x.model_dump(exclude_unset=True) for x in exported_entity]
                ),
                default_flow_style=False,
                allow_unicode=True,
            )
        )

    if output is not None:
        job.set_cache(output.getvalue())


def _csv_export_v2(
    job: Job,
    values: list[AdvancedSearchResultRecord],
    recv_data: dict[str, Any],
    has_referral: bool,
    *,
    split_array_values: bool = True,
) -> io.StringIO | None:
    """CSV export for v2. No Entity column; adds sub-attribute columns from join_attrs."""
    output = io.StringIO(newline="")
    # Keep LF row terminators consistent with multiline text values.
    writer = csv.writer(output, lineterminator=CSV_LINE_SEPARATOR)

    join_attrs = recv_data.get("join_attrs", [])
    join_attr_columns = [
        (f"{jattr['name']}.{attr['name']}", attr["name"])
        for jattr in join_attrs
        for attr in jattr["attrinfo"]
    ]
    columns = [("__entry_name__", "Name")]
    columns.extend((attr["name"], attr["name"]) for attr in recv_data["attrinfo"])
    columns.extend(join_attr_columns)
    requested_order = recv_data.get("column_order")
    if requested_order:
        column_by_key = dict(columns)
        ordered_keys = list(dict.fromkeys(key for key in requested_order if key in column_by_key))
        ordered_keys.extend(key for key, _ in columns if key not in ordered_keys)
        columns = [(key, column_by_key[key]) for key in ordered_keys]

    writer.writerow([label for _, label in columns])

    def _format_value(value: AdvancedSearchResultRecordAttr) -> str:
        if not value or "value" not in value or value["value"] is None:
            return ""
        vtype = value.get("type")
        vval = value["value"]
        match vtype:
            case (
                AttrType.STRING
                | AttrType.TEXT
                | AttrType.BOOLEAN
                | AttrType.DATE
                | AttrType.DATETIME
                | AttrType.NUMBER
            ):
                return str(vval)
            case AttrType.OBJECT | AttrType.GROUP | AttrType.ROLE:
                return str(vval["name"])
            case AttrType.NAMED_OBJECT | AttrType.NAMED_OBJECT_BOOLEAN:
                [(k, v)] = vval.items()
                return f"{k}: {v['name']}" if isinstance(v, dict) else f"{k}: "
            case AttrType.SELECT:
                if isinstance(vval, dict):
                    return str(vval.get("label", ""))
                return ""
            case AttrType.ARRAY_STRING:
                from natsort import natsorted

                return CSV_LINE_SEPARATOR.join(natsorted(vval))
            case AttrType.ARRAY_NUMBER:
                from natsort import natsorted

                return CSV_LINE_SEPARATOR.join(
                    natsorted([str(x) if x is not None else "" for x in vval])
                )
            case AttrType.MULTI_SELECT:
                from natsort import natsorted

                labels = [str(x.get("label", "")) for x in vval if isinstance(x, dict)]
                return CSV_LINE_SEPARATOR.join(natsorted(labels))
            case AttrType.ARRAY_OBJECT | AttrType.ARRAY_GROUP | AttrType.ARRAY_ROLE:
                from natsort import natsorted

                return CSV_LINE_SEPARATOR.join(natsorted([x["name"] for x in vval]))
            case AttrType.ARRAY_NAMED_OBJECT | AttrType.ARRAY_NAMED_OBJECT_BOOLEAN:
                from natsort import natsorted

                items = []
                for vset in vval:
                    [(k, v)] = vset.items()
                    items.append(f"{k}: {v['name']}" if isinstance(v, dict) else f"{k}: ")
                return CSV_LINE_SEPARATOR.join(natsorted(items))
        return ""

    # Keep each joined item's array values together in its CSV cell.
    source_attr_names = [attr["name"] for attr in recv_data["attrinfo"]]
    records = iter_csv_records(values, source_attr_names) if split_array_values else iter(values)
    for index, entry_info in enumerate(records):
        if index % Job.STATUS_CHECK_FREQUENCY == 0 and job.is_canceled():
            return None

        line_data = []
        for column_key, _ in columns:
            if column_key == "__entry_name__":
                line_data.append(entry_info.entry["name"])
                continue
            joined = entry_info.joined_attrs.get(column_key)
            if joined is not None:
                cell_values = map(_format_value, joined["values"])
                line_data.append(CSV_LINE_SEPARATOR.join(filter(None, cell_values)))
                continue
            value = entry_info.attrs.get(column_key)
            line_data.append(_format_value(value) if value else "")

        writer.writerow(line_data)

    return output


@register_job_task(JobOperation.EXPORT_SEARCH_RESULT_V2)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def export_search_result_v2(self: Any, job: Job) -> tuple[JobStatus, str, ACLBase | None] | None:
    user = job.user
    typed_params = job.get_typed_params(SearchExportParams)
    serializer = AdvancedSearchResultExportSerializer(
        data=typed_params.model_dump(mode="json", by_alias=True, exclude_unset=True)
    )
    serializer.is_valid(raise_exception=True)
    params: dict[str, Any] = serializer.validated_data
    join_attrs = params.get("join_attrs", [])

    has_referral: bool = params.get("has_referral", False)
    referral_name: str | None = params.get("referral_name")

    if has_referral and referral_name is None:
        referral_name = ""

    if not isinstance(params["attrinfo"], list):
        return JobStatus.ERROR, "Invalid attrinfo", None

    try:
        hint_attrs = [AttrHint.model_validate(x) for x in params["attrinfo"]]
    except ValidationError:
        return JobStatus.ERROR, "Invalid attrinfo", None

    hint_entry_raw = serializer.validated_data.get("hint_entry")
    hint_entry: EntryHint | None = None
    if hint_entry_raw and (
        hint_entry_raw.get("filter_key") is not None or hint_entry_raw.get("keyword")
    ):
        hint_entry = EntryHint(
            keyword=hint_entry_raw.get("keyword"),
            filter_key=hint_entry_raw.get("filter_key"),
        )

    resp = AdvancedSearchService.search_entries(
        user,
        params["entities"],
        hint_attrs,
        settings.ES_CONFIG["MAXIMUM_RESULTS_NUM"],
        entry_name=None,
        hint_referral=referral_name,
        is_output_all=False,
        hint_referral_entity_id=None,
        offset=0,
        hint_entry=hint_entry,
        exclude_referrals=params.get("exclude_referrals", []),
        include_referrals=params.get("include_referrals", []),
    )

    is_csv = params["export_style"] == "csv"
    split_array_values = params.get("split_array_values", True)

    # Apply join_attrs in the same way as AdvancedSearchAPI.post() in views.py
    join_attr_objects = AdvancedSearchJoinAttrInfoList.model_validate(join_attrs).root
    resp = AdvancedSearchService.apply_join_attrs(
        user,
        resp,
        join_attr_objects,
        expand_arrays=not is_csv or split_array_values,
        pair_array_values=is_csv and split_array_values,
    )

    output: io.StringIO | None = None
    match params["export_style"]:
        case "yaml":
            output = _yaml_export_v2(job, resp.ret_values, params, has_referral)
        case "csv":
            # Use v2 format (no Entity column, with sub-attribute columns)
            # when join_attrs is specified.
            export_csv = _csv_export_v2 if join_attrs else _csv_export
            output = export_csv(
                job, resp.ret_values, params, has_referral, split_array_values=split_array_values
            )

    if output:
        job.set_cache(output.getvalue())

    return None


@register_job_task(JobOperation.REGISTER_REFERRALS)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def register_referrals(self: Task[Any, Any], job: Job) -> None:
    job.get_typed_params(ReferralParams)
    if job.target is None:
        return
    # register entries data which refer target entry to elasticsearch
    entry = Entry.objects.filter(id=job.target.id, is_active=True).first()
    if entry:
        for r in entry.get_referred_objects():
            r.register_es()


def _notify_event(
    notification_method: Callable[[Entry, User], None], object_id: int, user: User
) -> tuple[JobStatus, str, None] | None:
    entry = Entry.objects.filter(id=object_id).first()
    if not entry:
        return JobStatus.ERROR, "Failed to get job.target (%s)" % object_id, None

    try:
        notification_method(entry, user)
        return None
    except Exception as e:
        return JobStatus.ERROR, str(e), None


@register_job_task(JobOperation.UPDATE_DOCUMENT)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def update_es_documents(self: Task[Any, Any], job: Job) -> JobStatus:
    params = job.get_typed_params(UpdateDocumentParams)

    if job.target is None:
        return JobStatus.ERROR
    entity = Entity.objects.get(id=job.target.id)
    AdvancedSearchService.update_documents(entity, params.is_update)

    return JobStatus.DONE


@register_job_task(JobOperation.NOTIFY_CREATE_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def notify_create_entry(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, None] | None:
    job.get_typed_params(EmptyParams)
    if job.target is None:
        return JobStatus.ERROR, "Failed to get job.target (None)", None
    return _notify_event(notify_entry_create, job.target.id, job.user)


@register_job_task(JobOperation.NOTIFY_UPDATE_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def notify_update_entry(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, None] | None:
    job.get_typed_params(EmptyParams)
    if job.target is None:
        return JobStatus.ERROR, "Failed to get job.target (None)", None
    return _notify_event(notify_entry_update, job.target.id, job.user)


@register_job_task(JobOperation.NOTIFY_DELETE_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def notify_delete_entry(self: Task[Any, Any], job: Job) -> tuple[JobStatus, str, None] | None:
    job.get_typed_params(EmptyParams)
    if job.target is None:
        return JobStatus.ERROR, "Failed to get job.target (None)", None
    return _notify_event(notify_entry_delete, job.target.id, job.user)


@register_job_task(JobOperation.CREATE_ENTRY_V2)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def create_entry_v2(self: Task[Any, Any], job: Job) -> JobStatus:
    params = job.get_typed_params(CreateEntryV2Params)
    serializer = EntryCreateSerializer(
        data=params.model_dump(mode="json", by_alias=True, exclude_unset=True),
        context={"_user": job.user},
    )
    if not serializer.is_valid():
        return JobStatus.ERROR

    entry = serializer.create(serializer.validated_data)

    # Associate the created entry with this job. The job is created with
    # target=None (the entry does not exist yet at request time), so without
    # this the create operation would be hidden from the job list, which
    # filters out non-export/non-delete jobs that have no active target.
    job.target = entry
    job.target_type = JobTarget.ENTRY
    job.save(update_fields=["target", "target_type"])

    return JobStatus.DONE


@register_job_task(JobOperation.EDIT_ENTRY_V2)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def edit_entry_v2(self: Task[Any, Any], job: Job) -> JobStatus:
    if job.target is None:
        return JobStatus.ERROR
    entry: Entry | None = Entry.objects.filter(id=job.target.id, is_active=True).first()
    if not entry:
        return JobStatus.ERROR

    params = job.get_typed_params(EntryV2Params)
    serializer = EntryUpdateSerializer(
        instance=entry,
        data=params.model_dump(mode="json", by_alias=True, exclude_unset=True),
        context={"_user": job.user},
    )
    if not serializer.is_valid():
        return JobStatus.ERROR

    serializer.update(entry, serializer.validated_data)

    return JobStatus.DONE


@register_job_task(JobOperation.DELETE_ENTRY_V2)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def delete_entry_v2(self: Task[Any, Any], job: Job) -> JobStatus | tuple[JobStatus, str, None]:
    params = job.get_typed_params(DeleteEntryV2Params)
    if job.target is None:
        return JobStatus.ERROR
    entry: Entry | None = (
        Entry.objects.select_related("schema").filter(id=job.target.id, is_active=True).first()
    )
    if not entry:
        return JobStatus.ERROR

    if params.is_bulk and entry.schema.bulk_operations_readonly:
        return JobStatus.ERROR, "Bulk deletion is disabled for this model.", None

    # Re-check at execution time: permissions may have changed while the job was waiting.
    if not job.user.has_permission(entry, ACLType.Writable):
        return JobStatus.ERROR, "Deleting this item is not allowed.", None

    # register operation History for deleting entry
    job.user.seth_entry_del(entry)
    entry.delete(deleted_user=job.user)

    for ref_entry, actions in TriggerCondition.get_invoked_actions_on_delete(entry):
        for action in actions:
            action.run(job.user, ref_entry)

    # Send notification to the webhook URL
    job_notify: Job = Job.new_notify_delete_entry(job.user, entry)
    job_notify.run()

    if custom_view.is_custom("after_delete_entry_v2", entry.schema.name):
        custom_view.call_custom("after_delete_entry_v2", entry.schema.name, job.user, entry)

    return JobStatus.DONE


@register_job_task(JobOperation.BULK_EDIT_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def bulk_update_entries(
    self: Any, job: Job
) -> JobStatus | tuple[JobStatus, str, ACLBase | None] | None:
    params = job.get_typed_params(BulkEditParams)
    job_params = params.model_dump(mode="json", by_alias=True, exclude_unset=True)

    target_attr = (
        EntityAttr.objects.select_related("parent_entity")
        .filter(id=job_params["value"]["id"], parent_entity_id=job_params["modelid"])
        .first()
    )
    if target_attr is None:
        return JobStatus.ERROR, "The attribute does not belong to the specified model.", None
    if target_attr.parent_entity.bulk_operations_readonly:
        return JobStatus.ERROR, "Bulk updates are disabled for this model.", None

    # Selected items are constrained to the user's searchable items in this model.
    # Without an explicit selection, retain the existing filter-based bulk edit.
    resp = AdvancedSearchService.search_entries(
        user=job.user,
        hint_entity_ids=[job_params["modelid"]],
        hint_attrs=[AttrHint(**x) for x in job_params.get("attrinfo", [])]
        if job_params.get("entry_ids") is None
        else [],
        hint_entry=EntryHint(**job_params.get("hint_entry"))
        if job_params.get("hint_entry") and job_params.get("entry_ids") is None
        else None,
        hint_referral=job_params.get("referral_name")
        if job_params.get("entry_ids") is None
        else None,
        entry_ids=job_params.get("entry_ids"),
        retrieve_all=True,
    )

    # update each items in accordance with job_params.value parameter
    context = {"request": DRFRequest(job.user)}
    selected_ids = set(job_params["entry_ids"]) if job_params.get("entry_ids") else None
    records = [
        record
        for record in resp.ret_values
        if selected_ids is None or record.entry["id"] in selected_ids
    ]
    total_count = len(records)
    # Attribute values written by this job, recorded so that the job can be rolled back.
    changes: list[BulkEditChange] = []
    try:
        for index, record in enumerate(records):
            job.text = "Now updating... (progress: [%5d/%5d])" % (index + 1, total_count)
            job.save(update_fields=["text"])

            # abort processing when job is canceled
            if job.is_canceled():
                job.status = JobStatus.CANCELED
                job.save(update_fields=["status"])
                return None

            entry = Entry.objects.get(id=record.entry["id"])
            updating_data: dict[str, list[Any]] = {"attrs": []}
            if job_params.get("value"):
                updating_data["attrs"].append(
                    {
                        "id": job_params.get("value")["id"],
                        "value": job_params.get("value")["value"],
                    }
                )

            old_attrv = _get_latest_top_level_value(entry, target_attr)

            serializer = EntryUpdateSerializer(instance=entry, data=updating_data, context=context)
            if serializer.is_valid():
                serializer.save()
            else:
                return (
                    JobStatus.ERROR,
                    "Validation error during bulk update (%s)" % serializer.errors,
                    None,
                )

            # The attribute may have been created by the save, so look it up again.
            attr = entry.attrs.filter(schema=target_attr, is_active=True).first()
            new_attrv = _get_latest_top_level_value(entry, target_attr)
            if attr is None or new_attrv is None:
                continue
            if old_attrv is not None and old_attrv.id == new_attrv.id:
                continue
            changes.append(
                BulkEditChange(
                    entry_id=entry.id,
                    attr_id=attr.id,
                    new_attrv_id=new_attrv.id,
                    old_attrv_id=old_attrv.id if old_attrv else None,
                )
            )
    finally:
        # Only add the "changes" key; the user-provided keys stay as they were.
        job.update_params({"changes": [change.model_dump(mode="json") for change in changes]})

    job.text = "Bulk update completed [%5d/%5d]" % (total_count, total_count)
    job.save(update_fields=["text"])
    return JobStatus.DONE


def _get_latest_top_level_value(entry: Entry, target_attr: EntityAttr) -> AttributeValue | None:
    attr = entry.attrs.filter(schema=target_attr, is_active=True).first()
    if attr is None:
        return None
    return (
        AttributeValue.objects.filter(parent_attr=attr, parent_attrv__isnull=True, is_latest=True)
        .order_by("-id")
        .first()
    )


@register_job_task(JobOperation.ROLLBACK_BULK_EDIT_ENTRY)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def rollback_bulk_update_entries(
    self: Any, job: Job
) -> JobStatus | tuple[JobStatus, str, ACLBase | None] | None:
    """Restore the values that a bulk edit job wrote.

    When skip_updated is set, an attribute is skipped if its latest value is no longer the
    one the bulk edit job wrote, because someone changed it afterwards. Otherwise every
    attribute is restored.
    """
    params = job.get_typed_params(BulkEditRollbackParams)
    source_job = Job.objects.filter(
        id=params.job_id, operation=JobOperation.BULK_EDIT_ENTRY
    ).first()
    if source_job is None:
        return JobStatus.ERROR, "The bulk edit job to roll back does not exist.", None

    changes = source_job.get_typed_params(BulkEditParams).changes or []
    total_count = len(changes)
    restored_count = 0
    skipped: list[BulkEditRollbackSkip] = []

    def _skip(entry_id: int, attr_id: int, reason: str) -> None:
        skipped.append(BulkEditRollbackSkip(entry_id=entry_id, attr_id=attr_id, reason=reason))

    try:
        for index, change in enumerate(changes):
            job.text = "Now rolling back... (progress: [%5d/%5d])" % (index + 1, total_count)
            job.save(update_fields=["text"])

            # abort processing when job is canceled
            if job.is_canceled():
                job.status = JobStatus.CANCELED
                job.save(update_fields=["status"])
                return None

            entry = Entry.objects.filter(id=change.entry_id, is_active=True).first()
            attr = entry.attrs.filter(id=change.attr_id, is_active=True).first() if entry else None
            if entry is None or attr is None:
                _skip(change.entry_id, change.attr_id, "The entry or attribute no longer exists.")
                continue
            if not job.user.has_permission(entry, ACLType.Writable) or not job.user.has_permission(
                attr, ACLType.Writable
            ):
                _skip(entry.id, attr.id, "No writable permission.")
                continue

            current = _get_latest_top_level_value(entry, attr.schema)
            changed_after_bulk_edit = current is None or current.id != change.new_attrv_id
            if changed_after_bulk_edit and params.skip_updated:
                _skip(entry.id, attr.id, "The value was changed after the bulk edit job.")
                continue
            if change.old_attrv_id is None:
                _skip(entry.id, attr.id, "The attribute had no value before the bulk edit job.")
                continue

            # Restore only a top-level value of this attribute, never one of another attribute.
            old_attrv = AttributeValue.objects.filter(
                id=change.old_attrv_id, parent_attr=attr, parent_attrv__isnull=True
            ).first()
            if old_attrv is None:
                _skip(entry.id, attr.id, "The previous value no longer exists.")
                continue

            try:
                attr.add_value(job.user, old_attrv.to_input_value())
            except TypeError as e:
                _skip(entry.id, attr.id, "The previous value cannot be restored (%s)." % e)
                continue

            entry.register_es()
            Job.new_notify_update_entry(job.user, entry).run()
            restored_count += 1
    finally:
        # Only add the "skipped" key; the source job id stays as the user sent it.
        job.update_params({"skipped": [item.model_dump(mode="json") for item in skipped]})

    job.text = "Rollback completed [restored %5d / skipped %5d]" % (
        restored_count,
        len(skipped),
    )
    job.save(update_fields=["text"])
    return JobStatus.DONE


@register_job_task(JobOperation.IMPORT_ENTRY_PREVIEW)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def import_entries_preview_v2(self: Task[Any, Any], job: Job) -> JobStatus:
    """Report what importing this file would do to the items of one model.

    It touches no item and no value; the only thing it writes is its own
    progress, onto the job row it runs as. See EntryImportPreviewService.
    """
    if job.target is None:
        return JobStatus.ERROR
    entity = Entity.objects.get(id=job.target.id)
    params = job.get_typed_params(ImportEntryParams)
    raw_data = params.model_dump(mode="json", by_alias=True, exclude_unset=True)
    resolved_entries = resolve_import_entry_references(params)

    payload = EntryImportPreviewService.build(
        job,
        job.user,
        entity,
        resolved_entries,
        raw_data.get("entries", []),
    )
    if payload is None:
        return JobStatus.CANCELED

    job.set_cache(payload)

    return JobStatus.DONE
