import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from skillut import cancellation
from skillut.core import service
from skillut.core.store import Store
from skillut.runner import ChatRunner
from skillut.web import create_app


class StopTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(service, "SKILLS_DIR", tmp.name), \
                patch.object(service, "build_gitstore", return_value=None):
            app = create_app(database_uri=f"sqlite:///{Path(tmp.name) / 'test.db'}")
        app.config.update(TESTING=True, LOGIN_DISABLED=True)
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.app = app

        def dispose():
            from skillut.models import db
            db.session.remove()
            db.engine.dispose()
        self.addCleanup(dispose)

        self.svc = app.extensions["svc"]
        self.client = app.test_client()
        self.jobs = app.extensions["jobs"]
        # 本组按提交顺序检查中断时尚未启动的用例，使用串行调度。
        self.jobs.set_retry_limit(1)
        path = Path(service.ROOT) / "contracts/etl-clarifying-requirements.yaml"
        self.sid = self.svc.import_skill(None, contract_override=yaml.safe_load(path.read_text()))
        self.entered = threading.Event()
        self.calls = []

    def judge(self, case, *args):
        self.calls.append(case["case_id"])
        if len(self.calls) == 2:
            self.entered.set()
            cancellation.wait(5)
        case.update(verdict="PASS", facts={}, checks=[], runIds=[], blocked_reasons=[])

    def run_stop(self, whole):
        with patch("harness.judge_execute", self.judge):
            eid = self.jobs.submit(self.sid, runner_kind="mock")
            self.assertTrue(self.entered.wait(3))
            url = f"/api/executions/{eid}/stop"
            page = self.client.get(f"/executions/{eid}").get_data(as_text=True)
            self.assertIn("停止全部", page)
            self.assertIn("停止用例", page)
            self.assertEqual(self.client.post(url, json={}).status_code, 400)
            self.assertEqual(self.client.post(url, json={"case_id": self.calls[0]}).status_code, 409)
            body = {"all": True} if whole else {"case_id": self.calls[1]}
            self.assertEqual(self.client.post(url, json=body).status_code, 202)
            deadline = time.monotonic() + 3
            while self.jobs.is_running(eid) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.jobs.is_running(eid))
            self.assertEqual(self.client.post(url, json=body).status_code, 409)
            row = self.svc.get_execution(eid)
            self.assertEqual(row["status"], "stopped" if whole else "done", row["error"])
            self.assertIn("用户停止", row["report_html"])
            cases = self.svc.case_progress(eid)["cases"]
            self.assertTrue(all(c["status"] == "done" for c in cases))
            self.assertEqual(next(c for c in cases if c["case_id"] == self.calls[0])["verdict"], "PASS")
            self.assertEqual(sum(c["stopped"] for c in cases), len(cases)-1 if whole else 1)

    def test_stop_one(self):
        self.run_stop(False)
        self.assertGreater(len(self.calls), 2)

    def test_stop_all(self):
        self.run_stop(True)
        self.assertEqual(len(self.calls), 2)

    def test_chat_stop(self):
        control = cancellation.Control()
        cancellation.bind(control)
        self.addCleanup(cancellation.bind, None)
        control.begin("example")
        control.request("example")
        with patch("skillut.runner.subprocess.run") as command:
            command.return_value.returncode = 0
            with self.assertRaises(cancellation.StopRequested):
                ChatRunner({}).poll("session-1", 60)
            self.assertEqual(command.call_args.args[0][1:], ["chat-session", "stop", "-s", "session-1"])

    def test_templates_with_pre_stop_server(self):
        # 旧进程自动加载新模板时，尚未注册停止路由。
        app = self.client.application
        original = app.url_for

        def legacy_url(endpoint, **kwargs):
            if endpoint == "api.exec_stop":
                from werkzeug.routing import BuildError
                raise BuildError(endpoint, kwargs, None)
            return original(endpoint, **kwargs)

        eid = self.svc.store.create_execution(self.sid, "execute", False, [])
        with patch.dict(app.jinja_env.globals, url_for=legacy_url):
            app.config.pop("EXECUTION_STOP_ENABLED", None)
            for path in [f"/executions/{eid}", "/executions"]:
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn('id="stopAll"', page.get_data(as_text=True))

    def test_second_app_does_not_interrupt_live_execution(self):
        eid = self.svc.store.create_execution(self.sid, "execute", False, [])
        self.svc.store.update_execution(eid, status="running")
        create_app(self.svc, database_uri="sqlite:///:memory:")
        self.assertEqual(self.svc.get_execution(eid)["status"], "running")

    def test_live_thread_overrides_stale_failure(self):
        eid = self.svc.store.create_execution(self.sid, "execute", False, [])
        self.svc.store.update_execution(eid, status="failed", error="服务重启中断")
        with patch.object(self.jobs, "is_running", return_value=True):
            page = self.client.get(f"/executions/{eid}").get_data(as_text=True)
            self.assertNotIn("服务重启中断", page)
            self.assertIn("setTimeout(refresh", page)

    def test_stop_after_chat_handoff(self):
        keys = [row["case_key"] for row in self.svc.list_cases(self.sid)
                if row["template"] in ("C-01", "C-02", "C-03")]
        eid = self.svc.store.create_execution(self.sid, "execute", False, keys)
        first = service._row_to_case(self.svc.list_cases(self.sid)[0])
        self.assertEqual(first["case_id"], keys[0])
        first.update(verdict="PASS", facts={}, checks=[], runIds=["old"])
        self.svc.store.update_execution(eid, status="running", results=[first])

        def poll(session, timeout):
            self.calls.append(session)
            self.entered.set()
            cancellation.wait(5)

        with patch("urllib.request.urlopen") as send, patch.object(ChatRunner, "poll", side_effect=poll):
            self.jobs._start(eid, self.sid, case_keys=keys, resume_chat=(keys[1], "existing"))
            self.assertTrue(self.entered.wait(3))
            data = self.client.get(f"/executions/{eid}/cases").get_json()
            self.assertEqual([c["status"] for c in data["cases"]][:2], ["done", "running"])
            response = self.client.post(f"/api/executions/{eid}/stop", json={"all": True})
            self.assertEqual(response.status_code, 202)
            deadline = time.monotonic() + 3
            while self.jobs.is_running(eid) and time.monotonic() < deadline:
                time.sleep(0.01)
            send.assert_not_called()
        self.assertEqual(self.calls, ["existing"])
        result = self.svc.get_execution(eid)
        self.assertEqual(result["status"], "stopped", result["error"])
        self.assertEqual(result["results"][0]["runIds"], ["old"])
        self.assertEqual(result["results"][1]["runIds"], ["existing"])
