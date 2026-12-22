# -*- coding: utf-8 -*-
"""后台执行任务管理（Web 长任务用）。线程跑 service.run_test，状态写 DB。"""
import threading


class JobManager:
    def __init__(self, service):
        self.service = service
        self._threads = {}

    def submit(self, skill_id, case_filter=None, mode="execute", allow_write=False,
               execute=True, runner_kind="chat", doctor=None, case_keys=None):
        exec_id = self.service.store.create_execution(skill_id, mode, allow_write, case_keys or case_filter)

        def _run():
            from skillut import set_log_context
            set_log_context(exec_id)
            try:
                self.service.run_test(skill_id, case_filter=case_filter, mode=mode,
                                      allow_write=allow_write, execute=execute,
                                      runner_kind=runner_kind, doctor=doctor, exec_id=exec_id,
                                      case_keys=case_keys)
            except Exception:
                pass  # run_test 内部已把状态置 failed 并记录 error

        t = threading.Thread(target=_run, daemon=True)
        self._threads[exec_id] = t
        t.start()
        return exec_id

    def is_running(self, exec_id):
        t = self._threads.get(exec_id)
        return bool(t and t.is_alive())