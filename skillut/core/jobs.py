# -*- coding: utf-8 -*-
"""Web 后台任务。普通批次顺序执行，原地重试共用有上限的调度队列。"""
from contextlib import nullcontext
from dataclasses import dataclass, field
import threading
import time

from skillut import cancellation, clear_cases, progress, set_log_context
from .retry_resources import WriteScope, write_scope
from .store import RetryBatch, _now


@dataclass
class _Retry:
    options: dict
    scope: WriteScope | None
    control: cancellation.Control = field(default_factory=cancellation.Control)
    submitted: float = field(default_factory=time.monotonic)
    started: float = 0
    wait: str = "batch"


@dataclass
class _Job:
    skill_id: int
    single_key: str | None = None
    control: cancellation.Control | None = None
    queued: dict[str, _Retry] = field(default_factory=dict)
    active: dict[str, _Retry] = field(default_factory=dict)
    stopping_all: bool = False
    batch: RetryBatch | None = None


class JobManager:
    def __init__(self, service, app_context=nullcontext):
        self._app_context = app_context
        self.service = service
        self._jobs = {}
        self._changed = threading.Condition()
        self.retry_limit = 3

    def set_retry_limit(self, limit):
        if type(limit) is not int or limit < 1:
            raise ValueError("重试并发数必须是正整数")
        with self._changed:
            self.retry_limit = limit
            self._changed.notify_all()

    def submit(self, skill_id, case_filter=None, mode="execute", allow_write=False,
               execute=True, runner_kind="chat", doctor=None, case_keys=None):
        exec_id = self.service.store.create_execution(skill_id, mode, allow_write, case_keys or case_filter)
        return self._start(exec_id, skill_id, case_filter=case_filter, mode=mode,
                           allow_write=allow_write, execute=execute, runner_kind=runner_kind,
                           doctor=doctor, case_keys=case_keys)

    def _busy_keys(self, skill_id):
        busy = set()
        for job in self._jobs.values():
            if job.skill_id == skill_id:
                busy.update(job.active)
                busy.update(job.queued)
                if job.control:
                    busy.add(job.single_key or job.control.active)
        return busy

    def case_progress(self, exec_id):
        data = self.service.case_progress(exec_id)
        if data is None:
            return None
        with self._changed:
            busy = self._busy_keys(data["skill_id"])
            job = self._jobs.get(exec_id)
            for case in data["cases"]:
                key = case["case_id"]
                case["retry_busy"] = key in busy
                if job and key in job.active:
                    elapsed = time.monotonic() - job.active[key].started
                    case.update(retry_state="running", status="running", percent=None,
                                duration_sec=round(elapsed, 1), chat_url=None, chat_urls=[])
                elif job and key in job.queued:
                    case.update(retry_state="queued", retry_wait=job.queued[key].wait)
            data.update(running=bool(job), stopping=self.stopping(exec_id), retry_limit=self.retry_limit)
        return data

    def retry(self, exec_id, skill_id, key, mode, runner, allow_write):
        with self._changed:
            original = self.service.get_execution(exec_id)
            if not original:
                raise LookupError("原执行不存在")
            if original["skill_id"] != skill_id or original["mode"] != mode:
                raise ValueError("重试不能切换技能或执行模式")
            if key in self._busy_keys(skill_id):
                raise ValueError("该用例正在执行或排队，请结束后再重试。")
            job = self._jobs.get(exec_id)
            if job and job.stopping_all:
                raise ValueError("执行正在停止，请结束后再重试。")
            if not job and original["status"] == "running":
                raise ValueError("本次执行仍在其他进程中运行，请结束后再重试。")
            target = self.service.validate_retry(original, key, runner, allow_write)
            contract = self.service.get_skill(skill_id)["contract"]
            options = dict(retry_key=key, mode=mode, execute=mode != "dry-run",
                           runner_kind=runner, allow_write=allow_write, doctor=self.service.load_doctor())
            task = _Retry(options, write_scope(contract, target, mode, runner))
            if job:
                job.queued[key] = task
                self._changed.notify_all()
            else:
                self._launch(exec_id, _Job(skill_id, queued={key: task}), None)
        return exec_id

    def resume(self, exec_id):
        with self._changed:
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
        with self._changed:
            keys = options.get("case_keys") or []
            job = _Job(skill_id, keys[0] if len(keys) == 1 else None, cancellation.Control())
            self._launch(exec_id, job, options)
        return exec_id

    def _launch(self, exec_id, job, options):
        if exec_id in self._jobs:
            raise ValueError("执行已在运行中")
        self._jobs[exec_id] = job
        try:
            threading.Thread(target=self._run, args=(exec_id, job, options), daemon=True).start()
        except Exception:
            self._jobs.pop(exec_id)
            raise

    def _run(self, exec_id, job, options):
        """同一执行只占用数据库一次，主批次完成后才允许重试写回。"""
        set_log_context(exec_id)
        try:
            if options is not None:
                cancellation.bind(job.control)
                try:
                    with self._app_context():
                        self.service.run_test(job.skill_id, exec_id=exec_id, **options)
                        status = self.service.get_execution(exec_id)["status"]
                except Exception as exc:
                    with self._app_context():
                        self.service.store.update_execution(
                            exec_id, status="failed", finished_at=_now(), error=str(exc))
                    status = "failed"
                finally:
                    job.control.close()
                    cancellation.bind(None)
                with self._changed:
                    job.control = None
                    if status in ("paused", "failed", "stopped"):
                        job.stopping_all = True
                        job.queued.clear()

            while True:
                with self._changed:
                    # 判空和注销必须原子执行，避免新提交的重试丢失。
                    if not job.queued:
                        self._jobs.pop(exec_id)
                        return
                with self._app_context():
                    with self.service.store.retrying(exec_id) as batch:
                        clear_cases(exec_id)
                        with self._changed:
                            job.batch = batch
                            while job.queued or job.active:
                                self._dispatch()
                                if job.queued or job.active:
                                    self._changed.wait()
                            job.batch = None
                    if batch.changed:
                        self.service.publish_execution(exec_id)
        except Exception as exc:
            with self._app_context():
                progress(f"重试调度失败：{exc}")
        finally:
            with self._changed:
                if self._jobs.get(exec_id) is job:
                    self._jobs.pop(exec_id)
                self._changed.notify_all()
            set_log_context(None)

    def _dispatch(self):
        """按提交时间分配空闲位置。被写入冲突挡住的任务不占并发名额。"""
        active = [task for job in self._jobs.values() for task in job.active.values()]
        waiting = [(eid, job, key, task) for eid, job in self._jobs.items() if job.batch
                   for key, task in job.queued.items()]
        for eid, job, key, task in sorted(waiting, key=lambda item: item[3].submitted):
            if task.scope and any(t.scope and task.scope.conflicts(t.scope) for t in active):
                task.wait = "resource"
                continue
            if len(active) >= self.retry_limit:
                task.wait = "limit"
                continue
            job.active[key] = job.queued.pop(key)
            task.started = time.monotonic()
            try:
                threading.Thread(target=self._run_retry, args=(eid, job, key, task), daemon=True).start()
            except RuntimeError as exc:
                job.active.pop(key)
                progress(f"无法启动重试 {key}：{exc}")
                self._changed.notify_all()
                continue
            active.append(task)

    def _run_retry(self, exec_id, job, key, task):
        cancellation.bind(task.control)
        set_log_context(exec_id, retry_key=key)
        try:
            with self._app_context():
                self.service.run_test(job.skill_id, exec_id=exec_id, retry_batch=job.batch,
                                      retry_scope=task.scope, **task.options)
        except Exception as exc:
            # 失败仅影响本条。切换会话记录异常，避免污染其他重试的事务。
            with self._app_context():
                progress(f"重试 {key} 失败，保留原结果：{exc}")
        finally:
            task.control.close()
            cancellation.bind(None)
            set_log_context(None)
            with self._changed:
                job.active.pop(key)
                self._changed.notify_all()

    def is_running(self, exec_id):
        with self._changed:
            return exec_id in self._jobs

    def stop(self, exec_id, case_id=None):
        with self._changed:
            job = self._jobs.get(exec_id)
            if not job:
                return False
            if case_id is None:
                job.stopping_all = True
                job.queued.clear()
                if job.control:
                    job.control.request(None)
                for task in job.active.values():
                    task.control.request(None)
                self._changed.notify_all()
                return True
            if case_id in job.queued:
                del job.queued[case_id]
                self._changed.notify_all()
                return True
            if case_id in job.active:
                return job.active[case_id].control.request(None)
            return bool(job.control and job.control.request(case_id))

    def stopping(self, exec_id):
        with self._changed:
            job = self._jobs.get(exec_id)
            if not job:
                return None
            keys = [k for k, task in job.active.items() if task.control.event.is_set()]
            if job.control and job.control.event.is_set() and job.control.active:
                keys.append(job.control.active)
            if keys or job.stopping_all:
                return {"all": job.stopping_all, "case_id": keys[0] if keys else None, "case_ids": keys}
            return None
