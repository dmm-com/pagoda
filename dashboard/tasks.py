import csv
import io
from collections.abc import Iterator
from itertools import product
from typing import Any

import yaml
from django.conf import settings
from natsort import natsorted

from airone.celery import app
from airone.lib.elasticsearch import AdvancedSearchResultRecord, AttrHint
from airone.lib.job import may_schedule_until_job_is_ready, register_job_task
from airone.lib.types import AttrType
from entry.services import AdvancedSearchService
from job.models import Job, JobOperation
from job.params import SearchExportParams


def iter_csv_records(
    values: list[AdvancedSearchResultRecord], attr_names: list[str]
) -> Iterator[AdvancedSearchResultRecord]:
    """Emit one element per array cell, repeating other values on each row.

    Independent arrays produce all combinations. Joined source arrays have
    already been narrowed to the reference belonging to each joined row.
    """
    for record in values:
        arrays = {
            name: record.attrs[name]["value"] or [None]
            for name in dict.fromkeys(attr_names)
            if name in record.attrs
            and record.attrs[name].get("type", 0) & AttrType._ARRAY
            and isinstance(record.attrs[name].get("value"), list)
        }
        if not arrays:
            yield record
            continue
        for items in product(*arrays.values()):
            row = record.model_copy(deep=True)
            for name, item in zip(arrays, items):
                row.attrs[name]["value"] = [] if item is None else [item]
            yield row


def _csv_export(
    job: Job,
    values: list[AdvancedSearchResultRecord],
    recv_data: dict[str, Any],
    has_referral: bool,
    *,
    split_array_values: bool = True,
) -> io.StringIO | None:
    output = io.StringIO(newline="")
    # Keep LF row terminators consistent with multiline text values.
    writer = csv.writer(output, lineterminator="\n")

    # Entity is always the first column. The saved UI order applies to Name
    # and attributes; Referral remains the trailing fixed column.
    column_keys = ["__entity__", "__entry_name__"] + [
        x["name"] for x in recv_data["attrinfo"]
    ]
    if has_referral is not False:
        column_keys.append("__referral__")
    requested_order = recv_data.get("column_order")
    if requested_order:
        ordered_keys = list(
            dict.fromkeys(
                key
                for key in requested_order
                if key != "__entity__" and key in column_keys
            )
        )
        ordered_keys.extend(
            key
            for key in column_keys
            if key not in ordered_keys and key != "__entity__"
        )
        column_keys = ["__entity__", *ordered_keys]
    header_by_key = {
        "__entry_name__": "Name",
        "__entity__": "Entity",
        "__referral__": "Referral",
        **{x["name"]: x["name"] for x in recv_data["attrinfo"]},
    }
    writer.writerow([header_by_key[key] for key in column_keys])

    attr_names = [attr["name"] for attr in recv_data["attrinfo"]]
    records = iter_csv_records(values, attr_names) if split_array_values else iter(values)
    for index, entry_info in enumerate(records):
        line_data = [entry_info.entry["name"]]

        # Abort processing when job is canceled
        if index % Job.STATUS_CHECK_FREQUENCY == 0 and job.is_canceled():
            return None

        # Append the data which specifies Entity name to which target Entry belongs
        line_data.append(entry_info.entity["name"])

        for attrinfo in recv_data["attrinfo"]:
            # This condition eliminates the possibility that an attribute
            # which target entry doens't have is specified in attrinfo variable.
            if attrinfo["name"] not in entry_info.attrs:
                line_data.append("")
                continue

            value = entry_info.attrs[attrinfo["name"]]

            vtype = None
            if "type" in value:
                vtype = value["type"]

            vval: Any = None
            if "value" in value:
                vval = value["value"]

            if not value or "value" not in value or value["value"] is None:
                line_data.append("")
                continue

            match vtype:
                case (
                    AttrType.STRING
                    | AttrType.TEXT
                    | AttrType.BOOLEAN
                    | AttrType.DATE
                    | AttrType.DATETIME
                    | AttrType.NUMBER
                ):
                    line_data.append(str(vval))

                case AttrType.OBJECT | AttrType.GROUP | AttrType.ROLE:
                    line_data.append(str(vval["name"]))

                case AttrType.NAMED_OBJECT | AttrType.NAMED_OBJECT_BOOLEAN:
                    [(k, v)] = vval.items()
                    line_data.append(
                        "%s: %s" % (k, v["name"]) if isinstance(v, dict) else "%s: " % k
                    )

                case AttrType.SELECT:
                    line_data.append(str(vval.get("label", "")) if isinstance(vval, dict) else "")

                case AttrType.MULTI_SELECT:
                    line_data.append("\n".join(str(item.get("label", "")) for item in vval))

                case AttrType.ARRAY_STRING:
                    line_data.append("\n".join(natsorted(vval)))

                case AttrType.ARRAY_NUMBER:
                    line_data.append(
                        "\n".join(natsorted([str(x) if x is not None else "" for x in vval]))
                    )

                case AttrType.ARRAY_OBJECT | AttrType.ARRAY_GROUP | AttrType.ARRAY_ROLE:
                    line_data.append("\n".join(natsorted([x["name"] for x in vval])))

                case AttrType.ARRAY_NAMED_OBJECT | AttrType.ARRAY_NAMED_OBJECT_BOOLEAN:
                    items = []
                    for vset in vval:
                        [(k, v)] = vset.items()
                        items.append(
                            "%s: %s" % (k, v["name"]) if isinstance(v, dict) else "%s: " % k
                        )

                    line_data.append("\n".join(natsorted(items)))

                case _:
                    # Types without a dedicated formatter (e.g. SELECT / MULTI_SELECT)
                    # still need a cell, otherwise the following columns get shifted.
                    line_data.append("")

        if has_referral is not False:
            line_data.append(
                str(
                    [
                        "%s / %s" % (x["name"], x["schema"]["name"])
                        for x in entry_info.referrals or []
                    ]
                )
            )

        value_by_key = {
            "__entry_name__": line_data[0],
            "__entity__": line_data[1],
            **{
                attr["name"]: line_data[index + 2]
                for index, attr in enumerate(recv_data["attrinfo"])
            },
        }
        if has_referral is not False:
            value_by_key["__referral__"] = line_data[-1]
        writer.writerow([value_by_key[key] for key in column_keys])

    return output


def _yaml_export(
    job: Job,
    values: list[AdvancedSearchResultRecord],
    recv_data: dict[str, Any],
    has_referral: bool,
) -> io.StringIO | None:
    output = io.StringIO()

    def _get_attr_value(atype: int, value: Any) -> Any:
        match atype:
            case _ if atype & AttrType._ARRAY:
                return [_get_attr_value(atype ^ AttrType._ARRAY, x) for x in value]

            case AttrType.NAMED_OBJECT:
                [(key, val)] = value.items()
                return {key: val["name"]}

            case AttrType.OBJECT | AttrType.GROUP | AttrType.ROLE:
                return value["name"]

            case _:
                return value

    resp_data: dict[str, Any] = {}
    for index, entry_info in enumerate(values):
        data: dict[str, Any] = {
            "name": entry_info.entry["name"],
            "attrs": {},
        }

        # Abort processing when job is canceled
        if index % Job.STATUS_CHECK_FREQUENCY == 0 and job.is_canceled():
            return None

        for attrinfo in recv_data["attrinfo"]:
            if attrinfo["name"] in entry_info.attrs:
                _adata = entry_info.attrs[attrinfo["name"]]
                if "value" not in _adata:
                    continue

                data["attrs"][attrinfo["name"]] = _get_attr_value(_adata["type"], _adata["value"])

        if has_referral is not False:
            data["referrals"] = [
                {
                    "entity": x["schema"]["name"],
                    "entry": x["name"],
                }
                for x in entry_info.referrals or []
            ]

        if entry_info.entity["name"] in resp_data:
            resp_data[entry_info.entity["name"]].append(data)
        else:
            resp_data[entry_info.entity["name"]] = [data]

    output.write(yaml.dump(resp_data, default_flow_style=False, allow_unicode=True))

    return output


@register_job_task(JobOperation.EXPORT_SEARCH_RESULT)
@app.task(bind=True)
@may_schedule_until_job_is_ready
def export_search_result(self: Any, job: Job) -> None:
    user = job.user
    params = job.get_typed_params(SearchExportParams)
    recv_data = params.model_dump(mode="json", by_alias=True, exclude_unset=True)

    # Do not care whether the "has_referral" value is
    has_referral: bool = recv_data.get("has_referral", False)
    referral_name: str | None = recv_data.get("referral_name")
    entry_name: str | None = recv_data.get("entry_name")
    hint_attrs = [AttrHint.model_validate(attr) for attr in recv_data["attrinfo"]]
    if has_referral and referral_name is None:
        referral_name = ""

    resp = AdvancedSearchService.search_entries(
        user,
        recv_data["entities"],
        hint_attrs,
        settings.ES_CONFIG["MAXIMUM_RESULTS_NUM"],
        entry_name,
        referral_name,
    )

    io_stream: io.StringIO | None = None
    match recv_data["export_style"]:
        case "yaml":
            io_stream = _yaml_export(job, resp.ret_values, recv_data, has_referral)
        case "csv":
            io_stream = _csv_export(job, resp.ret_values, recv_data, has_referral)

    if io_stream:
        job.set_cache(io_stream.getvalue())
