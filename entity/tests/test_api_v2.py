import datetime
import json
import logging
from unittest import mock
from unittest.mock import patch
from urllib.parse import urlencode

import requests
import yaml
from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError

from acl.models import ACLBase, ACLType
from airone.lib.drf import YAMLRenderer
from airone.lib.log import Logger
from airone.lib.test import AironeViewTest, load_export_payload
from airone.lib.types import AttrType
from common.lib.import_detector import ImportType
from common.tests.compat import post_import
from entity import tasks
from entity.api_v2.serializers import EntityImportExportRootSerializer, EntityUpdateSerializer
from entity.models import Entity, EntityAttr, ItemNameType
from entry.models import AttributeValue, Entry
from entry.tasks import create_entry_v2
from group.models import Group
from isolation.models import IsolationAction, IsolationParent
from job.models import Job, JobStatus
from role.models import Role
from trigger import tasks as trigger_tasks
from trigger.models import TriggerCondition
from user.models import History, User
from webhook.models import Webhook


class ViewTest(AironeViewTest):
    def setUp(self):
        super().setUp()

        self.user: User = self.guest_login()
        self.role: Role = Role.objects.create(name="Role")

        # create Entities, Entries and Group for using this test case
        self.ref_entity: Entity = self.create_entity(self.user, "ref_entity")
        self.ref_entry: Entry = self.add_entry(self.user, "r-0", self.ref_entity)
        self.group: Group = Group.objects.create(name="group0")
        self.role: Role = Role.objects.create(name="role0")

        self.entity: Entity = self.create_entity(
            **{
                "user": self.user,
                "name": "test-entity",
                "attrs": self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY,
                "webhooks": [{"url": "http://airone.com/"}],
            }
        )

    def _send_request_item_creation(self, model, params, expected_http_response_code):
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % model.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, expected_http_response_code)

        return resp

    @patch.object(Job, "run")
    def test_model_bulk_operations_policy_can_be_enabled_and_disabled(self, run):
        entity = self.create_entity(
            self.user, "Bulk policy", attrs=[{"name": "Value", "type": AttrType.STRING}]
        )
        entry = self.add_entry(self.user, "Example", entity)
        attr = entity.attrs.get(name="Value")
        model_url = f"/entity/api/v2/{entity.id}/"
        update_data = {"modelid": entity.id, "value": {"id": attr.id, "value": "changed"}}
        delete_url = f"/entry/api/v2/bulk_delete/?ids={entry.id}"

        response = self.client.put(
            model_url, {"bulk_operations_readonly": True}, "application/json"
        )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertTrue(self.client.get(model_url).json()["bulk_operations_readonly"])
        self.assertIn(entity.id, Entity.bulk_readonly_models().values_list("pk", flat=True))
        self.assertTrue(entity.history.order_by("-history_date").first().bulk_operations_readonly)

        run.reset_mock()
        self.assertEqual(
            self.client.put("/entry/api/v2/bulk/", update_data, "application/json").status_code, 403
        )
        self.assertEqual(self.client.delete(delete_url).status_code, 403)
        run.assert_not_called()

        response = self.client.put(
            model_url, {"bulk_operations_readonly": False}, "application/json"
        )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(self.client.get(model_url).json()["bulk_operations_readonly"])
        self.assertNotIn(entity.id, Entity.bulk_readonly_models().values_list("pk", flat=True))
        self.assertEqual(
            self.client.put("/entry/api/v2/bulk/", update_data, "application/json").status_code, 202
        )
        self.assertEqual(self.client.delete(delete_url).status_code, 204)

    def test_retrieve_entity(self):
        self.entity.attrs.all().delete()
        self.entity.webhooks.all().delete()
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {
                "id": self.entity.id,
                "is_toplevel": False,
                "bulk_operations_readonly": False,
                "item_name_pattern": "",
                "item_name_type": "US",
                "name": "test-entity",
                "note": "",
                "status": 0,
                "attrs": [],
                "webhooks": [],
                "isolation_rules": [],
                "is_public": True,
                "has_ongoing_changes": False,
                "permission": ACLType.Full.value,
                "delete_chain_exclude_entities": [],
            },
        )

        self.entity.note = "hoge"
        self.entity.status = Entity.STATUS_TOP_LEVEL
        self.entity.save()

        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.json()["note"], "hoge")
        self.assertEqual(resp.json()["is_toplevel"], True)

    def test_retrieve_entity_with_attr(self):
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)
        self.maxDiff = None
        self.assertEqual(
            resp.json()["attrs"],
            [
                {
                    "id": self.entity.attrs.get(name="val").id,
                    "index": 0,
                    "name": "val",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.STRING,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="vals").id,
                    "index": 1,
                    "name": "vals",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ARRAY_STRING,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="ref").id,
                    "index": 2,
                    "name": "ref",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.OBJECT,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="refs").id,
                    "index": 3,
                    "name": "refs",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ARRAY_OBJECT,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="name").id,
                    "index": 4,
                    "name": "name",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.NAMED_OBJECT,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="names").id,
                    "index": 5,
                    "name": "names",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ARRAY_NAMED_OBJECT,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="group").id,
                    "index": 6,
                    "name": "group",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.GROUP,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="groups").id,
                    "index": 7,
                    "name": "groups",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ARRAY_GROUP,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="bool").id,
                    "index": 8,
                    "name": "bool",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.BOOLEAN,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="text").id,
                    "index": 9,
                    "name": "text",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.TEXT,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="date").id,
                    "index": 10,
                    "name": "date",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.DATE,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="role").id,
                    "index": 11,
                    "name": "role",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ROLE,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="roles").id,
                    "index": 12,
                    "name": "roles",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ARRAY_ROLE,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="datetime").id,
                    "index": 13,
                    "name": "datetime",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.DATETIME,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="num").id,
                    "index": 14,
                    "is_delete_in_chain": False,
                    "is_mandatory": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "name": "num",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "referral": [],
                    "type": AttrType.NUMBER,
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
                {
                    "id": self.entity.attrs.get(name="nums").id,
                    "index": 15,
                    "name": "nums",
                    "name_order": 0,
                    "name_postfix": "",
                    "name_prefix": "",
                    "type": AttrType.ARRAY_NUMBER,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "is_summarized": False,
                    "is_writable": True,
                    "referral": [],
                    "note": "",
                    "default_value": None,
                    "display_attr": "",
                    "choices": None,
                    "choices_in_use": [],
                },
            ],
        )

        entity_attr: EntityAttr = self.entity.attrs.get(name="refs")
        entity_attr.index = 16
        entity_attr.is_delete_in_chain = True
        entity_attr.is_mandatory = True
        entity_attr.referral.add(self.ref_entity)
        entity_attr.save()

        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(
            resp.json()["attrs"][-1],
            {
                "id": entity_attr.id,
                "index": 16,
                "name": "refs",
                "name_order": 0,
                "name_postfix": "",
                "name_prefix": "",
                "type": AttrType.ARRAY_OBJECT,
                "is_mandatory": True,
                "is_delete_in_chain": True,
                "is_summarized": False,
                "is_writable": True,
                "referral": [
                    {
                        "id": self.ref_entity.id,
                        "name": "ref_entity",
                    }
                ],
                "note": "",
                "default_value": None,
                "display_attr": "",
                "choices": None,
                "choices_in_use": [],
            },
        )

    def test_retrieve_entity_with_webhook(self):
        webhook: Webhook = self.entity.webhooks.first()

        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            resp.json()["webhooks"],
            [
                {
                    "id": webhook.id,
                    "url": "http://airone.com/",
                    "is_enabled": True,
                    "is_verified": True,
                    "verification_error_details": None,
                    "label": "hoge",
                    "headers": [],
                }
            ],
        )

        webhook.is_enabled = True
        webhook.is_verified = True
        webhook.label = "hoge"
        webhook.headers = [
            {"header_key": "key1", "header_value": "value1"},
            {"header_key": "key2", "header_value": "value2"},
        ]
        webhook.save()

        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(
            resp.json()["webhooks"],
            [
                {
                    "id": webhook.id,
                    "url": "http://airone.com/",
                    "is_enabled": True,
                    "is_verified": True,
                    "verification_error_details": None,
                    "label": "hoge",
                    "headers": [
                        {"header_key": "key1", "header_value": "value1"},
                        {"header_key": "key2", "header_value": "value2"},
                    ],
                }
            ],
        )

    def test_retrieve_entity_hides_webhooks_from_readable_only_user(self):
        webhook: Webhook = self.entity.webhooks.first()
        webhook.headers = [{"header_key": "Authorization", "header_value": "Bearer secret"}]
        webhook.save()

        # The user can read the entity but is not allowed to edit its webhooks
        self.entity.is_public = False
        self.entity.save()
        self.role.users.add(self.user)
        self.entity.readable.roles.add(self.role)

        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["webhooks"], [])
        self.assertNotIn("Bearer secret", resp.content.decode())

        # The reader cannot send the (empty) list back to change stored webhooks
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id,
            json.dumps({"webhooks": [{"id": webhook.id, "url": "https://example.com/"}]}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        webhook.refresh_from_db()
        self.assertEqual(webhook.url, "http://airone.com/")
        self.assertEqual(
            webhook.headers, [{"header_key": "Authorization", "header_value": "Bearer secret"}]
        )

        # Once the user is allowed to edit the entity (and so its webhooks),
        # the configuration is returned so that it can be edited
        self.entity.writable.roles.add(self.role)
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.json()["webhooks"]), 1)
        self.assertEqual(resp.json()["webhooks"][0]["id"], webhook.id)
        self.assertEqual(
            resp.json()["webhooks"][0]["headers"],
            [{"header_key": "Authorization", "header_value": "Bearer secret"}],
        )

    def test_retrieve_entity_returns_webhooks_to_superuser(self):
        webhook: Webhook = self.entity.webhooks.first()
        webhook.headers = [{"header_key": "Authorization", "header_value": "Bearer secret"}]
        webhook.save()
        self.entity.is_public = False
        self.entity.save()

        self.admin_login()
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            resp.json()["webhooks"][0]["headers"],
            [{"header_key": "Authorization", "header_value": "Bearer secret"}],
        )

    def test_retrieve_entity_with_invalid_param(self):
        resp = self.client.get("/entity/api/v2/%d/" % 9999)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "No Entity matches the given query."}
        )

        resp = self.client.get("/entity/api/v2/%s/" % "hoge")
        self.assertEqual(resp.status_code, 404)

        self.entity.delete()
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "No Entity matches the given query."}
        )

    def test_retrieve_entity_without_permission(self):
        # permission nothing entity
        self.entity.is_public = False
        self.entity.save()
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "You do not have permission to perform this action.",
            },
        )

        # permission readble entity
        self.role.users.add(self.user)
        self.entity.readable.roles.add(self.role)
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)

        # permission nothing EntityAttr
        self.entity.writable.roles.add(self.role)
        entity_attr: EntityAttr = self.entity.attrs.first()
        entity_attr.is_public = False
        entity_attr.save()

        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["attrs"][0]["is_writable"])

        # permission readble EntityAttr update
        entity_attr.readable.roles.add(self.role)
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["attrs"][0]["is_writable"])

        # permission writable EntityAttr
        entity_attr.writable.roles.add(self.role)
        resp = self.client.get("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["attrs"][0]["is_writable"])

    @mock.patch(
        "airone.lib.custom_view.is_custom",
        mock.Mock(side_effect=lambda handler_name, *args: handler_name == "get_entity_attr"),
    )
    @mock.patch("airone.lib.custom_view.call_custom")
    def test_retrieve_entity_with_customview(self, mock_call_custom):
        def side_effect(handler_name, entity_name, entity, entity_attrs):
            self.assertEqual(handler_name, "get_entity_attr")
            self.assertEqual(entity_name, "test-entity")
            self.assertEqual(entity, self.entity)
            self.assertEqual(len(entity_attrs), len(self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY))

            # add attribute
            entity_attrs.append(
                {
                    "id": 0,
                    "name": "hoge",
                    "index": 11,
                    "type": AttrType.STRING,
                    "is_mandatory": False,
                    "is_delete_in_chain": False,
                    "referral": [],
                }
            )

            return entity_attrs

        mock_call_custom.side_effect = side_effect

        resp = self.client.get("/entity/api/v2/%s/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(
            len(resp.json()["attrs"]), len(self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY) + 1
        )
        self.assertEqual(
            resp.json()["attrs"][-1],
            {
                "id": 0,
                "name": "hoge",
                "index": 11,
                "type": AttrType.STRING,
                "is_mandatory": False,
                "is_delete_in_chain": False,
                "referral": [],
            },
        )

    def test_list_entity(self):
        resp = self.client.get("/entity/api/v2/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {
                "count": 2,
                "next": None,
                "previous": None,
                "results": [
                    {
                        "id": self.ref_entity.id,
                        "is_toplevel": False,
                        "item_name_pattern": "",
                        "item_name_type": "US",
                        "name": "ref_entity",
                        "note": "",
                        "permission": ACLType.Full.value,
                        "status": 0,
                    },
                    {
                        "id": self.entity.id,
                        "is_toplevel": False,
                        "item_name_pattern": "",
                        "item_name_type": "US",
                        "name": "test-entity",
                        "note": "",
                        "permission": ACLType.Full.value,
                        "status": 0,
                    },
                ],
            },
        )

    def test_list_entity_with_is_toplevel(self):
        self.entity.status = Entity.STATUS_TOP_LEVEL
        self.entity.save()

        resp = self.client.get("/entity/api/v2/?is_toplevel=true")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["id"], self.entity.id)

    def test_list_entity_with_deleted_entity(self):
        self.entity.delete()

        resp = self.client.get("/entity/api/v2/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["id"], self.ref_entity.id)

    def test_list_entity_with_search(self):
        for search in ["ref", "REF"]:
            resp = self.client.get("/entity/api/v2/?search=%s" % search)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["count"], 1)
            self.assertEqual(resp.json()["results"][0]["id"], self.ref_entity.id)

    def test_list_entity_with_ordering_name(self):
        resp = self.client.get("/entity/api/v2/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["name"] for x in resp.json()["results"]], ["ref_entity", "test-entity"])

    def test_list_entity_without_permission(self):
        self.entity.is_public = False
        self.entity.save()
        self.ref_entity.is_public = False
        self.ref_entity.save()

        resp = self.client.get("/entity/api/v2/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 2)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_create_entity(self):
        params = {
            "name": "entity1",
            "note": "hoge",
            "item_name_type": ItemNameType.ATTR.value,
            "is_toplevel": True,
            "attrs": [
                {
                    "name": "attr1",
                    "index": 1,
                    "type": AttrType.OBJECT,
                    "referral": [self.ref_entity.id],
                    "is_mandatory": True,
                    "is_delete_in_chain": True,
                    "is_summarized": True,
                    "note": "attr1 note",
                }
            ],
            "webhooks": [
                {
                    "url": "http://airone.com",
                    "label": "hoge",
                    "is_enabled": True,
                    "headers": [{"header_key": "Content-Type", "header_value": "application/json"}],
                }
            ],
        }

        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity: Entity = Entity.objects.get(name=params["name"])
        self.assertEqual(entity.name, "entity1")
        self.assertEqual(entity.note, "hoge")
        self.assertEqual(entity.status, Entity.STATUS_TOP_LEVEL)
        self.assertEqual(entity.item_name_type, ItemNameType.ATTR.value)
        self.assertEqual(entity.created_user, self.user)

        self.assertEqual(entity.attrs.count(), 1)
        entity_attr: EntityAttr = entity.attrs.first()
        self.assertEqual(entity_attr.name, "attr1")
        self.assertEqual(entity_attr.index, 1)
        self.assertEqual(entity_attr.type, AttrType.OBJECT)
        self.assertEqual(entity_attr.referral.count(), 1)
        self.assertEqual(entity_attr.referral.first().id, self.ref_entity.id)
        self.assertEqual(entity_attr.is_mandatory, True)
        self.assertEqual(entity_attr.is_delete_in_chain, True)
        self.assertEqual(entity_attr.is_summarized, True)
        self.assertEqual(entity_attr.created_user, self.user)
        self.assertEqual(entity_attr.note, "attr1 note")

        self.assertEqual(entity.webhooks.count(), 1)
        webhook: Webhook = entity.webhooks.first()
        self.assertEqual(webhook.url, "http://airone.com")
        self.assertEqual(webhook.label, "hoge")
        self.assertEqual(webhook.is_enabled, True)
        self.assertEqual(
            webhook.headers, [{"header_key": "Content-Type", "header_value": "application/json"}]
        )

        history: History = History.objects.get(target_obj=entity)
        self.assertEqual(history.user, self.user)
        self.assertEqual(history.operation, History.ADD_ENTITY)
        self.assertEqual(history.details.count(), 1)
        self.assertEqual(history.details.first().target_obj, entity_attr.aclbase_ptr)

    def test_create_entity_with_invalid_param(self):
        params = {}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(), {"name": [{"code": "AE-113000", "message": "This field is required."}]}
        )

        # test for setting invalid item_name_type parameter
        params = {"name": "hoge", "item_name_type": "None of the ItemNameType"}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "item_name_type": [
                    {
                        "code": "AE-999999",
                        "message": '"None of the ItemNameType" is not a valid choice.',
                    }
                ]
            },
        )

        # name param
        params = {"name": ["hoge"]}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(), {"name": [{"code": "AE-121000", "message": "Not a valid string."}]}
        )

        params = {"name": "a" * (Entity._meta.get_field("name").max_length + 1)}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "name": [
                    {
                        "code": "AE-122000",
                        "message": "Ensure this field has no more than 200 characters.",
                    }
                ]
            },
        )

        params = {"name": "test-entity"}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "name": [
                    {
                        "code": "AE-220000",
                        "message": "Duplication error. There is same named Entity",
                    }
                ]
            },
        )

        # note param
        params = {
            "name": "hoge",
            "note": ["hoge"],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(), {"note": [{"code": "AE-121000", "message": "Not a valid string."}]}
        )

        params = {
            "name": "hoge",
            "note": "a" * (Entity._meta.get_field("note").max_length + 1),
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "note": [
                    {
                        "code": "AE-122000",
                        "message": "Ensure this field has no more than 200 characters.",
                    }
                ]
            },
        )

        # is_toplevel param
        params = {
            "name": "hoge",
            "is_toplevel": "hoge",
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"is_toplevel": [{"code": "AE-121000", "message": "Must be a valid boolean."}]},
        )

    def test_create_entity_with_invalid_param_attrs(self):
        params = {
            "name": "hoge",
            "attrs": "hoge",
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": [
                    {
                        "code": "AE-121000",
                        "message": 'Expected a list of items but got type "str".',
                    }
                ]
            },
        )

        params = {
            "name": "hoge",
            "attrs": ["hoge"],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "non_field_errors": [
                            {
                                "code": "AE-121000",
                                "message": "Invalid data. Expected a dictionary, but got str.",
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [{}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "name": [{"code": "AE-113000", "message": "This field is required."}],
                        "type": [{"code": "AE-113000", "message": "This field is required."}],
                    }
                }
            },
        )

        # name param
        params = {
            "name": "hoge",
            "attrs": [{"name": ["hoge"], "type": AttrType.STRING}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"attrs": {"0": {"name": [{"code": "AE-121000", "message": "Not a valid string."}]}}},
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "a" * (EntityAttr._meta.get_field("name").max_length + 1),
                    "type": AttrType.STRING,
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "name": [
                            {
                                "code": "AE-122000",
                                "message": "Ensure this field has no more than 200 characters.",
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.STRING,
                },
                {
                    "name": "hoge",
                    "type": AttrType.STRING,
                },
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": [
                    {"code": "AE-220000", "message": "Duplicated attribute names are not allowed"}
                ]
            },
        )

        # type param
        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": "hoge",
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "type": [{"code": "AE-121000", "message": "A valid integer is required."}]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": 9999,
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "type": [
                            {"code": "AE-230000", "message": "attrs type(9999) does not exist"}
                        ]
                    }
                }
            },
        )

        # index param
        params = {
            "name": "hoge",
            "attrs": [{"name": "hoge", "type": AttrType.OBJECT, "index": "hoge"}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "index": [{"code": "AE-121000", "message": "A valid integer is required."}]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "index": 2**32,
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "index": [
                            {
                                "code": "AE-122000",
                                "message": "Ensure this value is less than or equal to 2147483647.",
                            }
                        ]
                    }
                }
            },
        )

        # is_mandatory, is_summarized, is_delete_in_chain param
        for param in ["is_mandatory", "is_summarized", "is_delete_in_chain"]:
            params = {
                "name": "hoge",
                "attrs": [
                    {
                        "name": "hoge",
                        "type": AttrType.OBJECT,
                        param: "hoge",
                    }
                ],
            }
            resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(
                resp.json(),
                {
                    "attrs": {
                        "0": {param: [{"code": "AE-121000", "message": "Must be a valid boolean."}]}
                    }
                },
            )

        # referral param
        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "referral": "hoge",
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "referral": [
                            {
                                "code": "AE-121000",
                                "message": 'Expected a list of items but got type "str".',
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "referral": ["hoge"],
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "referral": [
                            {
                                "code": "AE-121000",
                                "message": "Incorrect type. Expected pk value, received str.",
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "referral": [9999],
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "referral": [
                            {
                                "code": "AE-230000",
                                "message": 'Invalid pk "9999" - object does not exist.',
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": all_attr["name"],
                    "type": all_attr["type"],
                }
                for all_attr in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        attrs = {}
        for index, all_attr in enumerate(self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY):
            if all_attr["type"] & AttrType.OBJECT:
                attrs[str(index)] = {
                    "non_field_errors": [
                        {
                            "code": "AE-113000",
                            "message": "When specified object type, referral field is required",
                        }
                    ]
                }
        self.assertEqual(
            resp.json(),
            {"attrs": attrs},
        )

        params = {
            "name": "hoge",
            "attrs": [
                {
                    "name": all_attr["name"],
                    "type": all_attr["type"],
                    "referral": [],
                }
                for all_attr in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        attrs = {}
        for index, all_attr in enumerate(self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY):
            if all_attr["type"] & AttrType.OBJECT:
                attrs[str(index)] = {
                    "non_field_errors": [
                        {
                            "code": "AE-113000",
                            "message": "When specified object type, referral field is required",
                        }
                    ]
                }
        self.assertEqual(
            resp.json(),
            {"attrs": attrs},
        )

    def test_create_entity_with_invalid_param_webhooks(self):
        params = {
            "name": "hoge",
            "webhooks": "hoge",
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": {
                    "non_field_errors": [
                        {
                            "code": "AE-121000",
                            "message": 'Expected a list of items but got type "str".',
                        }
                    ]
                }
            },
        )

        params = {
            "name": "hoge",
            "webhooks": ["hoge"],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "non_field_errors": [
                            {
                                "code": "AE-121000",
                                "message": "Invalid data. Expected a dictionary, but got str.",
                            }
                        ]
                    }
                ]
            },
        )

        params = {
            "name": "hoge",
            "webhooks": [{}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "non_field_errors": [
                            {"code": "AE-113000", "message": "id or url field is required"}
                        ]
                    }
                ]
            },
        )

        # url param
        params = {
            "name": "hoge",
            "webhooks": [{"url": "hoge"}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {"non_field_errors": [{"code": "AE-121000", "message": "Enter a valid URL."}]}
                ]
            },
        )

        params = {
            "name": "hoge",
            "webhooks": [
                {"url": "http://airone.com/" + "a" * Webhook._meta.get_field("url").max_length}
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "url": [
                            {
                                "code": "AE-122000",
                                "message": "Ensure this field has no more than 200 characters.",
                            }
                        ]
                    }
                ]
            },
        )

        # label param
        params = {
            "name": "hoge",
            "webhooks": [{"url": "http://airone.com/", "label": ["hoge"]}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"webhooks": [{"label": [{"code": "AE-121000", "message": "Not a valid string."}]}]},
        )

        # is_enabled param
        params = {
            "name": "hoge",
            "webhooks": [{"url": "http://airone.com/", "is_enabled": "hoge"}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {"is_enabled": [{"code": "AE-121000", "message": "Must be a valid boolean."}]}
                ]
            },
        )

        # headers param
        params = {
            "name": "hoge",
            "webhooks": [{"url": "http://airone.com/", "headers": "hoge"}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": [
                            {
                                "code": "AE-121000",
                                "message": 'Expected a list of items but got type "str".',
                            }
                        ]
                    }
                ]
            },
        )

        params = {
            "name": "hoge",
            "webhooks": [{"url": "http://airone.com/", "headers": ["hoge"]}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": {
                            "0": {
                                "non_field_errors": [
                                    {
                                        "code": "AE-121000",
                                        "message": "Invalid data. Expected a dictionary, "
                                        + "but got str.",
                                    }
                                ]
                            }
                        }
                    }
                ]
            },
        )

        params = {
            "name": "hoge",
            "webhooks": [{"url": "http://airone.com/", "headers": [{}]}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": {
                            "0": {
                                "header_key": [
                                    {
                                        "code": "AE-113000",
                                        "message": "This field is required.",
                                    }
                                ],
                                "header_value": [
                                    {
                                        "code": "AE-113000",
                                        "message": "This field is required.",
                                    }
                                ],
                            }
                        }
                    }
                ]
            },
        )

        params = {
            "name": "hoge",
            "webhooks": [
                {
                    "url": "http://airone.com/",
                    "headers": [{"header_key": ["hoge"], "header_value": ["hoge"]}],
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": {
                            "0": {
                                "header_key": [
                                    {"code": "AE-121000", "message": "Not a valid string."}
                                ],
                                "header_value": [
                                    {"code": "AE-121000", "message": "Not a valid string."}
                                ],
                            }
                        }
                    }
                ]
            },
        )

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_create_entity_with_attrs_referral(self):
        params = {
            "name": "entity1",
            "attrs": [
                {
                    "name": all_attr["name"],
                    "index": 1,
                    "type": all_attr["type"],
                    "referral": [self.ref_entity.id],
                }
                for all_attr in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
            ],
        }

        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity: Entity = Entity.objects.get(name=params["name"])
        for entity_attr in entity.attrs.all():
            if entity_attr.type & AttrType.OBJECT:
                self.assertEqual([x.id for x in entity_attr.referral.all()], [self.ref_entity.id])
            else:
                self.assertEqual([x.id for x in entity_attr.referral.all()], [])

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @override_settings(WEBHOOK_VERIFY_TLS=True)
    @mock.patch("requests.post")
    def test_create_entity_with_webhook_is_verified(self, mock_post):
        def mock_post_side_effect(url, *args, **kwargs):
            if url == "http://example.net/":
                mock_response = mock.Mock()
                mock_response.status_code = 200
                return mock_response
            return requests.post(url, *args, **kwargs)

        mock_post.side_effect = mock_post_side_effect

        params = {
            "name": "entity1",
            "webhooks": [{"url": "http://example.net/"}, {"url": "http://hoge.hoge/"}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        entity: Entity = Entity.objects.get(name=params["name"])
        self.assertEqual([x.is_verified for x in entity.webhooks.all()], [True, False])
        self.assertTrue(mock_post.call_args_list[0].kwargs["verify"])

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("airone.lib.custom_view.is_custom", mock.Mock(return_value=True))
    @mock.patch("airone.lib.custom_view.call_custom")
    def test_create_entity_with_customview(self, mock_call_custom):
        params = {"name": "hoge"}

        def side_effect(handler_name, entity_name, user, *args):
            raise ValidationError("create error")

        mock_call_custom.side_effect = side_effect
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(mock_call_custom.called)

        def side_effect(handler_name, entity_name, user, *args):
            # Check specified parameters are expected
            self.assertIsNone(entity_name)
            self.assertEqual(user, self.user)

            if handler_name == "before_create_entity_v2":
                self.assertDictEqual(
                    args[0],
                    {
                        "name": "hoge",
                        "is_toplevel": False,
                        "attrs": [],
                        "webhooks": [],
                        "isolation_rules": [],
                        "delete_chain_exclude_entities": [],
                        "created_user": self.user,
                    },
                )
                return args[0]

            if handler_name == "after_create_entity_v2":
                entity = Entity.objects.get(name="hoge", is_active=True)
                self.assertEqual(args[0], entity)

        mock_call_custom.side_effect = side_effect
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(mock_call_custom.called)

    def test_create_entity_with_webhook_is_disabled(self):
        params = {
            "name": "entity1",
            "note": "hoge",
            "is_toplevel": True,
            "attrs": [],
            "webhooks": [
                {
                    "url": "http://airone.com",
                    "label": "hoge",
                    "is_enabled": True,
                    "headers": [{"header_key": "Content-Type", "header_value": "application/json"}],
                }
            ],
        }
        try:
            settings.AIRONE_FLAGS = {"WEBHOOK": False}
            resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(
                resp.json(), {"webhooks": [{"code": "AE-121000", "message": "webhook is disabled"}]}
            )
        finally:
            settings.AIRONE_FLAGS = {"WEBHOOK": True}

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity(self):
        entity: Entity = self.create_entity(
            **{
                "user": self.user,
                "name": "entity1",
                "attrs": [
                    {
                        "name": "attr1",
                        "type": AttrType.OBJECT,
                    }
                ],
                "webhooks": [
                    {
                        "url": "http://airone.com/",
                    }
                ],
            }
        )
        entity_attr: EntityAttr = entity.attrs.first()
        webhook: Webhook = entity.webhooks.first()
        params = {
            "id": entity.id,
            "name": "change-entity1",
            "note": "change-hoge",
            "is_toplevel": True,
            "attrs": [
                {
                    "id": entity_attr.id,
                    "name": "change-attr1",
                    "index": 1,
                    "type": AttrType.OBJECT,
                    "referral": [self.ref_entity.id],
                    "is_mandatory": True,
                    "is_delete_in_chain": True,
                    "is_summarized": True,
                    "note": "change-attr1 note",
                    "display_attr": "change-display-attr",
                }
            ],
            "webhooks": [
                {
                    "id": webhook.id,
                    "url": "http://change-airone.com",
                    "label": "change-hoge",
                    "is_enabled": False,
                    "headers": [{"header_key": "Content-Type", "header_value": "application/json"}],
                }
            ],
        }

        resp = self.client.put(
            "/entity/api/v2/%d/" % entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity.refresh_from_db()
        self.assertEqual(entity.name, "change-entity1")
        self.assertEqual(entity.note, "change-hoge")
        self.assertEqual(entity.status, Entity.STATUS_TOP_LEVEL)
        self.assertEqual(entity.created_user, self.user)

        self.assertEqual(entity.attrs.count(), 1)
        entity_attr.refresh_from_db()
        self.assertEqual(entity_attr.name, "change-attr1")
        self.assertEqual(entity_attr.index, 1)
        self.assertEqual(entity_attr.type, AttrType.OBJECT)
        self.assertEqual(entity_attr.referral.count(), 1)
        self.assertEqual(entity_attr.referral.first().id, self.ref_entity.id)
        self.assertEqual(entity_attr.is_mandatory, True)
        self.assertEqual(entity_attr.is_delete_in_chain, True)
        self.assertEqual(entity_attr.is_summarized, True)
        self.assertEqual(entity_attr.created_user, self.user)
        self.assertEqual(entity_attr.note, "change-attr1 note")
        self.assertEqual(entity_attr.display_attr, "change-display-attr")

        self.assertEqual(entity.webhooks.count(), 1)
        webhook.refresh_from_db()
        self.assertEqual(webhook.url, "http://change-airone.com")
        self.assertEqual(webhook.label, "change-hoge")
        self.assertEqual(webhook.is_enabled, False)
        self.assertEqual(
            webhook.headers, [{"header_key": "Content-Type", "header_value": "application/json"}]
        )

        history: History = History.objects.get(target_obj=entity)
        self.assertEqual(history.user, self.user)
        self.assertEqual(history.operation, History.MOD_ENTITY)
        self.assertEqual(history.details.count(), 1)
        self.assertEqual(history.details.first().target_obj, entity_attr.aclbase_ptr)

        # unset toplevel attribute
        params = {
            "id": entity.id,
            "is_toplevel": False,
        }
        self.client.put("/entity/api/v2/%d/" % entity.id, json.dumps(params), "application/json")
        entity.refresh_from_db()
        self.assertEqual(entity.status, 0)

    def test_update_entity_with_invalid_url(self):
        params = {}
        resp = self.client.put(
            "/entity/api/v2/%s/" % "hoge", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 404)

        params = {}
        resp = self.client.put("/entity/api/v2/%d/" % 9999, json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "No Entity matches the given query."}
        )

        self.entity.delete()
        params = {}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "No Entity matches the given query."}
        )

    def test_update_entity_with_invalid_param(self):
        # name param
        params = {"name": ["hoge"]}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(), {"name": [{"code": "AE-121000", "message": "Not a valid string."}]}
        )

        params = {"name": "a" * (Entity._meta.get_field("name").max_length + 1)}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "name": [
                    {
                        "code": "AE-122000",
                        "message": "Ensure this field has no more than 200 characters.",
                    }
                ]
            },
        )

        params = {"name": "test-entity"}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.ref_entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "name": [
                    {
                        "code": "AE-220000",
                        "message": "Duplication error. There is same named Entity",
                    }
                ]
            },
        )

        # note param
        params = {
            "name": "hoge",
            "note": ["hoge"],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(), {"note": [{"code": "AE-121000", "message": "Not a valid string."}]}
        )

        params = {
            "name": "hoge",
            "note": "a" * (Entity._meta.get_field("note").max_length + 1),
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "note": [
                    {
                        "code": "AE-122000",
                        "message": "Ensure this field has no more than 200 characters.",
                    }
                ]
            },
        )

        # is_toplevel param
        params = {
            "name": "hoge",
            "is_toplevel": "hoge",
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"is_toplevel": [{"code": "AE-121000", "message": "Must be a valid boolean."}]},
        )

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_with_invalid_param_attrs(self):
        params = {
            "attrs": "hoge",
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": [
                    {
                        "code": "AE-121000",
                        "message": 'Expected a list of items but got type "str".',
                    }
                ]
            },
        )

        params = {
            "attrs": ["hoge"],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "non_field_errors": [
                            {
                                "code": "AE-121000",
                                "message": "Invalid data. Expected a dictionary, but got str.",
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "attrs": [{}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "non_field_errors": [
                            {
                                "code": "AE-113000",
                                "message": "id or (name and type) field is required",
                            }
                        ]
                    }
                }
            },
        )

        # id param
        params = {
            "attrs": [{"id": "hoge"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {"id": [{"code": "AE-121000", "message": "A valid integer is required."}]}
                }
            },
        )

        params = {
            "attrs": [{"id": 9999}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "id": [
                            {
                                "code": "AE-230000",
                                "message": "Invalid id(%s) object does not exist" % 9999,
                            }
                        ]
                    }
                }
            },
        )

        entity_attr: EntityAttr = self.entity.attrs.first()
        entity_attr.delete()
        params = {
            "attrs": [{"id": entity_attr.id}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "id": [
                            {
                                "code": "AE-230000",
                                "message": "Invalid id(%s) object does not exist" % entity_attr.id,
                            }
                        ]
                    }
                }
            },
        )
        entity_attr.restore()

        # name param
        params = {
            "attrs": [{"name": ["hoge"], "type": AttrType.STRING}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"attrs": {"0": {"name": [{"code": "AE-121000", "message": "Not a valid string."}]}}},
        )

        params = {
            "attrs": [
                {
                    "name": "a" * (EntityAttr._meta.get_field("name").max_length + 1),
                    "type": AttrType.STRING,
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "name": [
                            {
                                "code": "AE-122000",
                                "message": "Ensure this field has no more than 200 characters.",
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.STRING,
                },
                {
                    "name": "hoge",
                    "type": AttrType.STRING,
                },
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": [
                    {"code": "AE-220000", "message": "Duplicated attribute names are not allowed"}
                ]
            },
        )

        params = {
            "attrs": [
                {
                    "name": "val",
                    "type": AttrType.STRING,
                },
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": [
                    {"code": "AE-220000", "message": "Duplicated attribute names are not allowed"}
                ]
            },
        )

        # type param
        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": "hoge",
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "type": [{"code": "AE-121000", "message": "A valid integer is required."}]
                    }
                }
            },
        )

        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": 9999,
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "type": [
                            {"code": "AE-230000", "message": "attrs type(9999) does not exist"}
                        ]
                    }
                }
            },
        )

        params = {
            "attrs": [{"id": entity_attr.id, "type": AttrType.ARRAY_STRING}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "non_field_errors": [
                            {"code": "AE-121000", "message": "type cannot be changed"}
                        ]
                    }
                }
            },
        )

        # index param
        params = {
            "attrs": [{"name": "hoge", "type": AttrType.OBJECT, "index": "hoge"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "index": [{"code": "AE-121000", "message": "A valid integer is required."}]
                    }
                }
            },
        )

        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "index": 2**32,
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "index": [
                            {
                                "code": "AE-122000",
                                "message": "Ensure this value is less than or equal to 2147483647.",
                            }
                        ]
                    }
                }
            },
        )

        # is_mandatory, is_summarized, is_delete_in_chain param
        for param in ["is_mandatory", "is_summarized", "is_delete_in_chain"]:
            params = {
                "attrs": [
                    {
                        "name": "hoge",
                        "type": AttrType.OBJECT,
                        param: "hoge",
                    }
                ],
            }
            resp = self.client.put(
                "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
            )
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(
                resp.json(),
                {
                    "attrs": {
                        "0": {param: [{"code": "AE-121000", "message": "Must be a valid boolean."}]}
                    }
                },
            )

        # referral param
        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "referral": "hoge",
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "referral": [
                            {
                                "code": "AE-121000",
                                "message": 'Expected a list of items but got type "str".',
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "referral": ["hoge"],
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "referral": [
                            {
                                "code": "AE-121000",
                                "message": "Incorrect type. Expected pk value, received str.",
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.OBJECT,
                    "referral": [9999],
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "referral": [
                            {
                                "code": "AE-230000",
                                "message": 'Invalid pk "9999" - object does not exist.',
                            }
                        ]
                    }
                }
            },
        )

        params = {
            "attrs": [
                {
                    "name": all_attr["name"],
                    "type": all_attr["type"],
                }
                for all_attr in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        attrs = {}
        for index, all_attr in enumerate(self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY):
            if all_attr["type"] & AttrType.OBJECT:
                attrs[str(index)] = {
                    "non_field_errors": [
                        {
                            "code": "AE-113000",
                            "message": "When specified object type, referral field is required",
                        }
                    ]
                }
        self.assertEqual(
            resp.json(),
            {"attrs": attrs},
        )

        params = {
            "attrs": [
                {
                    "name": all_attr["name"],
                    "type": all_attr["type"],
                    "referral": [],
                }
                for all_attr in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        attrs = {}
        for index, all_attr in enumerate(self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY):
            if all_attr["type"] & AttrType.OBJECT:
                attrs[str(index)] = {
                    "non_field_errors": [
                        {
                            "code": "AE-113000",
                            "message": "When specified object type, referral field is required",
                        }
                    ]
                }
        self.assertEqual(
            resp.json(),
            {"attrs": attrs},
        )

        # When a new attribute parameter includes "is_deleted",
        # it's acceptable but this attribute won't be created.
        params = {
            "attrs": [
                {
                    "name": "hoge",
                    "type": AttrType.STRING,
                    "is_deleted": True,
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(
            all(["hoge" not in x.name for x in self.entity.attrs.filter(is_active=True)])
        )

        entity_attr.refresh_from_db()
        params = {
            "attrs": [
                {
                    "id": entity_attr.id,
                    "is_deleted": "hoge",
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "attrs": {
                    "0": {
                        "is_deleted": [{"code": "AE-121000", "message": "Must be a valid boolean."}]
                    }
                }
            },
        )

        entity_attr.refresh_from_db()
        params = {
            "attrs": [
                {
                    "id": entity_attr.id,
                    "is_deleted": True,
                },
                {
                    "name": entity_attr.name,
                    "type": AttrType.STRING,
                },
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    def test_update_entity_with_isolation_rule_of_another_entity(self):
        # an isolation rule that belongs to an entity the user is editing elsewhere
        other_entity: Entity = self.create_entity(self.user, "other-entity")
        other_rule: IsolationParent = IsolationParent.objects.create(entity=other_entity)

        params = {
            "isolation_rules": [
                {
                    "id": other_rule.id,
                    "conditions": [],
                    "action": {"is_prevent_all": True},
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "isolation_rules": [
                    {
                        "id": [
                            {
                                "code": "AE-230000",
                                "message": "Invalid id(%s) object does not exist" % other_rule.id,
                            }
                        ]
                    }
                ]
            },
        )

        # the other entity's isolation rule has not been touched
        self.assertEqual(IsolationParent.objects.filter(id=other_rule.id).count(), 1)
        self.assertEqual(other_rule.conditions.count(), 0)
        self.assertEqual(IsolationAction.objects.filter(parent=other_rule).count(), 0)
        self.assertEqual(self.entity.isolation_rules.count(), 0)

    def test_update_entity_with_own_isolation_rule(self):
        # a rule id that belongs to the entity being edited is still accepted,
        # so the ownership check above does not break the normal flow
        rule: IsolationParent = IsolationParent.objects.create(entity=self.entity)

        params = {
            "isolation_rules": [
                {
                    "id": rule.id,
                    "conditions": [],
                    "action": {"is_prevent_all": True},
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 202)

    def test_create_entity_with_isolation_rule_of_another_entity(self):
        # creating an entity while pointing at a rule that belongs to somebody
        # else used to adopt (and clear) that rule instead of creating a new one
        other_entity: Entity = self.create_entity(self.user, "create-other-entity")
        other_rule: IsolationParent = IsolationParent.objects.create(entity=other_entity)
        other_rule.save_conditions([])
        IsolationAction.objects.create(parent=other_rule, is_prevent_all=False)

        params = {
            "name": "new-entity-with-foreign-rule",
            "isolation_rules": [
                {
                    "id": other_rule.id,
                    "conditions": [],
                    "action": {"is_prevent_all": True},
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(Entity.objects.filter(name="new-entity-with-foreign-rule").exists())

        # the victim rule keeps the action it had
        self.assertEqual(IsolationAction.objects.get(parent=other_rule).is_prevent_all, False)

    def test_update_entity_applies_own_isolation_rule(self):
        """The serializer path the EDIT_ENTITY_V2 task uses keeps own rule ids."""
        rule: IsolationParent = IsolationParent.objects.create(entity=self.entity)

        params = {
            "isolation_rules": [
                {
                    "id": rule.id,
                    "conditions": [],
                    "action": {"is_prevent_all": True},
                }
            ],
        }
        serializer = EntityUpdateSerializer(
            instance=self.entity, data=params, context={"_user": self.user}
        )
        self.assertTrue(serializer.is_valid())
        serializer.update_remaining(self.entity, serializer.validated_data)

        # the specified rule is updated in place instead of being re-created
        self.assertEqual(self.entity.isolation_rules.count(), 1)
        self.assertEqual(IsolationAction.objects.get(parent=rule).is_prevent_all, True)

    def test_update_entity_isolation_rule_with_foreign_id_is_rejected_by_serializer(self):
        """The same validation has to protect the EDIT_ENTITY_V2 task path."""
        other_entity: Entity = self.create_entity(self.user, "serializer-other-entity")
        other_rule: IsolationParent = IsolationParent.objects.create(entity=other_entity)

        params = {
            "isolation_rules": [
                {
                    "id": other_rule.id,
                    "conditions": [],
                    "action": {"is_prevent_all": True},
                }
            ],
        }
        serializer = EntityUpdateSerializer(
            instance=self.entity, data=params, context={"_user": self.user}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("isolation_rules", serializer.errors)

    def test_update_entity_with_invalid_param_webhooks(self):
        params = {
            "webhooks": "hoge",
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": {
                    "non_field_errors": [
                        {
                            "code": "AE-121000",
                            "message": 'Expected a list of items but got type "str".',
                        }
                    ]
                }
            },
        )

        params = {
            "webhooks": ["hoge"],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "non_field_errors": [
                            {
                                "code": "AE-121000",
                                "message": "Invalid data. Expected a dictionary, but got str.",
                            }
                        ]
                    }
                ]
            },
        )

        params = {
            "webhooks": [{}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "non_field_errors": [
                            {"code": "AE-113000", "message": "id or url field is required"}
                        ]
                    }
                ]
            },
        )

        # id param
        params = {
            "webhooks": [{"id": "hoge"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {"id": [{"code": "AE-121000", "message": "A valid integer is required."}]}
                ]
            },
        )

        params = {
            "webhooks": [{"id": 9999}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "id": [
                            {
                                "code": "AE-230000",
                                "message": "Invalid id(%s) object does not exist" % 9999,
                            }
                        ]
                    }
                ]
            },
        )

        # url param
        params = {
            "webhooks": [{"url": "hoge"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {"non_field_errors": [{"code": "AE-121000", "message": "Enter a valid URL."}]}
                ]
            },
        )

        params = {
            "webhooks": [
                {"url": "http://airone.com/" + "a" * Webhook._meta.get_field("url").max_length}
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "url": [
                            {
                                "code": "AE-122000",
                                "message": "Ensure this field has no more than 200 characters.",
                            }
                        ]
                    }
                ]
            },
        )

        # label param
        params = {
            "webhooks": [{"url": "http://airone.com/", "label": ["hoge"]}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"webhooks": [{"label": [{"code": "AE-121000", "message": "Not a valid string."}]}]},
        )

        # is_enabled param
        params = {
            "webhooks": [{"url": "http://airone.com/", "is_enabled": "hoge"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {"is_enabled": [{"code": "AE-121000", "message": "Must be a valid boolean."}]}
                ]
            },
        )

        # headers param
        params = {
            "webhooks": [{"url": "http://airone.com/", "headers": "hoge"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": [
                            {
                                "code": "AE-121000",
                                "message": 'Expected a list of items but got type "str".',
                            }
                        ]
                    }
                ]
            },
        )

        params = {
            "webhooks": [{"url": "http://airone.com/", "headers": ["hoge"]}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": {
                            "0": {
                                "non_field_errors": [
                                    {
                                        "code": "AE-121000",
                                        "message": "Invalid data. Expected a dictionary, "
                                        + "but got str.",
                                    }
                                ]
                            }
                        }
                    }
                ]
            },
        )

        params = {
            "webhooks": [{"url": "http://airone.com/", "headers": [{}]}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": {
                            "0": {
                                "header_key": [
                                    {
                                        "code": "AE-113000",
                                        "message": "This field is required.",
                                    }
                                ],
                                "header_value": [
                                    {
                                        "code": "AE-113000",
                                        "message": "This field is required.",
                                    }
                                ],
                            }
                        }
                    }
                ]
            },
        )

        params = {
            "webhooks": [
                {
                    "url": "http://airone.com/",
                    "headers": [{"header_key": ["hoge"], "header_value": ["hoge"]}],
                }
            ],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "webhooks": [
                    {
                        "headers": {
                            "0": {
                                "header_key": [
                                    {"code": "AE-121000", "message": "Not a valid string."}
                                ],
                                "header_value": [
                                    {"code": "AE-121000", "message": "Not a valid string."}
                                ],
                            }
                        }
                    }
                ]
            },
        )

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_with_attrs_referral(self):
        self.entity.attrs.all().delete()
        params = {
            "attrs": [
                {
                    "name": all_attr["name"],
                    "index": 1,
                    "type": all_attr["type"],
                    "referral": [self.ref_entity.id],
                }
                for all_attr in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY
            ],
        }

        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        for entity_attr in self.entity.attrs.all():
            if entity_attr.type & AttrType.OBJECT:
                self.assertEqual([x.id for x in entity_attr.referral.all()], [self.ref_entity.id])
            else:
                self.assertEqual([x.id for x in entity_attr.referral.all()], [])

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    @mock.patch("requests.post")
    def test_update_entity_with_webhook_is_verified(self, mock_post):
        def mock_post_side_effect(url, *args, **kwargs):
            if url == "http://example.net/":
                mock_response = mock.Mock()
                mock_response.status_code = 200
                return mock_response
            return requests.post(url, *args, **kwargs)

        mock_post.side_effect = mock_post_side_effect

        self.entity.webhooks.all().delete()
        params = {
            "name": "entity1",
            "webhooks": [{"url": "http://example.net/"}, {"url": "http://hoge.hoge/"}],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        self.assertEqual([x.is_verified for x in self.entity.webhooks.all()], [True, False])

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    @mock.patch("airone.lib.custom_view.is_custom", mock.Mock(return_value=True))
    @mock.patch("airone.lib.custom_view.call_custom")
    def test_update_entity_with_customview(self, mock_call_custom):
        params = {"name": "hoge"}

        def side_effect(handler_name, entity_name, user, *args):
            raise ValidationError("update error")

        mock_call_custom.side_effect = side_effect
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(mock_call_custom.called)

        def side_effect(handler_name, entity_name, user, *args):
            # Check specified parameters are expected
            self.assertIsNone(entity_name)
            self.assertEqual(user, self.user)

            if handler_name == "before_update_entity_v2":
                self.assertEqual(
                    args[0],
                    {
                        "name": "hoge",
                        "attrs": [],
                        "webhooks": [],
                        "isolation_rules": [],
                        "delete_chain_exclude_entities": [],
                    },
                )
                self.assertEqual(args[1], self.entity)
                return args[0]

            if handler_name == "after_update_entity_v2":
                self.assertEqual(args[0], self.entity)

        mock_call_custom.side_effect = side_effect
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(mock_call_custom.called)

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entry_with_specified_only_param(self):
        self.entity.note = "hoge"
        self.entity.status = Entity.STATUS_TOP_LEVEL
        self.entity.save()

        attr_count = self.entity.attrs.filter(is_active=True).count()
        webhook_count = self.entity.webhooks.count()

        params = {
            "name": "change-entity",
            "attr": [],
            "webhooks": [],
        }
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        self.entity.refresh_from_db()
        changed_attr_count = self.entity.attrs.filter(is_active=True).count()
        changed_webhook_count = self.entity.webhooks.count()
        self.assertEqual(self.entity.name, "change-entity")
        self.assertEqual(self.entity.note, "hoge")
        self.assertEqual(self.entity.status, Entity.STATUS_TOP_LEVEL)
        self.assertEqual(attr_count, changed_attr_count)
        self.assertEqual(webhook_count, changed_webhook_count)

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_without_permission(self):
        self.role.users.add(self.user)

        # permission nothing Entity
        self.entity.is_public = False
        self.entity.save()
        paramas = {}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(paramas), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "You do not have permission to perform this action.",
            },
        )

        # permission readble Entity
        self.entity.readable.roles.add(self.role)
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(paramas), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "You do not have permission to perform this action.",
            },
        )

        # permission writable Entity
        self.entity.writable.roles.add(self.role)
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(paramas), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # permission nothing EntityAttr update
        self.entity.is_public = True
        self.entity.save()
        entity_attr: EntityAttr = self.entity.attrs.first()
        entity_attr.is_public = False
        entity_attr.save()
        params = {"attrs": [{"id": entity_attr.id}]}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {"code": "AE-210000", "message": "Does not have permission to update"},
        )

        # permission readble EntityAttr update
        entity_attr.readable.roles.add(self.role)
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {"code": "AE-210000", "message": "Does not have permission to update"},
        )

        # permission writable EntityAttr update
        entity_attr.writable.roles.add(self.role)
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # permission writable EntityAttr delete
        params = {"attrs": [{"id": entity_attr.id, "is_deleted": True}]}
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {"code": "AE-210000", "message": "Does not have permission to delete"},
        )

        # permission full EntityAttr delete
        entity_attr.full.roles.add(self.role)
        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_with_other_created_user(self):
        self.admin_login()

        params = {
            "id": self.entity.id,
            "name": "change-entity",
            "note": "change-hoge",
        }

        resp = self.client.put(
            "/entity/api/v2/%d/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        self.entity.refresh_from_db()
        self.assertEqual(self.entity.name, "change-entity")
        self.assertEqual(self.entity.note, "change-hoge")

    def test_update_entity_with_webhook_is_disabled(self):
        entity: Entity = self.create_entity(
            **{
                "user": self.user,
                "name": "entity1",
                "attrs": [],
                "webhooks": [],
            }
        )
        params = {
            "name": "entity1",
            "note": "hoge",
            "is_toplevel": True,
            "attrs": [],
            "webhooks": [
                {
                    "url": "http://airone.com",
                    "label": "hoge",
                    "is_enabled": True,
                    "headers": [{"header_key": "Content-Type", "header_value": "application/json"}],
                }
            ],
        }
        try:
            settings.AIRONE_FLAGS = {"WEBHOOK": False}
            resp = self.client.put(
                "/entity/api/v2/%d/" % entity.id, json.dumps(params), "application/json"
            )
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(
                resp.json(), {"webhooks": [{"code": "AE-121000", "message": "webhook is disabled"}]}
            )
        finally:
            settings.AIRONE_FLAGS = {"WEBHOOK": True}

    @mock.patch(
        "entity.tasks.delete_entity_v2.delay", mock.Mock(side_effect=tasks.delete_entity_v2)
    )
    def test_delete_entity(self):
        resp = self.client.delete("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        self.entity.refresh_from_db()
        self.assertFalse(self.entity.is_active)
        self.assertFalse(self.entity.attrs.filter(is_active=True).exists())
        history: History = History.objects.get(target_obj=self.entity)
        self.assertEqual(history.user, self.user)
        self.assertEqual(history.operation, History.DEL_ENTITY)
        self.assertEqual(history.details.count(), self.entity.attrs.count())
        self.assertEqual(history.details.first().target_obj, self.entity.attrs.first().aclbase_ptr)

    @mock.patch(
        "entity.tasks.delete_entity_v2.delay", mock.Mock(side_effect=tasks.delete_entity_v2)
    )
    @mock.patch("airone.lib.custom_view.is_custom", mock.Mock(return_value=True))
    @mock.patch("airone.lib.custom_view.call_custom")
    def test_delete_entity_with_customview(self, mock_call_custom):
        def side_effect(handler_name, entity_name, user, entity):
            raise ValidationError("delete error")

        mock_call_custom.side_effect = side_effect
        resp = self.client.delete("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(mock_call_custom.called)

        def side_effect(handler_name, entity_name, user, entity):
            # Check specified parameters are expected
            self.assertTrue(handler_name in ["before_delete_entity_v2", "after_delete_entity_v2"])
            self.assertIsNone(entity_name)
            self.assertEqual(user, self.user)
            self.assertEqual(entity, self.entity)

        mock_call_custom.side_effect = side_effect
        resp = self.client.delete("/entity/api/v2/%d/" % self.entity.id)
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(mock_call_custom.called)

    def test_delete_entity_with_invalid_param(self):
        resp = self.client.delete("/entity/api/v2/%s/" % "hoge", None, "application/json")
        self.assertEqual(resp.status_code, 404)

        resp = self.client.delete("/entity/api/v2/%d/" % 9999, None, "application/json")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "No Entity matches the given query."}
        )

        self.entity.delete()
        resp = self.client.delete("/entity/api/v2/%d/" % self.entity.id, None, "application/json")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "No Entity matches the given query."}
        )

    def test_delete_entity_with_exist_entry(self):
        self.add_entry(self.user, "entry", self.entity)
        resp = self.client.delete("/entity/api/v2/%s/" % self.entity.id, None, "application/json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            [
                {
                    "code": "AE-240000",
                    "message": "cannot delete Entity because one or more Entries are not deleted",
                }
            ],
        )

    def test_list_entry(self):
        entries = []
        for index in range(2):
            entries.append(self.add_entry(self.user, "e-%d" % index, self.entity))

        resp = self.client.get("/entity/api/v2/%d/entries/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)

        resp_results = resp.json()["results"]
        self.assertEqual([x["name"] for x in resp_results], ["e-0", "e-1"])
        self.assertTrue(all([x["is_active"] for x in resp_results]))
        self.assertTrue(all([x["deleted_time"] is None for x in resp_results]))
        self.assertTrue(all([x["deleted_user"] is None for x in resp_results]))
        self.assertTrue(
            all(
                [
                    x["schema"]
                    == {
                        "id": self.entity.id,
                        "name": "test-entity",
                        "is_public": self.entity.is_public,
                        "permission": ACLType.Full.value,
                    }
                    for x in resp_results
                ]
            )
        )
        for info in resp_results:
            entry = [e for e in entries if e.id == info["id"]][0]
            self.assertEqual(
                info["updated_time"], entry.updated_time.astimezone(self.TZ_INFO).isoformat()
            )

        # check result with ordering parameter
        resp = self.client.get("/entity/api/v2/%d/entries/?ordering=-updated_time" % self.entity.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["name"] for x in resp.json()["results"]], ["e-1", "e-0"])

    def test_list_entry_with_param_is_active(self):
        entries = []
        for index in range(2):
            entries.append(self.add_entry(self.user, "e-%d" % index, self.entity))

        entries[0].delete()

        resp = self.client.get("/entity/api/v2/%d/entries/?is_active=true" % self.entity.id)
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["name"], "e-1")

        resp = self.client.get("/entity/api/v2/%d/entries/?is_active=false" % self.entity.id)
        self.assertEqual(resp.json()["count"], 1)
        self.assertRegex(resp.json()["results"][0]["name"], "e-0")

    def test_list_entry_with_param_serach(self):
        for index in range(2):
            self.add_entry(self.user, "e-%d" % index, self.entity)

        resp = self.client.get("/entity/api/v2/%d/entries/?search=-0" % self.entity.id)
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["name"], "e-0")

    def test_list_entry_with_param_search_case_insensitive(self):
        self.add_entry(self.user, "Foo-0", self.entity)

        for search in ["foo", "FOO", "Foo"]:
            resp = self.client.get(
                "/entity/api/v2/%d/entries/?search=%s" % (self.entity.id, search)
            )
            self.assertEqual(resp.json()["count"], 1)
            self.assertEqual(resp.json()["results"][0]["name"], "Foo-0")

    def test_list_entry_with_ordering(self):
        self.add_entry(self.user, "e-2", self.entity)
        self.add_entry(self.user, "e-3", self.entity)
        self.add_entry(self.user, "e-1", self.entity)

        resp = self.client.get("/entity/api/v2/%d/entries/?" % self.entity.id)
        self.assertEqual([x["name"] for x in resp.json()["results"]], ["e-2", "e-3", "e-1"])

        resp = self.client.get("/entity/api/v2/%d/entries/?ordering=name" % self.entity.id)
        self.assertEqual([x["name"] for x in resp.json()["results"]], ["e-1", "e-2", "e-3"])

        resp = self.client.get("/entity/api/v2/%d/entries/?ordering=-name" % self.entity.id)
        self.assertEqual([x["name"] for x in resp.json()["results"]], ["e-3", "e-2", "e-1"])

    def test_list_entry_without_permission(self):
        self.entity.is_public = False
        self.entity.save()

        resp = self.client.get("/entity/api/v2/%d/entries/" % self.entity.id)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "You do not have permission to perform this action.",
            },
        )

        self.entity.readable.roles.add(self.role)
        self.role.users.add(self.user)

        resp = self.client.get("/entity/api/v2/%d/entries/" % self.entity.id)
        self.assertEqual(resp.status_code, 200)

    def test_list_entry_with_invalid_param(self):
        resp = self.client.get("/entity/api/v2/%s/entries/" % "hoge")
        self.assertEqual(resp.status_code, 404)

        resp = self.client.get("/entity/api/v2/%s/entries/" % 9999)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"code": "AE-230000", "message": "Not found."})

    def test_list_entry_when_alias_is_related(self):
        # create items and set alias at one of them
        ALIAS_NAME = "test alias"
        items = [self.add_entry(self.user, "e-%i" % i, self.entity) for i in range(3)]
        items[0].add_alias(ALIAS_NAME)

        # search item by alias name
        resp = self.client.get(
            "/entity/api/v2/%d/entries/?search=%s&with_alias=1" % (self.entity.id, ALIAS_NAME)
        )
        self.assertEqual(resp.status_code, 200)

        # then only item that alias is set was returned
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["results"][0]["name"], "e-0")
        self.assertEqual(resp.json()["results"][0]["aliases"][0]["name"], ALIAS_NAME)

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=create_entry_v2))
    def test_create_entry(self):
        attr = {}
        for attr_name in [x["name"] for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY]:
            attr[attr_name] = self.entity.attrs.get(name=attr_name)

        params = {
            "name": "entry1",
            "attrs": [
                {"id": attr["val"].id, "value": "hoge"},
                {"id": attr["vals"].id, "value": ["hoge", "fuga"]},
                {"id": attr["ref"].id, "value": self.ref_entry.id},
                {"id": attr["refs"].id, "value": [self.ref_entry.id]},
                {"id": attr["name"].id, "value": {"name": "hoge", "id": self.ref_entry.id}},
                {"id": attr["names"].id, "value": [{"name": "hoge", "id": self.ref_entry.id}]},
                {"id": attr["group"].id, "value": self.group.id},
                {"id": attr["groups"].id, "value": [self.group.id]},
                {"id": attr["text"].id, "value": "hoge\nfuga"},
                {"id": attr["bool"].id, "value": True},
                {"id": attr["date"].id, "value": "2018-12-31"},
                {"id": attr["role"].id, "value": self.role.id},
                {"id": attr["roles"].id, "value": [self.role.id]},
                {"id": attr["num"].id, "value": 123.45},
                {"id": attr["nums"].id, "value": [123.45, 678.90]},
                {"id": attr["datetime"].id, "value": "2018-12-31T00:00Z"},
            ],
        }
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entry: Entry = Entry.objects.get(name=params["name"], is_active=True)
        self.assertEqual(entry.schema, self.entity)
        self.assertEqual(entry.created_user, self.user)
        self.assertEqual(entry.status, 0)
        self.assertEqual(
            {
                attrv.parent_attr.name: attrv.get_value()
                for attrv in [attr.get_latest_value() for attr in entry.attrs.all()]
            },
            {
                "bool": True,
                "date": datetime.date(2018, 12, 31),
                "group": "group0",
                "groups": ["group0"],
                "name": {"hoge": "r-0"},
                "names": [{"hoge": "r-0"}],
                "num": 123.45,
                "nums": [123.45, 678.90],
                "ref": "r-0",
                "refs": ["r-0"],
                "text": "hoge\nfuga",
                "val": "hoge",
                "vals": ["hoge", "fuga"],
                "role": "role0",
                "roles": ["role0"],
                "datetime": datetime.datetime(2018, 12, 31, 0, 0, tzinfo=datetime.UTC),
            },
        )
        search_result = self._es.search(body={"query": {"term": {"name": entry.name}}})
        self.assertEqual(search_result["hits"]["total"]["value"], 1)

    def test_create_entry_when_duplicated_alias_exists(self):
        # make an Item and Alias to prevent to creating another Item
        entry: Entry = self.add_entry(self.user, "Everest", self.entity)
        entry.add_alias("Chomolungma")

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({"name": "Chomolungma"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "non_field_errors": [
                    {
                        "message": "A duplicated named Alias exists in this model",
                        "code": "AE-220000",
                    }
                ]
            },
        )

    def test_create_entry_without_permission_entity(self):
        params = {
            "name": "entry1",
        }

        # permission nothing
        self.entity.is_public = False
        self.entity.save()
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "You do not have permission to perform this action.",
            },
        )

        # permission readable
        self.entity.readable.roles.add(self.role)
        self.role.users.add(self.user)
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "You do not have permission to perform this action.",
            },
        )

        # permission writable
        self.entity.writable.roles.add(self.role)
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=create_entry_v2))
    def test_create_entry_without_permission_entity_attr(self):
        attr = {}
        for attr_name in [x["name"] for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY]:
            attr[attr_name] = self.entity.attrs.get(name=attr_name)

        params = {
            "attrs": [
                {"id": attr["val"].id, "value": "hoge"},
                {"id": attr["vals"].id, "value": ["hoge"]},
            ]
        }

        attr["vals"].is_public = False
        attr["vals"].save()
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({**params, "name": "entry1"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entry: Entry = Entry.objects.get(name="entry1", is_active=True)
        self.assertEqual(entry.attrs.get(schema=attr["val"]).get_latest_value().get_value(), "hoge")
        self.assertEqual(entry.attrs.get(schema=attr["vals"]).get_latest_value().get_value(), [])

        attr["vals"].is_mandatory = True
        attr["vals"].save()
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({**params, "name": "entry2"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "mandatory attrs id(%s) is permission denied" % attr["vals"].id,
            },
        )

    def test_create_entry_with_invalid_param_entity_id(self):
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % "hoge",
            json.dumps({"name": "entry1"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 404)

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % 9999, json.dumps({"name": "entry1"}), "application/json"
        )
        self.assertEqual(
            resp.json(),
            {
                "schema": [
                    {
                        "code": "AE-230000",
                        "message": 'Invalid pk "9999" - object does not exist.',
                    }
                ]
            },
        )

    def test_create_entry_with_invalid_param_name(self):
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({"name": "a" * (Entry._meta.get_field("name").max_length + 1)}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "name": [
                    {
                        "code": "AE-122000",
                        "message": "Ensure this field has no more than 200 characters.",
                    }
                ]
            },
        )

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({"name": "a" * (Entry._meta.get_field("name").max_length)}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entry = self.add_entry(self.user, "hoge", self.entity)
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({"name": "hoge"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {"name": [{"code": "AE-220000", "message": "specified name(hoge) already exists"}]},
        )

        entry.delete()
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({"name": "hoge"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    def test_create_entry_with_invalid_param_attrs(self):
        attr = {}
        for attr_name in [x["name"] for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY]:
            attr[attr_name] = self.entity.attrs.get(name=attr_name)

        test_values = [
            {
                "input": "hoge",
                "error_msg": {
                    "attrs": [
                        {
                            "code": "AE-121000",
                            "message": 'Expected a list of items but got type "str".',
                        }
                    ]
                },
            },
            {
                "input": ["hoge"],
                "error_msg": {
                    "attrs": {
                        "0": {
                            "non_field_errors": [
                                {
                                    "code": "AE-121000",
                                    "message": "Invalid data. Expected a dictionary, but got str.",
                                }
                            ]
                        }
                    }
                },
            },
            {
                "input": [{"attr1": "hoge"}],
                "error_msg": {
                    "attrs": {
                        "0": {
                            "id": [{"code": "AE-113000", "message": "This field is required."}],
                            "value": [{"code": "AE-113000", "message": "This field is required."}],
                        }
                    }
                },
            },
            {
                "input": [
                    {
                        "id": "hoge",
                        "value": "hoge",
                    }
                ],
                "error_msg": {
                    "attrs": {
                        "0": {
                            "id": [{"code": "AE-121000", "message": "A valid integer is required."}]
                        }
                    }
                },
            },
            {
                "input": [
                    {
                        "id": 9999,
                        "value": "hoge",
                    }
                ],
                "error_msg": {
                    "non_field_errors": [
                        {"code": "AE-230000", "message": "attrs id(9999) does not exist"}
                    ]
                },
            },
            {
                "input": [
                    {
                        "id": attr["ref"].id,
                        "value": "hoge",
                    }
                ],
                "error_msg": {
                    "non_field_errors": [
                        {
                            "code": "AE-121000",
                            "message": "attrs id(%s) - value(hoge) is not int" % attr["ref"].id,
                        }
                    ]
                },
            },
        ]

        for test_value in test_values:
            params = {"name": "entry1", "attrs": test_value["input"]}
            resp = self.client.post(
                "/entity/api/v2/%s/entries/" % self.entity.id,
                json.dumps(params),
                "application/json",
            )
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json(), test_value["error_msg"])

        params = {"name": "entry1", "attrs": []}

        attr["val"].is_mandatory = True
        attr["val"].save()

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "non_field_errors": [
                    {
                        "code": "AE-113000",
                        "message": "mandatory attrs id(%s) is not specified" % attr["val"].id,
                    }
                ]
            },
        )

        attr["val"].is_public = False
        attr["val"].save()

        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            resp.json(),
            {
                "code": "AE-210000",
                "message": "mandatory attrs id(%s) is permission denied" % attr["val"].id,
            },
        )

        attr["val"].delete()
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=create_entry_v2))
    @mock.patch("entry.tasks.notify_create_entry.delay")
    def test_create_entry_notify(self, mock_task):
        self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id,
            json.dumps({"name": "hoge"}),
            "application/json",
        )

        self.assertTrue(mock_task.called)

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=create_entry_v2))
    @mock.patch("airone.lib.custom_view.is_custom", mock.Mock(return_value=True))
    @mock.patch("airone.lib.custom_view.call_custom")
    def test_create_entry_with_customview(self, mock_call_custom):
        attr = {}
        for attr_name in [x["name"] for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY]:
            attr[attr_name] = self.entity.attrs.get(name=attr_name)
        params = {
            "name": "hoge",
            "attrs": [
                {"id": attr["val"].id, "value": "fuga"},
            ],
        }

        def side_effect(handler_name, entity_name, user, *args):
            raise ValidationError("create error")

        mock_call_custom.side_effect = side_effect
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(mock_call_custom.called)

        def side_effect(handler_name, entity_name, user, *args):
            # Check specified parameters are expected
            self.assertEqual(entity_name, self.entity.name)
            self.assertEqual(user, self.user)

            if handler_name == "validate_entry":
                self.assertEqual(args[0], self.entity.name)
                self.assertEqual(args[1], params["name"])
                self.assertEqual(args[2], params["attrs"])
                self.assertIsNone(args[3])

            if handler_name == "before_create_entry_v2":
                self.assertEqual(
                    args[0], {**params, "schema": self.entity, "created_user": self.user}
                )
                return args[0]

            if handler_name == "after_create_entry":
                entry = Entry.objects.get(name="hoge", is_active=True)
                self.assertEqual(args[0], entry)

        mock_call_custom.side_effect = side_effect
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(mock_call_custom.called)

    @mock.patch("entity.tasks.create_entity.delay", mock.Mock(side_effect=tasks.create_entity))
    def test_history(self):
        params = {
            "name": "hoge",
            "note": "fuga",
            "is_toplevel": True,
            "attrs": [
                {
                    "name": "foo",
                    "type": str(AttrType.STRING),
                    "is_delete_in_chain": False,
                    "is_mandatory": True,
                    "row_index": "1",
                },
                {
                    "name": "bar",
                    "type": str(AttrType.TEXT),
                    "is_delete_in_chain": False,
                    "is_mandatory": True,
                    "row_index": "2",
                },
                {
                    "name": "baz",
                    "type": str(AttrType.ARRAY_STRING),
                    "is_delete_in_chain": False,
                    "is_mandatory": False,
                    "row_index": "3",
                },
                {
                    "name": "attr_bool",
                    "type": str(AttrType.BOOLEAN),
                    "is_delete_in_chain": False,
                    "is_mandatory": False,
                    "row_index": "4",
                },
                {
                    "name": "attr_group",
                    "type": str(AttrType.GROUP),
                    "is_delete_in_chain": False,
                    "is_mandatory": False,
                    "row_index": "5",
                },
                {
                    "name": "attr_date",
                    "type": str(AttrType.DATE),
                    "is_delete_in_chain": False,
                    "is_mandatory": False,
                    "row_index": "6",
                },
                {
                    "name": "attr_datetime",
                    "type": str(AttrType.DATETIME),
                    "is_delete_in_chain": False,
                    "is_mandatory": False,
                    "row_index": "7",
                },
            ],
        }
        resp = self.client.post(reverse("entity:do_create"), json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, 200)
        entity = Entity.objects.filter(name="hoge", is_active=True).first()

        resp = self.client.get("/entity/api/v2/history/%s" % entity.id)
        self.assertEqual(resp.status_code, 200)

        histories = resp.json()
        self.assertEqual(len(histories), 1)
        self.assertEqual(len(histories[0]["details"]), 7)

    def test_history_without_permission(self):
        # make the entity invisible for everybody except users who have explicit ACLs
        self.entity.is_public = False
        self.entity.save()

        resp = self.client.get("/entity/api/v2/history/%s" % self.entity.id)
        self.assertEqual(resp.status_code, 403)

        # a superuser can still read the history of any entity
        self.admin_login()
        resp = self.client.get("/entity/api/v2/history/%s" % self.entity.id)
        self.assertEqual(resp.status_code, 200)

    def test_import(self):
        self.admin_login()

        self.ref_entity.delete()
        self.entity.attrs.all().delete()
        self.entity.delete()

        user = User.objects.get(username="admin")
        ACLBase.objects.create(id=1000, name="entity1", created_user=user)

        fp = self.open_fixture_file("entity.yaml")
        resp = post_import(
            self, "/entity/api/v2/import", fp.read(), content_type="application/yaml"
        )
        self.assertEqual(resp.status_code, 200)
        fp.close()

        # checks each objects are created safety
        self.assertEqual(Entity.objects.filter(is_active=True).count(), 3)
        self.assertEqual(EntityAttr.objects.filter(is_active=True).count(), 4)

        # checks keeping the correspondence relationship with id and name
        self.assertEqual(Entity.objects.get(id="1001").name, "entity1")
        self.assertEqual(EntityAttr.objects.get(id="1005").name, "attr-obj")

        # checks contains required attributes (for Entity)
        entity = Entity.objects.get(name="entity")
        self.assertEqual(entity.note, "note1")
        self.assertTrue(entity.status & Entity.STATUS_TOP_LEVEL)

        entity1 = Entity.objects.get(name="entity1")
        self.assertEqual(entity1.note, "")
        self.assertFalse(entity1.status & Entity.STATUS_TOP_LEVEL)

        # checks contains required attributes (for EntityAttr)
        self.assertEqual(entity.attrs.count(), 4)
        self.assertEqual(entity.attrs.get(name="attr-str").type, AttrType.STRING)
        self.assertEqual(entity.attrs.get(name="attr-obj").type, AttrType.OBJECT)
        self.assertEqual(entity.attrs.get(name="attr-arr-str").type, AttrType.ARRAY_STRING)
        self.assertEqual(entity.attrs.get(name="attr-arr-obj").type, AttrType.ARRAY_OBJECT)
        self.assertFalse(entity.attrs.get(name="attr-str").is_mandatory)
        self.assertTrue(entity.attrs.get(name="attr-obj").is_mandatory)
        self.assertEqual(entity.attrs.get(name="attr-obj").referral.count(), 1)
        self.assertEqual(entity.attrs.get(name="attr-arr-obj").referral.count(), 2)

    def _clear_entities(self):
        self.ref_entity.delete()
        self.entity.attrs.all().delete()
        self.entity.delete()

    def _preview_import(self, payload, **params):
        """Start a preview job, run it inline, and read the result back."""
        with mock.patch(
            "entity.tasks.import_entities_preview_v2.delay",
            mock.Mock(side_effect=tasks.import_entities_preview_v2),
        ):
            resp = self.client.post(
                "/entity/api/v2/import/preview", payload, content_type="application/yaml"
            )
        self.assertEqual(resp.status_code, 202)

        job_id = resp.json()["job_id"]
        query = "?" + urlencode(params) if params else ""
        preview = self.client.get("/job/api/v2/%d/preview%s" % (job_id, query))
        self.assertEqual(preview.status_code, 200)
        return preview.json()

    def test_import_preview_reports_creations_without_writing(self):
        self.admin_login()
        self._clear_entities()

        entity_count = Entity.objects.filter(is_active=True).count()
        attr_count = EntityAttr.objects.filter(is_active=True).count()

        fp = self.open_fixture_file("entity.yaml")
        body = self._preview_import(fp.read())
        fp.close()

        # 3 Entities and 4 EntityAttrs would be created
        self.assertEqual(body["summary"]["created"], 7)
        self.assertEqual(body["summary"]["total"], 7)
        self.assertEqual(body["summary"]["updated"], 0)
        self.assertEqual(body["summary"]["errored"], 0)

        # An EntityAttr referring to an Entity created by the very same file must be
        # previewed as a creation, not as an error
        attr_obj = next(x for x in body["rows"] if x["name"] == "attr-obj")
        self.assertEqual(attr_obj["kind"], "EntityAttr")
        self.assertEqual(attr_obj["action"], "create")
        self.assertIn(
            "entity1", [x["after"] for x in attr_obj["changes"] if x["field"] == "referral"]
        )

        # nothing was actually persisted
        self.assertEqual(Entity.objects.filter(is_active=True).count(), entity_count)
        self.assertEqual(EntityAttr.objects.filter(is_active=True).count(), attr_count)

    def test_import_preview_reports_updates_and_unchanged_rows(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity.yaml")
        payload = fp.read()
        fp.close()
        self.assertEqual(
            post_import(
                self, "/entity/api/v2/import", payload, content_type="application/yaml"
            ).status_code,
            200,
        )

        # Previewing the very same file again reports no change, except for the one
        # EntityAttr row that carries no id: the importer cannot match it against the
        # existing attribute and creates a duplicate. That is existing import behavior,
        # and being able to see it beforehand is exactly the point of the preview.
        body = self._preview_import(payload)
        self.assertEqual(body["summary"]["unchanged"], 6)
        self.assertEqual(body["summary"]["updated"], 0)
        self.assertEqual([x["name"] for x in body["rows"] if x["action"] == "create"], ["attr-str"])

        # changing a single value is reported as that single field's difference
        changed = yaml.safe_load(payload)
        changed["Entity"][2]["note"] = "note1-updated"
        body = self._preview_import(yaml.dump(changed))
        self.assertEqual(body["summary"]["updated"], 1)
        self.assertEqual(body["summary"]["unchanged"], 5)

        updated = next(x for x in body["rows"] if x["action"] == "update")
        self.assertEqual(updated["name"], "entity")
        self.assertEqual(
            updated["changes"], [{"field": "note", "before": "note1", "after": "note1-updated"}]
        )

        # the preview did not apply the change
        self.assertEqual(Entity.objects.get(name="entity").note, "note1")

    def test_exported_entity_round_trip_preserves_item_name_pattern(self):
        entity = Entity.objects.create(
            name="round-trip", created_user=self.user, item_name_pattern="^original$"
        )
        exported = yaml.safe_load(
            YAMLRenderer().render(
                EntityImportExportRootSerializer({"Entity": [entity], "EntityAttr": []}).data
            )
        )

        self.assertEqual(exported["Entity"][0]["item_name_pattern"], "^original$")
        preview = self._preview_import(yaml.safe_dump(exported))
        self.assertEqual(preview["summary"]["errored"], 0)
        self.assertEqual(preview["rows"][0]["action"], "unchanged")

        exported["Entity"][0]["item_name_pattern"] = "^changed$"
        changed = yaml.safe_dump(exported)
        preview = self._preview_import(changed)
        self.assertEqual(
            preview["rows"][0]["changes"],
            [{"field": "item_name_pattern", "before": "^original$", "after": "^changed$"}],
        )
        import_url = "/entity/api/v2/import"
        response = self.client.post(import_url, changed, content_type="application/yaml")
        self.assertEqual(response.status_code, 200)
        entity.refresh_from_db()
        self.assertEqual(entity.item_name_pattern, "^changed$")

        del exported["Entity"][0]["item_name_pattern"]
        legacy = yaml.safe_dump(exported)
        self.assertEqual(self._preview_import(legacy)["rows"][0]["action"], "unchanged")
        response = self.client.post(import_url, legacy, content_type="application/yaml")
        self.assertEqual(response.status_code, 200)
        entity.refresh_from_db()
        self.assertEqual(entity.item_name_pattern, "^changed$")

        exported["Entity"][0]["item_name_pattern"] = ""
        cleared = yaml.safe_dump(exported)
        self.assertEqual(self._preview_import(cleared)["rows"][0]["action"], "update")
        response = self.client.post(import_url, cleared, content_type="application/yaml")
        self.assertEqual(response.status_code, 200)
        entity.refresh_from_db()
        self.assertEqual(entity.item_name_pattern, "")

    def test_import_without_created_user_uses_importer_for_new_rows_only(self):
        original_owner = User.objects.create(username="original-owner")
        source = self.create_entity(
            original_owner, "portable", attrs=[{"name": "value", "type": AttrType.STRING}]
        )
        exported = yaml.safe_load(
            YAMLRenderer().render(
                EntityImportExportRootSerializer(
                    {"Entity": [source], "EntityAttr": list(source.attrs.all())}
                ).data
            )
        )
        source.attrs.all().delete()
        Entity.objects.filter(pk=source.pk).delete()
        model = exported["Entity"][0]
        attr = exported["EntityAttr"][0]
        for row in (model, attr):
            self.assertNotIn("created_user", row)

        payload = yaml.safe_dump(exported)
        preview = self._preview_import(payload)
        self.assertEqual(preview["summary"]["created"], 2, preview["rows"])
        import_url = "/entity/api/v2/import"
        response = self.client.post(import_url, payload, content_type="application/yaml")
        self.assertEqual(response.status_code, 200)
        imported_model = Entity.objects.get(pk=model["id"])
        imported_attr = imported_model.attrs.get(pk=attr["id"])
        self.assertEqual(imported_model.created_user, self.user)
        self.assertEqual(imported_attr.created_user, self.user)

        self.admin_login()
        model["note"] = "updated note"
        attr["is_mandatory"] = True
        payload = yaml.safe_dump(exported)
        preview = self._preview_import(payload)
        self.assertEqual(preview["summary"]["updated"], 2, preview["rows"])
        response = self.client.post(import_url, payload, content_type="application/yaml")
        self.assertEqual(response.status_code, 200)
        imported_model.refresh_from_db()
        imported_attr.refresh_from_db()
        self.assertEqual(imported_model.note, "updated note")
        self.assertTrue(imported_attr.is_mandatory)
        self.assertEqual(imported_model.created_user, self.user)
        self.assertEqual(imported_attr.created_user, self.user)

    def test_import_preview_surfaces_rows_the_import_would_drop(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity_without_mandatory_param.yaml")
        body = self._preview_import(fp.read())
        fp.close()

        # These rows are only logged as warnings by the real import, so the preview is
        # the sole way for a user to notice them beforehand.
        self.assertEqual(body["summary"]["errored"], 3)
        reasons = sorted(x["reason"] for x in body["rows"] if x["action"] == "error")
        self.assertEqual(
            reasons,
            [
                "Mandatory key doesn't exist",
                "The parameter 'type' is mandatory when a new EntityAtter create",
                "refer to invalid entity object",
            ],
        )

    def test_import_new_attr_into_unwritable_entity_is_skipped(self):
        owner = User.objects.create(username="owner")
        self.create_entity(owner, "private-entity", is_public=False)

        payload = yaml.dump(
            {
                "Entity": [],
                "EntityAttr": [
                    {
                        "name": "injected",
                        "entity": "private-entity",
                        "type": int(AttrType.STRING),
                        "refer": "",
                        "created_user": self.user.username,
                        "is_mandatory": False,
                    }
                ],
            }
        )

        # the preview reports the row the way the import treats it
        body = self._preview_import(payload)
        row = next(x for x in body["rows"] if x["name"] == "injected")
        self.assertEqual(row["action"], "skip")
        self.assertEqual(row["reason"], "permission_denied")

        resp = post_import(self, "/entity/api/v2/import", payload, content_type="application/yaml")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(EntityAttr.objects.filter(name="injected").exists())

    def test_import_preview_pages_its_rows(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity.yaml")
        payload = fp.read()
        fp.close()

        body = self._preview_import(payload, offset=2, limit=3)
        # The summary always covers the whole file, however few rows are listed
        self.assertEqual(body["summary"]["total"], 7)
        self.assertEqual(body["count"], 7)
        self.assertFalse(body["truncated"])
        self.assertEqual(len(body["rows"]), 3)
        self.assertEqual([x["index"] for x in body["rows"]], [2, 3, 4])

    def test_import_preview_never_writes(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity.yaml")
        payload = fp.read()
        fp.close()

        # A preview must be a read. Nothing it does may reach the database --
        # not even inside a transaction it means to roll back, which would still
        # take write locks and would leave the rows behind if it never ran.
        with mock.patch.object(Entity, "save", side_effect=AssertionError("wrote Entity")):
            with mock.patch.object(
                EntityAttr, "save", side_effect=AssertionError("wrote EntityAttr")
            ):
                body = self._preview_import(payload)

        self.assertEqual(body["summary"]["created"], 7)

    def test_import_preview_filters_rows_by_action(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity_without_mandatory_param.yaml")
        payload = fp.read()
        fp.close()

        body = self._preview_import(payload, action="error")

        # Filtering narrows the list, never the summary: a user who asks to see
        # only the errors still has to be told how much else the file does.
        self.assertEqual(body["count"], 3)
        self.assertEqual({x["action"] for x in body["rows"]}, {"error"})
        self.assertEqual(body["summary"]["total"], 7)

    def test_import_preview_rejects_an_unknown_action(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity.yaml")
        payload = fp.read()
        fp.close()

        with mock.patch(
            "entity.tasks.import_entities_preview_v2.delay",
            mock.Mock(side_effect=tasks.import_entities_preview_v2),
        ):
            resp = self.client.post(
                "/entity/api/v2/import/preview", payload, content_type="application/yaml"
            )
        job_id = resp.json()["job_id"]

        resp = self.client.get("/job/api/v2/%d/preview?action=nonsense" % job_id)
        self.assertEqual(resp.status_code, 400)

    def test_import_preview_keeps_the_summary_exact_when_rows_are_capped(self):
        self.admin_login()
        self._clear_entities()

        fp = self.open_fixture_file("entity.yaml")
        payload = fp.read()
        fp.close()

        with mock.patch("airone.lib.import_preview.PREVIEW_MAX_DETAIL_ROWS", 2):
            body = self._preview_import(payload)

        self.assertEqual(body["summary"]["total"], 7)
        self.assertEqual(body["summary"]["created"], 7)
        self.assertEqual(body["count"], 2)
        self.assertTrue(body["truncated"])

    def test_import_with_unnecessary_param(self):
        self.admin_login()

        self.ref_entity.delete()
        self.entity.attrs.all().delete()
        self.entity.delete()

        fp = self.open_fixture_file("entity_with_unnecessary_param.yaml")
        resp = post_import(
            self, "/entity/api/v2/import", fp.read(), content_type="application/yaml"
        )
        self.assertEqual(resp.status_code, 200)
        fp.close()

        # unnecessary params are simply ignored
        self.assertEqual(Entity.objects.filter(is_active=True).count(), 3)
        self.assertEqual(EntityAttr.objects.filter(is_active=True).count(), 4)

    def test_import_without_mandatory_param(self):
        self.admin_login()

        self.ref_entity.delete()
        self.entity.attrs.all().delete()
        self.entity.delete()

        fp = self.open_fixture_file("entity_without_mandatory_param.yaml")
        with self.assertLogs(logger=Logger, level=logging.WARNING) as warning_log:
            resp = post_import(
                self, "/entity/api/v2/import", fp.read(), content_type="application/yaml"
            )
            self.assertEqual(resp.status_code, 200)

            # checks that warning messagees were outputted
            self.assertEqual(len(warning_log.output), 3)
            self.assertRegex(warning_log.output[0], "Entity.*Mandatory key doesn't exist$")
            self.assertRegex(
                warning_log.output[1],
                "The parameter 'type' is mandatory when a new EntityAtter create$",
            )
            self.assertRegex(warning_log.output[2], "refer to invalid entity object$")
        fp.close()

        # checks not to create EntityAttr that refers invalid object
        self.assertEqual(Entity.objects.filter(is_active=True).count(), 2)
        self.assertEqual(EntityAttr.objects.filter(is_active=True).count(), 2)
        self.assertEqual(EntityAttr.objects.filter(name="attr-arr-obj").count(), 0)

    def test_import_with_spoofing_user(self):
        self.admin_login()

        self.ref_entity.delete()
        self.entity.attrs.all().delete()
        self.entity.delete()

        # A user who creates original mock object
        user = User.objects.create(username="test-user")
        Entity.objects.create(id=1003, name="baz-original", created_user=user)

        fp = self.open_fixture_file("entity.yaml")
        with self.assertLogs(logger=Logger, level=logging.WARNING) as warning_log:
            resp = post_import(
                self, "/entity/api/v2/import", fp.read(), content_type="application/yaml"
            )
            self.assertEqual(resp.status_code, 200)

            # checks to show warning messages
            self.assertEqual(len(warning_log.output), 4)
            for warn_msg in warning_log.output:
                self.assertRegex(warn_msg, "failed to identify entity object$")
        fp.close()

        # checks that import data doens't appied
        entity = Entity.objects.get(id=1003)
        self.assertEqual(entity.name, "baz-original")

        # checks that the EntityAttr objects which refers invalid Entity won't create
        self.assertEqual(entity.attrs.count(), 0)
        self.assertEqual(EntityAttr.objects.filter(name="attr-str").count(), 0)

    def test_export(self):
        self.admin_login()

        with patch.object(Job, "run") as enqueue:
            resp = self.client.post("/entity/api/v2/export")
        enqueue.assert_called_once_with()
        self.assertEqual(resp.status_code, 202)
        self.assertNotIn("Content-Disposition", resp)
        job = Job.objects.get(id=resp.json()["id"])
        job.run(will_delay=False)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.DONE)
        resp = self.client.get(f"/job/api/v2/{job.id}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertRegex(
            resp["Content-Disposition"],
            r'^attachment; filename="entity_\d{4}_\d{2}_\d{2}_\d{2}_\d{2}\.yaml"$',
        )

        obj = load_export_payload(resp.content, ImportType.ENTITY)
        self.assertTrue(isinstance(obj, dict))
        self.assertEqual(sorted(obj.keys()), ["Entity", "EntityAttr"])
        self.assertEqual(len(obj["EntityAttr"]), self.entity.attrs.count())
        self.assertEqual(len(obj["Entity"]), 2)

    def test_get_entity_attr_names(self):
        user = self.admin_login()

        self.ref_entity.delete()
        self.entity.attrs.all().delete()
        self.entity.delete()

        entity_info = {
            "test_entity1": ["foo", "bar", "fuga"],
            "test_entity2": ["bar", "hoge", "fuga"],
        }
        for i, (entity_name, attrnames) in enumerate(entity_info.items()):
            entity = Entity.objects.create(name=entity_name, created_user=user)

            for j, attrname in enumerate(attrnames):
                is_object = attrname == "bar"
                attrtype = AttrType.OBJECT if is_object else AttrType.STRING

                attr = EntityAttr.objects.create(
                    name=attrname,
                    type=attrtype.value,
                    created_user=user,
                    parent_entity=entity,
                )
                if is_object:
                    attr.referral.add(entity)

        entities = Entity.objects.filter(name__contains="test_entity")

        entity3 = self.create_entity(
            user,
            "test_entity3",
            [
                {
                    "name": "puyo",
                    "type": AttrType.OBJECT,
                    "ref": entities.first(),
                }
            ],
        )

        # get partially
        def order_by_id(x):
            return x["id"]

        resp = self.client.get(
            "/entity/api/v2/attrs?entity_ids=%s" % ",".join([str(x.id) for x in entities[:2]])
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted(resp.json(), key=order_by_id),
            sorted(
                sum(
                    [
                        [{"id": a.id, "name": a.name, "type": a.type} for a in m.attrs.all()]
                        for m in entities[:2]
                    ],
                    [],
                ),
                key=order_by_id,
            ),
        )

        resp = self.client.get(
            "/entity/api/v2/attrs?entity_ids=%s&referral_attr=%s" % (entity3.id, "puyo")
        )
        self.assertEqual(resp.status_code, 200)
        # order in the list is non-deterministic and it's not necessary
        self.assertEqual(
            sorted(resp.json(), key=order_by_id),
            sorted(
                [{"id": a.id, "name": a.name, "type": a.type} for a in entities[0].attrs.all()],
                key=order_by_id,
            ),
        )

        # get all attribute infomations are returned collectly
        resp = self.client.get("/entity/api/v2/attrs")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted(resp.json(), key=order_by_id),
            sorted(
                sum(
                    [
                        [{"id": a.id, "name": a.name, "type": a.type} for a in m.attrs.all()]
                        for m in entities
                    ],
                    [],
                ),
                key=order_by_id,
            ),
        )

        # invalid entity_id(s)
        resp = self.client.get("/entity/api/v2/attrs?entity_ids=9999")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            resp.json(), {"code": "AE-230000", "message": "Target Entity doesn't exist"}
        )

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=create_entry_v2))
    @mock.patch(
        "trigger.tasks.may_invoke_trigger.delay",
        mock.Mock(side_effect=trigger_tasks.may_invoke_trigger),
    )
    def test_create_entry_when_trigger_is_set(self):
        attr = {}
        for attr_name in [x["name"] for x in self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY]:
            attr[attr_name] = self.entity.attrs.get(name=attr_name)

        # register Trigger and Action that specify "fuga" at text attribute
        # when value "hoge" is set to the Attribute "val".
        TriggerCondition.register(
            self.entity,
            [{"attr_id": attr["val"].id, "cond": "hoge"}],
            [{"attr_id": attr["vals"].id, "values": ["fuga", "piyo"]}],
        )
        TriggerCondition.register(
            self.entity,
            [{"attr_id": attr["vals"].id, "cond": "fuga"}],
            [{"attr_id": attr["text"].id, "value": "hogefuga"}],
        )

        # send request to create an Entry that have "hoge" at the Attribute "val".
        params = {
            "name": "entry1",
            "attrs": [{"id": attr["val"].id, "value": "hoge"}],
        }
        resp = self.client.post(
            "/entity/api/v2/%s/entries/" % self.entity.id, json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # check Attribute "vals", which is specified by TriggerCondition, was changed as expected
        entry: Entry = Entry.objects.get(name=params["name"], is_active=True)
        self.assertEqual(entry.get_attrv("text").value, "hogefuga")
        self.assertEqual(
            [x.value for x in entry.get_attrv("vals").data_array.all()], ["fuga", "piyo"]
        )

    @mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=create_entry_v2))
    def test_create_entry_when_pattern_is_set(self):
        # helper method to create item
        def _send_request(item_name, expected_status):
            return self._send_request_item_creation(
                model, {"name": item_name, "attrs": []}, expected_status
            )

        model: Entity = self.create_entity(
            **{
                "user": self.user,
                "name": "VM",
                "attrs": self.ALL_TYPED_ATTR_PARAMS_FOR_CREATING_ENTITY,
                "item_name_pattern": "^vm[0-9]+$|^template-.*",
            }
        )

        # send request to create an Entry that complies with item_name_pattern
        for item_name in ["vm1234", "template-vm-hoge"]:
            _send_request(item_name, status.HTTP_202_ACCEPTED)

        # send request to create an Entry that doesn't comply with item_name_pattern
        for item_name in ["Incompatible Item", "vm1234-hoge"]:
            resp = _send_request(item_name, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                resp.json()["name"][0]["message"],
                'Specified name doesn\'t match configured pattern "%s"' % model.item_name_pattern,
            )

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_create_entity_with_attr_default_values(self):
        """Test creating an entity with attributes that have default values"""
        params = {
            "name": "entity_with_defaults",
            "note": "test entity with default values",
            "attrs": [
                {
                    "name": "string_attr",
                    "type": AttrType.STRING,
                    "default_value": "default string value",
                    "index": 1,
                },
                {
                    "name": "text_attr",
                    "type": AttrType.TEXT,
                    "default_value": "default\nmultiline\ntext",
                    "index": 2,
                },
                {
                    "name": "bool_attr",
                    "type": AttrType.BOOLEAN,
                    "default_value": True,
                    "index": 3,
                },
                {
                    "name": "bool_false_attr",
                    "type": AttrType.BOOLEAN,
                    "default_value": False,
                    "index": 4,
                },
            ],
        }

        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Verify entity was created
        try:
            entity = Entity.objects.get(name="entity_with_defaults")
            self.assertEqual(entity.note, "test entity with default values")
        except Entity.DoesNotExist:
            # Check what entities exist
            entities = Entity.objects.filter(name__contains="entity_with_defaults")
            entity_names = list(entities.values_list("name", flat=True))
            self.fail(
                f"Entity 'entity_with_defaults' was not created. Existing entities: {entity_names}"
            )

        # Verify attributes have correct default values
        string_attr = entity.attrs.get(name="string_attr")
        self.assertEqual(string_attr.default_value, "default string value")

        text_attr = entity.attrs.get(name="text_attr")
        self.assertEqual(text_attr.default_value, "default\nmultiline\ntext")

        bool_attr = entity.attrs.get(name="bool_attr")
        self.assertEqual(bool_attr.default_value, True)

        bool_false_attr = entity.attrs.get(name="bool_false_attr")
        self.assertEqual(bool_false_attr.default_value, False)

    def test_create_entity_with_invalid_default_values(self):
        """Test creating entity with invalid default values should fail"""
        params = {
            "name": "entity_with_invalid_defaults",
            "attrs": [
                {
                    "name": "string_attr",
                    "type": AttrType.STRING,
                    "default_value": 123,  # Invalid: number for string type
                    "index": 1,
                }
            ],
        }

        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Default value must be a string", str(resp.json()))

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_create_entity_with_object_default_values(self):
        """Object defaults round-trip as Entry IDs through create and retrieve."""
        first_ref = self.add_entry(self.user, "first-ref", self.ref_entity)
        second_ref = self.add_entry(self.user, "second-ref", self.ref_entity)
        params = {
            "name": "entity_with_object_defaults",
            "attrs": [
                {
                    "name": "object_attr",
                    "type": AttrType.OBJECT,
                    "default_value": first_ref.id,
                    "referral": [self.ref_entity.id],
                    "index": 1,
                },
                {
                    "name": "array_object_attr",
                    "type": AttrType.ARRAY_OBJECT,
                    "default_value": [second_ref.id, first_ref.id],
                    "referral": [self.ref_entity.id],
                    "index": 2,
                },
            ],
        }

        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity = Entity.objects.get(name="entity_with_object_defaults")
        object_attr = entity.attrs.get(name="object_attr")
        array_object_attr = entity.attrs.get(name="array_object_attr")
        self.assertEqual(object_attr.default_value, first_ref.id)
        self.assertEqual(array_object_attr.default_value, [second_ref.id, first_ref.id])

        detail = self.client.get(f"/entity/api/v2/{entity.id}/")
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        defaults = {attr["name"]: attr["default_value"] for attr in detail.json()["attrs"]}
        self.assertEqual(defaults["object_attr"], first_ref.id)
        self.assertEqual(defaults["array_object_attr"], [second_ref.id, first_ref.id])

    def test_create_entity_rejects_object_default_from_unreferred_entity(self):
        other_entity = self.create_entity(self.user, "other-default-entity")
        outside = self.add_entry(self.user, "outside", other_entity)
        params = {
            "name": "entity_with_invalid_object_default",
            "attrs": [
                {
                    "name": "object_attr",
                    "type": AttrType.OBJECT,
                    "default_value": outside.id,
                    "referral": [self.ref_entity.id],
                    "index": 1,
                }
            ],
        }

        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must be active and belong", str(resp.json()))

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_attr_default_values(self):
        """Test updating entity attributes with default values"""
        # First create an entity with some attributes
        entity = Entity.objects.create(name="update_test_entity", created_user=self.user)
        string_attr = EntityAttr.objects.create(
            name="string_attr",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=entity,
            default_value="original value",
        )
        bool_attr = EntityAttr.objects.create(
            name="bool_attr",
            type=AttrType.BOOLEAN,
            created_user=self.user,
            parent_entity=entity,
            default_value=False,
        )

        # Update the entity with new default values
        params = {
            "id": entity.id,
            "name": "update_test_entity",
            "attrs": [
                {
                    "id": string_attr.id,
                    "name": "string_attr",
                    "type": AttrType.STRING,
                    "default_value": "updated string value",
                    "index": 1,
                },
                {
                    "id": bool_attr.id,
                    "name": "bool_attr",
                    "type": AttrType.BOOLEAN,
                    "default_value": True,  # Use boolean value
                    "index": 2,
                },
            ],
        }

        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Verify default values were updated
        string_attr.refresh_from_db()
        bool_attr.refresh_from_db()

        self.assertEqual(string_attr.default_value, "updated string value")
        self.assertEqual(bool_attr.default_value, True)

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_attr_clear_default_value(self):
        """Explicitly null default_value must clear an existing default value"""
        entity = Entity.objects.create(name="clear_default_entity", created_user=self.user)
        string_attr = EntityAttr.objects.create(
            name="string_attr",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=entity,
            default_value="old default",
        )
        number_attr = EntityAttr.objects.create(
            name="number_attr",
            type=AttrType.NUMBER,
            created_user=self.user,
            parent_entity=entity,
            default_value=42,
        )

        params = {
            "id": entity.id,
            "name": "clear_default_entity",
            "attrs": [
                {
                    "id": string_attr.id,
                    "name": "string_attr",
                    "type": AttrType.STRING,
                    "default_value": None,
                    "index": 1,
                },
                {
                    "id": number_attr.id,
                    "name": "number_attr",
                    "type": AttrType.NUMBER,
                    "default_value": None,
                    "index": 2,
                },
            ],
        }

        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Verify default values were cleared
        string_attr.refresh_from_db()
        number_attr.refresh_from_db()

        self.assertIsNone(string_attr.default_value)
        self.assertIsNone(number_attr.default_value)

    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_update_entity_attr_default_value_kept_when_omitted(self):
        """Omitting default_value in an update must keep the existing value"""
        entity = Entity.objects.create(name="keep_default_entity", created_user=self.user)
        string_attr = EntityAttr.objects.create(
            name="string_attr",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=entity,
            default_value="existing default",
        )

        # Update another field of the attribute without specifying default_value
        params = {
            "id": entity.id,
            "name": "keep_default_entity",
            "attrs": [
                {
                    "id": string_attr.id,
                    "name": "string_attr",
                    "type": AttrType.STRING,
                    "note": "updated note",
                    "index": 1,
                },
            ],
        }

        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        string_attr.refresh_from_db()
        self.assertEqual(string_attr.default_value, "existing default")
        self.assertEqual(string_attr.note, "updated note")

    def test_retrieve_entity_includes_default_values(self):
        """Test that entity retrieval includes default_value in response"""
        # Create entity with attributes that have default values
        entity = Entity.objects.create(name="retrieve_test_entity", created_user=self.user)
        EntityAttr.objects.create(
            name="string_attr",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=entity,
            default_value="test default",
        )
        EntityAttr.objects.create(
            name="bool_attr",
            type=AttrType.BOOLEAN,
            created_user=self.user,
            parent_entity=entity,
            default_value=True,
        )
        EntityAttr.objects.create(
            name="no_default_attr", type=AttrType.TEXT, created_user=self.user, parent_entity=entity
        )

        resp = self.client.get(f"/entity/api/v2/{entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Find the attributes in the response
        attrs = resp.json()["attrs"]
        string_attr_data = next(attr for attr in attrs if attr["name"] == "string_attr")
        bool_attr_data = next(attr for attr in attrs if attr["name"] == "bool_attr")
        no_default_attr_data = next(attr for attr in attrs if attr["name"] == "no_default_attr")

        # Verify default values are included in response
        self.assertEqual(string_attr_data["default_value"], "test default")
        self.assertEqual(bool_attr_data["default_value"], True)
        self.assertIsNone(no_default_attr_data["default_value"])

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_boolean_edge_cases_api(self):
        """Test that string and numeric values are rejected for boolean type through API"""
        # All these should be rejected now
        invalid_cases = [
            "false",
            "FALSE",
            "0",
            0,
            "1",
            1,
        ]

        for i, input_value in enumerate(invalid_cases):
            params = {
                "name": f"bool_test_entity_{i}",
                "attrs": [
                    {
                        "name": "bool_attr",
                        "type": AttrType.BOOLEAN,
                        "default_value": input_value,
                        "index": 1,
                    }
                ],
            }

            resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
            self.assertEqual(
                resp.status_code,
                status.HTTP_400_BAD_REQUEST,
                f"Should have rejected: {input_value}",
            )

        # Test with valid boolean values
        for i, bool_value in enumerate([True, False]):
            params = {
                "name": f"valid_bool_test_{i}",
                "attrs": [
                    {
                        "name": "bool_attr",
                        "type": AttrType.BOOLEAN,
                        "default_value": bool_value,
                        "index": 1,
                    }
                ],
            }

            resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
            self.assertEqual(
                resp.status_code, status.HTTP_202_ACCEPTED, f"Should accept boolean: {bool_value}"
            )

    def test_boolean_invalid_values_api(self):
        """Test that invalid boolean values are rejected through API"""
        invalid_values = ["yes", "no", "invalid", 2, -1, 1.5]

        for i, invalid_value in enumerate(invalid_values):
            params = {
                "name": f"invalid_bool_test_{i}",
                "attrs": [
                    {
                        "name": "bool_attr",
                        "type": AttrType.BOOLEAN,
                        "default_value": invalid_value,
                        "index": 1,
                    }
                ],
            }

            resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
            self.assertEqual(
                resp.status_code,
                status.HTTP_400_BAD_REQUEST,
                f"Should have failed for invalid value: {invalid_value}",
            )
            # Check that the error message indicates boolean type issue
            error_msg = str(resp.json())
            self.assertTrue(
                "Default value must be a boolean for BOOLEAN type" in error_msg
                or "boolean" in error_msg.lower(),
                f"Error message doesn't indicate boolean type issue: {error_msg}",
            )


class EntityHistoryAPITest(AironeViewTest):
    """Tests for EntityHistoryAPI with simple-history changes support."""

    def setUp(self):
        super().setUp()
        self.user = self.guest_login()

    def _create_entity_via_api(self, name, attrs=None):
        """Helper to create entity via API with synchronous task execution."""
        params = {"name": name}
        if attrs:
            params["attrs"] = attrs
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        return Entity.objects.get(name=name)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_saving_unchanged_attributes_preserves_history_and_timestamps(self):
        first = Entity.objects.create(name="network-a", created_user=self.user)
        second = Entity.objects.create(name="network-b", created_user=self.user)
        attrs = [
            {"name": "hostname", "type": AttrType.STRING, "index": 0},
            {
                "name": "network",
                "type": AttrType.OBJECT,
                "index": 1,
                "referral": [first.id, second.id],
            },
        ]
        entity = self._create_entity_via_api("server", attrs=attrs)
        objects = list(entity.attrs.order_by("index"))
        timestamps = {a.id: a.updated_time for a in objects}
        snapshots = {a.id: a.history.count() for a in objects}
        histories = list(History.objects.filter(target_obj__in=objects).values_list("id", "time"))
        payload = [{**data, "id": obj.id} for data, obj in zip(attrs, objects)]
        # Referral order has no effect on the relation.
        payload[1]["referral"] = [second.id, first.id]
        for _ in range(2):
            resp = self.client.put(
                f"/entity/api/v2/{entity.id}/", json.dumps({"attrs": payload}), "application/json"
            )
            self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        for attr in objects:
            attr.refresh_from_db()
            self.assertEqual(attr.updated_time, timestamps[attr.id])
            self.assertEqual(attr.history.count(), snapshots[attr.id])
        self.assertEqual(
            list(History.objects.filter(target_obj__in=objects).values_list("id", "time")),
            histories,
        )

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_saving_one_changed_attribute_leaves_other_attributes_untouched(self):
        entity = self._create_entity_via_api(
            "server",
            attrs=[
                {"name": "hostname", "type": AttrType.STRING},
                {"name": "description", "type": AttrType.STRING},
            ],
        )
        changed, unchanged = list(entity.attrs.order_by("id"))
        old_time = unchanged.updated_time
        old_snapshots = unchanged.history.count()
        old_ids = set(History.objects.values_list("id", flat=True))
        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/",
            json.dumps(
                {
                    "attrs": [
                        {"id": changed.id, "note": "new note"},
                        {"id": unchanged.id},
                    ]
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        unchanged.refresh_from_db()
        self.assertEqual(unchanged.updated_time, old_time)
        self.assertEqual(unchanged.history.count(), old_snapshots)
        details = History.objects.exclude(id__in=old_ids).filter(is_detail=True)
        self.assertEqual(list(details.values_list("target_obj_id", flat=True)), [changed.id])

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_referral_update_records_complete_before_and_after_once(self):
        refs = [
            Entity.objects.create(name=f"network-{i}", created_user=self.user) for i in range(4)
        ]
        entity = self._create_entity_via_api(
            "server",
            attrs=[
                {"name": "network", "type": AttrType.OBJECT, "referral": [r.id for r in refs[:2]]},
            ],
        )
        attr = entity.attrs.get()
        old_snapshots = attr.history.count()
        old_ids = set(History.objects.values_list("id", flat=True))
        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/",
            json.dumps(
                {
                    "attrs": [
                        {"id": attr.id, "note": "updated", "referral": [r.id for r in refs[2:]]}
                    ]
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(attr.history.count(), old_snapshots + 1)
        detail = History.objects.exclude(id__in=old_ids).get(is_detail=True)
        self.assertEqual(detail.target_obj_id, attr.id)
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        latest = next(h for h in resp.json()["results"] if h["operation"] == History.MOD_ATTR)
        changes = {change["target"]: change for change in latest["changes"]}
        self.assertEqual(changes["referral"]["before"], [r.name for r in refs[:2]])
        self.assertEqual(changes["referral"]["after"], [r.name for r in refs[2:]])
        self.assertEqual(changes["note"]["after"], "updated")
        # Omitting referrals in a subsequent partial update must preserve them.
        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/",
            json.dumps({"attrs": [{"id": attr.id, "note": "another note"}]}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertCountEqual(attr.referral.values_list("id", flat=True), [r.id for r in refs[2:]])

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_referral_only_changes_and_clear_each_record_one_history(self):
        old_ref = Entity.objects.create(name="old-network", created_user=self.user)
        new_ref = Entity.objects.create(name="new-network", created_user=self.user)
        entity = self._create_entity_via_api(
            "server",
            attrs=[
                {"name": "network", "type": AttrType.OBJECT, "referral": [old_ref.id]},
            ],
        )
        attr = entity.attrs.get()
        for referral_ids, before, after in [
            ([new_ref.id], [old_ref.name], [new_ref.name]),
            ([], [new_ref.name], []),
        ]:
            with self.subTest(referral_ids=referral_ids):
                old_snapshots = attr.history.count()
                old_ids = set(History.objects.values_list("id", flat=True))
                resp = self.client.put(
                    f"/entity/api/v2/{entity.id}/",
                    json.dumps({"attrs": [{"id": attr.id, "referral": referral_ids}]}),
                    "application/json",
                )
                self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
                self.assertEqual(attr.history.count(), old_snapshots + 1)
                self.assertEqual(
                    History.objects.exclude(id__in=old_ids).filter(is_detail=True).count(), 1
                )
                resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
                latest = next(
                    h for h in resp.json()["results"] if h["operation"] == History.MOD_ATTR
                )
                self.assertEqual(
                    latest["changes"],
                    [
                        {
                            "action": "update",
                            "target": "referral",
                            "before": before,
                            "after": after,
                        },
                    ],
                )

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_empty_parent_history_is_hidden_before_pagination(self):
        entity = self._create_entity_via_api(
            "server",
            attrs=[
                {"name": "hostname", "type": AttrType.STRING},
            ],
        )
        attr = entity.attrs.get()
        for note in ["first change", "second change"]:
            resp = self.client.put(
                f"/entity/api/v2/{entity.id}/",
                json.dumps({"attrs": [{"id": attr.id, "note": note}]}),
                "application/json",
            )
            self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        parents = list(History.objects.filter(target_obj=entity, operation=History.MOD_ENTITY))
        self.assertEqual(len(parents), 2)
        self.assertTrue(all(parent.details.count() == 1 for parent in parents))

        url = f"/entity/api/v2/{entity.id}/histories/"
        data = self.client.get(url + "?limit=2").json()
        self.assertEqual(data["count"], 4)
        self.assertEqual(len(data["results"]), 2)
        self.assertTrue(all(h["operation"] == History.MOD_ATTR for h in data["results"]))
        remaining = self.client.get(url + "?limit=2&offset=2").json()
        self.assertEqual(remaining["count"], 4)
        self.assertCountEqual(
            [h["operation"] for h in remaining["results"]], [History.ADD_ENTITY, History.ADD_ATTR]
        )
        self.assertIsNone(remaining["next"])
        # Filtering the list must preserve both parent records and their details.
        self.assertEqual(History.objects.filter(id__in=[p.id for p in parents]).count(), 2)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_empty_save_after_rename_does_not_repeat_previous_change(self):
        entity = self._create_entity_via_api("old-name")
        for payload in [{"name": "new-name"}, {"name": "new-name"}]:
            resp = self.client.put(
                f"/entity/api/v2/{entity.id}/", json.dumps(payload), "application/json"
            )
            self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(data["count"], 2)
        changes = [h for h in data["results"] if h["operation"] == History.MOD_ENTITY]
        self.assertEqual(len(changes), 1)
        self.assertIn(
            {"action": "update", "target": "name", "before": "old-name", "after": "new-name"},
            changes[0]["changes"],
        )
        self.assertEqual(
            History.objects.filter(target_obj=entity, operation=History.MOD_ENTITY).count(), 2
        )

    def test_empty_create_and_delete_history_are_preserved(self):
        entity = Entity.objects.create(name="server", created_user=self.user)
        entity.history.all().delete()
        self.user.seth_entity_add(entity)
        self.user.seth_entity_mod(entity)
        self.user.seth_entity_del(entity)
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["count"], 2)
        self.assertCountEqual(
            [h["operation"] for h in resp.json()["results"]],
            [History.ADD_ENTITY, History.DEL_ENTITY],
        )

    def test_added_attribute_history_includes_referral_names(self):
        entity = Entity.objects.create(name="server", created_user=self.user)
        referred = Entity.objects.create(name="network", created_user=self.user)
        attr = EntityAttr.objects.create(
            name="connected-network",
            type=AttrType.OBJECT,
            parent_entity=entity,
            created_user=self.user,
        )
        attr.referral.add(referred)
        self.user.seth_entity_add(entity).add_attr(attr)

        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        histories = [h for h in resp.json()["results"] if h["operation"] == History.ADD_ATTR]
        self.assertEqual(len(histories), 1)
        self.assertEqual(histories[0]["target_obj"], "connected-network")
        self.assertIn(
            {"action": "create", "target": "referral", "before": None, "after": ["network"]},
            histories[0]["changes"],
        )

    def test_referral_history_displays_names(self):
        entity = Entity.objects.create(name="server", created_user=self.user)
        old_model = Entity.objects.create(name="old-model", created_user=self.user)
        new_model = Entity.objects.create(name="new-model", created_user=self.user)
        attr = EntityAttr.objects.create(
            name="related-object",
            type=AttrType.OBJECT,
            parent_entity=entity,
            created_user=self.user,
        )
        other_attr = EntityAttr.objects.create(
            name="related-attribute",
            type=AttrType.STRING,
            parent_entity=entity,
            created_user=self.user,
        )
        item = Entry.objects.create(name="related-item", schema=new_model, created_user=self.user)
        attr.referral.add(old_model)
        attr.referral_clear()
        attr.referral.add(new_model, other_attr, item)
        self.user.seth_entity_mod(entity).mod_attr(attr)

        # Soft deletion must preserve a readable name in existing history.
        old_model.delete()
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        changes = [
            change
            for history in resp.json()["results"]
            for change in history["changes"]
            if change["target"] == "referral"
        ]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["before"], ["old-model"])
        self.assertCountEqual(
            changes[0]["after"], ["new-model", "related-attribute", "related-item"]
        )

    def test_referral_history_displays_empty_list_after_clear(self):
        entity = Entity.objects.create(name="server", created_user=self.user)
        referred = Entity.objects.create(name="network", created_user=self.user)
        attr = EntityAttr.objects.create(
            name="network", type=AttrType.OBJECT, parent_entity=entity, created_user=self.user
        )
        attr.referral.add(referred)
        attr.referral.clear()
        self.user.seth_entity_mod(entity).mod_attr(attr)

        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        changes = [
            change
            for history in resp.json()["results"]
            for change in history["changes"]
            if change["target"] == "referral"
        ]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["before"], ["network"])
        self.assertEqual(changes[0]["after"], [])

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_get_entity_history_returns_changes_field(self):
        """Test that EntityHistory API returns changes field in response."""
        # Create an entity via API
        entity = self._create_entity_via_api("test-entity-history")

        # Get history
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        self.assertIn("results", data)
        # Should have at least one history record (from creation)
        self.assertGreater(len(data["results"]), 0)
        # Each history record should have a changes field
        for history in data["results"]:
            self.assertIn("changes", history)
            self.assertIsInstance(history["changes"], list)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_add_entity_history_has_create_changes(self):
        """Test that ADD_ENTITY operation includes creation changes."""
        # Create an entity via API
        entity = self._create_entity_via_api("new-entity-create")

        # Get history
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        # Find the ADD_ENTITY history
        add_entity_histories = [h for h in data["results"] if h["operation"] == History.ADD_ENTITY]
        self.assertGreater(len(add_entity_histories), 0)

        history = add_entity_histories[0]
        self.assertIn("changes", history)
        # ADD_ENTITY should have changes with action "create"
        if history["changes"]:
            for change in history["changes"]:
                self.assertEqual(change["action"], "create")
                self.assertIn("target", change)
                self.assertIn("before", change)
                self.assertIn("after", change)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_mod_entity_history_has_update_changes(self):
        """Test that MOD_ENTITY operation includes before/after changes."""
        # Create an entity via API
        entity = self._create_entity_via_api("entity-to-modify")
        original_name = entity.name

        # Update the entity name
        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/",
            json.dumps({"name": "modified-entity-name"}),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Get history
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        # Find the MOD_ENTITY history
        mod_entity_histories = [h for h in data["results"] if h["operation"] == History.MOD_ENTITY]
        self.assertGreater(len(mod_entity_histories), 0)

        history = mod_entity_histories[0]
        self.assertIn("changes", history)

        # MOD_ENTITY should have changes with action "update" and before/after values
        if history["changes"]:
            name_changes = [c for c in history["changes"] if c["target"] == "name"]
            if name_changes:
                change = name_changes[0]
                self.assertEqual(change["action"], "update")
                self.assertEqual(change["before"], original_name)
                self.assertEqual(change["after"], "modified-entity-name")

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_add_attr_history_has_create_changes(self):
        """Test that ADD_ATTR operation includes creation changes."""
        # Create an entity without attrs via API
        entity = self._create_entity_via_api("entity-for-attr")

        # Add an attribute
        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/",
            json.dumps(
                {
                    "attrs": [
                        {
                            "name": "new-attr",
                            "type": AttrType.STRING,
                        }
                    ]
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Get history
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        # Find the ADD_ATTR history
        add_attr_histories = [h for h in data["results"] if h["operation"] == History.ADD_ATTR]
        self.assertGreater(len(add_attr_histories), 0)

        history = add_attr_histories[0]
        self.assertIn("changes", history)
        # ADD_ATTR should have changes with action "create"
        if history["changes"]:
            for change in history["changes"]:
                self.assertEqual(change["action"], "create")

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_mod_attr_history_has_update_changes(self):
        """Test that MOD_ATTR operation includes before/after changes."""
        # Create an entity with an attribute via API
        entity = self._create_entity_via_api(
            "entity-with-attr",
            attrs=[{"name": "attr-to-modify", "type": AttrType.STRING}],
        )
        attr = entity.attrs.get(name="attr-to-modify")

        # Update the attribute (change is_mandatory)
        resp = self.client.put(
            f"/entity/api/v2/{entity.id}/",
            json.dumps(
                {
                    "attrs": [
                        {
                            "id": attr.id,
                            "is_mandatory": True,
                        }
                    ]
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Get history
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        # Find the MOD_ATTR history
        mod_attr_histories = [h for h in data["results"] if h["operation"] == History.MOD_ATTR]
        self.assertGreater(len(mod_attr_histories), 0)

        history = mod_attr_histories[0]
        self.assertIn("changes", history)

        # MOD_ATTR should have changes with action "update"
        if history["changes"]:
            for change in history["changes"]:
                self.assertEqual(change["action"], "update")
                self.assertIn("before", change)
                self.assertIn("after", change)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    def test_history_changes_field_is_list(self):
        """Test that changes field is always a list."""
        # Create an entity via API
        entity = self._create_entity_via_api("test-entity-list")

        # Get history
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        # All histories should have changes field as list
        for history in data["results"]:
            self.assertIn("changes", history)
            self.assertIsInstance(history["changes"], list)

    @mock.patch(
        "entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2)
    )
    @mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
    def test_history_pagination_with_changes(self):
        """Test that pagination works correctly with changes field."""
        # Create an entity via API
        entity = self._create_entity_via_api("entity-pagination")

        # Update it multiple times
        for i in range(5):
            self.client.put(
                f"/entity/api/v2/{entity.id}/",
                json.dumps({"name": f"entity-pagination-{i}"}),
                "application/json",
            )

        # Get history with limit
        resp = self.client.get(f"/entity/api/v2/{entity.id}/histories/?limit=3")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        self.assertEqual(len(data["results"]), 3)
        # Each result should have changes field
        for history in data["results"]:
            self.assertIn("changes", history)


class ReadonlyUserPermissionTest(AironeViewTest):
    def setUp(self):
        super().setUp()

        self.user: User = self.guest_login()
        self.user.is_readonly = True
        self.user.save()

        self.entity: Entity = self.create_entity(user=self.user, name="test-entity")

    def test_create_entity_is_forbidden_for_readonly_user(self):
        params = {"name": "new-entity", "note": "", "attrs": [], "webhooks": []}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_entity_is_forbidden_for_readonly_user(self):
        params = {"name": "updated-entity", "note": "", "attrs": [], "webhooks": []}
        resp = self.client.put(
            f"/entity/api/v2/{self.entity.id}/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_delete_entity_is_forbidden_for_readonly_user(self):
        resp = self.client.delete(f"/entity/api/v2/{self.entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_retrieve_entity_is_allowed_for_readonly_user(self):
        resp = self.client.get(f"/entity/api/v2/{self.entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

    def test_retrieve_entity_hides_webhooks_from_readonly_user(self):
        # The entity is public, but a read-only user can never edit its webhooks
        webhook = Webhook.objects.create(
            url="https://example.com/",
            headers=[{"header_key": "X-Api-Key", "header_value": "secret-key"}],
        )
        self.entity.webhooks.add(webhook)

        resp = self.client.get(f"/entity/api/v2/{self.entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["webhooks"], [])
        self.assertNotIn("secret-key", resp.content.decode())

    def test_create_entry_is_forbidden_for_readonly_user(self):
        params = {"name": "new-entry", "attrs": []}
        resp = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_import_entity_is_forbidden_for_readonly_user(self):
        resp = post_import(
            self, "/entity/api/v2/import", b"Entity: []", content_type="application/yaml"
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_import_preview_is_forbidden_for_readonly_user(self):
        resp = self.client.post(
            "/entity/api/v2/import/preview",
            b"Entity: []\nEntityAttr: []",
            content_type="application/yaml",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)


class EntityDiffAPITest(AironeViewTest):
    def setUp(self):
        super().setUp()
        self.user = self.guest_login()
        self.entity = self.create_entity(
            self.user,
            "diff-entity",
            attrs=[
                {"name": "str", "type": AttrType.STRING},
                {"name": "other", "type": AttrType.STRING},
            ],
        )

    def _set_value(self, entry, value, at, attr_name="str"):
        attr = entry.attrs.get(schema__name=attr_name)
        attr.add_value(self.user, value)
        AttributeValue.objects.filter(parent_attr=attr, is_latest=True).update(created_time=at)

    def test_diff(self):
        t = timezone.now()
        t0, t1 = t - datetime.timedelta(days=2), t - datetime.timedelta(days=1)
        changed = self.add_entry(self.user, "changed", self.entity)
        same = self.add_entry(self.user, "same", self.entity)
        empty = self.add_entry(self.user, "empty", self.entity)
        self._set_value(changed, "a", t0 - datetime.timedelta(hours=1))
        self._set_value(changed, "b", t0 + datetime.timedelta(hours=1))
        self._set_value(same, "x", t0 - datetime.timedelta(hours=1))
        self._set_value(empty, "", t0 + datetime.timedelta(hours=1))

        resp = self.client.get(
            "/entity/api/v2/diff",
            {"model": "diff-entity", "attr": "str", "t0": t0.isoformat(), "t1": t1.isoformat()},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)
        item = resp.json()["items"][0]
        self.assertEqual(item["id"], changed.id)
        self.assertEqual(item["name"], "changed")
        self.assertEqual(len(item["attrs"]), 1)
        attribute = item["attrs"][0]
        self.assertEqual(attribute["name"], "str")
        self.assertEqual(attribute["type"], AttrType.STRING)
        self.assertEqual(attribute["value_t0"], "a")
        self.assertEqual(attribute["value_t1"], "b")

    def test_diff_multiple_attrs(self):
        t = timezone.now()
        t0, t1 = t - datetime.timedelta(days=2), t - datetime.timedelta(days=1)
        both = self.add_entry(self.user, "both", self.entity)
        only_other = self.add_entry(self.user, "only_other", self.entity)
        same = self.add_entry(self.user, "same", self.entity)
        empty = self.add_entry(self.user, "empty", self.entity)
        before, after = t0 - datetime.timedelta(hours=1), t0 + datetime.timedelta(hours=1)
        for entry in (both, only_other):
            self._set_value(entry, "a", before, "other")
            self._set_value(entry, "b", after, "other")
        self._set_value(both, "a", before)
        self._set_value(both, "b", after)
        self._set_value(only_other, "", after)
        self._set_value(same, "x", before)
        self._set_value(empty, "", after)

        resp = self.client.get(
            "/entity/api/v2/diff",
            {
                "model": "diff-entity",
                "attr": ["str", "other"],
                "t0": t0.isoformat(),
                "t1": t1.isoformat(),
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 2)
        attrs_by_entry = {
            item["name"]: sorted(a["name"] for a in item["attrs"]) for item in resp.json()["items"]
        }
        self.assertEqual(attrs_by_entry, {"both": ["other", "str"], "only_other": ["other"]})

    def test_diff_invalid_params(self):
        params = {"model": "nothing", "attr": "str", "t0": "2024-01-01", "t1": "2024-01-02"}
        self.assertEqual(self.client.get("/entity/api/v2/diff", params).status_code, 404)
        params["model"] = "diff-entity"
        params["attr"] = "nothing"
        self.assertEqual(self.client.get("/entity/api/v2/diff", params).status_code, 404)
        params["attr"] = ["str", "nothing"]
        self.assertEqual(self.client.get("/entity/api/v2/diff", params).status_code, 404)
        params["attr"] = "str"
        del params["t1"]
        self.assertEqual(self.client.get("/entity/api/v2/diff", params).status_code, 400)
