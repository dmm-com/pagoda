import json
import math
from unittest import mock
from unittest.mock import Mock, patch

import yaml
from rest_framework import status

from acl.models import ACLType
from airone.lib.elasticsearch import EntryFilterKey, FilterKey
from airone.lib.types import (
    AttrType,
)
from entity.models import EntityAttr, ItemNameType
from entry import tasks
from entry.models import Entry
from entry.tests.api.test_api_v2 import BaseViewTest
from job.models import Job, JobOperation, JobStatus
from user.models import User


class ViewTest(BaseViewTest):
    def _create_lb_models_for_autoname(self):
        """
        This is a helper function to create LB and LBServiceGroup models for autoname tests.
        """
        model_lb = self.create_entity(self.user, "LB")
        model_sg = self.create_entity(
            self.user,
            "LBServiceGroup",
            attrs=[
                {
                    "name": "LB",
                    "type": AttrType.OBJECT,
                    "ref": model_lb,
                    "name_order": 1,
                    "name_prefix": "[",
                    "name_postfix": "]",
                },
                {"name": "label", "type": AttrType.STRING},
                {"name": "domain", "type": AttrType.STRING, "name_order": 2, "name_prefix": " "},
                {"name": "port", "type": AttrType.STRING, "name_order": 3, "name_prefix": ":"},
                {
                    "name": "number",
                    "type": AttrType.NUMBER,
                    "name_order": 4,
                    "name_prefix": " #",
                },
                {
                    "name": "dict",
                    "type": AttrType.NAMED_OBJECT,
                    "name_order": 5,
                },  # This should be ignored
            ],
            item_name_type=ItemNameType.ATTR,
        )

        return (model_lb, model_sg)

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=tasks.create_entry_v2))
    @mock.patch("entry.api_v2.serializers.Job.new_notify_create_entry")
    @mock.patch("entry.api_v2.serializers.Job.new_invoke_trigger")
    def test_create_entry_with_default_values(self, invoke_trigger, notify_create):
        """Test entries are created with default values from EntityAttr when no value provided"""
        notify_create.return_value.run.return_value = None
        invoke_trigger.return_value.run.return_value = None
        referred_entity = self.create_entity(self.user, "ReferredEntity")
        first_ref = self.add_entry(self.user, "first-ref", referred_entity)
        second_ref = self.add_entry(self.user, "second-ref", referred_entity)

        # Create entity with attributes that have default values
        entity = self.create_entity(
            self.user,
            "TestEntity",
            attrs=[
                {"name": "string_with_default", "type": AttrType.STRING},
                {"name": "bool_with_default", "type": AttrType.BOOLEAN},
                {"name": "text_with_default", "type": AttrType.TEXT},
                {"name": "number_with_default", "type": AttrType.NUMBER},
                {"name": "object_with_default", "type": AttrType.OBJECT, "ref": referred_entity},
                {
                    "name": "array_object_with_default",
                    "type": AttrType.ARRAY_OBJECT,
                    "ref": referred_entity,
                },
                {"name": "string_no_default", "type": AttrType.STRING},
            ],
        )

        # Set default values for some attributes
        string_attr = entity.attrs.get(name="string_with_default")
        string_attr.default_value = "default string value"
        string_attr.save()

        bool_attr = entity.attrs.get(name="bool_with_default")
        bool_attr.default_value = True
        bool_attr.save()

        text_attr = entity.attrs.get(name="text_with_default")
        text_attr.default_value = "default text value"
        text_attr.save()

        number_attr = entity.attrs.get(name="number_with_default")
        number_attr.default_value = 42.5
        number_attr.save()

        object_attr = entity.attrs.get(name="object_with_default")
        object_attr.default_value = first_ref.id
        object_attr.save()

        array_object_attr = entity.attrs.get(name="array_object_with_default")
        array_object_attr.default_value = [second_ref.id, first_ref.id]
        array_object_attr.save()

        # Create entry without providing values for attributes with defaults
        params = {
            "name": "test_entry",
            "attrs": [
                # Only provide value for one attribute, others should use defaults
                {"id": entity.attrs.get(name="string_no_default").id, "value": "provided value"}
            ],
        }

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Wait for entry creation job to complete
        job = Job.objects.filter(operation=JobOperation.CREATE_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        # Verify entry was created with default values
        entry = Entry.objects.get(name="test_entry", schema=entity)
        self.assertIsNotNone(entry)

        # Check that attributes with default values were created with those defaults
        string_attr_value = entry.attrs.get(schema=string_attr)
        self.assertEqual(string_attr_value.get_latest_value().get_value(), "default string value")

        bool_attr_value = entry.attrs.get(schema=bool_attr)
        self.assertEqual(bool_attr_value.get_latest_value().get_value(), True)

        text_attr_value = entry.attrs.get(schema=text_attr)
        self.assertEqual(text_attr_value.get_latest_value().get_value(), "default text value")

        number_attr_value = entry.attrs.get(schema=number_attr)
        self.assertEqual(number_attr_value.get_latest_value().get_value(), 42.5)

        object_attr_value = entry.attrs.get(schema=object_attr)
        self.assertEqual(object_attr_value.get_latest_value().referral_id, first_ref.id)

        array_object_attr_value = entry.attrs.get(schema=array_object_attr)
        self.assertEqual(
            list(
                array_object_attr_value.get_latest_value()
                .data_array.order_by("id")
                .values_list("referral_id", flat=True)
            ),
            [second_ref.id, first_ref.id],
        )

        effective_attrs = invoke_trigger.call_args.args[2]
        self.assertIn({"id": object_attr.id, "value": first_ref.id}, effective_attrs)
        self.assertIn(
            {"id": array_object_attr.id, "value": [second_ref.id, first_ref.id]},
            effective_attrs,
        )

        # Check that attribute without default was not created (no value provided)
        string_no_default_attr = entity.attrs.get(name="string_no_default")
        string_no_default_value = entry.attrs.get(schema=string_no_default_attr)
        self.assertEqual(string_no_default_value.get_latest_value().get_value(), "provided value")

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=tasks.create_entry_v2))
    def test_create_entry_provided_value_overrides_default(self):
        """Test that provided values override default values from EntityAttr"""
        # Create entity with attribute that has default value
        entity = self.create_entity(
            self.user,
            "TestEntity",
            attrs=[
                {"name": "string_attr", "type": AttrType.STRING},
                {"name": "bool_attr", "type": AttrType.BOOLEAN},
                {"name": "number_attr", "type": AttrType.NUMBER},
            ],
        )

        # Set default values
        string_attr = entity.attrs.get(name="string_attr")
        string_attr.default_value = "default value"
        string_attr.save()

        bool_attr = entity.attrs.get(name="bool_attr")
        bool_attr.default_value = True
        bool_attr.save()

        number_attr = entity.attrs.get(name="number_attr")
        number_attr.default_value = 123.456
        number_attr.save()

        # Create entry providing values that should override defaults
        params = {
            "name": "test_entry_override",
            "attrs": [
                {"id": string_attr.id, "value": "provided value"},
                {"id": bool_attr.id, "value": False},
                {"id": number_attr.id, "value": 999.999},
            ],
        }

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Wait for entry creation job to complete
        job = Job.objects.filter(operation=JobOperation.CREATE_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        # Verify entry was created with provided values, not defaults
        entry = Entry.objects.get(name="test_entry_override", schema=entity)

        string_attr_value = entry.attrs.get(schema=string_attr)
        self.assertEqual(
            string_attr_value.get_latest_value().get_value(), "provided value"
        )  # Not default

        bool_attr_value = entry.attrs.get(schema=bool_attr)
        self.assertEqual(
            bool_attr_value.get_latest_value().get_value(), False
        )  # Not default (True)

        number_attr_value = entry.attrs.get(schema=number_attr)
        self.assertEqual(
            number_attr_value.get_latest_value().get_value(), 999.999
        )  # Not default (123.456)

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=tasks.create_entry_v2))
    def test_create_entry_unsupported_type_no_default(self):
        """Test that unsupported types don't get default values applied"""
        # Create entity with unsupported type attribute that has default_value
        entity = self.create_entity(
            self.user,
            "TestEntity",
            attrs=[
                {"name": "date_attr", "type": AttrType.DATE},
            ],
        )

        # Try to set default values (should be ignored for unsupported types)
        date_attr = entity.attrs.get(name="date_attr")
        date_attr.default_value = "2023-01-01"
        date_attr.save()

        # Create entry without providing values
        params = {
            "name": "test_entry_unsupported",
            "attrs": [],
        }

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Wait for entry creation job to complete
        job = Job.objects.filter(operation=JobOperation.CREATE_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        # Verify entry was created but unsupported types should use type defaults, not custom
        entry = Entry.objects.get(name="test_entry_unsupported", schema=entity)

        # Since unsupported types don't apply default_value, these attributes should either
        # not have AttributeValues created or use the hardcoded type defaults
        date_attr_values = entry.attrs.filter(schema=date_attr)

        # For unsupported types, no custom default should be applied
        # The behavior should be the same as before (either no value or type default)
        if date_attr_values.exists():
            date_attr_value = date_attr_values.first()
            # Should not be the custom default "2023-01-01"
            self.assertNotEqual(date_attr_value.get_latest_value().get_value(), "2023-01-01")

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=tasks.create_entry_v2))
    def test_create_entry_number_default_value_scenarios(self):
        """Test Number type default value scenarios (integer, float, zero, negative)"""
        # Create entity with number attributes
        entity = self.create_entity(
            self.user,
            "NumberTestEntity",
            attrs=[
                {"name": "number_int", "type": AttrType.NUMBER},
                {"name": "number_float", "type": AttrType.NUMBER},
                {"name": "number_zero", "type": AttrType.NUMBER},
                {"name": "number_negative", "type": AttrType.NUMBER},
            ],
        )

        # Set different number default values
        number_int_attr = entity.attrs.get(name="number_int")
        number_int_attr.default_value = 42
        number_int_attr.save()

        number_float_attr = entity.attrs.get(name="number_float")
        number_float_attr.default_value = 3.14159
        number_float_attr.save()

        number_zero_attr = entity.attrs.get(name="number_zero")
        number_zero_attr.default_value = 0
        number_zero_attr.save()

        number_negative_attr = entity.attrs.get(name="number_negative")
        number_negative_attr.default_value = -123.45
        number_negative_attr.save()

        # Create entry without providing values for number attributes
        params = {
            "name": "test_entry_number_defaults",
            "attrs": [],
        }

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Wait for entry creation job to complete
        job = Job.objects.filter(operation=JobOperation.CREATE_ENTRY_V2).last()
        self.assertEqual(job.status, JobStatus.DONE)

        # Verify entry was created with number default values
        entry = Entry.objects.get(name="test_entry_number_defaults", schema=entity)
        self.assertIsNotNone(entry)

        # Check integer default
        number_int_value = entry.attrs.get(schema=number_int_attr)
        self.assertEqual(number_int_value.get_latest_value().get_value(), 42)

        # Check float default
        number_float_value = entry.attrs.get(schema=number_float_attr)
        self.assertAlmostEqual(number_float_value.get_latest_value().get_value(), 3.14159, places=5)

        # Check zero default
        number_zero_value = entry.attrs.get(schema=number_zero_attr)
        self.assertEqual(number_zero_value.get_latest_value().get_value(), 0)

        # Check negative default
        number_negative_value = entry.attrs.get(schema=number_negative_attr)
        self.assertEqual(number_negative_value.get_latest_value().get_value(), -123.45)

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_number_attr_api_response_preserves_int_type(self):
        # Regression test for #3458: integer values posted to NUMBER / ARRAY_NUMBER
        # attributes must come back as ints (not 4.0) on the GET response.
        num_entity_attr = self.entity.attrs.get(name="num")
        nums_entity_attr = self.entity.attrs.get(name="nums")

        payload = {
            "name": "int_number_entry",
            "schema": self.entity.id,
            "attrs": [
                {"id": num_entity_attr.id, "value": 4},
                {"id": nums_entity_attr.id, "value": [1, 2, 3]},
            ],
        }
        resp = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED, resp.content)

        created = Entry.objects.get(name="int_number_entry", schema=self.entity)
        resp = self.client.get(f"/entry/api/v2/{created.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)

        # Use json.loads on raw content to avoid DRF int/float coercion in helpers
        data = json.loads(resp.content)
        num_attr = next(a for a in data["attrs"] if a["schema"]["name"] == "num")
        self.assertEqual(num_attr["value"]["as_number"], 4)
        self.assertIsInstance(num_attr["value"]["as_number"], int)
        self.assertNotIsInstance(num_attr["value"]["as_number"], float)
        # JSON wire-format check: must serialise as 4, not 4.0
        body = resp.content.decode()
        self.assertIn('"as_number":4', body.replace(" ", ""))
        self.assertNotIn('"as_number":4.0', body.replace(" ", ""))
        self.assertNotIn('"as_array_number":[1.0,2.0,3.0]', body.replace(" ", ""))

        nums_attr = next(a for a in data["attrs"] if a["schema"]["name"] == "nums")
        self.assertEqual(nums_attr["value"]["as_array_number"], [1, 2, 3])
        for v in nums_attr["value"]["as_array_number"]:
            self.assertIsInstance(v, int)
            self.assertNotIsInstance(v, float)

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_create_and_retrieve_entry_with_number_attr(self):
        entry_name = "test_entry_with_number"
        number_value = 123.45
        # Ensure 'num' attribute exists in self.entity, created via
        # ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
        num_entity_attr = self.entity.attrs.get(name="num")

        payload = {
            "name": entry_name,
            "schema": self.entity.id,
            "attrs": [{"id": num_entity_attr.id, "value": number_value}],
        }

        # Create Entry with Number attribute
        resp_create = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp_create.status_code, status.HTTP_202_ACCEPTED, resp_create.content)

        # Wait for job to complete and get the created entry
        created_entry = Entry.objects.filter(name=entry_name, schema=self.entity).first()
        self.assertIsNotNone(created_entry, "Entry was not created")
        created_entry_id = created_entry.id

        # Retrieve the created entry
        resp_get = self.client.get(f"/entry/api/v2/{created_entry_id}/")
        self.assertEqual(resp_get.status_code, status.HTTP_200_OK, resp_get.content)
        retrieved_data = resp_get.json()
        self.assertEqual(retrieved_data["name"], entry_name)

        # Check 'num' attribute in retrieval response
        num_attr_retrieved = None
        for attr in retrieved_data.get("attrs", []):
            if attr["schema"]["name"] == "num":
                num_attr_retrieved = attr
                break
        self.assertIsNotNone(num_attr_retrieved, "'num' attribute not found in retrieval response")
        # Verify the value of the 'num' attribute - check for as_number format
        self.assertAlmostEqual(num_attr_retrieved["value"]["as_number"], number_value, places=5)

        # Test with None value for number
        entry_name_none = "test_entry_with_number_none"
        payload_none = {
            "name": entry_name_none,
            "schema": self.entity.id,
            "attrs": [{"id": num_entity_attr.id, "value": None}],
        }
        resp_create_none = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload_none, "application/json"
        )
        self.assertEqual(
            resp_create_none.status_code, status.HTTP_202_ACCEPTED, resp_create_none.content
        )

        # Wait for job to complete and get the created entry
        created_entry_none = Entry.objects.filter(name=entry_name_none, schema=self.entity).first()
        self.assertIsNotNone(created_entry_none, "Entry with None value was not created")
        created_entry_id_none = created_entry_none.id

        resp_get_none = self.client.get(f"/entry/api/v2/{created_entry_id_none}/")
        self.assertEqual(resp_get_none.status_code, status.HTTP_200_OK, resp_get_none.content)
        retrieved_data_none = resp_get_none.json()
        num_attr_retrieved_none = None
        for attr in retrieved_data_none.get("attrs", []):
            if attr["schema"]["name"] == "num":
                num_attr_retrieved_none = attr
                break
        self.assertIsNotNone(num_attr_retrieved_none)
        self.assertIsNone(num_attr_retrieved_none["value"]["as_number"])

        # Test with invalid number value
        entry_name_invalid = "test_entry_with_invalid_number"
        payload_invalid = {
            "name": entry_name_invalid,
            "schema": self.entity.id,
            "attrs": [
                {
                    "id": num_entity_attr.id,
                    "value": "not-a-number",  # Invalid string for number
                }
            ],
        }
        resp_create_invalid = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload_invalid, "application/json"
        )
        self.assertEqual(
            resp_create_invalid.status_code,
            status.HTTP_400_BAD_REQUEST,
            resp_create_invalid.content,
        )

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_create_and_retrieve_entry_with_array_number_attr(self):
        """Test array number functionality including creation, retrieval, and validation"""
        entry_name = "test_entry_with_array_number"
        number_values = [123.45, 67.89, 0.123, -45.67]

        # Ensure 'nums' attribute exists in self.entity
        nums_entity_attr = self.entity.attrs.get(name="nums")

        payload = {
            "name": entry_name,
            "schema": self.entity.id,
            "attrs": [{"id": nums_entity_attr.id, "value": number_values}],
        }

        # Create Entry with Array Number attribute
        resp_create = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp_create.status_code, status.HTTP_202_ACCEPTED, resp_create.content)

        # Wait for job to complete and get the created entry
        created_entry = Entry.objects.filter(name=entry_name, schema=self.entity).first()
        self.assertIsNotNone(created_entry, "Entry was not created")
        created_entry_id = created_entry.id

        # Retrieve the created entry
        resp_get = self.client.get(f"/entry/api/v2/{created_entry_id}/")
        self.assertEqual(resp_get.status_code, status.HTTP_200_OK, resp_get.content)
        retrieved_data = resp_get.json()
        self.assertEqual(retrieved_data["name"], entry_name)

        # Check 'nums' attribute in retrieval response
        nums_attr_retrieved = None
        for attr in retrieved_data.get("attrs", []):
            if attr["schema"]["name"] == "nums":
                nums_attr_retrieved = attr
                break
        self.assertIsNotNone(
            nums_attr_retrieved, "'nums' attribute not found in retrieval response"
        )

        # Verify the values of the 'nums' attribute - check for as_array_number format
        retrieved_values = nums_attr_retrieved["value"]["as_array_number"]
        self.assertEqual(len(retrieved_values), len(number_values))
        for i, expected_val in enumerate(number_values):
            self.assertAlmostEqual(retrieved_values[i], expected_val, places=5)

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_create_for_autoname_item(self):
        (model_lb, model_sg) = self._create_lb_models_for_autoname()

        item_lb = self.add_entry(self.user, "LB0001", model_lb)
        payload = {
            "name": "ChangingName",
            "schema": model_sg.id,
            "attrs": [
                {"id": model_sg.attrs.get(name="LB").id, "value": item_lb.id},
                {"id": model_sg.attrs.get(name="label").id, "value": "This is test ServiceGroup"},
                {"id": model_sg.attrs.get(name="domain").id, "value": "test.example.com"},
                {"id": model_sg.attrs.get(name="port").id, "value": "8080"},
                {"id": model_sg.attrs.get(name="number").id, "value": 123.456},
                {
                    "id": model_sg.attrs.get(name="dict").id,
                    "value": {"id": item_lb.id, "name": "hoge"},
                },
            ],
        }

        # Create Entry with Array Number attribute
        resp_create = self.client.post(
            f"/entity/api/v2/{model_sg.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp_create.status_code, status.HTTP_202_ACCEPTED)

        # Check create Item's name is expected one that is generated from autoname pattern
        self.assertEqual(
            Entry.objects.filter(schema=model_sg).last().name,
            "[LB0001] test.example.com:8080 #123.456",
        )

    @patch("entry.tasks.edit_entry_v2.delay", Mock(side_effect=tasks.edit_entry_v2))
    def test_manual_rename_propagates_to_autoname_referrals(self):
        model_lb, model_sg = self._create_lb_models_for_autoname()
        item_lb = self.add_entry(self.user, "LB0001", model_lb)
        item_sg = self.add_entry(self.user, "temporary", model_sg, values={"LB": item_lb})
        item_sg.save_autoname()
        previous_name = item_sg.name
        self.assertIn("LB0001", previous_name)

        resp = self.client.put(
            f"/entry/api/v2/{item_lb.id}/",
            json.dumps({"name": "LB0002"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        item_sg.refresh_from_db()
        self.assertEqual(item_sg.name, previous_name.replace("LB0001", "LB0002"))

    @patch("entry.tasks.edit_entry_v2.delay", Mock(side_effect=tasks.edit_entry_v2))
    def test_advanced_search_updates_object_name_after_cascaded_autoname(self):
        model_lb = self.create_entity(
            self.user,
            "LB",
            attrs=[{"name": "label", "type": AttrType.STRING, "name_order": 1}],
            item_name_type=ItemNameType.ATTR,
        )
        model_sg = self.create_entity(
            self.user,
            "ServiceGroup",
            attrs=[{"name": "LB", "type": AttrType.OBJECT, "ref": model_lb, "name_order": 1}],
            item_name_type=ItemNameType.ATTR,
        )
        model_service = self.create_entity(
            self.user,
            "Service",
            attrs=[{"name": "service_group", "type": AttrType.OBJECT, "ref": model_sg}],
        )
        item_lb = self.add_entry(self.user, "LB0001", model_lb, values={"label": "LB0001"})
        item_sg = self.add_entry(self.user, "LB0001", model_sg, values={"LB": item_lb})
        self.add_entry(self.user, "Service1", model_service, values={"service_group": item_sg})
        lb_name_attr = model_lb.attrs.get(name="label")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.put(
                f"/entry/api/v2/{item_lb.id}/",
                {"attrs": [{"id": lb_name_attr.id, "value": "LB0002"}]},
                content_type="application/json",
            )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        item_sg.refresh_from_db()
        self.assertEqual(item_sg.name, "LB0002")

        for keyword, expected_count in (("", 1), ("LB0002", 1), ("LB0001", 0)):
            with self.subTest(keyword=keyword):
                result = self.client.post(
                    "/entry/api/v2/advanced_search/",
                    {
                        "entities": [model_service.id],
                        "attrinfo": [{"name": "service_group", "keyword": keyword}],
                    },
                    content_type="application/json",
                )
                self.assertEqual(result.status_code, status.HTTP_200_OK)
                entries = result.json()["values"]
                self.assertEqual(len(entries), expected_count)
                if expected_count:
                    self.assertEqual(
                        entries[0]["attrs"]["service_group"]["value"]["as_object"],
                        {"id": item_sg.id, "name": "LB0002"},
                    )

    @patch("entry.tasks.edit_entry_v2.delay", Mock(side_effect=tasks.edit_entry_v2))
    def test_update_for_autoname_item(self):
        (model_lb, model_sg) = self._create_lb_models_for_autoname()

        item_lb = self.add_entry(self.user, "LB0001", model_lb)
        item_sg = self.add_entry(self.user, "ChangingName", model_sg)

        # attr = item_sg.schema.attrs.get(name="label")
        params = {
            "name": "ChangingName",
            "attrs": [
                {"id": model_sg.attrs.get(name="LB").id, "value": item_lb.id},
                {"id": model_sg.attrs.get(name="label").id, "value": "This is test ServiceGroup"},
                {"id": model_sg.attrs.get(name="domain").id, "value": "test.example.com"},
                {"id": model_sg.attrs.get(name="port").id, "value": "8080"},
                {"id": model_sg.attrs.get(name="number").id, "value": 123.456},
                {
                    "id": model_sg.attrs.get(name="dict").id,
                    "value": {"id": item_lb.id, "name": "hoge"},
                },
            ],
        }
        resp = self.client.put(
            "/entry/api/v2/%s/" % item_sg.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Check updated Item's name is expected one that is generated from autoname pattern
        item_sg.refresh_from_db()
        self.assertEqual(item_sg.name, "[LB0001] test.example.com:8080 #123.456")

    @patch("entry.tasks.import_entries_v2.delay", Mock(side_effect=tasks.import_entries_v2))
    def test_import_update_items_for_autoname(self):
        (model_lb, model_sg) = self._create_lb_models_for_autoname()

        item_lbs = [self.add_entry(self.user, "LB%04d" % x, model_lb) for x in range(3)]

        importing_params = [
            {
                "entity": model_sg.name,
                "entries": [
                    {
                        "name": "ShouldBeChanged",
                        "attrs": [
                            {"name": "LB", "value": item_lbs[index].name},
                            {"name": "port", "value": port},
                            {"name": "domain", "value": domain},
                        ],
                    }
                    for index, (domain, port) in enumerate(
                        [
                            ("hoge.example.com", "8080"),
                            ("fuga.example.com", "9090"),
                            ("puyo.example.com", "10000"),
                        ]
                    )
                ],
            }
        ]
        resp = self.client.post(
            "/entry/api/v2/import/", yaml.dump(importing_params), "application/yaml"
        )
        self.assertEqual(resp.status_code, 200)

        # check Item name is determined by its attribute values
        self.assertEqual(
            [
                "[LB0000] hoge.example.com:8080",
                "[LB0001] fuga.example.com:9090",
                "[LB0002] puyo.example.com:10000",
            ],
            [x.name for x in Entry.objects.filter(schema=model_sg).order_by("id")],
        )

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_array_number_with_null_values(self):
        """Test array number with null/None values"""
        entry_name = "test_entry_array_number_with_nulls"
        number_values = [123.45, None, 67.89, None, 0.0]

        nums_entity_attr = self.entity.attrs.get(name="nums")

        payload = {
            "name": entry_name,
            "schema": self.entity.id,
            "attrs": [{"id": nums_entity_attr.id, "value": number_values}],
        }

        resp_create = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp_create.status_code, status.HTTP_202_ACCEPTED, resp_create.content)

        created_entry = Entry.objects.filter(name=entry_name, schema=self.entity).first()
        self.assertIsNotNone(created_entry, "Entry was not created")

        resp_get = self.client.get(f"/entry/api/v2/{created_entry.id}/")
        self.assertEqual(resp_get.status_code, status.HTTP_200_OK, resp_get.content)
        retrieved_data = resp_get.json()

        nums_attr_retrieved = None
        for attr in retrieved_data.get("attrs", []):
            if attr["schema"]["name"] == "nums":
                nums_attr_retrieved = attr
                break
        self.assertIsNotNone(nums_attr_retrieved)

        retrieved_values = nums_attr_retrieved["value"]["as_array_number"]
        expected_values = [123.45, None, 67.89, None, 0.0]
        self.assertEqual(len(retrieved_values), len(expected_values))

        for i, expected_val in enumerate(expected_values):
            if expected_val is None:
                self.assertIsNone(retrieved_values[i])
            else:
                self.assertAlmostEqual(retrieved_values[i], expected_val, places=5)

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_array_number_empty_array(self):
        """Test array number with empty array"""
        entry_name = "test_entry_array_number_empty"
        number_values = []

        nums_entity_attr = self.entity.attrs.get(name="nums")

        payload = {
            "name": entry_name,
            "schema": self.entity.id,
            "attrs": [{"id": nums_entity_attr.id, "value": number_values}],
        }

        resp_create = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp_create.status_code, status.HTTP_202_ACCEPTED, resp_create.content)

        created_entry = Entry.objects.filter(name=entry_name, schema=self.entity).first()
        self.assertIsNotNone(created_entry, "Entry was not created")

        resp_get = self.client.get(f"/entry/api/v2/{created_entry.id}/")
        self.assertEqual(resp_get.status_code, status.HTTP_200_OK, resp_get.content)
        retrieved_data = resp_get.json()

        nums_attr_retrieved = None
        for attr in retrieved_data.get("attrs", []):
            if attr["schema"]["name"] == "nums":
                nums_attr_retrieved = attr
                break
        self.assertIsNotNone(nums_attr_retrieved)

        retrieved_values = nums_attr_retrieved["value"]["as_array_number"]
        self.assertEqual(retrieved_values, [])

    @patch("entry.tasks.create_entry_v2.delay", Mock(side_effect=tasks.create_entry_v2))
    def test_array_number_edge_case_values(self):
        """Test array number with edge case values like large numbers, small numbers, etc."""
        entry_name = "test_entry_array_number_edge_cases"
        # Test with various edge case numbers
        number_values = [
            0,
            -0,
            1e10,  # Large positive number
            -1e10,  # Large negative number
            1e-10,  # Very small positive number
            -1e-10,  # Very small negative number
            math.pi,  # Irrational number
            math.e,  # Euler's number
        ]

        nums_entity_attr = self.entity.attrs.get(name="nums")

        payload = {
            "name": entry_name,
            "schema": self.entity.id,
            "attrs": [{"id": nums_entity_attr.id, "value": number_values}],
        }

        resp_create = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        self.assertEqual(resp_create.status_code, status.HTTP_202_ACCEPTED, resp_create.content)

        created_entry = Entry.objects.filter(name=entry_name, schema=self.entity).first()
        self.assertIsNotNone(created_entry, "Entry was not created")

        resp_get = self.client.get(f"/entry/api/v2/{created_entry.id}/")
        self.assertEqual(resp_get.status_code, status.HTTP_200_OK, resp_get.content)
        retrieved_data = resp_get.json()

        nums_attr_retrieved = None
        for attr in retrieved_data.get("attrs", []):
            if attr["schema"]["name"] == "nums":
                nums_attr_retrieved = attr
                break
        self.assertIsNotNone(nums_attr_retrieved)

        retrieved_values = nums_attr_retrieved["value"]["as_array_number"]
        self.assertEqual(len(retrieved_values), len(number_values))

        for i, expected_val in enumerate(number_values):
            self.assertAlmostEqual(retrieved_values[i], expected_val, places=10)

    def test_array_number_invalid_values(self):
        """Test array number with invalid string values"""
        entry_name = "test_entry_array_number_invalid"
        # Mix of valid numbers and invalid strings
        invalid_values = [123.45, "not-a-number", 67.89, "invalid", ""]

        nums_entity_attr = self.entity.attrs.get(name="nums")

        payload = {
            "name": entry_name,
            "schema": self.entity.id,
            "attrs": [{"id": nums_entity_attr.id, "value": invalid_values}],
        }

        resp_create = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", payload, "application/json"
        )
        # This should return a validation error
        self.assertEqual(
            resp_create.status_code,
            status.HTTP_400_BAD_REQUEST,
            resp_create.content,
        )

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_items(self):
        # Create items for bulk updating
        for index, str_val in enumerate(["foo", "bar", "baz"]):
            self.add_entry(
                self.user,
                "item-%s" % index,
                self.entity,
                values={
                    "val": str_val,
                },
            )

        # Make parameters for sending server
        updating_attr = self.entity.attrs.get(name="val")

        params = {
            "value": {"id": updating_attr.id, "value": "updated"},
            "modelid": self.entity.id,
            "attrinfo": [{"name": "val", "filter_key": FilterKey.TEXT_CONTAINED, "keyword": "ba"}],
            "hint_entry": {"filter_key": EntryFilterKey.TEXT_CONTAINED, "keyword": "item"},
        }
        resp = self.client.put(
            "/entry/api/v2/bulk/",
            params,
            "application/json",
        )
        self.assertEqual(resp.status_code, 202)

        # Check items are pudate expectedly
        expected_values = [
            ("item-0", "foo"),
            ("item-1", "updated"),  # this one should be updated from bar to updated
            ("item-2", "updated"),  # this one should be updated from baz to updated
        ]

        for itemname, expected_value in expected_values:
            item = Entry.objects.get(name=itemname, schema=self.entity)
            self.assertEqual(item.get_attrv("val").value, expected_value)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_empty_object(self):
        attr = self.entity.attrs.get(name="ref")
        for mandatory in (False, True):
            with self.subTest(mandatory=mandatory):
                attr.is_mandatory = mandatory
                attr.save(update_fields=["is_mandatory"])
                entry = self.add_entry(
                    self.user,
                    f"clear-object-{mandatory}",
                    self.entity,
                    values={"ref": self.ref_entry.id},
                )
                response = self.client.put(
                    "/entry/api/v2/bulk/",
                    {
                        "modelid": self.entity.id,
                        "entry_ids": [entry.id],
                        "value": {"id": attr.id, "value": None},
                    },
                    "application/json",
                )
                self.assertEqual(response.status_code, 202)
                job = Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).last()
                if mandatory:
                    self.assertEqual(job.status, JobStatus.ERROR, job.text)
                    self.assertIn(f"attrs id({attr.id})", job.text)
                    self.assertIn("mandatory attrs value is not specified", job.text)
                    self.assertEqual(entry.get_attrv("ref").referral_id, self.ref_entry.id)
                else:
                    self.assertEqual(job.status, JobStatus.DONE, job.text)
                    self.assertIsNone(entry.get_attrv("ref").referral_id)

    def test_bulk_update_rejects_attribute_outside_model(self):
        original_job_count = Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).count()
        wrong_model_response = self.client.put(
            "/entry/api/v2/bulk/",
            {
                "value": {"id": 999999, "value": ["unsafe"]},
                "modelid": self.entity.id,
                "attrinfo": [],
            },
            "application/json",
        )
        self.assertEqual(wrong_model_response.status_code, 400)
        self.assertEqual(
            Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).count(),
            original_job_count,
        )

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_array_attributes(self):
        choices = [{"value": "old", "label": "Old"}, {"value": "new", "label": "New"}]
        multi_select = EntityAttr.objects.create(
            name="multi-select",
            type=AttrType.MULTI_SELECT,
            choices=choices,
            parent_entity=self.entity,
            created_user=self.user,
        )
        for attr, name, old_value, new_value, expected in (
            (self.entity.attrs.get(name="vals"), "vals", ["old"], ["new", "next"], ["new", "next"]),
            (multi_select, "multi-select", ["old"], ["new"], [choices[1]]),
            (self.entity.attrs.get(name="refs"), "refs", [self.ref_entry.id], [], []),
        ):
            with self.subTest(attr_type=attr.type):
                selected = self.add_entry(
                    self.user, f"selected-{name}", self.entity, values={name: old_value}
                )
                unchanged = self.add_entry(
                    self.user, f"unchanged-{name}", self.entity, values={name: old_value}
                )
                unchanged_value = unchanged.get_attrv(name).get_value()
                response = self.client.put(
                    "/entry/api/v2/bulk/",
                    {
                        "value": {"id": attr.id, "value": new_value},
                        "modelid": self.entity.id,
                        "entry_ids": [selected.id],
                    },
                    "application/json",
                )
                self.assertEqual(response.status_code, 202)
                job = Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).last()
                self.assertEqual(job.status, JobStatus.DONE, job.text)
                self.assertEqual(selected.get_attrv(name).get_value(), expected)
                self.assertEqual(
                    unchanged.get_attrv(name).get_value(),
                    unchanged_value,
                )

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_only_selected_items(self):
        entries = [
            self.add_entry(self.user, f"selected-{index}", self.entity, values={"val": "old"})
            for index in range(3)
        ]
        updating_attr = self.entity.attrs.get(name="val")
        response = self.client.put(
            "/entry/api/v2/bulk/",
            {
                "value": {"id": updating_attr.id, "value": "updated"},
                "modelid": self.entity.id,
                "entry_ids": [entries[1].id],
                "attrinfo": [],
            },
            "application/json",
        )
        self.assertEqual(response.status_code, 202)
        for index, entry in enumerate(entries):
            entry.refresh_from_db()
            self.assertEqual(
                entry.get_attrv("val").value,
                "updated" if index == 1 else "old",
            )

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_selected_items_excludes_other_model_and_unreadable_entry(self):
        selected = self.add_entry(self.user, "selected", self.entity, values={"val": "old"})
        other_entity = self.create_entity(
            self.user, "other-model", attrs=[{"name": "val", "type": AttrType.STRING}]
        )
        other_model_entry = self.add_entry(
            self.user, "other-model-entry", other_entity, values={"val": "old"}
        )
        other_user = User.objects.create(username="bulk-update-private-owner")
        unreadable = self.add_entry(
            other_user, "unreadable", self.entity, values={"val": "old"}, is_public=False
        )
        self.assertFalse(self.user.has_permission(unreadable, ACLType.Readable))

        response = self.client.put(
            "/entry/api/v2/bulk/",
            {
                "value": {"id": self.entity.attrs.get(name="val").id, "value": "updated"},
                "modelid": self.entity.id,
                "entry_ids": [selected.id, other_model_entry.id, unreadable.id],
            },
            "application/json",
        )
        self.assertEqual(response.status_code, 202)
        job = Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).last()
        self.assertEqual(job.status, JobStatus.DONE, job.text)
        self.assertEqual(selected.get_attrv("val").value, "updated")
        self.assertEqual(other_model_entry.get_attrv("val").value, "old")
        self.assertEqual(unreadable.get_attrv("val").value, "old")

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_without_selection_updates_all_matching_items(self):
        # The search UI shows 30 entries per page; an empty selection targets every page.
        entries = [
            self.add_entry(self.user, f"all-{index}", self.entity, values={"val": "old"})
            for index in range(31)
        ]
        response = self.client.put(
            "/entry/api/v2/bulk/",
            {
                "value": {"id": self.entity.attrs.get(name="val").id, "value": "updated"},
                "modelid": self.entity.id,
                "hint_entry": {"filter_key": EntryFilterKey.TEXT_CONTAINED, "keyword": "all-"},
            },
            "application/json",
        )
        self.assertEqual(response.status_code, 202)
        for entry in entries:
            self.assertEqual(entry.get_attrv("val").value, "updated")

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_items_with_referral_name_filter(self):
        """
        This tests bulk update when referral_name filter is used for advanced search.
        """
        # Create items that are referred by other items
        target_items = [self.add_entry(self.user, f"item-{i}", self.entity) for i in range(3)]
        [
            self.add_entry(
                self.user, "refering-item-%s" % v, self.entity, values={"ref": target_items[i]}
            )
            for (i, v) in enumerate(["foo", "bar", "baz"])
        ]

        # Make parameters for sending server
        updating_attr = self.entity.attrs.get(name="val")
        params = {
            "value": {"id": updating_attr.id, "value": "updated"},
            "modelid": self.entity.id,
            "referral_name": "ba",  # this would be matched with "bar" and "baz"
        }
        resp = self.client.put(
            "/entry/api/v2/bulk/",
            params,
            "application/json",
        )
        self.assertEqual(resp.status_code, 202)

        # Check items are pudate expectedly
        expected_values = [
            ("item-0", ""),
            ("item-1", "updated"),  # this one should be updated from bar to updated
            ("item-2", "updated"),  # this one should be updated from baz to updated
        ]

        for itemname, expected_value in expected_values:
            item = Entry.objects.get(name=itemname, schema=self.entity)
            self.assertEqual(item.get_attrv("val").value, expected_value)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_items_for_newly_added_attribute(self):
        """
        Regression-style assertion for issue #3449.

        The backend already handles "bulk update right after adding a new
        EntityAttr": EntryUpdateSerializer.update() back-fills any missing
        Attribute via add_attribute_from_base() before writing the value.
        This test pins that behavior so the *exception* reported in #3449 can
        be conclusively isolated to the frontend (AttributeValueField throws
        when its `type` prop is 0/undefined, which is what
        SearchResults.tsx hands it for an attribute that the first hit row
        does not yet have indexed in ES).
        """
        # Create items BEFORE adding the new attribute, so the existing entries
        # don't yet have a corresponding Attribute object for the new EntityAttr.
        for index in range(3):
            self.add_entry(
                self.user,
                "item-%s" % index,
                self.entity,
                values={
                    "val": "v-%s" % index,
                },
            )

        # Now add a brand new EntityAttr to the model. Existing entries are NOT
        # back-filled with a corresponding Attribute object until they are touched.
        new_attr = EntityAttr.objects.create(
            name="newattr",
            type=AttrType.STRING,
            is_mandatory=False,
            parent_entity=self.entity,
            created_user=self.user,
        )

        # Sanity check: existing entries do not yet have an Attribute for new_attr.
        for index in range(3):
            entry = Entry.objects.get(name="item-%s" % index, schema=self.entity)
            self.assertFalse(entry.attrs.filter(schema=new_attr).exists())

        params = {
            "value": {"id": new_attr.id, "value": "updated"},
            "modelid": self.entity.id,
            "attrinfo": [{"name": "val"}, {"name": "newattr"}],
        }
        resp = self.client.put(
            "/entry/api/v2/bulk/",
            params,
            "application/json",
        )
        self.assertEqual(resp.status_code, 202, resp.content)

        # Assert the bulk-update job finished successfully (regression assertion).
        job = Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).last()
        self.assertEqual(job.status, JobStatus.DONE.value, job.text)

        # All entries should now have "updated" for the new attribute.
        for index in range(3):
            item = Entry.objects.get(name="item-%s" % index, schema=self.entity)
            self.assertEqual(item.get_attrv("newattr").value, "updated")

    @patch.object(Job, "is_canceled", Mock(return_value=True))
    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_items_with_canceled(self):
        """
        This tests bulk update when the job is canceled during processing.
        """
        # Create items for bulk updating
        for index, str_val in enumerate(["foo", "bar", "baz"]):
            self.add_entry(
                self.user,
                "item-%s" % index,
                self.entity,
                values={
                    "val": str_val,
                },
            )

        # Make parameters for sending server
        updating_attr = self.entity.attrs.get(name="val")

        params = {
            "value": {"id": updating_attr.id, "value": "updated"},
            "modelid": self.entity.id,
            "attrinfo": [],
        }
        resp = self.client.put(
            "/entry/api/v2/bulk/",
            params,
            "application/json",
        )
        self.assertEqual(resp.status_code, 202)

        # Check items are not updated due to cancellation
        expected_values = [
            # These won't be updated because the job is canceled
            ("item-0", "foo"),
            ("item-1", "bar"),
            ("item-2", "baz"),
        ]
        for itemname, expected_value in expected_values:
            item = Entry.objects.get(name=itemname, schema=self.entity)
            self.assertEqual(item.get_attrv("val").value, expected_value)

        # check job text shows expected message
        job = Job.objects.filter(operation=JobOperation.BULK_EDIT_ENTRY).last()
        self.assertEqual(job.text, "Now updating... (progress: [    1/    3])")

    def _create_items_for_bulk_rollback(self, values: list[str]) -> None:
        for index, str_val in enumerate(values):
            self.add_entry(
                self.user,
                "item-%s" % index,
                self.entity,
                values={"val": str_val},
            )

    def _put_bulk_update(self, value: str) -> int:
        updating_attr = self.entity.attrs.get(name="val")
        resp = self.client.put(
            "/entry/api/v2/bulk/",
            {
                "value": {"id": updating_attr.id, "value": value},
                "modelid": self.entity.id,
                "attrinfo": [],
            },
            "application/json",
        )
        self.assertEqual(resp.status_code, 202)
        return int(resp.json()["job_id"])

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_returns_job_id(self):
        self._create_items_for_bulk_rollback(["foo"])

        job_id = self._put_bulk_update("updated")

        self.assertEqual(Job.objects.get(id=job_id).operation, JobOperation.BULK_EDIT_ENTRY)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_bulk_update_keeps_user_params_and_records_changes(self):
        self._create_items_for_bulk_rollback(["foo", "bar"])
        updating_attr = self.entity.attrs.get(name="val")

        job_id = self._put_bulk_update("updated")

        job = Job.objects.get(id=job_id)
        stored = json.loads(job.params)
        self.assertEqual(stored["modelid"], self.entity.id)
        self.assertEqual(stored["value"], {"id": updating_attr.id, "value": "updated"})
        self.assertEqual(len(stored["changes"]), 2)
        for change in stored["changes"]:
            self.assertIsNotNone(change["old_attrv_id"])
            self.assertIsNotNone(change["new_attrv_id"])

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_bulk_update_restores_previous_values(self):
        self._create_items_for_bulk_rollback(["foo", "bar", "baz"])
        job_id = self._put_bulk_update("updated")

        resp = self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id)

        self.assertEqual(resp.status_code, 202)
        rollback_job = Job.objects.get(id=resp.json()["job_id"])
        self.assertEqual(rollback_job.operation, JobOperation.ROLLBACK_BULK_EDIT_ENTRY)
        self.assertEqual(rollback_job.status, JobStatus.DONE)
        self.assertEqual(rollback_job.text, "Rollback completed [restored     3 / skipped     0]")
        for itemname, expected_value in [("item-0", "foo"), ("item-1", "bar"), ("item-2", "baz")]:
            item = Entry.objects.get(name=itemname, schema=self.entity)
            self.assertEqual(item.get_attrv("val").value, expected_value)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_skips_value_changed_after_bulk_update(self):
        self._create_items_for_bulk_rollback(["foo", "bar"])
        job_id = self._put_bulk_update("updated")

        # A later edit on item-1 must not be reverted by the rollback.
        updating_attr = self.entity.attrs.get(name="val")
        later_item = Entry.objects.get(name="item-1", schema=self.entity)
        later_item.attrs.get(schema=updating_attr).add_value(self.user, "later")

        resp = self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id)

        self.assertEqual(resp.status_code, 202)
        rollback_job = Job.objects.get(id=resp.json()["job_id"])
        self.assertEqual(rollback_job.text, "Rollback completed [restored     1 / skipped     1]")
        self.assertEqual(
            Entry.objects.get(name="item-0", schema=self.entity).get_attrv("val").value, "foo"
        )
        self.assertEqual(later_item.get_attrv("val").value, "later")

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_bulk_update_skip_updated_false_restores_changed_value(self):
        self._create_items_for_bulk_rollback(["foo", "bar"])
        job_id = self._put_bulk_update("updated")

        updating_attr = self.entity.attrs.get(name="val")
        later_item = Entry.objects.get(name="item-1", schema=self.entity)
        later_item.attrs.get(schema=updating_attr).add_value(self.user, "later")

        resp = self.client.post(
            "/entry/api/v2/bulk/%d/rollback/" % job_id, {"skip_updated": False}, "application/json"
        )

        self.assertEqual(resp.status_code, 202)
        rollback_job = Job.objects.get(id=resp.json()["job_id"])
        self.assertEqual(json.loads(rollback_job.params)["skip_updated"], False)
        self.assertEqual(rollback_job.text, "Rollback completed [restored     2 / skipped     0]")
        self.assertEqual(
            Entry.objects.get(name="item-0", schema=self.entity).get_attrv("val").value, "foo"
        )
        self.assertEqual(later_item.get_attrv("val").value, "bar")

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_bulk_update_skip_updated_true_keeps_changed_value(self):
        self._create_items_for_bulk_rollback(["foo", "bar"])
        job_id = self._put_bulk_update("updated")

        updating_attr = self.entity.attrs.get(name="val")
        later_item = Entry.objects.get(name="item-1", schema=self.entity)
        later_item.attrs.get(schema=updating_attr).add_value(self.user, "later")

        resp = self.client.post(
            "/entry/api/v2/bulk/%d/rollback/" % job_id, {"skip_updated": True}, "application/json"
        )

        self.assertEqual(resp.status_code, 202)
        rollback_job = Job.objects.get(id=resp.json()["job_id"])
        self.assertEqual(rollback_job.text, "Rollback completed [restored     1 / skipped     1]")
        self.assertEqual(later_item.get_attrv("val").value, "later")

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_bulk_update_rejects_invalid_skip_updated(self):
        self._create_items_for_bulk_rollback(["foo"])
        job_id = self._put_bulk_update("updated")

        resp = self.client.post(
            "/entry/api/v2/bulk/%d/rollback/" % job_id,
            {"skip_updated": "maybe"},
            "application/json",
        )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("skip_updated", resp.json())

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_bulk_update_twice_is_rejected(self):
        self._create_items_for_bulk_rollback(["foo"])
        job_id = self._put_bulk_update("updated")
        self.assertEqual(
            self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id).status_code, 202
        )

        resp = self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id)

        self.assertEqual(resp.status_code, 400)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_bulk_update_rejects_other_users_job(self):
        self._create_items_for_bulk_rollback(["foo"])
        job_id = self._put_bulk_update("updated")
        other_user = User.objects.create(username="bulk-rollback-other-user")
        Job.objects.filter(id=job_id).update(user=other_user)

        resp = self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id)

        self.assertEqual(resp.status_code, 403)

    def test_rollback_bulk_update_rejects_unknown_job(self):
        resp = self.client.post("/entry/api/v2/bulk/999999/rollback/")

        self.assertEqual(resp.status_code, 404)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_check_reports_already_rolled_back(self):
        self._create_items_for_bulk_rollback(["foo"])
        job_id = self._put_bulk_update("updated")

        before = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)
        self.assertIs(before.json()["has_already_been_rolled_back"], False)

        self.assertEqual(
            self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id).status_code, 202
        )

        after = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)
        self.assertIs(after.json()["has_already_been_rolled_back"], True)

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_check_shows_before_after_and_current_values(self):
        self._create_items_for_bulk_rollback(["foo", "bar"])
        job_id = self._put_bulk_update("updated")

        resp = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["job_id"], job_id)
        self.assertEqual(body["executed_user"], self.user.username)
        self.assertIsNotNone(body["executed_at"])
        self.assertEqual(len(body["items"]), 2)
        by_name = {item["entry_name"]: item for item in body["items"]}
        for itemname, previous in [("item-0", "foo"), ("item-1", "bar")]:
            item = by_name[itemname]
            self.assertEqual(item["attr_name"], "val")
            self.assertEqual(item["before"]["value"], previous)
            self.assertEqual(item["after"]["value"], "updated")
            self.assertEqual(item["current"]["value"], "updated")
            self.assertEqual(item["before"]["created_user"], self.user.username)
            self.assertIsNotNone(item["after"]["created_time"])
            self.assertTrue(item["rollbackable"])

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_check_marks_value_changed_after_bulk_update_as_not_rollbackable(self):
        self._create_items_for_bulk_rollback(["foo", "bar"])
        job_id = self._put_bulk_update("updated")
        updating_attr = self.entity.attrs.get(name="val")
        later_item = Entry.objects.get(name="item-1", schema=self.entity)
        later_item.attrs.get(schema=updating_attr).add_value(self.user, "later")

        resp = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)

        self.assertEqual(resp.status_code, 200)
        items = {item["entry_name"]: item for item in resp.json()["items"]}
        self.assertTrue(items["item-0"]["rollbackable"])
        self.assertFalse(items["item-1"]["rollbackable"])
        self.assertEqual(items["item-1"]["current"]["value"], "later")
        self.assertEqual(items["item-1"]["after"]["value"], "updated")

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_check_does_not_modify_values(self):
        self._create_items_for_bulk_rollback(["foo"])
        job_id = self._put_bulk_update("updated")

        self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)

        item = Entry.objects.get(name="item-0", schema=self.entity)
        self.assertEqual(item.get_attrv("val").value, "updated")
        self.assertFalse(
            Job.objects.filter(operation=JobOperation.ROLLBACK_BULK_EDIT_ENTRY).exists()
        )

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_check_rejects_other_users_job(self):
        self._create_items_for_bulk_rollback(["foo"])
        job_id = self._put_bulk_update("updated")
        other_user = User.objects.create(username="bulk-check-other-user")
        Job.objects.filter(id=job_id).update(user=other_user)

        resp = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)

        self.assertEqual(resp.status_code, 403)

    def test_rollback_check_rejects_unknown_job(self):
        resp = self.client.get("/entry/api/v2/bulk/999999/rollback_check/")

        self.assertEqual(resp.status_code, 404)

    def _create_unreadable_value(self):
        """Return a value of an attribute that the logged-in user cannot read."""
        secret_entity = self.create_entity(self.user, "secret-entity", attrs=[{"name": "secret"}])
        secret_entry = self.add_entry(
            self.user, "secret-item", secret_entity, values={"secret": "top-secret"}
        )
        secret_attr = secret_entry.attrs.get(schema__name="secret")
        secret_attr.is_public = False
        secret_attr.save()
        self.assertFalse(self.user.has_permission(secret_attr, ACLType.Readable))
        return secret_attr.get_latest_value()

    def _forge_change_record(self, job_id: int, value_id: int) -> None:
        """Point the change record of a job at a value of another attribute."""
        job = Job.objects.get(id=job_id)
        changes = json.loads(job.params)["changes"]
        for change in changes:
            change["old_attrv_id"] = value_id
        job.update_params({"changes": changes})

    @patch("entry.tasks.bulk_update_entries.delay", Mock())
    def test_bulk_update_ignores_client_supplied_change_record(self):
        self._create_items_for_bulk_rollback(["foo"])
        secret_value = self._create_unreadable_value()
        item = Entry.objects.get(name="item-0", schema=self.entity)
        attr = item.attrs.get(schema__name="val")

        # The worker has not run yet, so only the request could have written "changes".
        resp = self.client.put(
            "/entry/api/v2/bulk/",
            {
                "value": {"id": attr.schema.id, "value": "updated"},
                "modelid": self.entity.id,
                "attrinfo": [],
                "changes": [
                    {
                        "entry_id": item.id,
                        "attr_id": attr.id,
                        "new_attrv_id": secret_value.id,
                        "old_attrv_id": secret_value.id,
                    }
                ],
            },
            "application/json",
        )
        self.assertEqual(resp.status_code, 202)
        job_id = resp.json()["job_id"]
        self.assertNotIn("changes", json.loads(Job.objects.get(id=job_id).params))

        check = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)

        self.assertNotIn("top-secret", check.content.decode())

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    def test_rollback_check_hides_value_of_another_attribute(self):
        self._create_items_for_bulk_rollback(["foo"])
        secret_value = self._create_unreadable_value()
        job_id = self._put_bulk_update("updated")
        self._forge_change_record(job_id, secret_value.id)

        resp = self.client.get("/entry/api/v2/bulk/%d/rollback_check/" % job_id)

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("top-secret", resp.content.decode())
        [item] = resp.json()["items"]
        self.assertIsNone(item["before"])
        self.assertEqual(item["after"]["value"], "updated")
        self.assertFalse(item["rollbackable"])

    @patch("entry.tasks.bulk_update_entries.delay", Mock(side_effect=tasks.bulk_update_entries))
    @patch(
        "entry.tasks.rollback_bulk_update_entries.delay",
        Mock(side_effect=tasks.rollback_bulk_update_entries),
    )
    def test_rollback_does_not_copy_value_of_another_attribute(self):
        self._create_items_for_bulk_rollback(["foo"])
        secret_value = self._create_unreadable_value()
        job_id = self._put_bulk_update("updated")
        self._forge_change_record(job_id, secret_value.id)

        resp = self.client.post("/entry/api/v2/bulk/%d/rollback/" % job_id)

        self.assertEqual(resp.status_code, 202)
        rollback_job = Job.objects.get(id=resp.json()["job_id"])
        self.assertEqual(rollback_job.text, "Rollback completed [restored     0 / skipped     1]")
        item = Entry.objects.get(name="item-0", schema=self.entity)
        self.assertEqual(item.get_attrv("val").value, "updated")
