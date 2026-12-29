import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skillut.core import service
from skillut.web import create_app


class ContractImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.object(service, 'SKILLS_DIR', str(self.root)), \
                patch.object(service, 'build_gitstore', return_value=None):
            app = create_app(database_uri='sqlite:///:memory:')
        app.config.update(TESTING=True, LOGIN_DISABLED=True)
        self.ctx = app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)
        self.svc = app.extensions['svc']

    def package(self, code, version='1'):
        (self.root / 'SKILL.md').write_text(
            f'---\nname: {code}\nmetadata:\n  version: "{version}"\n---\n# Demo')
        return str(self.root)

    def test_first_import_and_repeat(self):
        code = 'etl-clarifying-requirements'
        sid = self.svc.import_skill(self.package(code))
        c = self.svc.get_skill(sid)['contract']
        self.assertEqual((c['class'], c['risk'], c['employee']['bound']),
                         ('R', 'medium', 'cloud-request-coordi'))
        c['employee']['bound'] = 'custom'
        c['reviewed'] = False
        self.svc.update_contract(sid, c)
        before = self.svc.list_cases(sid)
        self.assertEqual(sid, self.svc.import_skill(self.package(code, '2')))
        new = self.svc.get_skill(sid)['contract']
        self.assertEqual(new, dict(c, skill_version='2'))
        self.assertEqual(before, self.svc.list_cases(sid))

    def test_old_draft_recovery(self):
        path = self.package('etl-managing-jira-issues')
        draft = self.svc._draft_contract(service.skill_parser.parse_skill(path))
        sid = self.svc.store.upsert_skill(draft, package_path=path)
        self.svc.upload_cases(sid, [dict(case_id='manual', template='C-13')])
        before = self.svc.list_cases(sid)
        self.svc.import_skill(path)
        c = self.svc.get_skill(sid)['contract']
        self.assertEqual((c['class'], c['risk'], c['employee']['bound']),
                         ('W', 'high', 'cloud-request-coordi'))
        self.assertFalse(c['reviewed'])
        self.assertEqual(before, self.svc.list_cases(sid))

    def test_unknown_skill_reports_contract_errors(self):
        sid = self.svc.import_skill(self.package('unknown-sample'))
        self.assertFalse(self.svc.get_skill(sid)['contract']['reviewed'])
        eid = self.svc.run_test(sid, mode='dry-run', execute=False)
        result = self.svc.get_execution(eid)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('契约校验', result['error'])
        self.assertIn('class', result['error'])

    def test_saved_draft_is_not_replaced(self):
        path = self.package('etl-clarifying-requirements')
        draft = self.svc._draft_contract(service.skill_parser.parse_skill(path))
        draft['employee']['bound'] = 'manual-employee'
        sid = self.svc.store.upsert_skill(draft, package_path=path)
        self.svc.import_skill(path)
        self.assertEqual(self.svc.get_skill(sid)['contract'], draft)
        self.assertTrue(any('employee.unbound' in d for d in service.harness.validate_contract(draft)))
