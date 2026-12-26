# -*- coding: utf-8 -*-
"""后台执行任务管理（Web 长任务用）。线程跑 service.run_test，状态写 DB。"""
from contextlib import nullcontext
import threading

from skillut import cancellation
from .store import _now


class JobManager:
    def __init__(self, service, app_context=nullcontext):
        self._app_context = app_context
        self.service = service
        self._controls = {}
        self._resume_lock = threading.Lock()

    def submit(self, skill_id, case_filter=None, mode="execute", allow_write=False,
               execute=True, runner_kind="chat", doctor=None, case_keys=None):
        exec_id = self.service.store.create_execution(skill_id, mode, allow_write, case_keys or case_filter)

        return self._start(exec_id, skill_id, case_filter=case_filter, mode=mode,
                           allow_write=allow_write, execute=execute, runner_kind=runner_kind,
                           doctor=doctor, case_keys=case_keys)

    def resume(self, exec_id):
        with self._resume_lock:
            if self.is_running(exec_id):
                raise ValueError("执行已在运行中")
            execution = self.service.get_execution(exec_id)
            if not execution:
                raise LookupError("执行不存在")
            plan = self.service.resume_plan(execution)
            if not plan:
                raise ValueError("没有可继续的用例")
            doctor = self.service.load_doctor()
            self.service.store.claim_resume(execution)
            return self._start(exec_id, execution["skill_id"], resume_plan=plan,
                               runner_kind=plan.checkpoint["runner"], doctor=doctor)

    def _start(self, exec_id, skill_id, **options):
        if exec_id in self._controls:
            raise ValueError("执行已在运行中")
        control = cancellation.Control()
        self._controls[exec_id] = control

        def _run():
            cancellation.bind(control)
            from skillut import set_log_context
            set_log_context(exec_id)
            try:
                # 后台线程不继承请求线程的 Flask 上下文。
                with self._app_context():
                    self.service.run_test(skill_id, exec_id=exec_id, **options)
            except Exception as exc:
                # 原数据库事务可能已经失败，使用新会话写回错误。
                with self._app_context():
                    self.service.store.update_execution(
                        exec_id, status="failed", finished_at=_now(), error=str(exc))
            finally:
                control.close()
                self._controls.pop(exec_id, None)
                cancellation.bind(None)

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        return exec_id

    def is_running(self, exec_id):
        return exec_id in self._controls

    def stop(self, exec_id, case_id=None):
        control = self._controls.get(exec_id)
        return bool(control and control.request(case_id))

    def stopping(self, exec_id):
        control = self._controls.get(exec_id)
        if control:
            with control.lock:
                if control.event.is_set():
                    return {"all": control.all, "case_id": control.active}
        return None
