import json
import tempfile
import unittest
from unittest.mock import patch

from skillut.core import service
from skillut.core.store import Store
from skillut.web import create_app


class AssertionEditorTest(unittest.TestCase):
    def setUp(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(service, 'SKILLS_DIR', tmp), \
                patch.object(service, 'build_gitstore', return_value=None):
            app = create_app(database_uri='sqlite:///:memory:')
        app.config.update(TESTING=True, LOGIN_DISABLED=True)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.store = app.extensions['svc'].store
        self.client = app.test_client()
        self.sid = self.store.upsert_skill({
            'skill_code': 'example',
            'assertion_rules': {'field_contains': {'items.name': 'contract-only'}},
        })

    def test_rule_editors_are_independent(self):
        contract = self.client.get(f'/skills/{self.sid}').get_data(as_text=True)
        self.assertIn('id="field-contains-rows"', contract)
        self.assertIn('contract-only', contract)
        for template in ('C-01', 'C-02', 'C-03', 'C-09', 'C-12', 'C-13'):
            with self.subTest(template=template):
                scenario = {'name': 'demo', 'expect': {
                    'field_contains': {'$.items[*].name': ['one', 'two']},
                    'absent_keys': ['private_note'], 'fields': ['legacy'],
                }}
                cid = self.store.add_case(self.sid, {
                    'case_id': template+'#1', 'template': template, 'scenario': scenario,
                })
                route = f'/cases/{cid}/edit'
                form = self.client.get(route).get_data(as_text=True)
                self.assertIn('id="field-contains-rows"', form)
                self.assertIn('id="exp-extra"', form)
                self.assertNotIn('contract-only', form)
                response = self.client.post(route, data={
                    'name': 'edited', 'level': '必', 'scenario': json.dumps(scenario),
                })
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.store.get_case(cid)['scenario'], scenario)
        rules = self.store.get_skill(self.sid)['contract']['assertion_rules']
        self.assertEqual(rules, {'field_contains': {'items.name': 'contract-only'}})

    def test_empty_scenario_stays_absent(self):
        cid = self.store.add_case(self.sid, {'case_id': 'C-01#2', 'template': 'C-01'})
        response = self.client.post(f'/cases/{cid}/edit', data={
            'name': 'edited', 'level': '必', 'scenario': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(self.store.get_case(cid)['scenario'])
