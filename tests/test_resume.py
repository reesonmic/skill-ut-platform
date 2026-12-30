import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from skillut.core import service
from skillut.core.store import Store
from skillut.runner import ChatRunner
from skillut.web import create_app


def success(sid, timeout):
    return dict(run_id=sid, status="success", content="{}", input_tokens=1, total_tokens=2,
                duration_sec=1, error_code=None, error_message=None)


class ResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self._ctx = None
        self.addCleanup(self._cleanup_app)
        self.open_app()
        path = Path(service.ROOT) / "contracts/etl-clarifying-requirements.yaml"
        self.sid = self.svc.import_skill(None, contract_override=yaml.safe_load(path.read_text()))
        self.rows = self.svc.list_cases(self.sid)
        self.keys = [r["case_key"] for r in self.rows[:4]]

    def _cleanup_app(self):
        if self._ctx is not None:
            from skillut.models import db
            db.session.remove()
            db.engine.dispose()
            self._ctx.pop()
            self._ctx = None

    def open_app(self):
        if self._ctx is not None:
            from skillut.models import db
            db.session.remove()
            db.engine.dispose()
            self._ctx.pop()
            self._ctx = None
        with patch.object(service, "SKILLS_DIR", str(self.root)), \
                patch.object(service, "build_gitstore", return_value=None):
            app = create_app(database_uri=f"sqlite:///{self.root / 'test.db'}")
        app.config.update(TESTING=True, LOGIN_DISABLED=True)
        self._ctx = app.app_context()
        self._ctx.push()
        self.app = app
        self.svc = app.extensions["svc"]
        self.store = self.svc.store
        self.client = app.test_client()
        self.jobs = app.extensions["jobs"]
        # 本组按提交顺序检查中断时尚未启动的用例，使用串行调度。
        self.jobs.set_retry_limit(1)

    def resume(self, eid):
        return self.client.post(f"/api/executions/{eid}/resume", json={"confirm": True})

    def wait_for_job(self, eid):
        deadline = time.monotonic() + 5
        while self.jobs.is_running(eid) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.jobs.is_running(eid))
        return self.svc.get_execution(eid)

    def test_legacy_execution_reuses_session_and_keeps_real_failures(self):
        eid = self.store.create_execution(self.sid, "execute", False, self.keys)
        results = [service._row_to_case(row) for row in self.rows[:4]]
        for c, verdict, sid, error in zip(results, ["PASS", "ENV_BLOCKED", "FAIL", "FAIL"],
                                          ["first", "existing", "third", None],
                                          [None, "POLL_TIMEOUT", None, "SEND_FAIL"]):
            c.update(verdict=verdict, runIds=[sid] if sid else [], checks=[], blocked_reasons=[],
                     facts={"errorCode": error, "totalTokens": 10})
        self.store.update_execution(eid, status="done", results=results, report_html="old")
        self.store.append_log(eid, "[12:34:56]   发送会话消息（测试）")
        page = self.client.get(f"/executions/{eid}").get_data(as_text=True)
        self.assertIn("断点继续", page)
        self.assertIn("保留 2 条结果", page)
        self.assertEqual(self.client.post(f"/api/executions/{eid}/resume", json={}).status_code, 400)
        entered = threading.Event()
        release = threading.Event()

        def poll(sid, timeout):
            entered.set()
            release.wait(3)
            return success(sid, timeout)

        with patch.object(ChatRunner, "submit", return_value={"run_id": "new"}) as send, \
                patch.object(ChatRunner, "poll", side_effect=poll) as polls:
            try:
                self.assertEqual(self.resume(eid).status_code, 202)
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.resume(eid).status_code, 409)
                progress = self.client.get(f"/executions/{eid}/cases").get_json()
                self.assertEqual([c["status"] for c in progress["cases"]],
                                 ["done", "running", "done", "pending"])
            finally:
                release.set()
            e = self.wait_for_job(eid)
        self.assertEqual(e["status"], "done", e["error"])
        self.assertEqual([p.args[0] for p in polls.call_args_list], ["existing", "new"])
        self.assertEqual([s.args[0]["case_id"] for s in send.call_args_list], self.keys[3:])
        self.assertEqual([r["case_id"] for r in e["results"]], self.keys)
        self.assertEqual([r["verdict"] for r in e["results"][::2]], ["PASS", "FAIL"])
        self.assertEqual(e["token_total"], 24)
        self.assertNotEqual(e["report_html"], "old")
        self.assertEqual(self.resume(eid).status_code, 409)
        self.assertNotIn("断点继续", self.client.get(f"/executions/{eid}").get_data(as_text=True))

    def test_send_failure_pauses_then_poll_failure_survives_restart(self):
        with patch.object(ChatRunner, "poll", side_effect=success), \
                patch.object(ChatRunner, "submit", side_effect=[
                    {"run_id": "first"}, {"rejected": True, "error_code": "SEND_FAIL"}]) as send:
            eid = self.jobs.submit(self.sid, case_keys=self.keys[:3])
            e = self.wait_for_job(eid)
        self.assertEqual(e["status"], "paused", e["error"])
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(e["results"]), 1)
        with patch.object(ChatRunner, "submit", return_value={"run_id": "second"}) as send, \
                patch("skillut.runner._poll_command", side_effect=OSError("network down")) as get, \
                patch("skillut.runner.cancellation.wait"):
            self.assertEqual(self.resume(eid).status_code, 202)
            e = self.wait_for_job(eid)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(e["status"], "paused", e["error"])
        self.assertEqual(send.call_count, 1)
        self.open_app()
        cases = self.svc.case_progress(eid)["cases"]
        self.assertEqual([c["status"] for c in cases], ["done", "pending", "pending"])
        self.assertIn("second", cases[1]["chat_url"])
        with patch.object(ChatRunner, "submit", return_value={"run_id": "third"}) as send, \
                patch.object(ChatRunner, "poll", side_effect=success) as polls:
            self.assertEqual(self.resume(eid).status_code, 202)
            e = self.wait_for_job(eid)
        self.assertEqual(e["status"], "done", e["error"])
        self.assertEqual([p.args[0] for p in polls.call_args_list], ["second", "third"])
        self.assertEqual(send.call_count, 1)
        self.assertEqual([r["runIds"] for r in e["results"]], [["first"], ["second"], ["third"]])

    def test_repeat_reuses_only_previously_submitted_runs(self):
        key = next(r["case_key"] for r in self.rows if r["template"] == "C-12")
        eid = self.store.create_execution(self.sid, "execute", False, [key])
        self.store.update_execution(eid, status="running", checkpoint={
            "runner": "chat", "keys": [key], "sessions": {key: ["s1", "s2"]}})
        self.store.interrupt_stale_executions()
        with patch.object(ChatRunner, "submit", side_effect=[{"run_id": "s3"}, {"run_id": "s4"},
                                                             {"run_id": "s5"}]) as send, \
                patch.object(ChatRunner, "poll", side_effect=success) as polls:
            self.assertEqual(self.resume(eid).status_code, 202)
            e = self.wait_for_job(eid)
        self.assertEqual(e["status"], "done", e["error"])
        self.assertEqual(send.call_count, 3)
        self.assertEqual([p.args[0] for p in polls.call_args_list], ["s1", "s2", "s3", "s4", "s5"])

    def test_refuse_unknown_changed_or_write_execution(self):
        self.assertEqual(self.resume(99999).status_code, 404)
        eid = self.store.create_execution(self.sid, "execute", True, self.keys)
        checkpoint = {"runner": "chat", "keys": self.keys, "sessions": {}}
        self.store.update_execution(eid, status="paused", checkpoint=checkpoint)
        self.assertEqual(self.resume(eid).status_code, 409)
        self.store.update_execution(eid, allow_write=0, mode="mock")
        self.assertEqual(self.resume(eid).status_code, 409)
        self.store.update_execution(eid, mode="execute", checkpoint=dict(checkpoint, version="old"))
        self.assertEqual(self.resume(eid).status_code, 409)
        self.store.update_execution(eid, checkpoint=checkpoint)
        self.store.delete_cases(self.sid, [self.rows[0]["id"]])
        self.assertEqual(self.resume(eid).status_code, 409)
        self.assertEqual(self.svc.get_execution(eid)["status"], "paused")
