import tempfile
import threading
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
        for attr in ('DATA_DIR', 'RUNS_DIR'):
            override = patch('skillut.core.service.' + attr, str(root))
            override.start()
            self.addCleanup(override.stop)
        with patch('skillut.core.service.SKILLS_DIR', str(root / 'skills')), \
             patch('skillut.core.service.build_gitstore') as gitstore:
            gitstore.return_value.enabled = False
            self.app = create_app(database_uri=f'sqlite:///{root}/test.db')
        self.app.config.update(TESTING=True, LOGIN_DISABLED=True)

        def dispose():
            from skillut.models import db
            with self.app.app_context():
                db.session.remove()
                db.engine.dispose()
        self.addCleanup(dispose)

        self.client = self.app.test_client()
        self.jobs = self.app.extensions['jobs']
        self.store = self.jobs.service.store
        path = Path(__file__).resolve().parents[1] / 'contracts/etl-executing-dev-solutions.yaml'
        with self.app.app_context():
            self.sid = self.store.upsert_skill(yaml.safe_load(path.read_text()))
            self.store.add_case(self.sid, dict(case_id='C-13#1', template='C-13',
                                               name='test', assertion='test', payload={}))

    def submit(self, mode, case_keys=None):
        response = self.client.post(f'/skills/{self.sid}/run',
                                    data=dict(case_keys=case_keys or ['C-13#1'], mode=mode))
        self.assertEqual(response.status_code, 302)
        return self.wait_for_job(int(response.location.split('/')[-1]))

    def wait_for_job(self, eid):
        deadline = time.monotonic() + 5
        while self.jobs.is_running(eid) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.jobs.is_running(eid))
        self.assertEqual(self.client.get(f'/executions/{eid}').status_code, 200)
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
        self.wait_for_job(eid)
        self.assertEqual(self.client.get(f'/api/executions/{eid}/status').json['status'], 'done')

    def test_retry_dry_run_updates_only_selected_case(self):
        with self.app.app_context():
            self.store.add_case(self.sid, dict(case_id='C-13#10', template='C-13', name='other'))
        old = self.submit('dry-run', ['C-13#1', 'C-13#10'])
        with self.app.app_context():
            first, other = self.store.list_cases(self.sid)
            self.store.update_case(first['id'], {'name': 'new name'})
            self.store.delete_case(other['id'])
        with patch('skillut.core.service.build_runner') as runner:
            response = self.client.post('/api/executions', json=dict(
                retry_of=old['id'], skill_id=self.sid, case_keys=['C-13#1'],
                mode='dry-run', runner='chat', allow_write=False))
            self.assertIn(response.status_code, (200, 202))
            new = self.wait_for_job(response.json['exec_id'])
            runner.assert_not_called()
        self.assertEqual(new['id'], old['id'])
        self.assertEqual(new['status'], 'done', new['error'])
        self.assertEqual(new['results'][0]['name'], 'new name')
        self.assertEqual(new['results'][1:], old['results'][1:])
        self.assertIn('new name', new['report_html'])
        self.assertIn('other', new['report_html'])

    def prepare_write_cases(self, tables):
        keys = [f'C-13#{i + 1}' for i in range(len(tables))] if tables else ['C-13#1', 'C-13#10']
        with self.app.app_context():
            contract = self.store.get_skill(self.sid)['contract']
            contract['reviewed'] = True
            contract['budget']['basis'] = '测试基线'
            self.store.upsert_skill(contract)
            self.store.replace_cases(self.sid, [
                dict(case_id=key, template='C-13', name=key, level='必', sources=['A'],
                     assertion='ok', payload={'arguments': {'cloud_table': tables[i]} if tables else {},
                                              'employee': 'test'},
                     scenario={'expect': {'output_selection': 'last', 'equals': {'ok': True}}})
                for i, key in enumerate(keys)])
        return keys

    def start_write_run(self, pause_at, tables=None):
        # 第一次失败，另一条通过。可在批次内或重试期间阻塞轮询。
        keys = self.prepare_write_cases(tables)
        started, release = threading.Event(), threading.Event()

        def poll(run_id, timeout):
            run_id = int(run_id)
            if run_id == pause_at:
                started.set()
                if not release.wait(5):
                    raise TimeoutError('unexpected delay')
            return dict(run_id=str(run_id), status='success', total_tokens=run_id * 10, duration_sec=1,
                        content='{"ok": false}' if run_id == 1 else '{"ok": true}')

        factory = patch('skillut.core.service.build_runner')
        runner = factory.start().return_value
        self.addCleanup(factory.stop)
        if tables:
            # 独立资源可以同时提交，用例与回放编号的对应关系不依赖线程先后。
            runner.submit.side_effect = lambda req: {'run_id': str(keys.index(req['case_id']) + 1)}
        else:
            runner.submit.side_effect = [{'run_id': str(i)} for i in range(1, len(keys) + 2)]
        runner.poll.side_effect = poll
        body = dict(skill_id=self.sid, case_keys=keys, mode='execute', runner='winnexo', allow_write=True)
        response = self.client.post('/api/executions', json=body)
        self.assertEqual(response.status_code, 200)
        eid = response.json['exec_id']
        retry = dict(body, retry_of=eid, case_keys=keys[:1])
        return eid, retry, runner, started, release

    def start_selected_batch(self, tables, path='/run', fail_once=None):
        keys = self.prepare_write_cases(tables)
        started = {key: threading.Event() for key in keys}
        release = {key: threading.Event() for key in keys}
        submissions = []

        class Runner:
            def submit(self, req):
                key = req['case_id']
                submissions.append((key, self))
                return {'run_id': key}

            def poll(self, key, timeout):
                nonlocal fail_once
                started[key].set()
                if not release[key].wait(10):
                    raise TimeoutError(key)
                if fail_once == key:
                    fail_once = None
                    raise RuntimeError('simulated error')
                return dict(run_id=key, status='success', total_tokens=10, content='{"ok":true}')

        factory = patch('skillut.core.service.build_runner', side_effect=lambda *a, **kw: Runner())
        factory.start()
        self.addCleanup(factory.stop)
        response = self.client.post(path, data=dict(
            skill_id=self.sid, case_keys=keys, mode='execute', runner='winnexo', allow_write='on'))
        self.assertEqual(response.status_code, 302)
        eid = int(response.location.split('/')[-1])

        def finish():
            for event in release.values():
                event.set()
            self.wait_for_job(eid)

        self.addCleanup(finish)
        self.assertTrue(started[keys[0]].wait(5))
        return eid, keys, submissions, started, release

    def run_pending(self, eid, key):
        response = self.client.post(f'/api/executions/{eid}/run-case', json={'case_id': key})
        self.assertEqual(response.status_code, 202, response.json)
        self.assertEqual(response.json['exec_id'], eid)

    def test_selected_cases_fill_configured_limit_and_adapt_to_changes(self):
        def save(limit):
            self.assertEqual(self.client.post('/config/retries', data={'retry_limit': limit}).status_code, 303)

        save(2)
        eid, keys, _, started, release = self.start_selected_batch(
            ['a', 'b', 'c', 'd', 'e'], path=f'/skills/{self.sid}/run')
        first, second, third, fourth, fifth = keys
        self.assertTrue(started[second].wait(5))
        self.assertFalse(started[third].is_set())
        release[second].set()
        self.assertTrue(started[third].wait(5))
        self.assertFalse(started[fourth].is_set())
        progress = self.client.get(f'/executions/{eid}/cases').json
        self.assertEqual(progress['active_count'], 2)
        self.assertEqual(progress['cases'][3]['auto_wait'], 'limit')
        save(3)
        self.assertTrue(started[fourth].wait(5))
        save(1)
        release[third].set()
        release[fourth].set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            data = self.client.get(f'/executions/{eid}/cases').json
            if data['active_count'] == 1:
                break
            time.sleep(.01)
        self.assertEqual(data['active_count'], 1)
        self.assertEqual(data['cases'][0]['status'], 'running')
        self.assertFalse(started[fifth].is_set())
        release[first].set()
        self.assertTrue(started[fifth].wait(5))
        release[fifth].set()
        self.assertEqual(self.wait_for_job(eid)['metrics']['counts']['PASS'], 5)

    def test_auto_fills_three_slots_and_manual_priority_preserves_report_order(self):
        eid, keys, submissions, started, release = self.start_selected_batch(['a', 'b', 'c', 'd', 'e'])
        first, second, third, fourth, fifth = keys
        self.assertTrue(started[second].wait(5))
        self.assertTrue(started[third].wait(5))
        self.assertEqual(len({runner for _, runner in submissions}), 3)
        url = f'/api/executions/{eid}/run-case'
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual([row['can_execute'] for row in rows], [False] * 3 + [True] * 2)
        with self.app.app_context():
            self.store.add_case(self.sid, dict(case_id='C-13#99', template='C-13'))
        for body in ({'case_id': first}, {'case_id': 'C-13#99'}, {'case_id': fourth, 'allow_write': True}):
            self.assertIn(self.client.post(url, json=body).status_code, (400, 409))
        self.run_pending(eid, fifth)
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual(sum(c['status'] == 'running' for c in rows), 3)
        self.assertEqual(rows[4]['manual_state'], 'queued')
        self.assertEqual(rows[4]['manual_wait'], 'limit')
        self.assertEqual(self.client.post(url, json={'case_id': fifth}).status_code, 409)
        release[third].set()
        self.assertTrue(started[fifth].wait(5))
        self.assertEqual(self.client.post(url, json={'case_id': third}).status_code, 409)
        self.assertFalse(started[fourth].is_set())
        for event in release.values():
            event.set()
        result = self.wait_for_job(eid)
        self.assertCountEqual([key for key, _ in submissions], keys)
        self.assertEqual([c['case_id'] for c in result['results']], keys)
        self.assertEqual(result['metrics']['counts']['PASS'], len(keys))
        self.assertEqual(result['token_total'], 10 * len(keys))
        self.assertTrue(result['report_html'])
        self.assertEqual(len(self.client.get('/api/executions').json['executions']), 1)

    def test_auto_bypasses_conflict_and_stop_only_affects_target(self):
        eid, keys, submissions, started, release = self.start_selected_batch(['orders', 'orders', 'users'])
        auto, conflict, independent = keys
        self.assertTrue(started[independent].wait(5))
        self.assertFalse(started[conflict].is_set())
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual(rows[1]['auto_wait'], 'resource')
        self.run_pending(eid, conflict)
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual(rows[1]['manual_wait'], 'resource')
        self.assertFalse(started[conflict].is_set())
        stop = self.client.post(f'/api/executions/{eid}/stop', json={'case_id': independent})
        self.assertEqual(stop.status_code, 202)
        release[independent].set()
        release[auto].set()
        self.assertTrue(started[conflict].wait(5))
        release[conflict].set()
        result = self.wait_for_job(eid)
        self.assertEqual([c['verdict'] for c in result['results']], ['PASS', 'PASS', 'SKIP'])
        self.assertEqual(result['results'][2]['block_kind'], 'user_stop')
        self.assertEqual(len(submissions), 3)

    def test_stop_all_skips_pending_manual_execution(self):
        eid, keys, submissions, started, release = self.start_selected_batch(['a', 'b', 'c', 'd', 'e'])
        for key in keys[1:3]:
            self.assertTrue(started[key].wait(5))
        self.run_pending(eid, keys[-1])
        self.assertEqual(self.client.post(f'/api/executions/{eid}/stop', json={'all': True}).status_code, 202)
        for event in release.values():
            event.set()
        result = self.wait_for_job(eid)
        self.assertEqual(result['status'], 'stopped')
        self.assertFalse(any(started[key].is_set() for key in keys[3:]))
        self.assertEqual(len(submissions), 3)
        self.assertTrue(all(c.get('block_kind') == 'user_stop' for c in result['results']))

    def test_cancel_priority_restores_order_and_never_stops_a_started_case(self):
        self.jobs.set_retry_limit(1)
        eid, keys, _, started, release = self.start_selected_batch(['a', 'b', 'c', 'd'])
        first, second, third, last = keys
        self.run_pending(eid, third)
        url = f'/api/executions/{eid}/stop'
        cancel = {'case_id': third, 'queued_only': True}
        self.assertEqual(self.client.post(url, json=cancel).status_code, 202)
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertTrue(rows[2]['can_execute'])
        self.assertNotIn('manual_state', rows[2])
        release[first].set()
        self.assertTrue(started[second].wait(5))
        self.assertFalse(started[third].is_set())
        release[second].set()
        self.assertTrue(started[third].wait(5))
        self.assertFalse(started[last].is_set())
        self.assertEqual(self.client.post(url, json=cancel).status_code, 409)
        release[third].set()
        release[last].set()
        self.assertEqual(self.wait_for_job(eid)['metrics']['counts']['PASS'], 4)

    def test_auto_manual_and_retry_share_limit_across_batches(self):
        tables = ['a', 'b', 'c', 'd', 'e']
        old, retry, _, _, _ = self.start_write_run(None, tables)
        self.wait_for_job(old)
        eid, keys, _, started, release = self.start_selected_batch(tables)
        for key in keys[1:3]:
            self.assertTrue(started[key].wait(5))
        self.run_pending(eid, keys[4])
        release[keys[2]].set()
        self.assertTrue(started[keys[4]].wait(5))
        retry['case_keys'] = [keys[3]]
        self.assertEqual(self.client.post('/api/executions', json=retry).status_code, 200)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            progress = self.client.get(f'/executions/{old}/cases').json
            if progress['cases'][3].get('retry_wait') == 'limit':
                break
            time.sleep(.01)
        self.assertEqual(progress['active_count'], 3)
        self.assertEqual(progress['cases'][3]['retry_wait'], 'limit')
        self.assertFalse(started[keys[3]].is_set())
        release[keys[1]].set()
        self.assertTrue(started[keys[3]].wait(5))
        release[keys[3]].set()
        self.assertEqual(self.wait_for_job(old)['results'][3]['runIds'], [keys[3]])
        for event in release.values():
            event.set()
        self.assertEqual(self.wait_for_job(eid)['metrics']['counts']['PASS'], len(tables))

    def test_parallel_exception_can_retry_after_result_without_restarting_batch(self):
        eid, keys, submissions, _, release = self.start_selected_batch(['a', 'b'], fail_once='C-13#2')
        release[keys[1]].set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = self.client.get(f'/executions/{eid}/cases').json['cases'][1]
            if row['status'] == 'done' and not row['retry_busy']:
                break
            time.sleep(.01)
        self.assertEqual(row['verdict'], 'ENV_BLOCKED')
        self.assertFalse(row['can_execute'])
        response = self.client.post('/api/executions', json=dict(
            retry_of=eid, skill_id=self.sid, mode='execute', runner='winnexo',
            allow_write=True, case_keys=keys[1:]))
        self.assertEqual(response.json['exec_id'], eid)
        for event in release.values():
            event.set()
        result = self.wait_for_job(eid)
        self.assertEqual(result['metrics']['counts']['PASS'], 2)
        self.assertCountEqual([key for key, _ in submissions], keys + keys[1:])
        self.assertEqual(self.client.post(f'/api/executions/{eid}/run-case',
                                          json={'case_id': keys[1]}).status_code, 409)

    def start_retries(self, tables, fail_at=None):
        eid, retry, runner, _, _ = self.start_write_run(None, tables)
        old = self.wait_for_job(eid)
        keys = [c['case_id'] for c in old['results']]
        started = [threading.Event() for _ in keys]
        release = [threading.Event() for _ in keys]

        def poll(run_id, timeout):
            i = int(run_id.split('-')[-1])
            started[i].set()
            if not release[i].wait(10):
                raise TimeoutError('重试未收到释放信号')
            if i == fail_at:
                raise RuntimeError('模拟重试异常')
            return dict(run_id=run_id, status='success', total_tokens=100 + i,
                        duration_sec=1, content='{"ok": true}')

        def finish():
            for event in release:
                event.set()
            if self.jobs.is_running(eid):
                self.wait_for_job(eid)

        self.addCleanup(finish)
        runner.submit.side_effect = lambda req: {'run_id': f"retry-{keys.index(req['case_id'])}"}
        runner.poll.side_effect = poll
        for i, key in enumerate(keys):
            response = self.client.post('/api/executions', json=dict(retry, case_keys=[key]))
            self.assertEqual(response.json.get('exec_id'), eid, response.json)
            if i == 0:
                self.assertTrue(started[0].wait(5))
        return old, started, release

    def test_parallel_retries_fill_three_slots_and_merge_out_of_order(self):
        old, started, release = self.start_retries(['a', 'b', 'c', 'd'])
        eid = old['id']
        self.assertTrue(all(event.wait(5) for event in started[:3]))
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual([c['retry_state'] for c in rows], ['running'] * 3 + ['queued'])
        self.assertEqual(rows[3]['retry_wait'], 'limit')
        self.assertFalse(started[3].is_set())
        release[1].set()
        self.assertTrue(started[3].wait(5))
        for i in (3, 2, 0):
            release[i].set()
        new = self.wait_for_job(eid)
        self.assertEqual([c['runIds'] for c in new['results']], [[f'retry-{i}'] for i in range(4)])
        self.assertEqual(new['metrics']['counts']['PASS'], 4)
        self.assertEqual(new['token_total'], 406)
        self.assertEqual(new['gates']['gates'][0]['status'], 'MET')
        logs = self.client.get(f'/api/executions/{eid}/log').json['lines']
        for i in range(4):
            self.assertIn(f'runId=retry-{i}', new['report_html'])
            self.assertTrue(any(f'runId: retry-{i}' in line for line in logs))
        self.assertEqual(len(self.client.get('/api/executions').json['executions']), 1)

    def test_retry_limit_is_persisted_and_reschedules_without_stopping(self):
        def save(limit):
            return self.client.post('/config/retries', data={'retry_limit': limit})

        self.assertEqual(self.jobs.retry_limit, 3)
        for invalid in ('0', '-1', '1.1', 'abc'):
            self.assertEqual(save(invalid).status_code, 400)
        self.assertEqual(save(1).status_code, 303)
        old, started, release = self.start_retries(['a', 'b', 'c'])
        eid = old['id']
        self.assertFalse(started[1].is_set())
        self.assertEqual(save(2).status_code, 303)
        self.assertTrue(started[1].wait(5))
        self.assertEqual(save(1).status_code, 303)
        release[0].set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            data = self.client.get(f'/executions/{eid}/cases').json
            if not data['cases'][0]['retry_busy']:
                break
            time.sleep(.01)
        self.assertEqual(data['retry_limit'], 1)
        self.assertFalse(data['cases'][0]['retry_busy'])
        self.assertFalse(started[2].is_set())
        release[1].set()
        self.assertTrue(started[2].wait(5))
        release[2].set()
        self.assertEqual(self.wait_for_job(eid)['token_total'], 303)
        self.assertIn('value="1"', self.client.get('/config').get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(self.store.get_setting('retry_limit'), 1)

    def test_conflicting_write_waits_while_unrelated_table_runs(self):
        old, started, release = self.start_retries(['ut_orders', 'ut_orders', 'ut_users'])
        eid = old['id']
        self.assertTrue(started[2].wait(5))
        rows = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual(rows[1]['retry_state'], 'queued')
        self.assertEqual(rows[1]['retry_wait'], 'resource')
        self.assertFalse(started[1].is_set())
        release[0].set()
        self.assertTrue(started[1].wait(5))
        release[1].set()
        release[2].set()
        self.assertEqual(self.wait_for_job(eid)['metrics']['counts']['PASS'], 3)

    def test_retry_limit_and_write_conflicts_span_executions(self):
        self.jobs.set_retry_limit(2)
        first, started, release = self.start_retries(['orders', 'users'])
        self.assertTrue(started[1].wait(5))
        with self.app.app_context():
            contract = self.store.get_skill(self.sid)['contract']
            other = self.store.upsert_skill(dict(contract, skill_code='other'))
            keys = ['C-13#1', 'C-13#2']
            for key, table in zip(keys, ['orders', 'products']):
                self.store.add_case(other, dict(case_id=key, template='C-13', sources=['A'],
                    name=key, assertion='ok', payload={'arguments': {'cloud_table': table}, 'employee': 'test'},
                    scenario={'expect': {'output_selection': 'last', 'equals': {'ok': True}}}))
            eid = self.store.create_execution(other, 'execute', True, keys)
            self.store.update_execution(eid, status='done', results=first['results'])
        with patch('skillut.core.service.build_runner') as factory:
            runner = factory.return_value
            runner.submit.side_effect = lambda req: {'run_id': req['case_id']}
            runner.poll.return_value = dict(status='success', content='{"ok":true}')
            for key in keys:
                response = self.client.post('/api/executions', json=dict(
                    retry_of=eid, skill_id=other, mode='execute', runner='winnexo',
                    allow_write=True, case_keys=[key]))
                self.assertEqual(response.status_code, 200)
            self.assertFalse(runner.submit.called)
            release[1].set()
            deadline = time.monotonic() + 5
            while not runner.submit.called and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual([c.args[0]['case_id'] for c in runner.submit.call_args_list], keys[1:])
            release[0].set()
            self.wait_for_job(eid)
            self.assertEqual([c.args[0]['case_id'] for c in runner.submit.call_args_list], keys[::-1])

    def test_stop_one_cancel_queued_and_continue_after_error(self):
        self.jobs.set_retry_limit(2)
        old, started, release = self.start_retries(['a', 'b', 'c', 'd'], fail_at=1)
        eid = old['id']
        self.assertTrue(started[1].wait(5))
        self.assertFalse(started[2].is_set())
        for i in (3, 0):
            stop = self.client.post(f'/api/executions/{eid}/stop', json={'case_id': old['results'][i]['case_id']})
            self.assertEqual(stop.status_code, 202)
        release[1].set()
        self.assertTrue(started[2].wait(5))
        release[0].set()
        release[2].set()
        new = self.wait_for_job(eid)
        self.assertFalse(started[3].is_set())
        self.assertEqual(new['results'][2]['runIds'], ['retry-2'])
        for i in (0, 1, 3):
            self.assertEqual(new['results'][i], old['results'][i])

    def test_stop_all_cancels_active_and_queued_retries(self):
        old, started, release = self.start_retries(['a', 'b', 'c', 'd'])
        eid = old['id']
        self.assertTrue(all(event.wait(5) for event in started[:3]))
        stop = self.client.post(f'/api/executions/{eid}/stop', json={'all': True})
        self.assertEqual(stop.status_code, 202)
        for event in release:
            event.set()
        new = self.wait_for_job(eid)
        self.assertFalse(started[3].is_set())
        self.assertEqual(new['results'], old['results'])
        self.assertEqual(new['report_html'], old['report_html'])

    def test_retry_replaces_result_in_place_and_rebuilds_report(self):
        eid, retry, runner, started, release = self.start_write_run(pause_at=3)
        old = self.wait_for_job(eid)
        self.assertEqual(old['metrics']['functional_pass_rate'], 0.5)
        self.assertEqual(old['token_total'], 30)
        url = f'/executions/{eid}/cases'
        log_url = f'/api/executions/{eid}/log'
        before = self.client.get(log_url).json['lines']
        response = self.client.post('/api/executions', json=retry)
        try:
            self.assertEqual(response.json['exec_id'], eid)
            self.assertTrue(started.wait(5))
            progress = self.client.get(url).json
            self.assertTrue(progress['running'])
            self.assertTrue(progress['cases'][0]['retry_busy'])
            self.assertEqual(progress['cases'][0]['retry_state'], 'running')
            self.assertEqual(progress['cases'][1]['verdict'], 'PASS')
            self.assertEqual(self.client.post('/api/executions', json=retry).status_code, 409)
        finally:
            release.set()
        new = self.wait_for_job(eid)
        self.assertEqual(new['status'], 'done', new['error'])
        self.assertEqual(new['case_filter_json'], old['case_filter_json'])
        self.assertEqual(new['started_at'], old['started_at'])
        self.assertEqual(new['results'][1:], old['results'][1:])
        self.assertEqual(new['results'][0]['runIds'], ['3'])
        self.assertEqual(new['metrics']['counts']['PASS'], 2)
        self.assertEqual(new['metrics']['counts']['FAIL'], 0)
        self.assertEqual(new['metrics']['functional_pass_rate'], 1)
        self.assertEqual(new['gates']['gates'][0]['status'], 'MET')
        self.assertEqual(new['token_total'], 50)
        self.assertEqual(runner.submit.call_count, 3)
        self.assertIn('runId=3', new['report_html'])
        self.assertIn('runId=2', new['report_html'])
        self.assertNotIn('runId=1', new['report_html'])
        finished = self.client.get(url).json
        self.assertFalse(finished['cases'][0]['retry_busy'])
        self.assertEqual([c['verdict'] for c in finished['cases']], ['PASS', 'PASS'])
        after = self.client.get(log_url).json['lines']
        self.assertEqual(after[:len(before)], before)
        self.assertGreater(len(after), len(before))
        self.assertEqual(len(self.client.get('/api/executions').json['executions']), 1)

    def test_retry_with_failed_assertion_replaces_prior_pass(self):
        eid, retry, runner, _, _ = self.start_write_run(pause_at=None)
        old = self.wait_for_job(eid)
        self.assertEqual(old['results'][1]['verdict'], 'PASS')
        runner.poll.side_effect = None
        runner.poll.return_value = dict(run_id='3', status='success', content='{"ok": false}')
        response = self.client.post('/api/executions', json=dict(retry, case_keys=['C-13#10']))
        self.assertEqual(response.json['exec_id'], eid)
        new = self.wait_for_job(eid)
        self.assertEqual(new['results'][0], old['results'][0])
        self.assertEqual(new['results'][1]['verdict'], 'FAIL')
        self.assertEqual(new['metrics']['counts']['FAIL'], 2)
        self.assertEqual(new['metrics']['functional_pass_rate'], 0)

    def test_retry_during_run_needs_write_permission_and_waits_for_batch(self):
        eid, retry, runner, started, release = self.start_write_run(pause_at=2)
        try:
            self.assertTrue(started.wait(5))
            for change in ({'allow_write': False}, {'allow_write': 'true'},
                           {'case_keys': ['C-13#10']}, {'runner': 'chat'}):
                response = self.client.post('/api/executions', json=dict(retry, **change))
                self.assertIn(response.status_code, (400, 409))
            response = self.client.post('/api/executions', json=retry)
            self.assertEqual(response.json['exec_id'], eid)
            self.assertEqual(self.client.post('/api/executions', json=retry).status_code, 409)
            queued = self.client.get(f'/executions/{eid}/cases').json['cases'][0]
            self.assertTrue(queued['retry_busy'])
            self.assertEqual(queued['retry_state'], 'queued')
            self.assertEqual(queued['retry_wait'], 'batch')
            self.assertEqual(runner.submit.call_count, 2)
        finally:
            release.set()
        result = self.wait_for_job(eid)
        self.assertEqual([call.args[0]['case_id'] for call in runner.submit.call_args_list],
                         ['C-13#1', 'C-13#10', 'C-13#1'])
        self.assertEqual([c['runIds'] for c in result['results']], [['3'], ['2']])
        self.assertEqual(result['metrics']['counts']['PASS'], 2)
        self.assertEqual(len(self.client.get('/api/executions').json['executions']), 1)

    def test_stopped_retry_preserves_previous_result_and_report(self):
        eid, retry, _, started, release = self.start_write_run(pause_at=3)
        old = self.wait_for_job(eid)
        try:
            response = self.client.post('/api/executions', json=dict(retry, case_keys=['C-13#10']))
            self.assertEqual(response.json['exec_id'], eid)
            self.assertTrue(started.wait(5))
            stop = self.client.post(f'/api/executions/{eid}/stop', json={'case_id': 'C-13#10'})
            self.assertEqual(stop.status_code, 202)
        finally:
            release.set()
        new = self.wait_for_job(eid)
        for field in ('results', 'report_html', 'metrics', 'gates', 'token_total', 'duration_total'):
            self.assertEqual(new[field], old[field], field)
        cases = self.client.get(f'/executions/{eid}/cases').json['cases']
        self.assertEqual(cases[1]['verdict'], 'PASS')
        self.assertFalse(cases[1]['retry_busy'])

    def test_stop_after_judgement_before_publish_keeps_original(self):
        eid, retry, _, _, _ = self.start_write_run(pause_at=None)
        old = self.wait_for_job(eid)
        stopped = threading.Event()

        def stop_on_verdict(line):
            if line.startswith('◀ C-13#1 ') and self.jobs.stop(eid, 'C-13#1'):
                stopped.set()

        with patch('harness.progress', side_effect=stop_on_verdict):
            self.assertEqual(self.client.post('/api/executions', json=retry).status_code, 200)
            new = self.wait_for_job(eid)
        self.assertTrue(stopped.is_set())
        self.assertEqual(new['status'], old['status'])
        self.assertEqual(new['results'], old['results'])
        self.assertEqual(new['report_html'], old['report_html'])

    def test_stop_all_cancels_queued_retry(self):
        eid, retry, runner, started, release = self.start_write_run(pause_at=2)
        try:
            self.assertTrue(started.wait(5))
            response = self.client.post('/api/executions', json=retry)
            self.assertEqual(response.json['exec_id'], eid)
            stop = self.client.post(f'/api/executions/{eid}/stop', json={'all': True})
            self.assertEqual(stop.status_code, 202)
        finally:
            release.set()
        result = self.wait_for_job(eid)
        self.assertEqual(result['status'], 'stopped')
        self.assertEqual(runner.submit.call_count, 2)
        self.assertEqual(result['results'][0]['runIds'], ['1'])
        self.assertFalse(self.client.get(f'/executions/{eid}/cases').json['cases'][0]['retry_busy'])

    def test_retry_runner_exception_keeps_existing_report(self):
        eid, retry, runner, _, _ = self.start_write_run(pause_at=None)
        old = self.wait_for_job(eid)
        runner.poll.side_effect = RuntimeError('test poll failure')
        response = self.client.post('/api/executions', json=retry)
        self.assertEqual(response.json['exec_id'], eid)
        new = self.wait_for_job(eid)
        self.assertEqual(new['report_html'], old['report_html'])
        self.assertEqual(new['results'], old['results'])
        self.assertEqual(new['metrics'], old['metrics'])
        case = self.client.get(f'/executions/{eid}/cases').json['cases'][0]
        self.assertEqual(case['status'], 'done')
        self.assertEqual(case['verdict'], 'FAIL')
        self.assertFalse(case['retry_busy'])
        lines = self.client.get(f'/api/executions/{eid}/log').json['lines']
        self.assertTrue(any('test poll failure' in line for line in lines))

    def test_retry_rejects_invalid_selection_and_mode_changes(self):
        with self.app.app_context():
            for key in ('C-13#2', 'C-13#3'):
                self.store.add_case(self.sid, dict(case_id=key, template='C-13'))
        old = self.submit('dry-run', ['C-13#1', 'C-13#2'])
        body = dict(retry_of=old['id'], skill_id=self.sid, case_keys=['C-13#1'],
                    mode='dry-run', runner='chat', allow_write=False)

        def reject(**changes):
            response = self.client.post('/api/executions', json=dict(body, **changes))
            self.assertIn(response.status_code, range(400, 500))

        with patch.object(self.jobs, 'submit', return_value=123) as submit:
            reject(case_keys=['C-13#1', 'C-13#2'])
            reject(case_keys=['C-13#3'])
            reject(case_filter=['C-13'])
            reject(skill_id=self.sid + 1)
            reject(mode='execute', allow_write=True)
            with self.app.app_context():
                self.store.add_case(self.sid, dict(case_id='C-13#1', template='C-13'))
            reject()
            with self.app.app_context():
                self.store.replace_cases(self.sid, [])
            reject()
            submit.assert_not_called()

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

    def test_delete_execution_keeps_skill_cases_and_filter(self):
        from skillut.core.case_output import save_reply, read_reply
        from skillut.core.service import RUNS_DIR
        result = self.submit('dry-run')
        eid = result['id']
        case = result['results'][0]
        save_reply(RUNS_DIR, eid, case, '本地回复')
        with self.app.app_context():
            self.store.append_log(eid, 'test')
        listing = f'/executions?skill={self.sid}'
        url = f'/executions/{eid}/delete?skill={self.sid}'
        self.assertIn(url, self.client.get(listing).text)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 403)
        with self.client.session_transaction() as session:
            form = dict(token=session['delete_token'])
        response = self.client.post(url, data=form)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, listing)
        self.assertEqual(self.client.post(url, data=form).status_code, 404)
        self.assertEqual(self.client.get(f'/executions/{eid}').status_code, 404)
        self.assertFalse(read_reply(RUNS_DIR, eid, case)[1])
        with self.app.app_context():
            self.assertEqual(self.store.get_log_lines(eid), [])
            self.assertEqual(len(self.store.list_cases(self.sid)), 1)
            self.assertIsNotNone(self.store.get_skill(self.sid))

    def test_delete_rejects_busy_execution(self):
        with self.app.app_context():
            eid = self.store.create_execution(self.sid, 'execute', False, [])
        url = f'/executions/{eid}/delete'
        self.assertNotIn(url, self.client.get('/executions').text)
        with self.client.session_transaction() as session:
            form = dict(token=session['delete_token'])
        for status in ('pending', 'running'):
            with self.app.app_context():
                self.store.update_execution(eid, status=status)
            self.assertEqual(self.client.post(url, data=form).status_code, 409)
        with self.app.app_context():
            self.store.update_execution(eid, status='done')
        with patch.dict(self.jobs._jobs, {eid: object()}):
            self.assertEqual(self.client.post(url, data=form).status_code, 409)
        with self.app.app_context():
            self.assertEqual(self.store.get_execution(eid)['status'], 'done')
