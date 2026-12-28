import json
from unittest import mock

from rest_framework import status

from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType
from entity import tasks
from entity.models import Entity, EntityAttr, ModelRule, ModelRuleAttribute
from user.models import User

RULE_API_URL = "/entity/api/v2/rules/"
ENTITY_API_URL = "/entity/api/v2/"


class ModelRuleAPITest(AironeViewTest):
    def setUp(self):
        super().setUp()
        self.user: User = self.guest_login()

    def _post(self, url, params, method="post"):
        return getattr(self.client, method)(url, json.dumps(params), "application/json")

    def test_create_rule_with_attributes(self):
        params = {
            "name": "rule0",
            "note": "for test",
            "attributes": [
                {"name": "title", "type": AttrType.STRING, "default_value": "untitled"},
                {"name": "ref", "type": AttrType.OBJECT},
            ],
        }
        resp = self._post(RULE_API_URL, params)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

        rule = ModelRule.objects.get(name="rule0")
        self.assertEqual(rule.created_user, self.user)
        attrs = {a.name: a for a in rule.attributes.all()}
        self.assertEqual(set(attrs), {"title", "ref"})
        self.assertEqual(attrs["title"].default_value, "untitled")

    def test_update_rule_replaces_attributes(self):
        rule = ModelRule.objects.create(name="rule1", created_user=self.user)
        ModelRuleAttribute.objects.create(rule=rule, name="old", type=AttrType.STRING)

        params = {
            "name": "rule1",
            "attributes": [{"name": "new", "type": AttrType.NUMBER}],
        }
        resp = self._post(f"{RULE_API_URL}{rule.id}/", params, method="put")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list(rule.attributes.values_list("name", flat=True)),
            ["new"],
        )

    def test_attribute_order_is_saved(self):
        params = {
            "name": "ordered",
            "attributes": [
                {"name": "b", "type": AttrType.STRING},
                {"name": "a", "type": AttrType.NUMBER},
            ],
        }
        resp = self._post(RULE_API_URL, params)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        rule_id = resp.json()["id"]
        self.assertEqual([a["name"] for a in resp.json()["attributes"]], ["b", "a"])

        params["attributes"].reverse()
        resp = self._post(f"{RULE_API_URL}{rule_id}/", params, method="put")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        resp = self.client.get(f"{RULE_API_URL}{rule_id}/")
        self.assertEqual([a["name"] for a in resp.json()["attributes"]], ["a", "b"])

    def test_delete_rule_is_soft_delete(self):
        rule = ModelRule.objects.create(name="rule2", created_user=self.user)

        resp = self.client.delete(f"{RULE_API_URL}{rule.id}/")
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)

        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        self.assertEqual(self.client.get(f"{RULE_API_URL}{rule.id}/").status_code, 404)
        self.assertGreaterEqual(rule.history.count(), 2)

    def test_duplicated_rule_name_returns_400(self):
        ModelRule.objects.create(name="dup", created_user=self.user)
        resp = self._post(RULE_API_URL, {"name": "dup", "attributes": []})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_object_attribute_without_referral_is_allowed(self):
        params = {
            "name": "rule3",
            "attributes": [{"name": "ref", "type": AttrType.OBJECT}],
        }
        resp = self._post(RULE_API_URL, params)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(ModelRule.objects.filter(name="rule3").exists())

    def test_referral_in_rule_attribute_is_ignored(self):
        params = {
            "name": "rule4",
            "attributes": [{"name": "ref", "type": AttrType.OBJECT, "referral": [1]}],
        }
        resp = self._post(RULE_API_URL, params)
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("referral", resp.json()["attributes"][0])


# Run the asynchronous create / edit jobs inline, as the existing entity API tests do
@mock.patch("entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2))
@mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
class EntityWithModelRuleTest(AironeViewTest):
    def setUp(self):
        super().setUp()
        self.user: User = self.guest_login()
        self.ref_entity: Entity = self.create_entity(self.user, "ref_entity")

        self.rule_title = ModelRule.objects.create(name="title_rule", created_user=self.user)
        ModelRuleAttribute.objects.create(
            rule=self.rule_title,
            name="title",
            type=AttrType.STRING,
            default_value="default-title",
        )

        self.rule_ref = ModelRule.objects.create(name="ref_rule", created_user=self.user)
        ModelRuleAttribute.objects.create(rule=self.rule_ref, name="ref", type=AttrType.OBJECT)

    def _post_entity(self, name, attrs=None, rules=None):
        params = {"name": name, "attrs": attrs or [], "rules": rules or []}
        return self.client.post(ENTITY_API_URL, json.dumps(params), "application/json")

    def _put_entity(self, entity, params):
        return self.client.put(
            f"{ENTITY_API_URL}{entity.id}/", json.dumps(params), "application/json"
        )

    def test_create_entity_with_multiple_rules_creates_attributes(self):
        attrs = [{"name": "ref", "type": AttrType.OBJECT, "referral": [self.ref_entity.id]}]
        resp = self._post_entity(
            "entity-a", attrs=attrs, rules=[self.rule_title.id, self.rule_ref.id]
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity = Entity.objects.get(name="entity-a")
        self.assertEqual(
            set(entity.rules.values_list("id", flat=True)),
            {self.rule_title.id, self.rule_ref.id},
        )
        attrs = {a.name: a for a in EntityAttr.objects.filter(parent_entity=entity)}
        self.assertEqual(set(attrs), {"title", "ref"})
        self.assertEqual(attrs["title"].type, AttrType.STRING)
        self.assertEqual(attrs["title"].default_value, "default-title")
        self.assertEqual(
            list(attrs["ref"].referral.values_list("id", flat=True)), [self.ref_entity.id]
        )

    def test_default_value_difference_is_allowed(self):
        attrs = [{"name": "title", "type": AttrType.STRING, "default_value": "other"}]
        resp = self._post_entity("entity-b", attrs=attrs, rules=[self.rule_title.id])
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    def test_type_mismatch_returns_400(self):
        attrs = [{"name": "title", "type": AttrType.NUMBER}]
        resp = self._post_entity("entity-c", attrs=attrs, rules=[self.rule_title.id])
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Entity.objects.filter(name="entity-c").exists())

    def test_object_rule_attribute_without_attrs_entry_returns_400(self):
        resp = self._post_entity("entity-d", rules=[self.rule_ref.id])
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Entity.objects.filter(name="entity-d").exists())

    def test_object_rule_attribute_takes_referral_from_attrs(self):
        attrs = [{"name": "ref", "type": AttrType.OBJECT, "referral": [self.ref_entity.id]}]
        resp = self._post_entity("entity-i", attrs=attrs, rules=[self.rule_ref.id])
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity = Entity.objects.get(name="entity-i")
        ref_attr = EntityAttr.objects.get(parent_entity=entity, name="ref")
        self.assertEqual(list(ref_attr.referral.values_list("id", flat=True)), [self.ref_entity.id])

    def test_conflicting_rules_return_400(self):
        conflict = ModelRule.objects.create(name="conflict_rule", created_user=self.user)
        ModelRuleAttribute.objects.create(rule=conflict, name="title", type=AttrType.NUMBER)

        resp = self._post_entity("entity-e", rules=[self.rule_title.id, conflict.id])
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unknown_or_inactive_rule_returns_400(self):
        resp = self._post_entity("entity-f", rules=[999999])
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        self.rule_title.is_active = False
        self.rule_title.save()
        resp = self._post_entity("entity-g", rules=[self.rule_title.id])
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_attributes_outside_rules_are_allowed(self):
        attrs = [{"name": "extra", "type": AttrType.NUMBER}]
        resp = self._post_entity("entity-h", attrs=attrs, rules=[self.rule_title.id])
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity = Entity.objects.get(name="entity-h")
        self.assertEqual(
            set(EntityAttr.objects.filter(parent_entity=entity).values_list("name", flat=True)),
            {"title", "extra"},
        )

    def test_update_entity_applies_rules(self):
        entity = self.create_entity(self.user, "entity-i")

        resp = self._put_entity(entity, {"rules": [self.rule_title.id]})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(list(entity.rules.all()), [self.rule_title])
        self.assertTrue(EntityAttr.objects.filter(parent_entity=entity, name="title").exists())

    def test_update_entity_with_conflicting_existing_attr_returns_400(self):
        entity = self.create_entity(
            self.user,
            "entity-j",
            attrs=[{"name": "title", "type": AttrType.NUMBER}],
        )

        resp = self._put_entity(entity, {"rules": [self.rule_title.id]})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(entity.rules.exists())

    def test_rule_defined_attribute_cannot_be_deleted(self):
        resp = self._post_entity("entity-k", rules=[self.rule_title.id])
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        entity = Entity.objects.get(name="entity-k")
        attr = EntityAttr.objects.get(parent_entity=entity, name="title")

        resp = self._put_entity(entity, {"attrs": [{"id": attr.id, "is_deleted": True}]})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(EntityAttr.objects.filter(id=attr.id, is_active=True).exists())

    def test_entity_detail_lists_applied_active_rules(self):
        entity = self.create_entity(self.user, "entity-l")
        entity.rules.set([self.rule_title, self.rule_ref])
        self.rule_ref.is_active = False
        self.rule_ref.save()

        resp = self.client.get(f"{ENTITY_API_URL}{entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["rules"], [{"id": self.rule_title.id, "name": "title_rule"}])

    def _breach_flag(self, entity):
        entity.refresh_from_db()
        return (entity.status & Entity.STATUS_BREACH_OF_MODELRULE) != 0

    def _put_rule(self, rule, attributes):
        params = {"name": rule.name, "attributes": attributes}
        return self.client.put(f"{RULE_API_URL}{rule.id}/", json.dumps(params), "application/json")

    def test_rule_type_change_flags_applied_entities(self):
        entity = self.create_entity(
            self.user, "entity-m", attrs=[{"name": "title", "type": AttrType.STRING}]
        )
        entity.rules.set([self.rule_title])
        self.assertFalse(self._breach_flag(entity))

        resp = self._put_rule(self.rule_title, [{"name": "title", "type": AttrType.NUMBER}])
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(self._breach_flag(entity))

    def test_added_rule_attribute_flags_entity_until_entity_is_updated(self):
        entity = self.create_entity(
            self.user, "entity-n", attrs=[{"name": "title", "type": AttrType.STRING}]
        )
        entity.rules.set([self.rule_title])

        resp = self._put_rule(
            self.rule_title,
            [
                {"name": "title", "type": AttrType.STRING},
                {"name": "subtitle", "type": AttrType.STRING},
            ],
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(self._breach_flag(entity))

        # Saving the Entity adds the missing rule attribute and clears the flag
        resp = self._put_entity(entity, {"rules": [self.rule_title.id]})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        subtitle_attrs = EntityAttr.objects.filter(
            parent_entity=entity, name="subtitle", is_active=True
        )
        self.assertTrue(subtitle_attrs.exists())
        self.assertFalse(self._breach_flag(entity))

    def test_deleting_rule_clears_flag_of_applied_entities(self):
        entity = self.create_entity(
            self.user, "entity-o", attrs=[{"name": "title", "type": AttrType.STRING}]
        )
        entity.rules.set([self.rule_title])
        self._put_rule(self.rule_title, [{"name": "title", "type": AttrType.NUMBER}])
        self.assertTrue(self._breach_flag(entity))

        resp = self.client.delete(f"{RULE_API_URL}{self.rule_title.id}/")
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(self._breach_flag(entity))

    def test_inactive_attribute_does_not_satisfy_rule(self):
        entity = self.create_entity(
            self.user, "entity-p", attrs=[{"name": "title", "type": AttrType.STRING}]
        )
        entity.rules.set([self.rule_title])
        self.assertFalse(self._breach_flag(entity))

        EntityAttr.objects.filter(parent_entity=entity, name="title").update(is_active=False)
        entity.refresh_model_rule_breach_status()
        self.assertTrue(self._breach_flag(entity))
