import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from skillut.web.app import create_app


class WebExecutionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        data_dir = patch('skillut.core.service.DATA_DIR', str(root))
        data_dir.start()
        self.addCleanup(data_dir.stop)
        with patch('skillut.core.service.SKILLS_DIR', str(root / 'skills')), \
             patch('skillut.core.service.build_gitstore') as gitstore:
            gitstore.return_value.enabled = False
            self.app = create_app(database_uri=f'sqlite:///{root}/test.db')
        self.app.config.update(TESTING=True, LOGIN_DISABLED=True)
        self.client = self.app.test_client()
        self.jobs = self.app.extensions['jobs']
        self.store = self.jobs.service.store
        path = Path(__file__).resolve().parents[1] / 'contracts/etl-executing-dev-solutions.yaml'
        with self.app.app_context():
            self.sid = self.store.upsert_skill(yaml.safe_load(path.read_text()))
            self.store.add_case(self.sid, dict(case_id='C-13#1', template='C-13',
                                               name='test', assertion='test', payload={}))

    def submit(self, mode):
        response = self.client.post(f'/skills/{self.sid}/run',
                                    data=dict(case_keys='C-13#1', mode=mode))
        self.assertEqual(response.status_code, 302)
        eid = int(response.location.split('/')[-1])
        deadline = time.monotonic() + 5
        while self.jobs.is_running(eid) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.jobs.is_running(eid))
        self.assertEqual(self.client.get(response.location).status_code, 200)
        with self.app.app_context():
            return self.store.get_execution(eid)

    def test_background_run(self):
        result = self.submit('dry-run')
        self.assertEqual(result['status'], 'done', result.get('error'))
        self.assertEqual([c['case_id'] for c in result['results']], ['C-13#1'])

    def test_background_error(self):
        with patch.object(self.jobs.service, 'run_test', side_effect=ValueError('test error')):
            result = self.submit('dry-run')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'test error')

    def test_execute_without_review_or_write_permission(self):
        with self.app.app_context():
            contract = self.store.get_skill(self.sid)['contract']
            contract['reviewed'] = False
            self.store.upsert_skill(contract)
        with patch('skillut.core.service.build_runner') as runner:
            result = self.submit('execute')
            self.assertFalse(runner.return_value.method_calls)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('评审', result['error'])
        self.assertIn('写类授权', result['error'])
        with self.app.app_context():
            self.assertTrue(self.store.get_log_lines(result['id']))

    def test_api_submission(self):
        response = self.client.post('/api/executions', json=dict(
            skill_id=self.sid, case_keys=['C-13#1'], mode='dry-run'))
        self.assertEqual(response.status_code, 200)
        eid = response.json['exec_id']
        deadline = time.monotonic() + 5
        while self.jobs.is_running(eid) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.client.get(f'/api/executions/{eid}/status').json['status'], 'done')

    def test_review_blocked_write_and_start_new_run(self):
        with patch('skillut.core.service.build_runner'):
            old = self.submit('execute')
        url = f"/executions/{old['id']}/review-run"
        with self.client.session_transaction() as session:
            token = session['review_token']
        form = dict(token=token, reviewed='on', allow_write='on', basis='测试环境基线加余量')
        with patch.object(self.jobs, 'submit', return_value=123) as submit:
            for key in form:
                self.assertIn(self.client.post(url, data={**form, key: ''}).status_code, (400, 403))
            submit.assert_not_called()
            response = self.client.post(url, data=form)
            self.assertEqual(response.location, '/executions/123')
            self.assertEqual(self.client.post(url, data=form).status_code, 409)
            submit.assert_called_once()
            self.assertEqual(submit.call_args.kwargs['case_keys'], ['C-13#1'])
            self.assertTrue(submit.call_args.kwargs['allow_write'])
        with self.app.app_context():
            self.assertEqual(self.store.get_execution(old['id'])['status'], 'blocked')
            self.assertEqual(len(self.store.list_cases(self.sid)), 1)
            self.assertTrue(self.store.get_skill(self.sid)['contract']['reviewed'])
