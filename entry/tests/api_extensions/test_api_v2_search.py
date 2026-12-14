import json
from datetime import datetime
from unittest.mock import Mock, patch

from django.db.models import Max
from rest_framework import status

from acl.models import ACLType
from airone.lib.elasticsearch import FilterKey
from airone.lib.types import (
    AttrType,
    AttrTypeValue,
)
from entity.models import Entity, EntityAttr
from entry import tasks
from entry.models import Attribute, Entry
from entry.settings import CONFIG
from entry.tests.api.test_api_v2 import BaseViewTest
from group.models import Group
from role.models import Role


class ViewTest(BaseViewTest):
    def test_serach_entry(self):
        ref_entry4 = self.add_entry(self.user, "hoge4", self.ref_entity)
        ref_entry5 = self.add_entry(self.user, "hoge5", self.ref_entity)
        ref_entry6 = self.add_entry(self.user, "hoge6", self.ref_entity)
        ref_entry7 = self.add_entry(self.user, "hoge7", self.ref_entity)

        self.add_entry(
            self.user,
            "entry1",
            self.entity,
            values={
                "val": "hoge1",
            },
        )
        self.add_entry(
            self.user,
            "entry2",
            self.entity,
            values={
                "vals": ["hoge2", "fuga2"],
            },
        )
        self.add_entry(
            self.user,
            "entry3",
            self.entity,
            values={
                "text": "hoge3",
            },
        )
        self.add_entry(
            self.user,
            "entry4",
            self.entity,
            values={
                "ref": ref_entry4.id,
            },
        )
        self.add_entry(
            self.user,
            "entry5",
            self.entity,
            values={
                "refs": [ref_entry5.id],
            },
        )
        self.add_entry(
            self.user,
            "entry6",
            self.entity,
            values={
                "name": {"name": "index6", "id": ref_entry6.id},
            },
        )
        self.add_entry(
            self.user,
            "entry7",
            self.entity,
            values={"names": [{"name": "index7", "id": ref_entry7.id}]},
        )

        # test value attribute
        for x in range(1, 3):
            resp = self.client.get("/entry/api/v2/search/?query=hoge%s" % x)
            self.assertEqual(resp.status_code, 200)
            resp_data = resp.json()
            self.assertEqual(len(resp_data), 1)
            entry: Entry = Entry.objects.get(name="entry%s" % x)
            self.assertEqual(resp_data[0]["id"], entry.id)
            self.assertEqual(resp_data[0]["name"], entry.name)

        # test object attribute
        for x in range(4, 4):
            resp = self.client.get("/entry/api/v2/search/?query=hoge%s" % x)
            self.assertEqual(resp.status_code, 200)
            resp_data = resp.json()
            self.assertEqual(len(resp_data), 2)
            ref_entry: Entry = Entry.objects.get(name="hoge%s" % x)
            entry: Entry = Entry.objects.get(name="entry%s" % x)
            self.assertEqual(resp_data[0]["id"], ref_entry.id)
            self.assertEqual(resp_data[0]["name"], ref_entry.name)
            self.assertEqual(resp_data[1]["id"], entry.id)
            self.assertEqual(resp_data[1]["name"], entry.name)

        # test named_object attribute
        for x in range(6, 2):
            resp = self.client.get("/entry/api/v2/search/?query=index%s" % x)
            self.assertEqual(resp.status_code, 200)
            resp_data = resp.json()
            self.assertEqual(len(resp_data), 1)
            entry: Entry = Entry.objects.get(name="entry%s" % x)
            self.assertEqual(resp_data[0]["id"], entry.id)
            self.assertEqual(resp_data[0]["name"], entry.name)

    def test_serach_entry_with_regexp(self):
        entry: Entry = self.add_entry(
            self.user,
            "entry",
            self.entity,
            values={
                "val": "hoge",
                "ref": self.ref_entry.id,
            },
        )

        resp = self.client.get("/entry/api/v2/search/?query=Og")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual(len(resp_data), 1)
        self.assertEqual(resp_data[0]["id"], entry.id)
        self.assertEqual(resp_data[0]["name"], entry.name)

        resp = self.client.get("/entry/api/v2/search/?query=R-")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual(len(resp_data), 2)
        self.assertEqual(resp_data[0]["id"], self.ref_entry.id)
        self.assertEqual(resp_data[0]["name"], self.ref_entry.name)
        self.assertEqual(resp_data[1]["id"], entry.id)
        self.assertEqual(resp_data[1]["name"], entry.name)

    def test_serach_entry_multi_match(self):
        entry: Entry = self.add_entry(
            self.user,
            "hoge",
            self.entity,
            values={
                "val": "hoge",
            },
        )

        resp = self.client.get("/entry/api/v2/search/?query=hoge")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual(len(resp_data), 1)
        self.assertEqual(resp_data[0]["id"], entry.id)
        self.assertEqual(resp_data[0]["name"], entry.name)

    def test_serach_entry_order_by(self):
        self.add_entry(self.user, "z_hoge", self.entity)
        self.add_entry(self.user, "a_hoge", self.entity)
        self.add_entry(
            self.user,
            "a_entry",
            self.entity,
            values={
                "val": "z_hoge",
            },
        )
        self.add_entry(
            self.user,
            "z_entry",
            self.entity,
            values={
                "val": "a_hoge",
            },
        )

        # Entry name match has high priority
        resp = self.client.get("/entry/api/v2/search/?query=hoge")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual(len(resp_data), 4)
        for i, entry_name in enumerate(["a_hoge", "z_hoge", "a_entry", "z_entry"]):
            entry: Entry = Entry.objects.get(name=entry_name)
            self.assertEqual(resp_data[i]["id"], entry.id)
            self.assertEqual(resp_data[i]["name"], entry.name)

    def test_serach_entry_deleted_entry(self):
        entry1 = self.add_entry(
            self.user,
            "entry1",
            self.entity,
            values={
                "val": "hoge1",
                "ref": self.ref_entry.id,
            },
        )
        entry1.delete()

        self.add_entry(
            self.user,
            "entry2",
            self.entity,
            values={
                "ref": self.ref_entry.id,
            },
        )
        self.ref_entry.delete()

        for query in ["entry1", "hoge", "ref_entry"]:
            resp = self.client.get("/entry/api/v2/search/?query=%s" % query)
            self.assertEqual(resp.status_code, 200)
            resp_data = resp.json()
            self.assertEqual(len(resp_data), 0)

    def test_serach_entry_update_attrv(self):
        ref_entry1 = self.add_entry(self.user, "ref_entry1", self.ref_entity)
        ref_entry2 = self.add_entry(self.user, "ref_entry2", self.ref_entity)
        entry: Entry = self.add_entry(
            self.user,
            "entry",
            self.entity,
            values={
                "val": "hoge",
                "vals": ["hoge"],
                "ref": ref_entry1.id,
                "refs": [ref_entry1.id],
            },
        )
        entry.attrs.get(name="val").add_value(self.user, "fuga")
        entry.attrs.get(name="vals").add_value(self.user, ["fuga"])
        entry.attrs.get(name="ref").add_value(self.user, ref_entry2.id)
        entry.attrs.get(name="refs").add_value(self.user, [ref_entry2.id])
        entry.register_es()

        resp = self.client.get("/entry/api/v2/search/?query=hoge")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual(len(resp_data), 0)

        resp = self.client.get("/entry/api/v2/search/?query=ref_entry1")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual(len(resp_data), 1)
        self.assertEqual(resp_data[0]["id"], ref_entry1.id)
        self.assertEqual(resp_data[0]["name"], ref_entry1.name)

    def _search_entry_ids(self, query: str, params: str = "") -> list[int]:
        resp = self.client.get("/entry/api/v2/search/?query=%s%s" % (query, params))
        self.assertEqual(resp.status_code, 200)
        return [item["id"] for item in resp.json()]

    def test_serach_entry_hides_entries_of_unreadable_entity(self):
        entry: Entry = self.add_entry(self.user, "secret-entry", self.entity)
        attr_matched: Entry = self.add_entry(
            self.user, "other", self.entity, values={"val": "secret-value"}
        )

        self.entity.is_public = False
        self.entity.save()
        self.assertEqual(self._search_entry_ids("secret"), [])

        # Readable permission on the entity makes its entries searchable again
        self.role.users.add(self.user)
        self.entity.readable.roles.add(self.role)
        self.assertEqual(self._search_entry_ids("secret"), [entry.id, attr_matched.id])

    def test_serach_entry_hides_unreadable_entries(self):
        entry: Entry = self.add_entry(self.user, "secret-entry", self.entity)
        visible: Entry = self.add_entry(self.user, "secret-public", self.entity)
        attr_matched: Entry = self.add_entry(
            self.user, "other", self.entity, values={"val": "secret-value"}
        )

        for hidden in [entry, attr_matched]:
            hidden.is_public = False
            hidden.save()
        self.assertEqual(self._search_entry_ids("secret"), [visible.id])

        self.role.users.add(self.user)
        entry.readable.roles.add(self.role)
        self.assertEqual(self._search_entry_ids("secret"), [entry.id, visible.id])

    def test_serach_entry_does_not_expose_matched_attribute(self):
        entry: Entry = self.add_entry(
            self.user, "other", self.entity, values={"val": "secret-value"}
        )
        entity_attr = self.entity.attrs.get(name="val")
        entity_attr.is_public = False
        entity_attr.save()

        # The hit carries only the item and its model, never the matched
        # attribute's name or value.
        resp = self.client.get("/entry/api/v2/search/?query=secret")
        self.assertEqual(resp.status_code, 200)
        resp_data = resp.json()
        self.assertEqual([item["id"] for item in resp_data], [entry.id])
        self.assertEqual(set(resp_data[0].keys()), {"id", "name", "schema"})
        self.assertNotIn("val", json.dumps(resp_data))
        self.assertNotIn("secret-value", json.dumps(resp_data))

    def test_serach_entry_acl_for_superuser(self):
        entry: Entry = self.add_entry(self.user, "secret-entry", self.entity)
        entry.is_public = False
        entry.save()
        self.entity.is_public = False
        self.entity.save()

        self.user.is_superuser = True
        self.user.save()
        self.assertEqual(self._search_entry_ids("secret"), [entry.id])

    def test_serach_entry_acl_filters_within_requested_window(self):
        entries = [self.add_entry(self.user, "secret-%02d" % i, self.entity) for i in range(6)]
        for entry in entries[1::2]:
            entry.is_public = False
            entry.save()

        # Filtering is applied to the window selected by offset/limit, so the
        # readable entries are neither repeated nor skipped across pages.
        self.assertEqual(
            self._search_entry_ids("secret", "&offset=0&limit=3"),
            [entries[0].id, entries[2].id],
        )
        self.assertEqual(
            self._search_entry_ids("secret", "&offset=3&limit=3"),
            [entries[4].id],
        )

    def test_entry_after_entity_attr_was_deleted(self):
        entry: Entry = self.add_entry(self.user, "Entry", self.entity)

        # delete EntityAttr, then check it won't be returned in response
        self.entity.attrs.get(name="val", is_active=True).delete()

        resp = self.client.get("/entry/api/v2/%d/" % entry.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted([attr["schema"]["name"] for attr in resp.json()["attrs"]]),
            sorted(
                [
                    "ref",
                    "name",
                    "bool",
                    "date",
                    "datetime",
                    "group",
                    "groups",
                    "text",
                    "vals",
                    "refs",
                    "names",
                    "role",
                    "roles",
                    "num",
                    "nums",
                ]
            ),
        )

    def test_referral(self):
        entry = self.add_entry(
            self.user,
            "Entry",
            self.entity,
            values={
                "ref": self.ref_entry.id,
            },
        )

        resp = self.client.get("/entry/api/v2/%s/referral/" % self.ref_entry.id)
        self.assertEqual(resp.status_code, 200)

        resp_data = resp.json()
        results = resp_data["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0],
            {
                "id": entry.id,
                "name": entry.name,
                "schema": {
                    "id": entry.schema.id,
                    "name": entry.schema.name,
                    "is_public": True,
                    "permission": ACLType.Full.value,
                },
                "aliases": [],
                "is_active": True,
                "deleted_user": None,
                "deleted_time": None,
                "updated_time": entry.updated_time.astimezone(self.TZ_INFO).isoformat(),
                "permission": ACLType.Full.value,
            },
        )

    def test_referral_unrelated_to_entry(self):
        resp = self.client.get("/entry/api/v2/%s/referral/" % 99999)  # invalid entry id
        self.assertEqual(resp.status_code, 200)

        resp_data = resp.json()
        results = resp_data["results"]
        self.assertEqual(len(results), 0)

    def test_get_attr_referrals_of_role(self):
        entity = self.create_entity(
            self.user,
            "Entity",
            attrs=[
                {"name": "role", "type": AttrType.ROLE},
                {"name": "roles", "type": AttrType.ARRAY_ROLE},
            ],
        )

        # test to get groups through API calling of get_attr_referrals
        for attr in entity.attrs.all():
            resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id)
            self.assertEqual(resp.status_code, 200)

            # This expects results has all role information.
            self.assertIn("has_restricted_items", resp.json())
            self.assertIn("results", resp.json())
            self.assertFalse(resp.json()["has_restricted_items"])
            self.assertEqual(
                sorted(resp.json()["results"], key=lambda x: x["id"]),
                sorted(
                    [{"id": r.id, "name": r.name} for r in Role.objects.filter(is_active=True)],
                    key=lambda x: x["id"],
                ),
            )

    def test_get_attr_referrals_of_group(self):
        user = self.guest_login("guest2")

        # initialize instances to be used in this test case
        groups = [Group.objects.create(name=x) for x in ["g-foo", "g-bar", "g-baz"]]
        entity = Entity.objects.create(name="Entity", created_user=user)
        for name, type_index in [("grp", "group"), ("arr_group", "array_group")]:
            EntityAttr.objects.create(
                **{
                    "name": name,
                    "type": AttrTypeValue[type_index],
                    "created_user": user,
                    "parent_entity": entity,
                }
            )

        # test to get groups through API calling of get_attr_referrals
        for attr in entity.attrs.all():
            resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id)
            self.assertEqual(resp.status_code, 200)

            # This expects results has all groups information.
            self.assertEqual(
                sorted(resp.json()["results"], key=lambda x: x["id"]),
                sorted(
                    [{"id": g.id, "name": g.name} for g in Group.objects.all()],
                    key=lambda x: x["id"],
                ),
            )

        # test to get groups which are only active and matched with keyword
        groups[2].delete()
        for attr in entity.attrs.all():
            resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id, {"keyword": "ba"})
            self.assertEqual(resp.status_code, 200)

            # This expects results has only information of 'g-bar' because 'g-foo' is
            # not matched with keyword and 'g-baz' has already been deleted.
            self.assertEqual(resp.json()["results"], [{"id": groups[1].id, "name": groups[1].name}])

    def test_get_attr_referrals_of_entry(self):
        admin = self.admin_login()

        # create Entity&Entries
        ref_entity = Entity.objects.create(name="Referred Entity", created_user=admin)

        entity = Entity.objects.create(name="Entity", created_user=admin)
        entity_attr = EntityAttr.objects.create(
            **{
                "name": "Refer",
                "type": AttrType.OBJECT,
                "created_user": admin,
                "parent_entity": entity,
            }
        )

        entity_attr.referral.add(ref_entity)

        for index in range(CONFIG.MAX_LIST_REFERRALS, -1, -1):
            Entry.objects.create(name="e-%s" % index, schema=ref_entity, created_user=admin)

        entry = Entry.objects.create(name="entry", schema=entity, created_user=admin)

        # get Attribute object after complement them in the entry
        entry.complement_attrs(admin)
        attr = entry.attrs.get(name="Refer")

        # try to get entries without keyword
        resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["results"]), CONFIG.MAX_LIST_REFERRALS)

        # specify invalid Attribute ID. The view falls back to an EntityAttr lookup,
        # so the id must exist in neither table; pick one past the current max to avoid
        # collisions as the auto-increment grows across the suite.
        invalid_attr_id = (
            max(
                Attribute.objects.aggregate(max_id=Max("id"))["max_id"] or 0,
                EntityAttr.objects.aggregate(max_id=Max("id"))["max_id"] or 0,
            )
            + 1
        )
        resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % invalid_attr_id)
        self.assertEqual(resp.status_code, 404)

        # speify valid Attribute ID and a enalbed keyword
        resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id, {"keyword": "e-1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/json")

        # This means e-1 and 'e-10' to 'e-19' are returned
        self.assertEqual(len(resp.json()["results"]), 11)

        # speify valid Attribute ID and a unabailabe keyword
        resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id, {"keyword": "hoge"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["results"]), 0)

        # Add new data
        for index in [101, 111, 100, 110]:
            Entry.objects.create(name="e-%s" % index, schema=ref_entity, created_user=admin)

        # Run with 'e-1' as keyword
        resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id, {"keyword": "e-1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/json")

        # Check the number of return values
        self.assertEqual(len(resp.json()["results"]), 15)

        # TODO support natural sort?
        # Check if it is sorted in the expected order
        # targets = [1, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 100, 101, 110, 111]
        # for i, res in enumerate(resp.json()["results"]):
        #     self.assertEqual(res["name"], "e-%s" % targets[i])

        # send request with keywords that hit more than MAX_LIST_REFERRALS
        Entry.objects.create(name="e", schema=ref_entity, created_user=admin)

        resp = self.client.get("/entry/api/v2/%d/attr_referrals/" % attr.id, {"keyword": "e"})
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(resp.json()["results"][0]["name"], "e")

    def test_get_attr_referrals_with_entity_attr(self):
        """
        This test is needed because the get_attr_referrals API will receive an ID
        of Attribute from entry.edit view, but also receive an EntityAttr's one
        from entry.create view.
        """
        admin = self.admin_login()

        # create Entity&Entries
        ref_entity = Entity.objects.create(name="Referred Entity", created_user=admin)
        for index in range(0, CONFIG.MAX_LIST_REFERRALS + 1):
            Entry.objects.create(name="e-%s" % index, schema=ref_entity, created_user=admin)

        entity = Entity.objects.create(name="Entity", created_user=admin)
        entity_attr = EntityAttr.objects.create(
            **{
                "name": "Refer",
                "type": AttrType.NAMED_OBJECT,
                "created_user": admin,
                "parent_entity": entity,
            }
        )
        entity_attr.referral.add(ref_entity)

        resp = self.client.get(
            "/entry/api/v2/%d/attr_referrals/" % entity_attr.id, {"keyword": "e-1"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/json")

        # This means e-1 and 'e-10' to 'e-19' are returned
        self.assertEqual(len(resp.json()["results"]), 11)

    def test_advanced_search(self):
        entry1: Entry = self.add_entry(
            self.user,
            "Entry1",
            self.entity,
            values={
                "val": "hoge",
                "ref": self.ref_entry.id,
                "name": {"name": "hoge", "id": self.ref_entry.id},
                "bool": False,
                "date": "2018-12-31",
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
                "datetime": "2018-12-31T00:00:00+00:00",
            },
        )

        entry2: Entry = self.add_entry(
            self.user,
            "Entry2",
            self.entity,
        )

        params = {
            "entities": [self.entity.id],
            "attrinfo": [],
        }

        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {
                "count": 2,
                "total_count": 2,
                "values": [
                    {
                        "entity": {"id": self.entity.id, "name": "test-entity"},
                        "entry": {"id": entry1.id, "name": "Entry1"},
                        "attrs": {
                            "val": {
                                "is_readable": True,
                                "type": 2,
                                "value": {"as_string": "hoge"},
                            },
                            "vals": {
                                "is_readable": True,
                                "type": 1026,
                                "value": {"as_array_string": ["foo", "bar"]},
                            },
                            "ref": {
                                "is_readable": True,
                                "type": 1,
                                "value": {"as_object": {"id": self.ref_entry.id, "name": "r-0"}},
                            },
                            "refs": {
                                "is_readable": True,
                                "type": 1025,
                                "value": {
                                    "as_array_object": [{"id": self.ref_entry.id, "name": "r-0"}]
                                },
                            },
                            "name": {
                                "is_readable": True,
                                "type": 2049,
                                "value": {
                                    "as_named_object": {
                                        "name": "hoge",
                                        "object": {"id": self.ref_entry.id, "name": "r-0"},
                                    }
                                },
                            },
                            "names": {
                                "is_readable": True,
                                "type": 3073,
                                "value": {
                                    "as_array_named_object": [
                                        {
                                            "name": "foo",
                                            "object": {"id": self.ref_entry.id, "name": "r-0"},
                                        },
                                        {
                                            "name": "bar",
                                            "object": {"id": self.ref_entry.id, "name": "r-0"},
                                        },
                                    ]
                                },
                            },
                            "group": {
                                "is_readable": True,
                                "type": 16,
                                "value": {"as_group": {"id": self.group.id, "name": "group0"}},
                            },
                            "groups": {
                                "is_readable": True,
                                "type": 1040,
                                "value": {
                                    "as_array_group": [{"id": self.group.id, "name": "group0"}]
                                },
                            },
                            "bool": {
                                "is_readable": True,
                                "type": 8,
                                "value": {"as_boolean": False},
                            },
                            "text": {
                                "is_readable": True,
                                "type": 4,
                                "value": {"as_string": "fuga"},
                            },
                            "date": {
                                "is_readable": True,
                                "type": 32,
                                "value": {"as_string": "2018-12-31"},
                            },
                            "role": {
                                "is_readable": True,
                                "type": 64,
                                "value": {"as_role": {"id": self.role.id, "name": "role0"}},
                            },
                            "roles": {
                                "is_readable": True,
                                "type": 1088,
                                "value": {"as_array_role": [{"id": self.role.id, "name": "role0"}]},
                            },
                            "datetime": {
                                "is_readable": True,
                                "type": AttrType.DATETIME,
                                "value": {"as_string": "2018-12-31T00:00:00+00:00"},
                            },
                            "num": {
                                "is_readable": True,
                                "type": AttrType.NUMBER,
                                "value": {"as_number": None},
                            },
                            "nums": {
                                "is_readable": True,
                                "type": AttrType.ARRAY_NUMBER,
                                "value": {"as_array_number": []},
                            },
                        },
                        "is_readable": True,
                        "referrals": None,
                    },
                    {
                        "entity": {"id": self.entity.id, "name": "test-entity"},
                        "entry": {"id": entry2.id, "name": "Entry2"},
                        "attrs": {
                            "val": {"is_readable": True, "type": 2, "value": {"as_string": ""}},
                            "vals": {
                                "is_readable": True,
                                "type": 1026,
                                "value": {"as_array_string": []},
                            },
                            "ref": {
                                "is_readable": True,
                                "type": 1,
                                "value": {"as_object": {"id": "", "name": ""}},
                            },
                            "refs": {
                                "is_readable": True,
                                "type": 1025,
                                "value": {"as_array_object": []},
                            },
                            "name": {
                                "is_readable": True,
                                "type": 2049,
                                "value": {
                                    "as_named_object": {
                                        "name": "",
                                        "object": {"id": "", "name": ""},
                                    }
                                },
                            },
                            "names": {
                                "is_readable": True,
                                "type": 3073,
                                "value": {"as_array_named_object": []},
                            },
                            "group": {
                                "is_readable": True,
                                "type": 16,
                                "value": {"as_group": {"id": "", "name": ""}},
                            },
                            "groups": {
                                "is_readable": True,
                                "type": 1040,
                                "value": {"as_array_group": []},
                            },
                            "bool": {
                                "is_readable": True,
                                "type": 8,
                                "value": {"as_boolean": False},
                            },
                            "text": {"is_readable": True, "type": 4, "value": {"as_string": ""}},
                            "date": {
                                "is_readable": True,
                                "type": 32,
                                "value": {"as_string": ""},
                            },
                            "role": {
                                "is_readable": True,
                                "type": 64,
                                "value": {"as_role": {"id": "", "name": ""}},
                            },
                            "roles": {
                                "is_readable": True,
                                "type": 1088,
                                "value": {"as_array_role": []},
                            },
                            "datetime": {
                                "is_readable": True,
                                "type": AttrType.DATETIME,
                                "value": {"as_string": ""},
                            },
                            "num": {
                                "is_readable": True,
                                "type": AttrType.NUMBER,
                                "value": {"as_number": None},
                            },
                            "nums": {
                                "is_readable": True,
                                "type": AttrType.ARRAY_NUMBER,
                                "value": {"as_array_number": []},
                            },
                        },
                        "is_readable": True,
                        "referrals": None,
                    },
                ],
            },
        )

    def test_advanced_search_with_exclude_referrals(self):
        # create test Models
        models = [
            self.create_entity(
                user=self.user,
                name=name,
                attrs=[
                    {"name": "refs", "type": AttrType.ARRAY_OBJECT},
                ],
            )
            for name in ["ModelA", "ModelB", "ModelC", "ModelD"]
        ]
        # create Items that is referred by other items
        ref_items = [
            self.add_entry(self.user, name, schema)
            for (name, schema) in [
                ("r01", models[0]),
                ("r02", models[0]),
                ("r03", models[0]),
            ]
        ]
        # create items that refers ref_items
        [
            self.add_entry(self.user, name, schema, values={"refs": value})
            for (name, schema, value) in [
                ("item01", models[1], [ref_items[0]]),
                ("item02", models[2], [ref_items[0], ref_items[1]]),
                ("item03", models[3], [ref_items[1], ref_items[2]]),
            ]
        ]

        # This doesn't return items that are referred by models[1]
        REQUEST_AND_RESULTS = [
            ([models[1].id], [ref_items[1], ref_items[2]]),
            ([models[1].id, models[2].id], [ref_items[2]]),
            ([models[1].id, models[2].id, models[3].id], []),
        ]
        for exclude_referrals, expected_items in REQUEST_AND_RESULTS:
            params = {
                "entities": [models[0].id],
                "attrinfo": [],
                "has_referral": True,
                "referral_name": "",
                "exclude_referrals": exclude_referrals,
            }
            resp = self.client.post(
                "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
            )
            self.assertEqual(resp.status_code, 200)

            self.assertEqual(resp.json()["count"], len(expected_items))
            self.assertEqual(
                [x["entry"] for x in resp.json()["values"]],
                [{"id": x.id, "name": x.name} for x in expected_items],
            )

    def test_advanced_search_with_include_referrals(self):
        # create test Models
        models = [
            self.create_entity(
                user=self.user,
                name=name,
                attrs=[
                    {"name": "refs", "type": AttrType.ARRAY_OBJECT},
                ],
            )
            for name in ["ModelA", "ModelB", "ModelC", "ModelD"]
        ]
        # create Items that is referred by other items
        ref_items = [
            self.add_entry(self.user, name, schema)
            for (name, schema) in [
                ("r01", models[0]),
                ("r02", models[0]),
                ("r03", models[0]),
            ]
        ]
        # create items that refers ref_items
        [
            self.add_entry(self.user, name, schema, values={"refs": value})
            for (name, schema, value) in [
                ("item01", models[1], [ref_items[0]]),
                ("item02", models[2], [ref_items[1]]),
                ("item03", models[3], [ref_items[1], ref_items[2]]),
            ]
        ]

        # This returns only referred by specific item's Model
        REQUEST_AND_RESULTS = [
            ([models[1].id], [ref_items[0]]),
            ([models[1].id, models[2].id], [ref_items[0], ref_items[1]]),
            ([models[1].id, models[2].id, models[3].id], ref_items),
            ([models[3].id], [ref_items[1], ref_items[2]]),
        ]
        for include_referrals, expected_items in REQUEST_AND_RESULTS:
            params = {
                "entities": [models[0].id],
                "attrinfo": [],
                "has_referral": True,
                "referral_name": "",
                "include_referrals": include_referrals,
            }
            resp = self.client.post(
                "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
            )
            self.assertEqual(resp.status_code, 200)

            self.assertEqual(resp.json()["count"], len(expected_items))
            self.assertEqual(
                [x["entry"] for x in resp.json()["values"]],
                [{"id": x.id, "name": x.name} for x in expected_items],
            )

    def test_advanced_search_all_entities(self):
        params = {
            "entities": [],
            "is_all_entities": True,
            "attrinfo": [{"name": self.entity.attrs.first().name}],
        }

        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        # TODO assert result

    def test_advanced_search_with_too_long_keyword(self):
        params = {
            "entities": [],
            "is_all_entities": True,
            "attrinfo": [{"name": "a" * (CONFIG.MAX_QUERY_SIZE + 1)}],
        }

        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_advanced_search_with_too_long_hint_entry_keyword(self):
        params = {
            "entities": [],
            "is_all_entities": True,
            "hint_entry": [{"keyword": "a" * (CONFIG.MAX_QUERY_SIZE + 1)}],
        }

        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)

    def test_advanced_search_results_multiple_entities_different_attrs(self):
        alpha_entity_api = Entity.objects.create(
            name="AlphaEntityAPIResults", created_user=self.user
        )
        beta_entity_api = Entity.objects.create(name="BetaEntityAPIResults", created_user=self.user)

        # common attribute for both entities
        common_attr_alpha_schema = EntityAttr.objects.create(
            name="common_attr_api",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=alpha_entity_api,
        )
        common_attr_beta_schema = EntityAttr.objects.create(
            name="common_attr_api",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=beta_entity_api,
        )
        # attribute only for alpha entity
        alpha_only_attr_schema = EntityAttr.objects.create(
            name="alpha_only_attr_api",
            type=AttrType.STRING,
            created_user=self.user,
            parent_entity=alpha_entity_api,
        )

        entry_alpha_api = Entry.objects.create(
            name="entryAlphaAPIResults1", schema=alpha_entity_api, created_user=self.user
        )
        attr_alpha_common = entry_alpha_api.add_attribute_from_base(
            common_attr_alpha_schema, self.user
        )
        attr_alpha_common.add_value(self.user, "common_value_Alpha_API")
        attr_alpha_only = entry_alpha_api.add_attribute_from_base(alpha_only_attr_schema, self.user)
        attr_alpha_only.add_value(self.user, "alpha_specific_value_API")

        entry_beta_api = Entry.objects.create(
            name="entryBetaAPIResults1", schema=beta_entity_api, created_user=self.user
        )
        attr_beta_common = entry_beta_api.add_attribute_from_base(
            common_attr_beta_schema, self.user
        )
        attr_beta_common.add_value(self.user, "common_value_Beta_API")

        entry_alpha_api.register_es()
        entry_beta_api.register_es()

        params = {
            "entities": [str(alpha_entity_api.id), str(beta_entity_api.id)],
            "attrinfo": [
                {"name": "common_attr_api"},
                {"name": "alpha_only_attr_api"},
            ],
            "is_output_all": True,
            "is_all_entities": False,
            "entry_limit": 10,
            "entry_offset": 0,
        }

        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )

        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        response_data = resp.json()
        self.assertEqual(response_data["count"], 2)
        self.assertEqual(len(response_data["values"]), 2)

        ret_values_sorted = sorted(response_data["values"], key=lambda x: x["entry"]["name"])

        entry_alpha_result = ret_values_sorted[0]
        self.assertEqual(entry_alpha_result["entry"]["name"], "entryAlphaAPIResults1")
        self.assertEqual(entry_alpha_result["entity"]["name"], "AlphaEntityAPIResults")
        self.assertIn("common_attr_api", entry_alpha_result["attrs"])
        self.assertEqual(
            entry_alpha_result["attrs"]["common_attr_api"]["value"],
            {"as_string": "common_value_Alpha_API"},
        )
        self.assertIn("alpha_only_attr_api", entry_alpha_result["attrs"])
        self.assertEqual(
            entry_alpha_result["attrs"]["alpha_only_attr_api"]["value"],
            {"as_string": "alpha_specific_value_API"},
        )

        entry_beta_result = ret_values_sorted[1]
        self.assertEqual(entry_beta_result["entry"]["name"], "entryBetaAPIResults1")
        self.assertEqual(entry_beta_result["entity"]["name"], "BetaEntityAPIResults")
        self.assertIn("common_attr_api", entry_beta_result["attrs"])
        self.assertEqual(
            entry_beta_result["attrs"]["common_attr_api"]["value"],
            {"as_string": "common_value_Beta_API"},
        )
        self.assertNotIn("alpha_only_attr_api", entry_beta_result["attrs"])

    @patch(
        "entry.tasks.export_search_result_v2.delay", Mock(side_effect=tasks.export_search_result_v2)
    )
    def test_advanced_search_chain(self):
        ref_entry = self.add_entry(self.user, "RefEntry", self.ref_entity, values={"val": "hoge"})
        entry = self.add_entry(
            self.user,
            "Entry",
            self.entity,
            values={
                "ref": ref_entry.id,
            },
        )

        params = {
            "entities": [self.entity.id],
            "attrs": [{"name": "ref", "attrs": [{"name": "val", "value": "hoge"}]}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search_chain/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            [
                {
                    "id": entry.id,
                    "name": "Entry",
                    "schema": {
                        "id": entry.schema.id,
                        "name": "test-entity",
                        "is_public": True,
                        "permission": ACLType.Nothing.value,
                    },
                    "aliases": [],
                    "is_active": True,
                    "deleted_user": None,
                    "deleted_time": None,
                    "updated_time": entry.updated_time.astimezone(self.TZ_INFO).isoformat(),
                    "permission": ACLType.Nothing.value,
                },
            ],
        )

        # empty result case
        params = {
            "entities": [self.entity.id],
            "attrs": [{"name": "ref", "attrs": [{"name": "val", "value": "fuga"}]}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search_chain/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

        # bad request case
        params = {
            "entities": [self.entity.id],
            "attrs": [{"name": "ref", "attrs": [{"value": "fuga"}]}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search_chain/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json(),
            {
                "non_field_errors": [
                    {
                        "code": "AE-121000",
                        "message": "Invalid condition({'value': 'fuga'}) was specified",
                    }
                ]
            },
        )

    def test_advanced_search_chain_with_hint_item_name(self):
        # This creates following items
        #   * [hoge] item0 --> ref0
        #   * [hoge] item1 --> ref0
        #   * [fuga] item2 --> ref0
        #   * [fuga] item3 --> ref1  (note: referring item is different)
        item_refs = [self.add_entry(self.user, "ref%d" % i, self.ref_entity) for i in range(2)]
        for item_index, (prefix, ref_index) in enumerate(
            [("hoge", 0), ("hoge", 0), ("fuga", 0), ("fuga", 1)]
        ):
            self.add_entry(
                self.user,
                "[%s] item%d" % (prefix, item_index),
                self.entity,
                values={
                    "ref": item_refs[ref_index],
                },
            )

        # send search-chain request by ordinary parameter
        params = {
            "entities": [self.entity.id],
            "attrs": [{"name": "ref", "value": "ref0"}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search_chain/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [x["name"] for x in resp.json()], ["[hoge] item0", "[hoge] item1", "[fuga] item2"]
        )

        # send search-chain request with hint_item_name
        params = {
            "entities": [self.entity.id],
            "hint_item_name": "hoge",
            "attrs": [{"name": "ref", "value": "ref0"}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search_chain/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["name"] for x in resp.json()], ["[hoge] item0", "[hoge] item1"])

    def _post_advanced_search(self, params: dict):
        return self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )

    def test_advanced_search_datetime_filters(self):
        timestamps = {
            "before": "2026-11-20T23:59:59.999Z",
            "start": "2026-11-21T09:00:00+09:00",
            "fraction": "2026-11-21T00:00:00.123456Z",
            "end": "2026-11-21T00:00:00.999Z",
            "next-start": "2026-11-21T00:00:01.000Z",
            "next-end": "2026-11-21T00:00:01.999999Z",
            "after": "2026-11-21T00:00:02.000Z",
            "later": "2026-11-21T23:59:59.999Z",
        }
        for name, value in timestamps.items():
            self.add_entry(self.user, name, self.entity, values={"datetime": value})

        first_second = ["start", "fraction", "end"]
        next_second = ["next-start", "next-end"]
        two_seconds = [*first_second, *next_second]
        interval = "2026-11-21T00:00:00.123Z~2026-11-21T09:00:01.000+09:00"
        for keyword, filter_key, expected_names in (
            ("2026-11-21T09:00:00+09:00", FilterKey.TEXT_CONTAINED, first_second),
            ("2026-11-21T00:00Z", FilterKey.TEXT_CONTAINED, first_second),
            ("2026-11-21T00:00:00.000Z", FilterKey.TEXT_CONTAINED, first_second),
            ("2026-11-21T00:00:00.123Z", FilterKey.TEXT_CONTAINED, first_second),
            (
                "2026-11-21T00:00:00.123Z",
                FilterKey.TEXT_NOT_CONTAINED,
                ["before", *next_second, "after", "later"],
            ),
            (
                ">2026-11-21T00:00:00.123Z",
                FilterKey.TEXT_CONTAINED,
                [*next_second, "after", "later"],
            ),
            ("<2026-11-21T00:00:00.123Z", FilterKey.TEXT_CONTAINED, ["before"]),
            (interval, FilterKey.TEXT_CONTAINED, two_seconds),
            (interval, FilterKey.TEXT_NOT_CONTAINED, ["before", "after", "later"]),
            (
                "2026-11-21T00:00:00.999Z~2026-11-21T09:00:00.123+09:00",
                FilterKey.TEXT_CONTAINED,
                first_second,
            ),
            ("2026/11/21", FilterKey.TEXT_CONTAINED, [*two_seconds, "after", "later"]),
            (
                "2026-11-21T00:00:01.999Z~2026-11-21",
                FilterKey.TEXT_CONTAINED,
                [*next_second, "after", "later"],
            ),
        ):
            with self.subTest(keyword=keyword, filter_key=filter_key):
                resp = self._post_advanced_search(
                    {
                        "entities": [self.entity.id],
                        "attrinfo": [
                            {"name": "datetime", "keyword": keyword, "filter_key": filter_key}
                        ],
                    }
                )
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    {
                        row["entry"]["name"]: datetime.fromisoformat(
                            row["attrs"]["datetime"]["value"]["as_string"]
                        )
                        for row in resp.json()["values"]
                    },
                    {name: datetime.fromisoformat(timestamps[name]) for name in expected_names},
                )

    def test_advanced_search_datetime_keyword_in_text(self):
        keyword = "2026-11-21T00:00:00.123Z"
        self.add_entry(self.user, "match", self.entity, values={"val": f"recorded at {keyword}"})
        self.add_entry(
            self.user, "other", self.entity, values={"val": "recorded at 2026-11-21T00:00:00.999Z"}
        )
        for filter_key, expected in (
            (FilterKey.TEXT_CONTAINED, "match"),
            (FilterKey.TEXT_NOT_CONTAINED, "other"),
        ):
            with self.subTest(filter_key=filter_key):
                resp = self._post_advanced_search(
                    {
                        "entities": [self.entity.id],
                        "attrinfo": [{"name": "val", "keyword": keyword, "filter_key": filter_key}],
                    }
                )
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    [row["entry"]["name"] for row in resp.json()["values"]], [expected]
                )

    def test_advanced_search_includes_attributes_added_after_indexing(self):
        entry = self.add_entry(self.user, "indexed-entry", self.entity, values={"val": "indexed"})
        for name, attr_type in (
            ("new_boolean", AttrType.BOOLEAN),
            ("new_named_object", AttrType.NAMED_OBJECT),
        ):
            EntityAttr.objects.create(
                name=name, type=attr_type, parent_entity=self.entity, created_user=self.user
            )

        for is_output_all in (False, True):
            with self.subTest(is_output_all=is_output_all):
                resp = self._post_advanced_search(
                    {
                        "entities": [self.entity.id],
                        "attrinfo": [{"name": "val"}, {"name": "new_boolean"}],
                        "is_output_all": is_output_all,
                    }
                )
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                (row,) = resp.json()["values"]
                self.assertEqual(row["entry"]["id"], entry.id)
                self.assertEqual(row["attrs"]["val"]["value"], {"as_string": "indexed"})
                self.assertEqual(
                    row["attrs"]["new_boolean"],
                    {"type": AttrType.BOOLEAN, "is_readable": True, "value": None},
                )
                if is_output_all:
                    self.assertEqual(
                        row["attrs"]["new_named_object"],
                        {"type": AttrType.NAMED_OBJECT, "is_readable": True, "value": None},
                    )
                else:
                    self.assertNotIn("new_named_object", row["attrs"])

    def _seed_sort_entries(self):
        """Create three entries with distinct values across string/object/date attrs.

        Entry names intentionally do NOT line up with the attribute-value order
        so a name-based default sort would not accidentally pass the assertions.
        """
        ref_a = self.add_entry(self.user, "ref-a", self.ref_entity)
        ref_m = self.add_entry(self.user, "ref-m", self.ref_entity)
        ref_z = self.add_entry(self.user, "ref-z", self.ref_entity)

        # name → (val, ref, date)
        rows = [
            ("Cherry", "banana", ref_m.id, "2020-05-05"),
            ("Apple", "apple", ref_z.id, "2019-01-01"),
            ("Bravo", "cherry", ref_a.id, "2021-12-31"),
        ]
        entries = []
        for entry_name, val, ref_id, date in rows:
            entries.append(
                self.add_entry(
                    self.user,
                    entry_name,
                    self.entity,
                    values={"val": val, "ref": ref_id, "date": date},
                )
            )
        return entries

    def test_advanced_search_sort_by_string_asc_desc(self):
        self._seed_sort_entries()

        # asc: apple < banana < cherry
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "val"}],
                "sort": {"target_attrname": "val", "order": "asc"},
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [v["entry"]["name"] for v in resp.json()["values"]],
            ["Apple", "Cherry", "Bravo"],
        )

        # desc: cherry > banana > apple
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "val"}],
                "sort": {"target_attrname": "val", "order": "desc"},
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [v["entry"]["name"] for v in resp.json()["values"]],
            ["Bravo", "Cherry", "Apple"],
        )

    def test_advanced_search_sort_by_object_display_name(self):
        self._seed_sort_entries()
        # ref display name ordering: ref-a < ref-m < ref-z
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "ref"}],
                "sort": {"target_attrname": "ref", "order": "asc"},
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [v["entry"]["name"] for v in resp.json()["values"]],
            ["Bravo", "Cherry", "Apple"],
        )

    def test_advanced_search_sort_by_date(self):
        self._seed_sort_entries()
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "date"}],
                "sort": {"target_attrname": "date", "order": "asc"},
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [v["entry"]["name"] for v in resp.json()["values"]],
            ["Apple", "Cherry", "Bravo"],
        )

    def test_advanced_search_sort_by_entry_name(self):
        self._seed_sort_entries()
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "val"}],
                "sort": {"target_attrname": "__entry_name__", "order": "desc"},
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [v["entry"]["name"] for v in resp.json()["values"]],
            ["Cherry", "Bravo", "Apple"],
        )

    def test_advanced_search_sort_default_unchanged(self):
        self._seed_sort_entries()
        # Without sort: entry name ascending (existing behavior)
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "val"}],
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [v["entry"]["name"] for v in resp.json()["values"]],
            ["Apple", "Bravo", "Cherry"],
        )

    def test_advanced_search_sort_target_not_in_attrinfo(self):
        self._seed_sort_entries()
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "val"}],
                "sort": {"target_attrname": "date", "order": "asc"},
            }
        )
        self.assertEqual(resp.status_code, 400)

    def test_advanced_search_sort_unsortable_types(self):
        self._seed_sort_entries()
        # NUMBER / BOOLEAN / NAMED_OBJECT / ARRAY_STRING all reject.
        for attrname in ["num", "bool", "name", "vals"]:
            with self.subTest(attrname=attrname):
                resp = self._post_advanced_search(
                    {
                        "entities": [self.entity.id],
                        "attrinfo": [{"name": attrname}],
                        "sort": {"target_attrname": attrname, "order": "asc"},
                    }
                )
                self.assertEqual(resp.status_code, 400)

    def test_advanced_search_sort_unknown_attrname(self):
        self._seed_sort_entries()
        resp = self._post_advanced_search(
            {
                "entities": [self.entity.id],
                "attrinfo": [{"name": "no_such_attr"}],
                "sort": {"target_attrname": "no_such_attr", "order": "asc"},
            }
        )
        self.assertEqual(resp.status_code, 400)
