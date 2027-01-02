import csv
import datetime
import errno
import io
import json
import logging
from datetime import date
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import yaml

from airone.lib.acl import ACLType
from airone.lib.elasticsearch import EntryFilterKey
from airone.lib.log import Logger
from airone.lib.test import load_export_payload
from airone.lib.types import (
    AttrType,
)
from common.lib.import_detector import ImportType
from common.tests.compat import post_import
from entity.models import Entity, EntityAttr
from entry import tasks
from entry.models import Attribute, AttributeValue, Entry
from entry.services import AdvancedSearchService, resolve_import_entry_references
from entry.tests.api.test_api_v2 import BaseViewTest
from group.models import Group
from job.models import Job, JobOperation, JobStatus
from job.params import ImportedAttribute, ImportedEntry, ImportEntryParams
from role.models import Role
from trigger.models import TriggerCondition
from user.models import User


class ViewTest(BaseViewTest):
    def _create_user(
        self,
        name,
        email="email",
        is_superuser=False,
        authenticate_type=User.AuthenticateType.AUTH_TYPE_LOCAL,
    ):
        user = User(
            username=name,
            email=email,
            is_superuser=is_superuser,
            authenticate_type=authenticate_type,
        )
        user.set_password(name)
        user.save()

        return user

    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_post_export(self):
        user = self.admin_login()

        entity = Entity.objects.create(name="ほげ", created_user=user)
        for index, name in [(2, "foo"), (1, "bar")]:
            EntityAttr.objects.create(
                **{
                    "name": name,
                    "type": AttrType.STRING,
                    "created_user": user,
                    "parent_entity": entity,
                    "index": index,
                }
            )

        entry = self.add_entry(
            user,
            "Item",
            entity,
            values={
                "foo": "hoge",
                "bar": "fuga",
            },
        )

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % entity.id,
            json.dumps({}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"result": "Succeed in registering export processing. Please check Job list."},
        )

        job = Job.objects.last()
        self.assertEqual(job.operation, JobOperation.EXPORT_ENTRY_V2)
        self.assertEqual(job.status, JobStatus.DONE)
        self.assertRegex(job.text, r"^entry_ほげ_\d{4}_\d{2}_\d{2}_\d{2}_\d{2}\.yaml$")

        obj = load_export_payload(job.get_cache(), ImportType.ENTRY)

        self.assertEqual(len(obj), 1)
        entity_data = obj[0]
        self.assertEqual(entity_data["entity"], "ほげ")

        self.assertEqual(len(entity_data["entries"]), 1)
        entry_data = entity_data["entries"][0]
        self.assertEqual(entry_data["name"], "Item")
        self.assertEqual(entry_data["id"], entry.id)
        self.assertTrue("attrs" in entry_data)

        attrs_data = entry_data["attrs"]
        self.assertTrue(all(["name" in x and "value" in x for x in attrs_data]))
        self.assertEqual(len(attrs_data), entry.attrs.count())
        self.assertEqual(sorted([x["name"] for x in attrs_data]), sorted(["foo", "bar"]))
        self.assertTrue(all([x["value"] in ["hoge", "fuga"] for x in attrs_data]))

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % entity.id,
            json.dumps({"format": "CSV"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # check exported content
        content = Job.objects.filter(target=entity).last().get_cache().splitlines()
        # check header content is shown by expected order
        self.assertEqual(content[0], "Name,bar,foo")
        # check content value has expected order
        self.assertEqual(content[1], "Item,fuga,hoge")

        # append an unpermitted Attribute
        EntityAttr.objects.create(
            **{
                "name": "new_attr",
                "type": AttrType.STRING,
                "created_user": user,
                "parent_entity": entity,
                "is_public": False,
            }
        )

        # re-login with guest user
        self.guest_login("guest2")

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % entity.id,
            json.dumps({}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        obj = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)

        # check permitted attributes exist in the result
        self.assertTrue(all([x["name"] in ["foo", "bar"] for x in obj[0]["entries"][0]["attrs"]]))

        # check unpermitted attribute doesn't exist in the result
        self.assertFalse("new_attr" in obj[0]["entries"][0]["attrs"])

        ###
        # Check the case of canceling job
        ###
        with patch.object(Job, "is_canceled", return_value=True):
            resp = self.client.post(
                "/entry/api/v2/%d/export/" % entity.id,
                json.dumps({}),
                "application/json",
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"result": "Succeed in registering export processing. Please check Job list."},
        )

        job = Job.objects.last()
        self.assertEqual(job.operation, JobOperation.EXPORT_ENTRY_V2)
        self.assertRegex(job.text, r"^entry_ほげ_\d{4}_\d{2}_\d{2}_\d{2}_\d{2}\.yaml$")
        with self.assertRaises(OSError) as e:
            raise OSError

        if e.exception.errno == errno.ENOENT:
            job.get_cache()

    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_post_export_with_referrals(self):
        user = self.admin_login()

        entity = Entity.objects.create(name="entity", created_user=user)
        entity_attr_object = EntityAttr.objects.create(
            **{
                "name": "object",
                "type": AttrType.OBJECT,
                "created_user": user,
                "parent_entity": entity,
            }
        )
        entity_attr_object.referral.add(self.ref_entity)
        entity_attr_array_object = EntityAttr.objects.create(
            **{
                "name": "array_object",
                "type": AttrType.ARRAY_OBJECT,
                "created_user": user,
                "parent_entity": entity,
            }
        )
        entity_attr_array_object.referral.add(self.ref_entity)
        entity_attr_named_object = EntityAttr.objects.create(
            **{
                "name": "named_object",
                "type": AttrType.NAMED_OBJECT,
                "created_user": user,
                "parent_entity": entity,
            }
        )
        entity_attr_named_object.referral.add(self.ref_entity)
        entity_attr_named_object_without_key = EntityAttr.objects.create(
            **{
                "name": "named_object_without_key",
                "type": AttrType.NAMED_OBJECT,
                "created_user": user,
                "parent_entity": entity,
            }
        )
        entity_attr_named_object_without_key.referral.add(self.ref_entity)
        entity_attr_array_named_object = EntityAttr.objects.create(
            **{
                "name": "array_named_object",
                "type": AttrType.ARRAY_NAMED_OBJECT,
                "created_user": user,
                "parent_entity": entity,
            }
        )
        entity_attr_array_named_object.referral.add(self.ref_entity)

        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.get(name="object").add_value(self.user, self.ref_entry.id)
        entry.attrs.get(name="array_object").add_value(self.user, [self.ref_entry.id])
        entry.attrs.get(name="named_object").add_value(
            self.user, {"id": self.ref_entry.id, "name": "name1"}
        )
        entry.attrs.get(name="named_object_without_key").add_value(
            self.user, {"id": self.ref_entry.id, "name": ""}
        )
        entry.attrs.get(name="array_named_object").add_value(
            self.user,
            [{"id": self.ref_entry.id, "name": "name1"}, {"id": self.ref_entry.id, "name": ""}],
        )

        # delete referred entry
        self.ref_entry.delete()

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % entity.id,
            json.dumps({}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"result": "Succeed in registering export processing. Please check Job list."},
        )

        job = Job.objects.filter(target=entity).last()
        self.assertEqual(job.operation, JobOperation.EXPORT_ENTRY_V2)
        self.assertEqual(job.status, JobStatus.DONE)

        obj = load_export_payload(job.get_cache(), ImportType.ENTRY)

        self.assertEqual(len(obj), 1)
        entity_data = obj[0]
        self.assertEqual(entity_data["entity"], "entity")

        self.assertEqual(len(entity_data["entries"]), 1)
        entry_data = entity_data["entries"][0]
        self.assertEqual(entry_data["name"], "entry")
        self.assertTrue("attrs" in entry_data)

        attrs_data = entry_data["attrs"]
        self.assertTrue(all(["name" in x and "value" in x for x in attrs_data]))
        self.assertEqual(len(attrs_data), entry.attrs.count())

        # object related typed value refers deleted entry follows the rule:
        # on object type, value must be None
        # on array-object type, value must not have the element
        # on named-object type, value must be {"<name>": None}
        # on array-named-object type, value must not have the element
        self.assertEqual(
            sorted(attrs_data, key=lambda e: e["name"]),
            sorted(
                [
                    {"name": "object", "value": None},
                    {"name": "array_object", "value": []},
                    {"name": "named_object", "value": {"name1": None}},
                    {"name": "named_object_without_key", "value": {}},
                    {"name": "array_named_object", "value": [{"name1": None}]},
                ],
                key=lambda e: e["name"],
            ),
        )

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % entity.id,
            json.dumps({"format": "CSV"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_post_export_with_all_attribute(self):
        self.add_entry(
            self.user,
            "Entry",
            self.entity,
            values={
                "val": "hoge",
                "ref": self.ref_entry.id,
                "name": {"name": "hoge", "id": self.ref_entry.id},
                "bool": False,
                "date": "2018-12-31",
                "datetime": "2018-12-31T00:00:00+00:00",
                "group": self.group.id,
                "groups": [self.group.id],
                "text": "fuga",
                "vals": ["foo", "bar"],
                "refs": [self.ref_entry.id],
                "names": [
                    {"name": "foo", "id": self.ref_entry.id},
                    {"name": "bar", "id": self.ref_entry.id},
                ],
                "role": self.role.id,
                "roles": [self.role.id],
                "num": 123,
                "nums": [456, 789],
            },
        )

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % self.entity.id,
            json.dumps({}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        job = Job.objects.filter(target=self.entity).last()
        obj = load_export_payload(job.get_cache(), ImportType.ENTRY)
        self.assertEqual(
            obj[0]["entries"][0]["attrs"],
            [
                {"name": "val", "value": "hoge"},
                {"name": "vals", "value": ["foo", "bar"]},
                {"name": "ref", "value": {"entity": "ref_entity", "name": "r-0"}},
                {"name": "refs", "value": [{"entity": "ref_entity", "name": "r-0"}]},
                {"name": "name", "value": {"hoge": {"entity": "ref_entity", "name": "r-0"}}},
                {
                    "name": "names",
                    "value": [
                        {"foo": {"entity": "ref_entity", "name": "r-0"}},
                        {"bar": {"entity": "ref_entity", "name": "r-0"}},
                    ],
                },
                {"name": "group", "value": "group0"},
                {"name": "groups", "value": ["group0"]},
                {"name": "bool", "value": False},
                {"name": "text", "value": "fuga"},
                {"name": "date", "value": datetime.date(2018, 12, 31)},
                {"name": "role", "value": "role0"},
                {"name": "roles", "value": ["role0"]},
                {
                    "name": "datetime",
                    "value": datetime.datetime(2018, 12, 31, 0, 0, 0, tzinfo=datetime.timezone.utc),
                },
                {"name": "num", "value": 123},
                {"name": "nums", "value": [456, 789]},
            ],
        )

    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_get_export_csv_escape(self):
        user = self.admin_login()

        dummy_entity = Entity.objects.create(name="Dummy", created_user=user)
        dummy_entry = Entry(name='D,U"MM"Y', schema=dummy_entity, created_user=user)
        dummy_entry.save()

        CASES = [
            [AttrType.STRING, 'raison,de"tre', '"raison,de""tre"'],
            [AttrType.OBJECT, dummy_entry, '"D,U""MM""Y"'],
            [AttrType.TEXT, "1st line\r\n2nd line", '"1st line' + "\r\n" + '2nd line"'],
            [AttrType.NAMED_OBJECT, {"key": dummy_entry}, '"{\'key\': \'D,U""MM""Y\'}"'],
            [AttrType.ARRAY_STRING, ["one", "two", "three"], "\"['one', 'two', 'three']\""],
            [AttrType.ARRAY_OBJECT, [dummy_entry], '"[\'D,U""MM""Y\']"'],
            [
                AttrType.ARRAY_NAMED_OBJECT,
                [{"key1": dummy_entry}],
                '"[{\'key1\': \'D,U""MM""Y\'}]"',
            ],
        ]

        for type, value, expected in CASES:
            type_name = type.name
            attr_name = type_name + ',"ATTR"'

            test_entity = Entity.objects.create(name="TestEntity_" + type_name, created_user=user)

            test_entity_attr = EntityAttr.objects.create(
                name=attr_name,
                type=type,
                created_user=user,
                parent_entity=test_entity,
            )

            test_entry = Entry.objects.create(
                name=type_name + ',"ENTRY"', schema=test_entity, created_user=user
            )
            test_entry.save()

            test_attr = Attribute.objects.create(
                name=attr_name,
                schema=test_entity_attr,
                created_user=user,
                parent_entry=test_entry,
            )

            test_val = None

            if type & AttrType._ARRAY == 0:
                match type:
                    case AttrType.STRING:
                        test_val = AttributeValue.create(user=user, attr=test_attr, value=value)
                    case AttrType.OBJECT:
                        test_val = AttributeValue.create(user=user, attr=test_attr, referral=value)
                    case AttrType.TEXT:
                        test_val = AttributeValue.create(user=user, attr=test_attr, value=value)
                    case AttrType.NAMED_OBJECT:
                        [(k, v)] = value.items()
                        test_val = AttributeValue.create(
                            user=user, attr=test_attr, value=k, referral=v
                        )
            else:
                test_val = AttributeValue.create(user=user, attr=test_attr)
                test_val.set_status(AttributeValue.STATUS_DATA_ARRAY_PARENT)
                for child in value:
                    match type:
                        case AttrType.ARRAY_STRING:
                            AttributeValue.create(
                                user=user, attr=test_attr, value=child, parent_attrv=test_val
                            )
                        case AttrType.ARRAY_OBJECT:
                            AttributeValue.create(
                                user=user,
                                attr=test_attr,
                                referral=child,
                                parent_attrv=test_val,
                            )
                        case AttrType.ARRAY_NAMED_OBJECT:
                            [(k, v)] = child.items()
                            AttributeValue.create(
                                user=user,
                                attr=test_attr,
                                value=k,
                                referral=v,
                                parent_attrv=test_val,
                            )

            test_val.save()
            test_attr.values.add(test_val)
            test_attr.save()

            resp = self.client.post(
                "/entry/api/v2/%d/export/" % test_entity.id,
                json.dumps({"format": "CSV"}),
                "application/json",
            )
            self.assertEqual(resp.status_code, 200)

            content = Job.objects.filter(target=test_entity).last().get_cache()
            header = content.splitlines()[0]
            self.assertEqual(header, 'Name,"%s,""ATTR"""' % type_name)

            data = content.replace(header, "", 1).strip()
            self.assertEqual(data, '"%s,""ENTRY""",' % type_name + expected)

    def _preview_import(self, payload, **params):
        """Start item preview jobs, run them inline, and read the results back."""
        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        self.assertEqual(resp.status_code, 202)

        previews = []
        for job in resp.json()["result"]["jobs"]:
            query = "?" + urlencode(params) if params else ""
            preview = self.client.get("/job/api/v2/%d/preview%s" % (job["job_id"], query))
            self.assertEqual(preview.status_code, 200)
            previews.append(preview.json())
        return previews

    def test_import_preview_reports_creations_without_writing(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        [preview] = self._preview_import(payload)

        self.assertEqual(
            preview["summary"],
            {
                "created": 1,
                "updated": 0,
                "unchanged": 0,
                "skipped": 0,
                "errored": 0,
                "total": 1,
            },
        )
        [row] = preview["rows"]
        self.assertEqual(row["name"], "test-entry")
        self.assertEqual(row["action"], "create")
        self.assertIn(
            {"field": "val", "before": None, "after": "foo"},
            row["changes"],
        )

        # the preview did not create the item
        self.assertFalse(Entry.objects.filter(name="test-entry", is_active=True).exists())

    def test_import_preview_reports_the_attributes_that_would_change(self):
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        [preview] = self._preview_import(payload)

        self.assertEqual(preview["summary"]["updated"], 1)
        [row] = preview["rows"]
        self.assertEqual(row["action"], "update")
        self.assertIn(
            {"field": "val", "before": "before", "after": "foo"},
            row["changes"],
        )

        # the preview did not touch the value
        self.assertEqual(
            entry.attrs.get(schema__name="val").get_latest_value().get_value(), "before"
        )

    def test_import_preview_reports_no_change_for_an_identical_file(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            with patch(
                "entry.tasks.notify_create_entry.delay",
                Mock(side_effect=tasks.notify_create_entry),
            ):
                post_import(self, "/entry/api/v2/import/", payload, "application/yaml")

        [preview] = self._preview_import(payload)

        self.assertEqual(preview["summary"]["unchanged"], 1)
        self.assertEqual(preview["summary"]["updated"], 0)

    def test_import_preview_announces_a_trigger_that_would_fire(self):
        entity_attr = self.entity.attrs.get(name="val")
        TriggerCondition.register(
            self.entity,
            [{"attr_id": entity_attr.id, "cond": "foo"}],
            [{"attr_id": entity_attr.id, "values": ["triggered"]}],
        )

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        [preview] = self._preview_import(payload)

        # A trigger changes values the file never mentions, so a preview that
        # stayed silent about it would be describing the wrong outcome.
        [row] = preview["rows"]
        self.assertTrue(row["will_invoke_trigger"])

    def test_import_leaves_alone_an_item_changed_since_the_preview(self):
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        preview_job_id = resp.json()["result"]["jobs"][0]["job_id"]

        # Someone else edits the very attribute the file would overwrite.
        entry.attrs.get(schema__name="val").add_value(self.user, "changed by someone else")

        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            resp = post_import(
                self,
                "/entry/api/v2/import/?force=true&preview_job_id=%d" % preview_job_id,
                payload,
                "application/yaml",
            )
        self.assertEqual(resp.status_code, 200)

        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Skipped stale Entry: [test-entry]", job.text)

        # The other person's value survived: the preview the user approved no
        # longer described this item, so it was not applied.
        self.assertEqual(
            entry.attrs.get(schema__name="val").get_latest_value().get_value(),
            "changed by someone else",
        )

    def test_import_leaves_alone_an_item_someone_else_created_since_the_preview(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        preview_job_id = resp.json()["result"]["jobs"][0]["job_id"]

        # The preview said "create". Someone else gets there first with the same
        # name, so applying the preview would update their item, not create one.
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "theirs"})

        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            post_import(
                self,
                "/entry/api/v2/import/?force=true&preview_job_id=%d" % preview_job_id,
                payload,
                "application/yaml",
            )

        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertEqual(
            entry.attrs.get(schema__name="val").get_latest_value().get_value(), "theirs"
        )

    def test_import_applies_normally_when_nothing_changed_since_the_preview(self):
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        preview_job_id = resp.json()["result"]["jobs"][0]["job_id"]

        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            post_import(
                self,
                "/entry/api/v2/import/?force=true&preview_job_id=%d" % preview_job_id,
                payload,
                "application/yaml",
            )

        self.assertEqual(entry.attrs.get(schema__name="val").get_latest_value().get_value(), "foo")

    def test_preview_does_not_expose_its_internal_fingerprints(self):
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})
        self.assertTrue(entry)

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        [preview] = self._preview_import(payload)

        # The values a row would overwrite are recorded for the import to compare
        # against. They are database ids of no use to a client, so they stay in.
        for row in preview["rows"]:
            self.assertNotIn("baseline", row)

    def test_preview_can_be_downloaded_as_csv(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        job_id = resp.json()["result"]["jobs"][0]["job_id"]

        resp = self.client.get("/job/api/v2/%d/preview/download" % job_id)
        self.assertEqual(resp.status_code, 200)

        content = resp.content.decode("utf-8")
        self.assertIn("kind,name,action,reason,changes,will_invoke_trigger", content)
        self.assertIn("Item,test-entry,create", content)

    def test_import_preview_never_writes(self):
        self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        # An item import also reindexes and notifies, so its preview cannot lean
        # on a transaction to undo itself. It must simply not write.
        with patch.object(Entry, "save", side_effect=AssertionError("wrote Entry")):
            with patch.object(
                AttributeValue, "save", side_effect=AssertionError("wrote AttributeValue")
            ):
                [preview] = self._preview_import(payload)

        self.assertEqual(preview["summary"]["updated"], 1)

    def test_import_preview_reports_an_attribute_the_user_cannot_write(self):
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})
        attr = entry.attrs.get(schema__name="val")
        attr.is_public = False
        attr.default_permission = ACLType.Readable.id
        attr.save(update_fields=["is_public", "default_permission"])

        other = self._create_user("other")
        self.client.force_login(other)

        payload = yaml.dump(
            [
                {
                    "entity": self.entity.name,
                    "entries": [
                        {"name": "test-entry", "attrs": [{"name": "val", "value": "after"}]}
                    ],
                }
            ]
        )

        [preview] = self._preview_import(payload)

        # The import would leave this attribute alone. Calling that "unchanged"
        # would be true but misleading -- the file does ask for a change.
        [row] = preview["rows"]
        self.assertEqual(row["action"], "skip")
        self.assertEqual(row["reason"], "permission_denied")

    def _restrict_entry_to_readable(self, entry):
        entry.is_public = False
        entry.default_permission = ACLType.Readable.id
        entry.save(update_fields=["is_public", "default_permission"])

    def _rename_payload(self, entry, new_name, extra_entries=()):
        return yaml.dump(
            [
                {
                    "entity": self.entity.name,
                    "entries": [{"id": entry.id, "name": new_name, "attrs": []}, *extra_entries],
                }
            ]
        )

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_does_not_rename_an_item_the_user_cannot_write(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)

        # The importer can write the model, just not this particular item.
        other = self._create_user("other")
        self.client.force_login(other)

        payload = self._rename_payload(
            entry, "renamed-entry", extra_entries=[{"name": "new-entry", "attrs": []}]
        )
        resp = post_import(self, "/entry/api/v2/import/", payload, "application/yaml")
        self.assertEqual(resp.status_code, 200)

        entry.refresh_from_db()
        self.assertEqual(entry.name, "protected-entry")

        # The refusal is reported, and the rest of the file is still imported.
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Successfully imported: 1, Requested: 2", job.text)
        self.assertIn("Skipped Entry without permission: [renamed-entry]", job.text)
        self.assertTrue(
            Entry.objects.filter(name="new-entry", schema=self.entity, is_active=True).exists()
        )

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_renames_an_item_the_user_was_granted_write_on(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)

        other = self._create_user("other")
        self.role.users.add(other)
        entry.writable.roles.add(self.role)
        self.client.force_login(other)

        payload = self._rename_payload(entry, "renamed-entry")
        resp = post_import(self, "/entry/api/v2/import/", payload, "application/yaml")
        self.assertEqual(resp.status_code, 200)

        entry.refresh_from_db()
        self.assertEqual(entry.name, "renamed-entry")
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_refuses_an_unwritable_item_without_comparing_its_values(self):
        # Telling a no-op row apart would reveal whether the file matches values
        # the user may not be allowed to read, so every such row is refused.
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        entry.is_public = False
        entry.default_permission = ACLType.Nothing.id
        entry.save(update_fields=["is_public", "default_permission"])

        other = self._create_user("other")
        self.client.force_login(other)

        payload = self._rename_payload(entry, "protected-entry")

        [preview] = self._preview_import(payload)
        [row] = preview["rows"]
        self.assertEqual(row["action"], "skip")
        self.assertEqual(row["reason"], "permission_denied")

        resp = post_import(self, "/entry/api/v2/import/", payload, "application/yaml")
        self.assertEqual(resp.status_code, 200)

        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Skipped Entry without permission: [protected-entry]", job.text)

    def test_import_preview_refuses_an_unwritable_item_with_an_unknown_attribute(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)

        other = self._create_user("other")
        self.client.force_login(other)

        payload = yaml.dump(
            [
                {
                    "entity": self.entity.name,
                    "entries": [
                        {"name": "protected-entry", "attrs": [{"name": "nope", "value": "x"}]},
                        {"name": "new-entry", "attrs": []},
                    ],
                }
            ]
        )
        [preview] = self._preview_import(payload)

        # The refused row is reported and the rest of the file is still previewed.
        [refused, created] = preview["rows"]
        self.assertEqual(refused["action"], "skip")
        self.assertEqual(refused["reason"], "permission_denied")
        self.assertEqual(created["action"], "create")

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_does_not_change_values_of_an_item_the_user_cannot_write(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity, values={"val": "before"})
        self._restrict_entry_to_readable(entry)

        other = self._create_user("other")
        self.client.force_login(other)

        payload = yaml.dump(
            [
                {
                    "entity": self.entity.name,
                    "entries": [
                        {"name": "protected-entry", "attrs": [{"name": "val", "value": "after"}]}
                    ],
                }
            ]
        )
        resp = post_import(self, "/entry/api/v2/import/", payload, "application/yaml")
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(entry.get_attrv("val").value, "before")
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Skipped Entry without permission: [protected-entry]", job.text)

    def test_import_preview_reports_a_rename_of_an_item_the_user_cannot_write(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)

        other = self._create_user("other")
        self.client.force_login(other)

        [preview] = self._preview_import(self._rename_payload(entry, "renamed-entry"))

        # The preview must not promise a rename the import will refuse.
        [row] = preview["rows"]
        self.assertEqual(row["action"], "skip")
        self.assertEqual(row["reason"], "permission_denied")

    def _import_from_preview(self, payload, before_import):
        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        preview_job_id = resp.json()["result"]["jobs"][0]["job_id"]

        before_import()

        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            resp = post_import(
                self,
                "/entry/api/v2/import/?force=true&preview_job_id=%d" % preview_job_id,
                payload,
                "application/yaml",
            )
        self.assertEqual(resp.status_code, 200)
        return Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()

    def test_import_leaves_alone_an_item_granted_after_the_preview_refused_it(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)

        other = self._create_user("other")
        self.role.users.add(other)
        self.client.force_login(other)

        # The user approved a preview that said this row would be skipped.
        job = self._import_from_preview(
            self._rename_payload(entry, "renamed-entry"),
            before_import=lambda: entry.writable.roles.add(self.role),
        )

        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Skipped stale Entry: [renamed-entry]", job.text)
        entry.refresh_from_db()
        self.assertEqual(entry.name, "protected-entry")

    def test_import_does_not_create_an_item_for_a_row_the_preview_refused(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)

        other = self._create_user("other")
        self.client.force_login(other)

        # Once the protected item is gone, the row would match nothing.
        job = self._import_from_preview(
            self._rename_payload(entry, "protected-entry"), before_import=entry.delete
        )

        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Skipped stale Entry: [protected-entry]", job.text)
        self.assertFalse(
            Entry.objects.filter(name="protected-entry", schema=self.entity, is_active=True)
        )

    def test_refused_row_does_not_affect_the_import_of_another_model(self):
        entry = self.add_entry(self.user, "shared", self.entity)
        self._restrict_entry_to_readable(entry)
        self.create_entity(self.user, "other-model")

        other = self._create_user("other")
        self.client.force_login(other)

        # The preview id of the first model is handed to the imports of both.
        rows = [{"name": "shared", "attrs": []}]
        self._import_from_preview(
            yaml.dump(
                [
                    {"entity": self.entity.name, "entries": rows},
                    {"entity": "other-model", "entries": rows},
                ]
            ),
            before_import=lambda: None,
        )

        self.assertTrue(
            Entry.objects.filter(name="shared", schema__name="other-model", is_active=True).exists()
        )

    def test_refused_row_does_not_block_another_row_of_the_same_name(self):
        entry = self.add_entry(self.user, "protected-entry", self.entity)
        self._restrict_entry_to_readable(entry)
        writable = self.add_entry(self.user, "shared", self.entity, values={"val": "before"})

        other = self._create_user("other")
        self.client.force_login(other)

        applied = {"name": "shared", "attrs": [{"name": "val", "value": "after"}]}
        refused = {"id": entry.id, "name": "shared", "attrs": []}
        for value, rows in [("first", [applied, refused]), ("last", [refused, applied])]:
            with self.subTest(applied=value):
                applied["attrs"][0]["value"] = value
                payload = yaml.dump([{"entity": self.entity.name, "entries": rows}])
                job = self._import_from_preview(payload, before_import=lambda: None)

                self.assertIn("Successfully imported: 1, Requested: 2", job.text)
                self.assertIn("Skipped Entry without permission: [shared]", job.text)
                self.assertEqual(writable.get_attrv("val").value, value)

    def test_import_preview_warns_about_references_it_cannot_resolve(self):
        payload = yaml.dump(
            [
                {
                    "entity": "test-entity",
                    "entries": [
                        {
                            "name": "test-entry",
                            "attrs": [{"name": "ref", "value": "no-such-item"}],
                        }
                    ],
                }
            ]
        )

        [preview] = self._preview_import(payload)

        [row] = preview["rows"]
        # The importer stores an unresolvable reference as an empty value and says
        # nothing about it, so the preview is the only place a user can see it.
        self.assertEqual(row["action"], "create")
        self.assertEqual(row["reason"], "ref: 参照先が見つかりません (no-such-item)")

    def test_import_preview_reports_a_row_the_import_would_reject(self):
        payload = yaml.dump(
            [
                {
                    "entity": "test-entity",
                    "entries": [
                        {"name": "bad-value", "attrs": [{"name": "num", "value": "not-a-number"}]}
                    ],
                }
            ]
        )

        [preview] = self._preview_import(payload)

        self.assertEqual(preview["summary"]["errored"], 1)
        [row] = preview["rows"]
        self.assertEqual(row["action"], "error")
        # The importer's own complaint is passed through, so the file can be
        # fixed without running the import to find out what it objects to.
        self.assertIn("is not a valid number string", row["reason"])

    def test_import_preview_keeps_the_message_of_a_nested_error(self):
        payload = yaml.dump(
            [
                {
                    "entity": "test-entity",
                    "entries": [
                        {"name": "bad-attr", "attrs": [{"name": "no-such-attr", "value": "x"}]}
                    ],
                }
            ]
        )

        [preview] = self._preview_import(payload)

        [row] = preview["rows"]
        self.assertEqual(row["action"], "error")
        # Errors reported per attribute are keyed by row index, so reading only
        # the top level would reduce this to "attrs: 0".
        self.assertEqual(row["reason"], "attrs: 0: id: This field is required.")

    def test_import_preview_starts_one_job_per_model_in_the_file(self):
        other = self.create_entity(self.user, "other-entity", attrs=[])
        payload = yaml.dump(
            [
                {"entity": "test-entity", "entries": [{"name": "in-first", "attrs": []}]},
                {"entity": "other-entity", "entries": [{"name": "in-second", "attrs": []}]},
            ]
        )

        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        self.assertEqual(resp.status_code, 202)

        result = resp.json()["result"]
        self.assertEqual(result["error"], [])
        self.assertEqual(
            [(x["entity"], Job.objects.get(id=x["job_id"]).target.id) for x in result["jobs"]],
            [("test-entity", self.entity.id), ("other-entity", other.id)],
        )

    def test_import_preview_reports_models_it_cannot_preview(self):
        denied = self.create_entity(self.user, "denied-entity", attrs=[])
        denied.is_public = False
        denied.save()

        payload = yaml.dump(
            [
                {"entity": "no-such-entity", "entries": []},
                {"entity": "denied-entity", "entries": []},
            ]
        )

        other_user = self._create_user("other-user")
        self.client.force_login(other_user)
        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")

        # Nothing can be previewed, and the caller is told why for each model
        # rather than being handed an empty preview.
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(
            resp.json()["result"],
            {
                "jobs": [],
                "error": [
                    "no-such-entity: Entity does not exists.",
                    "denied-entity: Entity is permission denied.",
                ],
            },
        )

    def test_import_preview_is_forbidden_for_readonly_user(self):
        readonly = self._create_user("readonly-user")
        readonly.authenticate_type = User.AuthenticateType.AUTH_TYPE_LOCAL
        readonly.is_readonly = True
        readonly.save()
        self.client.force_login(readonly)

        payload = yaml.dump([{"entity": "test-entity", "entries": []}])
        resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")

        self.assertEqual(resp.status_code, 403)

    def test_import_rejects_a_preview_job_id_that_is_not_a_number(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            resp = post_import(
                self,
                "/entry/api/v2/import/?preview_job_id=not-a-number",
                payload,
                "application/yaml",
            )

        # A typo in the query string is the client's mistake, not a server error.
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).exists())

    def test_import_ignores_a_preview_that_belongs_to_someone_else(self):
        entry = self.add_entry(self.user, "test-entry", self.entity, values={"val": "before"})

        fp = self.open_fixture_file("import_data_v2.yaml")
        payload = fp.read()
        fp.close()

        with patch(
            "entry.tasks.import_entries_preview_v2.delay",
            Mock(side_effect=tasks.import_entries_preview_v2),
        ):
            resp = self.client.post("/entry/api/v2/import/preview/", payload, "application/yaml")
        preview_job_id = resp.json()["result"]["jobs"][0]["job_id"]

        # Someone else edits the attribute, then imports quoting a preview that
        # is not theirs. The values it recorded must not gate their import.
        entry.attrs.get(schema__name="val").add_value(self.user, "changed by someone else")

        other_user = self._create_user("other-user")
        self.client.force_login(other_user)
        with patch(
            "entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2)
        ):
            resp = post_import(
                self,
                "/entry/api/v2/import/?force=true&preview_job_id=%d" % preview_job_id,
                payload,
                "application/yaml",
            )
        self.assertEqual(resp.status_code, 200)

        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)
        self.assertEqual(entry.attrs.get(schema__name="val").get_latest_value().get_value(), "foo")

    @patch("entry.tasks.notify_create_entry.delay", Mock(side_effect=tasks.notify_create_entry))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_create_entry(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job = Job.objects.get(operation=JobOperation.IMPORT_ENTRY_V2)
        self.assertEqual(job.status, JobStatus.DONE)
        self.assertEqual(job.text, "Successfully imported: 1, Requested: 1")
        self.assertEqual(
            resp.json(),
            {
                "result": {
                    "error": [],
                    "job_ids": [job.id],
                }
            },
        )

        result = AdvancedSearchService.search_entries(
            self.user, [self.entity.id], is_output_all=True
        )
        self.assertEqual(result.ret_count, 1)
        self.assertEqual(result.ret_values[0].entry["name"], "test-entry")
        self.assertEqual(result.ret_values[0].entity["name"], "test-entity")
        attrs = {
            "bool": True,
            "date": "2018-12-31",
            "datetime": "2018-12-31T00:00:00+00:00",
            "group": {"id": self.group.id, "name": "group0"},
            "groups": [{"id": self.group.id, "name": "group0"}],
            "name": {"foo": {"id": self.ref_entry.id, "name": "r-0"}},
            "names": [{"foo": {"id": self.ref_entry.id, "name": "r-0"}}],
            "ref": {"id": self.ref_entry.id, "name": "r-0"},
            "refs": [{"id": self.ref_entry.id, "name": "r-0"}],
            "text": "foo\nbar",
            "val": "foo",
            "vals": ["foo"],
            "role": {"id": self.role.id, "name": "role0"},
            "roles": [{"id": self.role.id, "name": "role0"}],
            "num": 123.45,
            "nums": [123.45, 67.89, -45.67],
        }
        for attr_name in result.ret_values[0].attrs:
            self.assertEqual(result.ret_values[0].attrs[attr_name]["value"], attrs[attr_name])

        entry = Entry.objects.get(name="test-entry")
        job_notify = Job.objects.get(target=entry, operation=JobOperation.NOTIFY_CREATE_ENTRY)
        self.assertEqual(job_notify.status, JobStatus.DONE)

    @patch("entry.tasks.notify_update_entry.delay", Mock(side_effect=tasks.notify_update_entry))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_update_entry(self):
        entry = self.add_entry(self.user, "test-entry", self.entity)
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job = Job.objects.get(operation=JobOperation.IMPORT_ENTRY_V2)
        self.assertEqual(job.status, JobStatus.DONE)

        result = AdvancedSearchService.search_entries(
            self.user, [self.entity.id], is_output_all=True
        )
        self.assertEqual(result.ret_count, 1)
        self.assertEqual(result.ret_values[0].entry, {"id": entry.id, "name": "test-entry"})
        attrs = {
            "val": "foo",
            "vals": ["foo"],
            "ref": {"id": self.ref_entry.id, "name": "r-0"},
            "refs": [{"id": self.ref_entry.id, "name": "r-0"}],
            "name": {"foo": {"id": self.ref_entry.id, "name": "r-0"}},
            "names": [{"foo": {"id": self.ref_entry.id, "name": "r-0"}}],
            "group": {"id": self.group.id, "name": "group0"},
            "groups": [{"id": self.group.id, "name": "group0"}],
            "bool": True,
            "text": "foo\nbar",
            "date": "2018-12-31",
            "role": {"id": self.role.id, "name": "role0"},
            "roles": [{"id": self.role.id, "name": "role0"}],
            "num": 123.45,
            "nums": [123.45, 67.89, -45.67],
            "datetime": "2018-12-31T00:00:00+00:00",
        }
        for attr_name in result.ret_values[0].attrs:
            self.assertEqual(result.ret_values[0].attrs[attr_name]["value"], attrs[attr_name])

        job_notify = Job.objects.get(target=entry, operation=JobOperation.NOTIFY_UPDATE_ENTRY)
        self.assertEqual(job_notify.status, JobStatus.DONE)

        # Update only some attributes
        fp = self.open_fixture_file("import_data_v2_update_some.yaml")
        resp = post_import(self, "/entry/api/v2/import/?force=true", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        result = AdvancedSearchService.search_entries(
            self.user, [self.entity.id], is_output_all=True
        )
        attrs["val"] = "bar"
        for attr_name in result.ret_values[0].attrs:
            self.assertEqual(result.ret_values[0].attrs[attr_name]["value"], attrs[attr_name])

        # Update remove attribute value
        fp = self.open_fixture_file("import_data_v2_update_remove.yaml")
        resp = post_import(self, "/entry/api/v2/import/?force=true", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        result = AdvancedSearchService.search_entries(
            self.user, [self.entity.id], is_output_all=True
        )
        attrs = {
            "val": "",
            "vals": [],
            "ref": {"id": "", "name": ""},
            "refs": [],
            "name": {"": {"id": "", "name": ""}},
            "names": [],
            "group": {"id": "", "name": ""},
            "groups": [],
            "bool": False,
            "text": "",
            "date": None,
            "role": {"id": "", "name": ""},
            "roles": [],
            "num": 123.45,  # Should remain unchanged from first import
            "nums": [123.45, 67.89, -45.67],  # Should remain unchanged from first import
            "datetime": None,
        }
        for attr_name in result.ret_values[0].attrs:
            if "value" in result.ret_values[0].attrs[attr_name]:
                self.assertEqual(result.ret_values[0].attrs[attr_name]["value"], attrs[attr_name])

    @patch("entry.tasks.notify_update_entry.delay", Mock(side_effect=tasks.notify_update_entry))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_update_named_object_boolean_attrs(self):
        # Regression test: the boolean flag of (ARRAY_)NAMED_OBJECT_BOOLEAN was dropped
        # while converting import data, so the value was never treated as updated.
        user = self.user

        ref_entity = Entity.objects.create(name="BoolRefEntity", created_user=user)
        ref_entry = Entry.objects.create(name="ref", schema=ref_entity, created_user=user)
        ref_entry.register_es()

        entity = Entity.objects.create(name="BoolEntity", created_user=user)
        for name, attr_type in [
            ("nobool", AttrType.NAMED_OBJECT_BOOLEAN),
            ("arr_nobool", AttrType.ARRAY_NAMED_OBJECT_BOOLEAN),
        ]:
            entity_attr = EntityAttr.objects.create(
                name=name,
                type=attr_type,
                created_user=user,
                parent_entity=entity,
            )
            entity_attr.referral.add(ref_entity)

        entry = Entry.objects.create(name="item", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.get(schema__name="nobool").add_value(
            user, {"name": "key1", "id": ref_entry, "boolean": False}
        )
        entry.attrs.get(schema__name="arr_nobool").add_value(
            user, [{"name": "key2", "id": ref_entry, "boolean": False}]
        )

        def _latest_booleans():
            single = entry.attrs.get(schema__name="nobool").get_latest_value()
            array = entry.attrs.get(schema__name="arr_nobool").get_latest_value()
            return (single.boolean, [x.boolean for x in array.data_array.all()])

        def _import(query, value_single, value_array):
            resp = post_import(
                self,
                "/entry/api/v2/import/%s" % query,
                yaml.dump(
                    [
                        {
                            "entity": "BoolEntity",
                            "entries": [
                                {
                                    "name": "item",
                                    "attrs": [
                                        {"name": "nobool", "value": value_single},
                                        {"name": "arr_nobool", "value": value_array},
                                    ],
                                }
                            ],
                        }
                    ]
                ),
                "application/yaml",
            )
            self.assertEqual(resp.status_code, 200)
            job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
            self.assertEqual(job.status, JobStatus.DONE)

        self.assertEqual(_latest_booleans(), (False, [False]))

        # the flag is nested in the referral, as the yaml export emits it
        referral = {"entity": "BoolRefEntity", "name": "ref", "boolean": True}
        _import("", {"key1": referral}, [{"key2": referral}])
        self.assertEqual(_latest_booleans(), (True, [True]))

        # the flag is a sibling of the name key, as AttributeValue.get_value() emits it
        _import(
            "?force=true",
            {"key1": "ref", "boolean": False},
            [{"key2": "ref", "boolean": False}],
        )
        self.assertEqual(_latest_booleans(), (False, [False]))

        # the referral itself must survive both import shapes
        array = entry.attrs.get(schema__name="arr_nobool").get_latest_value()
        self.assertEqual(
            [(x.value, x.referral.id) for x in array.data_array.all()],
            [("key2", ref_entry.id)],
        )

    @patch("entry.tasks.notify_update_entry.delay", Mock(side_effect=tasks.notify_update_entry))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_import_update_entry_with_id(self):
        """
        This tests updating processing works correctly when entry ID is specified in import data.
        """
        # create initial item
        model = self.create_entity(
            self.user, "TestModel", attrs=[{"name": "val", "type": AttrType.STRING}]
        )
        item = self.add_entry(self.user, "OriginalItem", model, values={"val": "initial value"})

        # export Items that includes the created one
        resp = self.client.post(
            "/entry/api/v2/%d/export/" % model.id, json.dumps({}), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        exported_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)

        # then, change the "item" that would be updated by subsequent import processing
        item.name = "ChangedItem"
        item.attrs.get(name="val").add_value(self.user, "changed value")
        item.save()

        # import exported data again
        resp = post_import(
            self, "/entry/api/v2/import/?force=true", exported_data, "application/yaml"
        )
        self.assertEqual(resp.status_code, 200)

        # There is no created item, and only one item has been updated
        self.assertEqual(Entry.objects.filter(schema=model, is_active=True).count(), 1)

        # check importing job was done successfully
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        # check target item has been updated back to the exported state
        item.refresh_from_db()
        self.assertEqual(item.name, "OriginalItem")
        self.assertEqual(item.get_attrv("val").value, "initial value")

    @patch("entry.tasks.notify_update_entry.delay", Mock(side_effect=tasks.notify_update_entry))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_import_update_entry_with_id_prevent_duplicated_name(self):
        """
        This tests import processing to update item as duplicated name is prevented.
        """
        # create initial item
        model = self.create_entity(
            self.user, "TestModel", attrs=[{"name": "val", "type": AttrType.STRING}]
        )
        [self.add_entry(self.user, "item-%s" % x, model) for x in range(2)]

        # export Items that includes the created one
        resp = self.client.post(
            "/entry/api/v2/%d/export/" % model.id, json.dumps({}), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        exported_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)

        # update exported data to make duplicated name situation on import processing
        exported_data[0]["entries"][0]["name"] = "item-1"  # same as items[1].name

        # import exported data again
        resp = post_import(
            self, "/entry/api/v2/import/?force=true", exported_data, "application/yaml"
        )
        self.assertEqual(resp.status_code, 200)

        # Check importing job was failed due to duplicated name
        job = Job.objects.filter(operation=JobOperation.IMPORT_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Failed import Entry: [item-1:", job.text)

        # Check each Items have individual names has after importing processing
        self.assertEqual(
            [x.name for x in Entry.objects.filter(schema=model, is_active=True)],
            ["item-0", "item-1"],
        )

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_multi_entity(self):
        entity1 = self.create_entity(self.user, "test-entity1")
        entity2 = self.create_entity(self.user, "test-entity2")
        fp = self.open_fixture_file("import_data_v2_multi_entity.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job1 = Job.objects.get(target=entity1, operation=JobOperation.IMPORT_ENTRY_V2)
        job2 = Job.objects.get(target=entity2, operation=JobOperation.IMPORT_ENTRY_V2)
        self.assertEqual(job1.text, "Successfully imported: 1, Requested: 1")
        self.assertEqual(job2.text, "Successfully imported: 1, Requested: 1")
        self.assertEqual(
            resp.json(),
            {
                "result": {
                    "error": [],
                    "job_ids": [job1.id, job2.id],
                }
            },
        )

        result = AdvancedSearchService.search_entries(self.user, [entity1.id, entity2.id])
        self.assertEqual(result.ret_count, 2)
        self.assertEqual(result.ret_values[0].entry["name"], "test-entry1")
        self.assertEqual(result.ret_values[0].entity["name"], "test-entity1")
        self.assertEqual(result.ret_values[1].entry["name"], "test-entry2")
        self.assertEqual(result.ret_values[1].entity["name"], "test-entity2")

    @patch("entry.tasks.notify_create_entry.delay", Mock(side_effect=tasks.notify_create_entry))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_entry_has_referrals_with_entities(self):
        ref_entity2: Entity = self.create_entity(self.user, "ref_entity2")
        attr: EntityAttr = self.entity.attrs.get(name="ref")
        attr.referral.add(ref_entity2)

        fp = self.open_fixture_file("import_data_v2_with_entities.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job = Job.objects.get(operation=JobOperation.IMPORT_ENTRY_V2)
        self.assertEqual(job.status, JobStatus.DONE)
        self.assertEqual(job.text, "Successfully imported: 1, Requested: 1")
        self.assertEqual(
            resp.json(),
            {
                "result": {
                    "error": [],
                    "job_ids": [job.id],
                }
            },
        )

        result = AdvancedSearchService.search_entries(
            self.user, [self.entity.id], is_output_all=True
        )
        self.assertEqual(result.ret_count, 1)
        self.assertEqual(result.ret_values[0].entry["name"], "test-entry")
        self.assertEqual(result.ret_values[0].entity["name"], "test-entity")
        attrs = {
            "bool": True,
            "date": "2018-12-31",
            "group": {"id": self.group.id, "name": "group0"},
            "groups": [{"id": self.group.id, "name": "group0"}],
            "name": {"foo": {"id": self.ref_entry.id, "name": "r-0"}},
            "names": [{"foo": {"id": self.ref_entry.id, "name": "r-0"}}],
            "ref": {"id": self.ref_entry.id, "name": "r-0"},
            "refs": [{"id": self.ref_entry.id, "name": "r-0"}],
            "text": "foo\nbar",
            "val": "foo",
            "vals": ["foo"],
            "role": {"id": self.role.id, "name": "role0"},
            "roles": [{"id": self.role.id, "name": "role0"}],
            "num": 123.45,
            "nums": [],
            "datetime": "2018-12-31T00:00:00+00:00",
        }
        for attr_name in result.ret_values[0].attrs:
            self.assertEqual(result.ret_values[0].attrs[attr_name]["value"], attrs[attr_name])

        entry = Entry.objects.get(name="test-entry")
        job_notify = Job.objects.get(target=entry, operation=JobOperation.NOTIFY_CREATE_ENTRY)
        self.assertEqual(job_notify.status, JobStatus.DONE)

        with self.assertLogs(logger=Logger, level=logging.WARNING) as warning_log:
            fp = self.open_fixture_file("import_data_v2.yaml")
            resp = post_import(
                self, "/entry/api/v2/import/?force=true", fp.read(), "application/yaml"
            )
            fp.close()
            self.assertEqual(
                warning_log.output,
                [
                    "WARNING:airone:ambiguous object given: entry name(r-0), "
                    "entity names(['ref_entity', 'ref_entity2'])"
                ],
            )

    def test_import_invalid_data(self):
        # nothing data
        resp = post_import(self, "/entry/api/v2/import/", None, "application/yaml")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "non_field_errors": [
                    {
                        "code": "AE-121000",
                        "message": 'Expected a list of items but got type "dict".',
                    }
                ]
            },
        )

        # wrong content-type
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/json")
        fp.close()
        self.assertEqual(resp.status_code, 415)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-130000",
                "message": 'Unsupported media type "application/json" in request.',
            },
        )

        # faild parse yaml
        fp = self.open_fixture_file("import_data_v2_failed_parse.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "AE-140000")
        self.assertTrue("YAML parse error" in resp.json()["message"])

        # faild scan yaml
        fp = self.open_fixture_file("import_data_v2_failed_scan.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["code"], "AE-140000")
        self.assertTrue("YAML parse error" in resp.json()["message"])

        # invalid param
        fp = self.open_fixture_file("import_data_v2_invalid_param.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 400)

        # invalid required param (entity, entries)
        self.assertEqual(
            resp.json()[0],
            {
                "entity": [{"code": "AE-113000", "message": "This field is required."}],
                "entries": [{"code": "AE-113000", "message": "This field is required."}],
            },
        )

        # invalid type param (entity, entries)
        self.assertEqual(
            resp.json()[1],
            {
                "entity": [{"code": "AE-121000", "message": "Not a valid string."}],
                "entries": [
                    {
                        "code": "AE-121000",
                        "message": 'Expected a list of items but got type "str".',
                    }
                ],
            },
        )

        # invalid type param (entries)
        self.assertEqual(
            resp.json()[2]["entries"]["0"],
            {
                "non_field_errors": [
                    {
                        "code": "AE-121000",
                        "message": "Invalid data. Expected a dictionary, but got str.",
                    }
                ]
            },
        )

        # invalid required param (entries)
        self.assertEqual(
            resp.json()[2]["entries"]["1"],
            {"name": [{"code": "AE-113000", "message": "This field is required."}]},
        )

        # invalid type param (name, attrs)
        self.assertEqual(
            resp.json()[2]["entries"]["2"],
            {
                "attrs": [
                    {
                        "code": "AE-121000",
                        "message": 'Expected a list of items but got type "str".',
                    }
                ],
                "name": [{"code": "AE-121000", "message": "Not a valid string."}],
            },
        )

        # invalid type param (attrs)
        self.assertEqual(
            resp.json()[2]["entries"]["3"]["attrs"]["0"],
            {
                "non_field_errors": [
                    {
                        "code": "AE-121000",
                        "message": "Invalid data. Expected a dictionary, but got str.",
                    }
                ]
            },
        )

        # invalid required param (name, value)
        self.assertEqual(
            resp.json()[2]["entries"]["3"]["attrs"]["1"],
            {
                "name": [{"code": "AE-113000", "message": "This field is required."}],
                "value": [{"code": "AE-113000", "message": "This field is required."}],
            },
        )

        # invalid type param (name)
        self.assertEqual(
            resp.json()[2]["entries"]["3"]["attrs"]["2"]["name"],
            [{"code": "AE-121000", "message": "Not a valid string."}],
        )

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_invalid_data_value(self):
        fp = self.open_fixture_file("import_data_v2_invalid_value.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        job_id = resp.json()["result"]["job_ids"][0]
        job = Job.objects.get(id=job_id)
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Successfully imported:", job.text)
        self.assertIn("Requested:", job.text)

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_invalid_data_entity(self):
        # not exsits entity
        fp = self.open_fixture_file("import_data_v2_invalid_entity.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()["result"], {"job_ids": [], "error": ["no-entity: Entity does not exists."]}
        )

        # permission nothing entity
        self.entity.is_public = False
        self.entity.save()
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()["result"],
            {"job_ids": [], "error": ["test-entity: Entity is permission denied."]},
        )

        # permission readble entity
        self.role.users.add(self.user)
        self.entity.readable.roles.add(self.role)
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()["result"],
            {"job_ids": [], "error": ["test-entity: Entity is permission denied."]},
        )

        # permission writable entity
        self.role.users.add(self.user)
        self.entity.writable.roles.add(self.role)
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 200)
        job = Job.objects.get(target=self.entity, operation=JobOperation.IMPORT_ENTRY_V2)
        self.assertEqual(resp.json()["result"], {"job_ids": [job.id], "error": []})

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_warning(self):
        fp = self.open_fixture_file("import_data_v2_warning.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job_id = resp.json()["result"]["job_ids"][0]
        job = Job.objects.get(id=job_id)
        self.assertEqual(job.status, JobStatus.WARNING)
        self.assertIn("Failed import Entry: [test-entry1:", job.text)
        self.assertTrue(Entry.objects.filter(name="test-entry2").exists())

    @patch.object(Job, "is_canceled", Mock(return_value=True))
    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_cancel(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()

        self.assertEqual(resp.status_code, 200)
        job_id = resp.json()["result"]["job_ids"][0]
        job = Job.objects.get(id=job_id)
        self.assertEqual(job.status, JobStatus.CANCELED)
        self.assertEqual(job.text, "Now importing... (progress: [    1/    1])")
        self.assertFalse(Entry.objects.filter(name="test-entry").exists())

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_frequent_jobs(self):
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 200)

        # without force param, it should exceed the limit
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/?force=false", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 400)

        # with force param, it should ignore the limit
        fp = self.open_fixture_file("import_data_v2.yaml")
        resp = post_import(self, "/entry/api/v2/import/?force=true", fp.read(), "application/yaml")
        fp.close()
        self.assertEqual(resp.status_code, 200)

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_advanced_search_result(self):
        user = self._create_user("admin", is_superuser=True)

        ref_entity = Entity.objects.create(name="Referred Entity", created_user=user)
        ref_entry = Entry.objects.create(name="ref_entry", schema=ref_entity, created_user=user)
        grp_entry = Group.objects.create(name="group_entry")
        role_entry = Role.objects.create(name="role_entry")
        attr_info = {
            "str": {"type": AttrType.STRING, "value": "foo"},
            "text": {"type": AttrType.TEXT, "value": "foo"},
            "bool": {"type": AttrType.BOOLEAN, "value": True},
            "date": {"type": AttrType.DATE, "value": "2020-01-01"},
            "obj": {"type": AttrType.OBJECT, "value": ref_entry},
            "grp": {"type": AttrType.GROUP, "value": grp_entry},
            "role": {"type": AttrType.ROLE, "value": role_entry},
            "name": {
                "type": AttrType.NAMED_OBJECT,
                "value": {"name": "bar", "id": ref_entry.id},
            },
            "arr_str": {"type": AttrType.ARRAY_STRING, "value": ["foo"]},
            "arr_obj": {"type": AttrType.ARRAY_OBJECT, "value": [ref_entry]},
            "arr_grp": {"type": AttrType.ARRAY_GROUP, "value": [grp_entry]},
            "arr_role": {"type": AttrType.ARRAY_ROLE, "value": [role_entry]},
            "arr_name": {
                "type": AttrType.ARRAY_NAMED_OBJECT,
                "value": [{"name": "hoge", "id": ref_entry.id}],
            },
        }

        entity = Entity.objects.create(name="Entity", created_user=user)
        for attr_name, info in attr_info.items():
            EntityAttr.objects.create(
                **{
                    "name": attr_name,
                    "type": info["type"],
                    "created_user": user,
                    "parent_entity": entity,
                }
            )

        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        for attr_name, info in attr_info.items():
            attr = entry.attrs.get(schema__name=attr_name)
            attr.add_value(user, info["value"])

        # register entry information to the index database
        entry.register_es()

        exporting_attrs = [
            {"name": "str", "value": "foo"},
            {"name": "text", "value": "foo"},
            {"name": "bool", "value": "True"},
            {"name": "date", "value": "2020-01-01"},
            {"name": "obj", "value": "ref_entry"},
            {"name": "grp", "value": "group_entry"},
            {"name": "role", "value": "role_entry"},
            {"name": "name", "value": "bar: ref_entry"},
            {"name": "arr_str", "value": "foo"},
            {"name": "arr_obj", "value": "ref_entry"},
            {"name": "arr_grp", "value": "group_entry"},
            {"name": "arr_role", "value": "role_entry"},
            {"name": "arr_name", "value": "hoge: ref_entry"},
        ]

        # test to export_search_result without mandatory params
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("entities", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("export_style", resp.json())

        # test to export_search_result with invalid params
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": "hoge",
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("entities", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [{"key": "value"}],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("entities", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": ["hoge"],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("entities", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [9999],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("entities", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": "hoge",
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": ["hoge"],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"hoge": "value"}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": ["hoge"]}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": "hoge", "keyword": ["hoge"]}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "hoge",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("export_style", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                    "hint_entry": [],  # invalid type
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("hint_entry", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                    "has_referral": "hoge",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("has_referral", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                    "referral_name": [],
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("referral_name", resp.json())

        # test to show advanced_search_result page with large param
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": "attr"}],
                    "export_style": "csv",
                    "hint_entry": {
                        "filter_key": EntryFilterKey.TEXT_CONTAINED,
                        "keyword": "a" * 250,
                    },
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("hint_entry", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": "attr", "keyword": "a" * 250}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("attrinfo", resp.json())

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": "attr"}],
                    "export_style": "csv",
                    "hint_entry": {
                        "filter_key": EntryFilterKey.TEXT_CONTAINED,
                        "keyword": "a" * 249,
                    },
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": "attr", "keyword": "a" * 249}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # send request to export data
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": x["name"]} for x in exporting_attrs],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # verifying result has referral entry's infomations
        csv_contents = [x for x in Job.objects.last().get_cache().splitlines() if x]

        # checks all attribute are exported in order of specified sequence
        self.assertEqual(
            csv_contents[0], "Entity,Name,%s" % ",".join([x["name"] for x in exporting_attrs])
        )

        # checks all data value are exported
        self.assertEqual(
            csv_contents[1], "Entity,entry,%s" % ",".join([x["value"] for x in exporting_attrs])
        )

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_advanced_search_result_with_referral(self):
        user = self._create_user("admin", is_superuser=True)

        # initialize Entities
        ref_entity = Entity.objects.create(name="Referred Entity", created_user=user)
        entity = Entity.objects.create(name="entity", created_user=user)
        entity_attr = EntityAttr.objects.create(
            name="attr_ref",
            type=AttrType.OBJECT,
            created_user=user,
            parent_entity=entity,
        )
        entity_attr.referral.add(ref_entity)

        # initialize Entries
        ref_entry = Entry.objects.create(name="ref", schema=ref_entity, created_user=user)
        ref_entry.register_es()

        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.first().add_value(user, ref_entry)
        entry.register_es()

        # export with 'has_referral' parameter which has blank value
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [ref_entity.id],
                    "attrinfo": [],
                    "has_referral": True,
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # verifying result has referral entry's infomations
        csv_contents = [x for x in Job.objects.last().get_cache().splitlines() if x]
        self.assertEqual(len(csv_contents), 2)
        self.assertEqual(csv_contents[0], "Entity,Name,Referral")
        self.assertEqual(csv_contents[1], "Referred Entity,ref,['entry / entity']")

        # export with 'has_referral' parameter which has invalid value
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [ref_entity.id],
                    "attrinfo": [],
                    "has_referral": True,
                    "referral_name": "hogefuga",
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        csv_contents = [x for x in Job.objects.last().get_cache().splitlines() if x]
        self.assertEqual(len(csv_contents), 1)

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_advanced_search_result_with_no_permission(self):
        admin = self._create_user("admin", is_superuser=True)

        entry = Entry.objects.create(name="private", schema=self.entity, created_user=admin)
        entry.is_public = False
        entry.save(update_fields=["is_public"])
        entry.register_es()

        self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [self.entity.id],
                    "attrinfo": [{"name": "text"}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )

        csv_contents = [x for x in Job.objects.last().get_cache().splitlines() if x]
        self.assertEqual(len(csv_contents), 2)
        self.assertEqual(csv_contents[0], "Entity,Name,text")
        self.assertEqual(csv_contents[1], "test-entity,private,")

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_show_advanced_search_results_csv_escape(self):
        user = self._create_user("admin", is_superuser=True)

        dummy_entity = Entity.objects.create(name="Dummy", created_user=user)
        dummy_entry = Entry(name='D,U"MM"Y', schema=dummy_entity, created_user=user)
        dummy_entry.save()

        CASES = [
            [AttrType.STRING, 'raison,de"tre', '"raison,de""tre"'],
            [AttrType.OBJECT, dummy_entry, '"D,U""MM""Y"'],
            [AttrType.TEXT, "1st line\r\n2nd line", '"1st line' + "\r\n" + '2nd line"'],
            [AttrType.NAMED_OBJECT, {"key": dummy_entry}, '"key: D,U""MM""Y"'],
            [AttrType.ARRAY_STRING, ["one", "two", "three"], '"one\nthree\ntwo"'],
            [AttrType.ARRAY_OBJECT, [dummy_entry], '"D,U""MM""Y"'],
            [AttrType.ARRAY_NAMED_OBJECT, [{"key1": dummy_entry}], '"key1: D,U""MM""Y"'],
        ]

        for type, value, expected in CASES:
            # setup data
            type_name = type.name
            attr_name = type_name + ',"ATTR"'

            test_entity = Entity.objects.create(name="TestEntity_" + type_name, created_user=user)

            test_entity_attr = EntityAttr.objects.create(
                name=attr_name,
                type=type,
                created_user=user,
                parent_entity=test_entity,
            )

            test_entry = Entry.objects.create(
                name=type_name + ',"ENTRY"', schema=test_entity, created_user=user
            )
            test_entry.save()

            test_attr = Attribute.objects.create(
                name=attr_name,
                schema=test_entity_attr,
                created_user=user,
                parent_entry=test_entry,
            )

            test_val = None

            if type & AttrType._ARRAY == 0:
                match type:
                    case AttrType.STRING:
                        test_val = AttributeValue.create(user=user, attr=test_attr, value=value)
                    case AttrType.OBJECT:
                        test_val = AttributeValue.create(user=user, attr=test_attr, referral=value)
                    case AttrType.TEXT:
                        test_val = AttributeValue.create(user=user, attr=test_attr, value=value)
                    case AttrType.NAMED_OBJECT:
                        [(k, v)] = value.items()
                        test_val = AttributeValue.create(
                            user=user, attr=test_attr, value=k, referral=v
                        )
            else:
                test_val = AttributeValue.create(user=user, attr=test_attr)
                test_val.set_status(AttributeValue.STATUS_DATA_ARRAY_PARENT)
                for child in value:
                    match type:
                        case AttrType.ARRAY_STRING:
                            AttributeValue.create(
                                user=user,
                                attr=test_attr,
                                value=child,
                                parent_attrv=test_val,
                            )
                        case AttrType.ARRAY_OBJECT:
                            AttributeValue.create(
                                user=user,
                                attr=test_attr,
                                referral=child,
                                parent_attrv=test_val,
                            )
                        case AttrType.ARRAY_NAMED_OBJECT:
                            [(k, v)] = child.items()
                            AttributeValue.create(
                                user=user,
                                attr=test_attr,
                                value=k,
                                referral=v,
                                parent_attrv=test_val,
                            )

            test_val.save()
            test_attr.values.add(test_val)
            test_attr.save()

            test_entry.register_es()

            resp = self.client.post(
                "/entry/api/v2/advanced_search_result_export/",
                json.dumps(
                    {
                        "entities": [test_entity.id],
                        "attrinfo": [{"name": test_attr.name, "keyword": ""}],
                        "export_style": "csv",
                    }
                ),
                "application/json",
            )
            self.assertEqual(resp.status_code, 200)

            content = Job.objects.last().get_cache()
            header = content.splitlines()[0]
            self.assertEqual(header, 'Entity,Name,"%s,""ATTR"""' % type_name)

            data = content.replace(header, "", 1).strip()
            if type == AttrType.ARRAY_STRING:
                self.assertEqual(
                    list(csv.reader(io.StringIO(content)))[1:],
                    [[test_entity.name, test_entry.name, item] for item in value],
                )
            else:
                self.assertEqual(
                    data, '%s,"%s,""ENTRY""",%s' % (test_entity.name, type_name, expected)
                )

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_csv_export_array_string_uses_consistent_newlines(self):
        # Regression test for stray ^M (CR) control characters in CSV export.
        #
        # csv.writer terminates each row with CRLF ("\r\n"), while ARRAY_STRING
        # values are joined with a bare LF ("\n") via "\n".join(). When an
        # exported entry contains an array attribute, the CSV ends up mixing
        # CRLF row terminators with bare-LF in-cell separators. Editors that
        # then guess the file as LF-only render the row-terminating CR as a
        # stray "^M" control character. The export must use a single,
        # consistent newline convention.
        user = self._create_user("admin", is_superuser=True)

        entity = Entity.objects.create(name="ArrayStringEntity", created_user=user)
        entity_attr = EntityAttr.objects.create(
            name="arr",
            type=AttrType.ARRAY_STRING,
            created_user=user,
            parent_entity=entity,
        )

        entry = Entry.objects.create(name="entry1", schema=entity, created_user=user)
        attr = Attribute.objects.create(
            name="arr", schema=entity_attr, created_user=user, parent_entry=entry
        )

        parent_val = AttributeValue.create(user=user, attr=attr)
        parent_val.set_status(AttributeValue.STATUS_DATA_ARRAY_PARENT)
        for child in ["one", "two", "three"]:
            AttributeValue.create(user=user, attr=attr, value=child, parent_attrv=parent_val)
        parent_val.save()
        attr.values.add(parent_val)
        attr.save()

        entry.register_es()

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [{"name": "arr", "keyword": ""}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        content = Job.objects.last().get_cache()

        self.assertEqual(
            list(csv.reader(io.StringIO(content))),
            [
                ["Entity", "Name", "arr"],
                ["ArrayStringEntity", "entry1", "one"],
                ["ArrayStringEntity", "entry1", "two"],
                ["ArrayStringEntity", "entry1", "three"],
            ],
        )

        has_crlf = "\r\n" in content
        has_bare_lf = "\n" in content.replace("\r\n", "")
        self.assertFalse(
            has_crlf and has_bare_lf,
            "CSV export mixes CRLF row terminators with bare-LF in-cell separators, "
            "which makes editors render the CR as a stray ^M. raw=%r" % content,
        )

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_yaml_export(self):
        user = self.admin_login()

        # create entity
        entity_ref = Entity.objects.create(name="RefEntity", created_user=user)
        entry_ref = Entry.objects.create(name="ref", schema=entity_ref, created_user=user)
        entry_group = Group.objects.create(name="group")
        entry_role = Role.objects.create(name="role")

        attr_info = {
            "str": {
                "type": AttrType.STRING,
                "value": "foo",
                "invalid_values": [123, entry_ref, True],
            },
            "obj": {"type": AttrType.OBJECT, "value": str(entry_ref.id)},
            "name": {
                "type": AttrType.NAMED_OBJECT,
                "value": {"name": "bar", "id": str(entry_ref.id)},
            },
            "bool": {"type": AttrType.BOOLEAN, "value": False},
            "arr_str": {
                "type": AttrType.ARRAY_STRING,
                "value": ["foo", "bar", "baz"],
            },
            "arr_obj": {
                "type": AttrType.ARRAY_OBJECT,
                "value": [str(entry_ref.id)],
            },
            "arr_name": {
                "type": AttrType.ARRAY_NAMED_OBJECT,
                "value": [
                    {"name": "hoge", "id": str(entry_ref.id)},
                    {"name": "fuga", "boolean": False},  # specify boolean parameter
                ],
            },
            "group": {
                "type": AttrType.GROUP,
                "value": str(entry_group.id),
            },
            "arr_group": {
                "type": AttrType.ARRAY_GROUP,
                "value": [str(entry_group.id)],
            },
            "role": {
                "type": AttrType.ROLE,
                "value": str(entry_role.id),
            },
            "arr_role": {
                "type": AttrType.ARRAY_ROLE,
                "value": [str(entry_role.id)],
            },
            "date": {"type": AttrType.DATE, "value": date(2020, 1, 1)},
        }
        entities = []
        for index in range(2):
            entity = Entity.objects.create(name="Entity-%d" % index, created_user=user)
            for attr_name, info in attr_info.items():
                attr = EntityAttr.objects.create(
                    name=attr_name,
                    type=info["type"],
                    created_user=user,
                    parent_entity=entity,
                )

                if info["type"] & AttrType.OBJECT:
                    attr.referral.add(entity_ref)

            # create an entry of Entity
            for e_index in range(2):
                entry = Entry.objects.create(
                    name="e-%d" % e_index, schema=entity, created_user=user
                )
                entry.complement_attrs(user)

                for attr_name, info in attr_info.items():
                    attr = entry.attrs.get(name=attr_name)
                    attrv = attr.add_value(user, info["value"])

                entry.register_es()

            entities.append(entity)

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [x.id for x in Entity.objects.filter(name__regex="^Entity-")],
                    "attrinfo": [{"name": x, "keyword": ""} for x in attr_info.keys()],
                    "export_style": "yaml",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        resp_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        for index in range(2):
            entity = Entity.objects.get(name="Entity-%d" % index)
            found = next(filter(lambda x: x["entity"] == entity.name, resp_data), None)
            self.assertEqual(len(found["entries"]), Entry.objects.filter(schema=entity).count())
            for e_data in found["entries"]:
                self.assertTrue(e_data["name"] in ["e-0", "e-1"])
                self.assertTrue(all([a["name"] in attr_info.keys() for a in e_data["attrs"]]))

        self.assertEqual(
            next(filter(lambda x: x["entity"] == "Entity-0", resp_data), None)["entries"][0][
                "attrs"
            ],
            [
                {"name": "str", "value": "foo"},
                {"name": "obj", "value": {"entity": "RefEntity", "name": "ref"}},
                {"name": "name", "value": {"bar": {"entity": "RefEntity", "name": "ref"}}},
                {"name": "bool", "value": False},
                {"name": "arr_str", "value": ["foo", "bar", "baz"]},
                {"name": "arr_obj", "value": [{"entity": "RefEntity", "name": "ref"}]},
                {
                    "name": "arr_name",
                    "value": [
                        {"hoge": {"entity": "RefEntity", "name": "ref"}},
                        {"fuga": None},
                    ],
                },
                {"name": "group", "value": "group"},
                {"name": "arr_group", "value": ["group"]},
                {"name": "role", "value": "role"},
                {"name": "arr_role", "value": ["role"]},
                {"name": "date", "value": "2020-01-01"},
            ],
        )

        # Checked to be able to import exported data
        entry_another_ref = Entry.objects.create(
            name="another_ref", schema=entity_ref, created_user=user
        )
        new_group = Group.objects.create(name="new_group")
        new_role = Role.objects.create(name="new_role")
        new_attr_values = [
            {"name": "str", "value": "bar"},
            {"name": "obj", "value": {"entity": "RefEntity", "name": "another_ref"}},
            {"name": "name", "value": {"hoge": {"entity": "RefEntity", "name": "another_ref"}}},
            {"name": "bool", "value": True},
            {"name": "arr_str", "value": ["hoge", "fuga"]},
            {"name": "arr_obj", "value": [{"entity": "RefEntity", "name": "another_ref"}]},
            {
                "name": "arr_name",
                "value": [
                    {"foo": {"entity": "RefEntity", "name": "another_ref"}},
                    {"bar": {"entity": "RefEntity", "name": "ref"}},
                ],
            },
            {"name": "group", "value": "new_group"},
            {"name": "arr_group", "value": ["new_group"]},
            {"name": "role", "value": "new_role"},
            {"name": "arr_role", "value": ["new_role"]},
            {"name": "date", "value": "1999-01-01"},
        ]
        resp_data = [
            next(filter(lambda x: x["entity"] == "Entity-0", resp_data), {}),
            {
                "entity": "Entity-1",
                "entries": [
                    {
                        "attrs": new_attr_values,
                        "name": "e-100",
                    },
                ],
            },
        ]

        resp = post_import(self, "/entry/api/v2/import/", yaml.dump(resp_data), "application/yaml")
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(entry_another_ref.get_referred_objects().count(), 1)

        updated_entry = entry_another_ref.get_referred_objects().first()
        entity1 = next(filter(lambda x: x["entity"] == "Entity-1", resp_data), None)
        self.assertIsNotNone(entity1)
        self.assertEqual(updated_entry.name, entity1["entries"][0]["name"])

        for attr in new_attr_values:
            attr_name, value_info = attr["name"], attr["value"]
            attrv = updated_entry.attrs.get(name=attr_name).get_latest_value()

            if attr_name == "str":
                self.assertEqual(attrv.value, value_info)
            elif attr_name == "obj":
                self.assertEqual(attrv.referral.id, entry_another_ref.id)
            elif attr_name == "name":
                self.assertEqual(attrv.value, list(value_info.keys())[0])
                self.assertEqual(attrv.referral.id, entry_another_ref.id)
            elif attr_name == "bool":
                self.assertTrue(attrv.boolean)
            elif attr_name == "arr_str":
                self.assertEqual(
                    sorted([x.value for x in attrv.data_array.all()]),
                    sorted(value_info),
                )
            elif attr_name == "arr_obj":
                self.assertEqual(
                    [x.referral.id for x in attrv.data_array.all()],
                    [entry_another_ref.id],
                )
            elif attr_name == "arr_name":
                self.assertEqual(
                    sorted([x.value for x in attrv.data_array.all()]),
                    sorted([list(x.keys())[0] for x in value_info]),
                )
                self.assertEqual(
                    sorted([x.referral.name for x in attrv.data_array.all()]),
                    sorted([list([xx["name"] for xx in x.values()])[0] for x in value_info]),
                )
            elif attr_name == "group":
                self.assertEqual(attrv.group, new_group)
            elif attr_name == "arr_group":
                self.assertEqual(
                    [x.group for x in attrv.data_array.all().select_related("group")],
                    [new_group],
                )
            elif attr_name == "role":
                self.assertEqual(attrv.role, new_role)
            elif attr_name == "arr_role":
                self.assertEqual(
                    [x.role for x in attrv.data_array.all().select_related("role")],
                    [new_role],
                )
            elif attr_name == "date":
                self.assertEqual(attrv.date, date(1999, 1, 1))

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_duplicate_export(self):
        user = self.admin_login()

        entity = Entity.objects.create(name="Entity", created_user=user)
        export_params = {
            "entities": [entity.id],
            "attrinfo": [{"name": "attr", "keyword": "data-5"}],
            "is_all_entities": False,
            "export_style": "csv",
        }

        # create a job to export search result
        job = Job.new_export_search_result_v2(user, params=export_params)

        # A request with same parameter which is under execution will be denied
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(export_params, sort_keys=True),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)

        # A request with another condition will be accepted
        new_export_params = dict(export_params, **{"export_style": "yaml"})
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(new_export_params, sort_keys=True),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # When the job is finished, the processing is passed.
        job.status = JobStatus.DONE
        job.save(update_fields=["status"])
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(export_params, sort_keys=True),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_with_hint_entry(self):
        admin = self._create_user("admin", is_superuser=True)

        entity = Entity.objects.create(name="Entity", created_user=admin)
        for name in ["foo", "bar", "baz"]:
            Entry.objects.create(name=name, schema=entity, created_user=admin).register_es()

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [],
                    "hint_entry": {"filter_key": EntryFilterKey.TEXT_CONTAINED, "keyword": "ba"},
                    "export_style": "yaml",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        resp_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        self.assertEqual(len(resp_data[0]["entries"]), 2)
        self.assertEqual([x["name"] for x in resp_data[0]["entries"]], ["bar", "baz"])

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_yaml_export_with_referral(self):
        user = self._create_user("admin", is_superuser=True)

        # initialize Entities
        ref_entity = Entity.objects.create(name="ReferredEntity", created_user=user)
        entity = Entity.objects.create(name="entity", created_user=user)
        entity_attr = EntityAttr.objects.create(
            name="attr_ref",
            type=AttrType.OBJECT,
            created_user=user,
            parent_entity=entity,
        )
        entity_attr.referral.add(ref_entity)

        # initialize Entries
        ref_entry = Entry.objects.create(name="ref", schema=ref_entity, created_user=user)
        ref_entry.register_es()

        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.first().add_value(user, ref_entry)
        entry.register_es()

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [ref_entity.id],
                    "attrinfo": [],
                    "export_style": "yaml",
                    "has_referral": True,
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        resp_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        referred_entity = next(filter(lambda x: x["entity"] == "ReferredEntity", resp_data), None)
        self.assertIsNotNone(referred_entity)
        referrals = referred_entity["entries"][0]["referrals"]
        self.assertEqual(len(referrals), 1)
        self.assertEqual(referrals[0]["entity"], "entity")
        self.assertEqual(referrals[0]["entry"], "entry")

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_named_object_boolean_attrs(self):
        # Regression test: (ARRAY_)NAMED_OBJECT_BOOLEAN values were not handled by the
        # v2 exporters, so the YAML export aborted the Job with an AssertionError and
        # the CSV export emitted an empty cell.
        user = self._create_user("admin", is_superuser=True)

        ref_entity = Entity.objects.create(name="ReferredEntity", created_user=user)
        entity = Entity.objects.create(name="entity", created_user=user)
        for name, attr_type in [
            ("nobool", AttrType.NAMED_OBJECT_BOOLEAN),
            ("arr_nobool", AttrType.ARRAY_NAMED_OBJECT_BOOLEAN),
        ]:
            entity_attr = EntityAttr.objects.create(
                name=name,
                type=attr_type,
                created_user=user,
                parent_entity=entity,
            )
            entity_attr.referral.add(ref_entity)

        ref_entry = Entry.objects.create(name="ref", schema=ref_entity, created_user=user)
        ref_entry.register_es()

        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.get(schema__name="nobool").add_value(
            user, {"name": "key1", "id": ref_entry, "boolean": True}
        )
        entry.attrs.get(schema__name="arr_nobool").add_value(
            user, [{"name": "key2", "id": ref_entry, "boolean": True}]
        )
        entry.register_es()

        export_params = {
            "entities": [entity.id],
            "attrinfo": [
                {"name": "nobool", "filter_key": 0, "keyword": ""},
                {"name": "arr_nobool", "filter_key": 0, "keyword": ""},
            ],
        }

        # YAML export
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(dict(export_params, export_style="yaml")),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        job = Job.objects.last()
        self.assertEqual(job.status, JobStatus.DONE)
        resp_data = load_export_payload(job.get_cache(), ImportType.ENTRY)
        attrs = {x["name"]: x["value"] for x in resp_data[0]["entries"][0]["attrs"]}
        self.assertEqual(
            attrs["nobool"],
            {"key1": {"entity": "ReferredEntity", "name": "ref", "boolean": True}},
        )
        self.assertEqual(
            attrs["arr_nobool"],
            [{"key2": {"entity": "ReferredEntity", "name": "ref", "boolean": True}}],
        )

        # CSV export
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(dict(export_params, export_style="csv")),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        job = Job.objects.last()
        self.assertEqual(job.status, JobStatus.DONE)
        self.assertEqual(
            job.get_cache(),
            "Entity,Name,nobool,arr_nobool\nentity,entry,key1: ref,key2: ref\n",
        )

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_yaml_export_without_has_referral_omits_referrals_key(self):
        # Regression test for #3459: when 'has_referral' is not enabled, the YAML output
        # must NOT contain the 'referrals' key (previously emitted as 'referrals: null').
        user = self._create_user("admin", is_superuser=True)

        ref_entity = Entity.objects.create(name="ReferredEntity", created_user=user)
        entity = Entity.objects.create(name="entity", created_user=user)
        entity_attr = EntityAttr.objects.create(
            name="attr_ref",
            type=AttrType.OBJECT,
            created_user=user,
            parent_entity=entity,
        )
        entity_attr.referral.add(ref_entity)

        ref_entry = Entry.objects.create(name="ref", schema=ref_entity, created_user=user)
        ref_entry.register_es()

        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.first().add_value(user, ref_entry)
        entry.register_es()

        # case 1: has_referral omitted entirely
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [ref_entity.id],
                    "attrinfo": [],
                    "export_style": "yaml",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        resp_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        for entity_block in resp_data:
            for entry_block in entity_block["entries"]:
                self.assertNotIn("referrals", entry_block)

        # case 2: has_referral explicitly False
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [ref_entity.id],
                    "attrinfo": [],
                    "export_style": "yaml",
                    "has_referral": False,
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        resp_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        for entity_block in resp_data:
            for entry_block in entity_block["entries"]:
                self.assertNotIn("referrals", entry_block)

    @patch("entry.tasks.export_entries_v2.delay", Mock(side_effect=tasks.export_entries_v2))
    def test_entity_yaml_export_omits_referrals_key(self):
        # Regression test for #3459: the per-entity YAML export must not emit a stray
        # 'referrals: null' field for each entry.
        user = self.admin_login()

        entity = Entity.objects.create(name="entity", created_user=user)
        EntityAttr.objects.create(
            name="val",
            type=AttrType.STRING,
            created_user=user,
            parent_entity=entity,
        )
        entry = Entry.objects.create(name="entry", schema=entity, created_user=user)
        entry.complement_attrs(user)
        entry.attrs.get(name="val").add_value(user, "hoge")

        resp = self.client.post(
            "/entry/api/v2/%d/export/" % entity.id,
            json.dumps({}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        obj = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        for entity_block in obj:
            for entry_block in entity_block["entries"]:
                self.assertNotIn("referrals", entry_block)

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_advanced_search_result_with_no_value(self):
        admin = self._create_user("admin", is_superuser=True)

        entity: Entity = self.create_entity(
            **{
                "user": admin,
                "name": "test-entity",
                "attrs": self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY,
            }
        )
        entry = Entry.objects.create(name="test-entry", schema=entity, created_user=admin)
        entry.complement_attrs(admin)
        entry.register_es()

        results = [
            {"column": "val", "csv": "", "yaml": ""},
            {"column": "vals", "csv": "", "yaml": []},
            {"column": "ref", "csv": "", "yaml": None},
            {"column": "refs", "csv": "", "yaml": []},
            {"column": "name", "csv": ": ", "yaml": {}},
            {"column": "names", "csv": "", "yaml": []},
            {"column": "group", "csv": "", "yaml": None},
            {"column": "groups", "csv": "", "yaml": []},
            {"column": "bool", "csv": "False", "yaml": False},
            {"column": "text", "csv": "", "yaml": ""},
            {"column": "date", "csv": "", "yaml": None},
            {"column": "role", "csv": "", "yaml": None},
            {"column": "roles", "csv": "", "yaml": []},
            {"column": "datetime", "csv": "", "yaml": None},
            {"column": "num", "csv": "", "yaml": None},
            {"column": "nums", "csv": "", "yaml": []},
        ]

        # send request to export data
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [
                        {"name": x["name"]} for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
                    ],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # verifying result
        csv_contents = [x for x in Job.objects.last().get_cache().splitlines() if x]
        self.assertEqual(
            csv_contents[0], "Entity,Name,%s" % ",".join([x["column"] for x in results])
        )
        self.assertEqual(
            csv_contents[1], "test-entity,test-entry,%s" % ",".join([x["csv"] for x in results])
        )

        # send request to export data
        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [entity.id],
                    "attrinfo": [
                        {"name": x["name"]} for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
                    ],
                    "export_style": "yaml",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        # verifying result
        yaml_contents = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        self.assertEqual(
            yaml_contents[0]["entries"][0]["attrs"],
            [{"name": x["column"], "value": x["yaml"]} for x in results],
        )

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_export_with_all_entities(self):
        test_item = self.add_entry(self.user, "Entry", self.entity, values={"val": "hoge"})

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [],
                    "attrinfo": [{"name": "hoge"}],
                    "is_all_entities": "true",
                    "export_style": "yaml",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "non_field_errors": [
                    {
                        "code": "AE-121000",
                        "message": "Invalid value for attribute parameter",
                    }
                ]
            },
        )

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [],
                    "attrinfo": [{"name": "val"}],
                    "is_all_entities": "true",
                    "export_style": "yaml",
                }
            ),
            "application/json",
        )

        self.assertEqual(resp.status_code, 200)
        resp_data = load_export_payload(Job.objects.last().get_cache(), ImportType.ENTRY)
        self.assertEqual(
            resp_data,
            [
                {
                    "entity": "ref_entity",
                    "entries": [
                        {
                            "id": self.ref_entry.id,
                            "name": "r-0",
                            "attrs": [{"name": "val", "value": ""}],
                        }
                    ],
                },
                {
                    "entity": "test-entity",
                    "entries": [
                        {
                            "id": test_item.id,
                            "name": "Entry",
                            "attrs": [{"name": "val", "value": "hoge"}],
                        }
                    ],
                },
            ],
        )

    def test_resolve_import_entry_references_resolves_names(self):
        entity_attr = self.entity.attrs.filter(type=AttrType.STRING).first()
        params = ImportEntryParams(
            entity=self.entity.name,
            entries=[
                ImportedEntry(
                    name="Entry",
                    attrs=[ImportedAttribute(name=entity_attr.name, value="hoge")],
                )
            ],
        )

        entries = resolve_import_entry_references(params)

        self.assertEqual(entries[0]["attrs"][0]["id"], entity_attr.id)
        self.assertEqual(entries[0]["attrs"][0]["value"], "hoge")

    def test_resolve_import_entry_references_leaves_unknown_attribute_unbound(self):
        # The import identifies an attribute by name; an unknown name must stay
        # without an ``id`` so the model serializer reports it, exactly like the
        # former DRF conversion did.
        params = ImportEntryParams(
            entity=self.entity.name,
            entries=[
                ImportedEntry(name="Entry", attrs=[ImportedAttribute(name="unknown", value="x")])
            ],
        )

        entries = resolve_import_entry_references(params)

        self.assertNotIn("id", entries[0]["attrs"][0])

    def test_resolve_import_entry_references_carries_named_object_boolean(self):
        ref_entity = Entity.objects.create(name="BoolRefEntity2", created_user=self.user)
        ref_entry = Entry.objects.create(name="ref2", schema=ref_entity, created_user=self.user)
        ref_entry.register_es()

        entity = Entity.objects.create(name="BoolEntity2", created_user=self.user)
        entity_attr = EntityAttr.objects.create(
            name="nobool",
            type=AttrType.NAMED_OBJECT_BOOLEAN,
            created_user=self.user,
            parent_entity=entity,
        )
        entity_attr.referral.add(ref_entity)

        params = ImportEntryParams(
            entity=entity.name,
            entries=[
                ImportedEntry(
                    name="item",
                    attrs=[
                        ImportedAttribute(
                            name="nobool",
                            value={
                                "key1": {
                                    "entity": ref_entity.name,
                                    "name": ref_entry.name,
                                    "boolean": True,
                                }
                            },
                        )
                    ],
                )
            ],
        )

        entries = resolve_import_entry_references(params)

        self.assertEqual(
            entries[0]["attrs"][0]["value"],
            {"name": "key1", "id": ref_entry.id, "boolean": True},
        )

    def test_resolve_import_entry_references_resolves_each_reference_type(self):
        ref_dict = {"entity": self.ref_entity.name, "name": self.ref_entry.name}
        values: dict[str, Any] = {
            "ref": self.ref_entry.name,
            "refs": [self.ref_entry.name, ref_dict],
            "name": {"key": ref_dict},
            "names": [{"key1": self.ref_entry.name}, {"key2": ref_dict}],
            "group": self.group.name,
            "groups": [self.group.name],
            "role": self.role.name,
            "roles": [self.role.name],
        }
        params = ImportEntryParams(
            entity=self.entity.name,
            entries=[
                ImportedEntry(
                    name="Entry",
                    attrs=[ImportedAttribute(name=k, value=v) for k, v in values.items()],
                )
            ],
        )

        entries = resolve_import_entry_references(params)

        resolved = {x["name"]: x["value"] for x in entries[0]["attrs"]}
        self.assertEqual(
            resolved,
            {
                "ref": self.ref_entry.id,
                "refs": [self.ref_entry.id, self.ref_entry.id],
                "name": {"name": "key", "id": self.ref_entry.id},
                "names": [
                    {"name": "key1", "id": self.ref_entry.id},
                    {"name": "key2", "id": self.ref_entry.id},
                ],
                "group": self.group.id,
                "groups": [self.group.id],
                "role": self.role.id,
                "roles": [self.role.id],
            },
        )
        # The typed params must not be mutated by the resolution.
        self.assertEqual(params.entries[0].attrs[1].value, [self.ref_entry.name, ref_dict])

    def test_resolve_import_entry_references_marks_unresolved_references(self):
        # Unresolvable names become 0 so the model serializer reports them per
        # entry, while empty values stay None.
        values: dict[str, Any] = {
            "ref": "missing",
            "refs": ["missing", ""],
            "name": {"key": {"entity": self.ref_entity.name, "name": "missing"}},
            "group": "missing",
            "groups": ["missing"],
            "role": "missing",
            "roles": [None],
        }
        params = ImportEntryParams(
            entity=self.entity.name,
            entries=[
                ImportedEntry(
                    name="Entry",
                    attrs=[ImportedAttribute(name=k, value=v) for k, v in values.items()],
                )
            ],
        )

        entries = resolve_import_entry_references(params)

        resolved = {x["name"]: x["value"] for x in entries[0]["attrs"]}
        self.assertEqual(
            resolved,
            {
                "ref": 0,
                "refs": [0, None],
                "name": {"name": "key", "id": 0},
                "group": 0,
                "groups": [0],
                "role": 0,
                "roles": [None],
            },
        )

    def test_resolve_import_entry_references_with_unknown_entity(self):
        params = ImportEntryParams(
            entity="unknown-entity",
            entries=[
                ImportedEntry(
                    id=1,
                    name="Entry",
                    attrs=[ImportedAttribute(name="ref", value=self.ref_entry.name)],
                )
            ],
        )

        entries = resolve_import_entry_references(params)

        # Nothing is resolved without the entity; values pass through untouched.
        self.assertEqual(
            entries,
            [{"id": 1, "name": "Entry", "attrs": [{"name": "ref", "value": self.ref_entry.name}]}],
        )
