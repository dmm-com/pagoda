import csv
import io
import json
from unittest.mock import Mock, patch

from airone.lib.elasticsearch import FilterKey
from airone.lib.test import load_export_payload
from airone.lib.types import AttrType
from common.lib.import_detector import ImportType
from entity.models import EntityAttr
from entry import tasks
from entry.tests.api.test_api_v2 import BaseViewTest
from job.models import Job


class ViewTest(BaseViewTest):
    def setUp(self):
        super(ViewTest, self).setUp()

        # create Items to be search by join_attrs parameter
        ref_entries = [
            self.add_entry(
                self.user,
                "RefEntry-%s" % i,
                self.ref_entity,
                values={
                    "val": "hoge-%s" % i if i % 2 == 0 else "",
                    "ref": self.ref_entry.id,
                    "name": {"name": "abcd-%s" % i, "id": self.ref_entry.id},
                },
            )
            for i in range(2)
        ]

        # create Items that are search by ordinary processing
        for index, (val, ref_id, refs) in enumerate(
            [
                ("foo", ref_entries[0].id, []),
                ("bar", ref_entries[0].id, []),
                ("baz", ref_entries[1].id, []),
                ("qux", None, ref_entries),
            ]
        ):
            self.add_entry(
                self.user,
                "Entry%s" % index,
                self.entity,
                values={
                    "val": val,
                    "ref": ref_id,
                    "name": {"name": "fuga", "id": ref_id},
                    "refs": [r.id for r in refs],
                    "names": [{"name": "fuga-%s" % index, "id": r.id} for r in refs],
                },
            )

    def test_join_attr_for_array_object(self):
        params = {
            "entities": [self.entity.id],
            "attrinfo": [
                {
                    "name": "refs",
                }
            ],
            "join_attrs": [
                {
                    "name": "refs",
                    "attrinfo": [
                        {"name": "val"},
                    ],
                },
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(resp.json()["count"], 4)
        self.assertEqual(len(resp.json()["values"]), 4)
        for result in resp.json()["values"]:
            expected = ["hoge-0", ""] if result["entry"]["name"] == "Entry3" else []
            self.assertEqual(
                [
                    attr["value"]["as_string"]
                    for attr in result["joined_attrs"]["refs.val"]["values"]
                ],
                expected,
            )
            self.assertEqual(
                len(result["attrs"]["refs"]["value"]["as_array_object"]), len(expected)
            )

    def test_join_attr_for_array_named_object(self):
        params = {
            "entities": [self.entity.id],
            "attrinfo": [{"name": "names"}],
            "join_attrs": [{"name": "names", "attrinfo": [{"name": "val"}]}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["values"]), 4)
        for result in resp.json()["values"]:
            expected = ["hoge-0", ""] if result["entry"]["name"] == "Entry3" else []
            self.assertEqual(
                [
                    attr["value"]["as_string"]
                    for attr in result["joined_attrs"]["names.val"]["values"]
                ],
                expected,
            )

    def test_array_join_filter_preserves_source_slots(self):
        params = {
            "entities": [self.entity.id],
            "attrinfo": [{"name": "refs"}],
            "join_attrs": [{"name": "refs", "attrinfo": [{"name": "val", "keyword": "hoge"}]}],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)
        result = resp.json()["values"][0]
        self.assertEqual(result["entry"]["name"], "Entry3")
        self.assertEqual(len(result["attrs"]["refs"]["value"]["as_array_object"]), 2)
        self.assertEqual(
            [attr["value"]["as_string"] for attr in result["joined_attrs"]["refs.val"]["values"]],
            ["hoge-0", ""],
        )

    def test_multiple_array_joins_do_not_multiply_rows(self):
        params = {
            "entities": [self.entity.id],
            "attrinfo": [{"name": "refs"}, {"name": "names"}],
            "join_attrs": [
                {"name": name, "attrinfo": [{"name": "val"}]} for name in ["refs", "names"]
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["values"]), 4)
        result = next(r for r in resp.json()["values"] if r["entry"]["name"] == "Entry3")
        self.assertEqual(
            result["joined_attrs"]["refs.val"]["values"],
            result["joined_attrs"]["names.val"]["values"],
        )
        self.assertEqual(len(result["joined_attrs"]["refs.val"]["values"]), 2)

    def test_array_join_pagination_keeps_parent_and_all_values_together(self):
        params = {
            "entities": [self.entity.id],
            "attrinfo": [{"name": "refs"}],
            "join_attrs": [{"name": "refs", "attrinfo": [{"name": "val"}]}],
            "entry_limit": 1,
            "entry_offset": 3,
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(resp.json()["total_count"], 4)
        self.assertEqual(len(resp.json()["values"][0]["joined_attrs"]["refs.val"]["values"]), 2)

    def test_basic_join_attr_feature(self):
        # send request to search Entries with join_attrs
        params = {
            "entities": [self.entity.id],
            "attrinfo": [
                {"name": "val"},
                {"name": "ref"},
                {"name": "name"},
            ],
            "join_attrs": [
                {
                    "name": "ref",
                    "attrinfo": [
                        {"name": "val"},
                        {"name": "ref"},
                        {"name": "name"},
                    ],
                },
                {
                    "name": "name",
                    "attrinfo": [
                        {"name": "val"},
                        {"name": "ref"},
                        {"name": "name"},
                    ],
                },
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)

        # prepare comparison data with returned result
        REF_DATA = {"id": self.ref_entry.id, "name": self.ref_entry.name}
        expected_results = [
            (
                "Entry0",
                {
                    "ref.val": {"as_string": "hoge-0"},
                    "ref.ref": {"as_object": REF_DATA},
                    "ref.name": {"as_named_object": {"name": "abcd-0", "object": REF_DATA}},
                    "name.val": {"as_string": "hoge-0"},
                    "name.ref": {"as_object": REF_DATA},
                    "name.name": {"as_named_object": {"name": "abcd-0", "object": REF_DATA}},
                },
            ),
            (
                "Entry1",
                {
                    "ref.val": {"as_string": "hoge-0"},
                    "ref.ref": {"as_object": REF_DATA},
                    "ref.name": {"as_named_object": {"name": "abcd-0", "object": REF_DATA}},
                    "name.val": {"as_string": "hoge-0"},
                    "name.ref": {"as_object": REF_DATA},
                    "name.name": {"as_named_object": {"name": "abcd-0", "object": REF_DATA}},
                },
            ),
            (
                "Entry2",
                {
                    "ref.val": {"as_string": ""},
                    "ref.ref": {"as_object": REF_DATA},
                    "ref.name": {"as_named_object": {"name": "abcd-1", "object": REF_DATA}},
                    "name.val": {"as_string": ""},
                    "name.ref": {"as_object": REF_DATA},
                    "name.name": {"as_named_object": {"name": "abcd-1", "object": REF_DATA}},
                },
            ),
            (
                "Entry3",
                {
                    "ref.val": {"as_string": ""},
                    "ref.ref": {"as_string": ""},
                    "ref.name": {"as_string": ""},
                    "name.val": {"as_string": ""},
                    "name.ref": {"as_string": ""},
                    "name.name": {"as_string": ""},
                },
            ),
        ]

        # check returned processing has expected values
        for index, result in enumerate(resp.json()["values"]):
            (e_name, e_attrinfo) = expected_results[index]
            self.assertEqual(result["entry"]["name"], e_name)

            for attrname, attrvalue in e_attrinfo.items():
                self.assertEqual(result["attrs"][attrname]["value"], attrvalue)

    def test_join_attr_with_keyword(self):
        # This sends request with keyword in join_attrs parameter and
        # confirms filter processing works with its filter parameter of attrinfo
        params = {
            "entities": [self.entity.id],
            "attrinfo": [
                {"name": "val", "keyword": "bar"},
                {"name": "ref"},
            ],
            "join_attrs": [
                {
                    "name": "ref",
                    "attrinfo": [
                        {"name": "val", "keyword": "hoge-0"},
                    ],
                },
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["entry"]["name"] for x in resp.json()["values"]], ["Entry1"])

        # This sends request with join_attrs that have filter_key to get empty Items
        params = {
            "entities": [self.entity.id],
            "attrinfo": [{"name": "ref"}],
            "join_attrs": [
                {
                    "name": "ref",
                    "attrinfo": [
                        {"name": "val", "filter_key": FilterKey.EMPTY},
                    ],
                },
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["entry"]["name"] for x in resp.json()["values"]], ["Entry2"])
        self.assertEqual(
            [x["attrs"]["ref.val"]["value"] for x in resp.json()["values"]], [{"as_string": ""}]
        )

        # This sends request with join_attrs that have filter_key to get non-empty Items
        params = {
            "entities": [self.entity.id],
            "attrinfo": [{"name": "ref"}],
            "join_attrs": [
                {
                    "name": "ref",
                    "attrinfo": [
                        {"name": "val", "filter_key": FilterKey.NON_EMPTY},
                    ],
                },
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["entry"]["name"] for x in resp.json()["values"]], ["Entry0", "Entry1"])
        self.assertEqual(
            [x["attrs"]["ref.val"]["value"] for x in resp.json()["values"]],
            [
                {"as_string": "hoge-0"},
                {"as_string": "hoge-0"},
            ],
        )

    def test_join_attr_keeps_fetching_until_page_is_full(self):
        """Join filtering must fill a 100-row page from later ES candidate pages."""
        ref_entity = self.create_entity(
            self.user, "Paging targets", attrs=[{"name": "val", "type": AttrType.STRING}]
        )
        source_entity = self.create_entity(
            self.user,
            "Paging sources",
            attrs=[{"name": "ref", "type": AttrType.OBJECT, "ref": ref_entity}],
        )
        non_matching_ref = self.add_entry(self.user, "non-matching", ref_entity)
        matching_ref = self.add_entry(self.user, "matching", ref_entity, values={"val": "matched"})

        for i in range(110):
            ref_entry = non_matching_ref if i < 10 else matching_ref
            self.add_entry(
                self.user,
                f"entry-{i:03d}",
                source_entity,
                values={"ref": ref_entry.id},
            )

        params = {
            "entities": [source_entity.id],
            "attrinfo": [{"name": "ref"}],
            "entry_limit": 100,
            "join_attrs": [
                {
                    "name": "ref",
                    "attrinfo": [
                        {"name": "val", "keyword": "matched"},
                    ],
                }
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 100)
        self.assertEqual(resp.json()["total_count"], 100)
        self.assertEqual(len(resp.json()["values"]), 100)
        self.assertTrue(
            all(
                result["attrs"]["ref.val"]["value"] == {"as_string": "matched"}
                for result in resp.json()["values"]
            )
        )

    def test_join_attr_add_attribute_case(self):
        # Added new attribute
        new_attr = EntityAttr.objects.create(
            name="new_attr",
            type=AttrType.OBJECT,
            parent_entity=self.entity,
            created_user=self.user,
        )
        new_attr.add_referral(self.ref_entity)
        self.entity.attrs.add(new_attr)

        # Creates an entry with the new attributes.
        # old entry does not have the new attributes.
        self.add_entry(
            self.user,
            "NewEntry",
            self.entity,
            {"new_attr": self.ref_entry.id},
        )

        params = {
            "entities": [self.entity.id],
            "attrinfo": [
                {"name": "val"},
                {"name": "new_attr"},
            ],
            "join_attrs": [
                {
                    "name": "new_attr",
                    "attrinfo": [{"name": "val"}],
                },
            ],
        }
        resp = self.client.post(
            "/entry/api/v2/advanced_search/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["total_count"], 5)

    @patch(
        "entry.tasks.export_search_result_v2.delay",
        Mock(side_effect=tasks.export_search_result_v2),
    )
    def test_post_export_with_join_attrs(self):
        user = self.guest_login("guest2")

        # create model and items that are reffered by other items.
        model_devil = self.create_entity(
            user,
            "Devil",
            attrs=[
                {"name": "ability", "type": AttrType.STRING},
            ],
        )
        item_devils = {
            name: self.add_entry(user, name, model_devil, values={"ability": ability})
            for (name, ability) in [
                ("chaincaw", "Immotal"),
                ("blood", "Half-Immotal"),
            ]
        }

        # create model and items that refer to the above items.
        model_member = self.create_entity(
            user,
            "Member",
            attrs=[
                {"name": "age", "type": AttrType.STRING},
                {"name": "devil", "type": AttrType.OBJECT, "ref": model_devil.id},
            ],
        )
        {
            name: self.add_entry(user, name, model_member, values={"devil": devil, "age": age})
            for (name, age, devil) in [
                ("Denji", "17", item_devils["chaincaw"].id),
                ("Power", "19", item_devils["blood"].id),
                ("Kishibe", "51", None),
            ]
        }

        # This filters both age and ability.
        export_params = {
            "export_style": "csv",
            "attrinfo": [
                {"name": "age", "filter_key": 3, "keyword": "1"},
                {"name": "devil", "filter_key": 0, "keyword": ""},
            ],
            "entities": [model_member.id],
            "has_referral": False,
            "is_all_entities": False,
            "join_attrs": [
                {
                    "name": "devil",
                    "attrinfo": [
                        {
                            "name": "ability",
                            "keyword": "Half",
                        }
                    ],
                }
            ],
        }

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(export_params),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

        csv_contents = [x for x in Job.objects.last().get_cache().splitlines() if x]
        # check header contents
        self.assertEqual(csv_contents[0], "Name,age,devil,ability")

        # check data contents, both age and ability are filtered,
        # so only Power matches the condition.
        self.assertEqual(csv_contents[1], "Power,19,blood,Half-Immotal")

    @patch(
        "entry.tasks.export_search_result_v2.delay",
        Mock(side_effect=tasks.export_search_result_v2),
    )
    def test_array_join_csv_layouts_and_yaml_export(self):
        user = self.admin_login()
        ip_entity = self.create_entity(
            user,
            "IP",
            attrs=[
                {"name": "Network", "type": AttrType.STRING},
                {"name": "Aliases", "type": AttrType.ARRAY_STRING},
            ],
        )
        pairs = [
            ("172.27.24.100", "172.27.16.0/20"),
            ("172.27.163.32", "172.27.163.0/24"),
            ("172.27.164.32", "172.27.164.0/24"),
        ]
        aliases = {ip: [f"ip-{i}-primary", f"ip-{i}-secondary"] for i, (ip, _) in enumerate(pairs)}
        ips = [
            self.add_entry(user, ip, ip_entity, values={"Network": network, "Aliases": aliases[ip]})
            for ip, network in pairs
        ]
        for attr_type in [AttrType.ARRAY_OBJECT, AttrType.ARRAY_NAMED_OBJECT]:
            with self.subTest(attr_type=attr_type):
                vm_entity = self.create_entity(
                    user,
                    f"VM-{attr_type}",
                    attrs=[{"name": "IP Addresses", "type": attr_type, "ref": ip_entity.id}],
                )
                source_values = (
                    [ip.id for ip in ips]
                    if attr_type == AttrType.ARRAY_OBJECT
                    else [{"name": f"nic-{i}", "id": ip.id} for i, ip in enumerate(ips)]
                )
                self.add_entry(user, "vm7264", vm_entity, values={"IP Addresses": source_values})
                self.add_entry(user, "empty", vm_entity, values={"IP Addresses": []})
                for style, layout in [
                    ("csv", {}),
                    ("csv", {"split_array_values": False}),
                    ("yaml", {}),
                ]:
                    grouped = layout.get("split_array_values") is False
                    for keyword in ["", "164"]:
                        with self.subTest(style=style, grouped=grouped, keyword=keyword):
                            response = self.client.post(
                                "/entry/api/v2/advanced_search_result_export/",
                                json.dumps(
                                    {
                                        "entities": [vm_entity.id],
                                        "attrinfo": [{"name": "IP Addresses"}],
                                        "join_attrs": [
                                            {
                                                "name": "IP Addresses",
                                                "attrinfo": [
                                                    {"name": "Network", "keyword": keyword},
                                                    {"name": "Aliases"},
                                                ],
                                            }
                                        ],
                                        "export_style": style,
                                        **layout,
                                    }
                                ),
                                "application/json",
                            )
                            self.assertEqual(response.status_code, 200)
                            job = Job.objects.latest("id")
                            expected = [pair for pair in pairs if keyword in pair[1]]
                            if style == "csv":
                                download = self.client.get(f"/job/api/v2/{job.id}/download")
                                self.assertEqual(download.status_code, 200)
                                rows = list(csv.reader(io.StringIO(download.content.decode())))
                                self.assertEqual(
                                    rows[0], ["Name", "IP Addresses", "Network", "Aliases"]
                                )
                                vm_rows = [row for row in rows[1:] if row[0] == "vm7264"]
                                source_cells = {
                                    ip: ip
                                    if attr_type == AttrType.ARRAY_OBJECT
                                    else f"nic-{i}: {ip}"
                                    for i, (ip, _) in enumerate(pairs)
                                }
                                if grouped:
                                    expected_rows = [
                                        [
                                            "vm7264",
                                            "\n".join(source_cells.values()),
                                            "\n".join(network for _, network in expected),
                                            "\n".join(
                                                alias for ip, _ in expected for alias in aliases[ip]
                                            ),
                                        ]
                                    ]
                                else:
                                    expected_rows = [
                                        [
                                            "vm7264",
                                            source_cells[ip],
                                            network,
                                            "\n".join(aliases[ip]),
                                        ]
                                        for ip, network in expected
                                    ]
                                self.assertCountEqual(vm_rows, expected_rows)
                                empty_rows = [row for row in rows[1:] if row[0] == "empty"]
                                self.assertEqual(
                                    empty_rows, [] if keyword else [["empty", "", "", ""]]
                                )
                            else:
                                payload = load_export_payload(job.get_cache(), ImportType.ENTRY)
                                entries = payload[0]["entries"]
                                vm_rows = [row for row in entries if row["name"] == "vm7264"]
                                # YAML keeps the original full source array on every
                                # joined row and does not add joined attributes.
                                self.assertEqual(len(vm_rows), len(expected))
                                expected_sources = [
                                    {"entity": "IP", "name": ip}
                                    if attr_type == AttrType.ARRAY_OBJECT
                                    else {f"nic-{i}": {"entity": "IP", "name": ip}}
                                    for i, (ip, _) in enumerate(pairs)
                                ]
                                for row in vm_rows:
                                    self.assertEqual(
                                        row["attrs"],
                                        [{"name": "IP Addresses", "value": expected_sources}],
                                    )
                                empty_rows = [row for row in entries if row["name"] == "empty"]
                                self.assertEqual(len(empty_rows), 0 if keyword else 1)
