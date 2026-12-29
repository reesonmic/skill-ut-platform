# -*- coding: utf-8 -*-
"""Web 后台任务。自动执行、手动提前执行和原地重试共用并发名额。"""
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
import threading
import time
from typing import Callable, Literal

from skillut import cancellation, clear_cases, progress, set_case_state, set_log_context, snapshot_results
from skillut.runner import clean_error
from .resume import Paused
from .retry_resources import WriteScope, write_scope
from .store import RetryBatch, _now


@dataclass
class _Task:
    key: str
    scope: WriteScope | None
    kind: Literal["auto", "manual", "retry"]
    index: int | None = None
    options: dict = field(default_factory=dict)
    control: cancellation.Control = field(default_factory=cancellation.Control)
    submitted: float = field(default_factory=time.monotonic)
    started: float = 0
    wait: str = "batch"


@dataclass
class _Plan:
    cases: list
    run_one: Callable[[dict, int], None]
    pending: dict[int, _Task]
    selectable: dict[str, _Task]
    save_lock: threading.Lock = field(default_factory=threading.Lock)
    error: Exception | None = None


@dataclass
class _Job:
    skill_id: int
    single_key: str | None = None
    control: cancellation.Control | None = None
    queued: dict[str, _Task] = field(default_factory=dict)
    active: dict[str, _Task] = field(default_factory=dict)
    plan: _Plan | None = None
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
            raise ValueError("用例并发数必须是正整数")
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
                if job.plan:
                    busy.update(t.key for t in job.plan.pending.values() if t.kind == "manual")
                elif job.control and job.single_key:
                    busy.add(job.single_key)
        return busy

    def case_progress(self, exec_id):
        data = self.service.case_progress(exec_id)
        if data is None:
            return None
        with self._changed:
            busy = self._busy_keys(data["skill_id"])
            job = self._jobs.get(exec_id)
            plan = job.plan if job and not job.stopping_all else None
            for case in data["cases"]:
                key = case["case_id"]
                case["retry_busy"] = key in busy
                pending = plan.selectable.get(key) if plan and not plan.error else None
                case["can_execute"] = bool(pending and key not in busy and case["status"] == "pending")
                if job and key in job.active:
                    task = job.active[key]
                    elapsed = time.monotonic() - task.started
                    case.update(status="running", percent=None, duration_sec=round(elapsed, 1))
                    if task.kind == "retry":
                        case.update(retry_state="running", chat_url=None, chat_urls=[])
                elif job and key in job.queued:
                    case.update(retry_state="queued", retry_wait=job.queued[key].wait)
                elif pending and pending.kind == "manual":
                    case.update(manual_state="queued", manual_wait=pending.wait)
                elif pending:
                    case["auto_wait"] = pending.wait
            data.update(running=bool(job), stopping=self.stopping(exec_id), retry_limit=self.retry_limit,
                        active_count=sum(len(j.active) for j in self._jobs.values()))
        return data

    def run_case(self, exec_id, key):
        """只调整当前批次内尚未领取的用例，复用批次授权和用例快照。"""
        with self._changed:
            job = self._jobs.get(exec_id)
            if not job or job.stopping_all or not job.plan or job.plan.error:
                raise ValueError("当前批次不能手动执行，请刷新后查看进度。")
            task = job.plan.selectable.get(key)
            if not task or key in self._busy_keys(job.skill_id):
                raise ValueError("只能执行本批次中尚未运行且未排队的用例。")
            task.kind = "manual"
            task.submitted = time.monotonic()
            self._dispatch()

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
            task = _Task(key, write_scope(contract, target, mode, runner), "retry", options=options)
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
                        self.service.run_test(job.skill_id, exec_id=exec_id,
                                              schedule_cases=partial(self._schedule_cases, job), **options)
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

    def _schedule_cases(self, job, cases, indices, contract, mode, runner, run_one):
        """主线程等待整个批次收齐，再统一生成报告、执行清理和处理重试。"""
        counts = Counter(c["case_id"] for c in cases)
        pending = {i: _Task(cases[i]["case_id"], write_scope(contract, cases[i], mode, runner),
                            "auto", index=i) for i in indices}
        selectable = {t.key: t for t in pending.values() if counts[t.key] == 1}
        plan = _Plan(cases, run_one, pending, selectable)
        with self._changed:
            job.plan = plan
            try:
                while True:
                    self._dispatch()
                    if not job.active and (not plan.pending or job.stopping_all or plan.error):
                        break
                    self._changed.wait()
            finally:
                job.plan = None
            if plan.error:
                raise plan.error

    @staticmethod
    def _candidates(job):
        if job.stopping_all:
            return
        if job.batch:
            yield from job.queued.values()
        elif job.plan and not job.plan.error:
            # 同时考察所有待执行用例，前面的写冲突不阻塞后面的独立用例。
            yield from job.plan.pending.values()

    def _dispatch(self):
        """持有条件锁时领取任务。优先调度已点击的用例，冲突等待不占名额。"""
        active = [t for job in self._jobs.values() for t in job.active.values()]
        waiting = [(eid, job, t) for eid, job in self._jobs.items() for t in self._candidates(job)]
        # 自动任务按批次和用例的原顺序领取，取消优先后也回到原位置。
        def priority(item):
            task = item[2]
            return (1, 0) if task.kind == "auto" else (0, task.submitted)

        for eid, job, task in sorted(waiting, key=priority):
            if job.plan and job.plan.error:
                continue
            if (any(j.skill_id == job.skill_id and task.key in j.active for j in self._jobs.values())
                    or (task.scope and any(t.scope and task.scope.conflicts(t.scope) for t in active))):
                task.wait = "resource"
                continue
            if len(active) >= self.retry_limit:
                task.wait = "limit"
                continue
            if task.kind == "retry":
                job.queued.pop(task.key)
            else:
                job.plan.pending.pop(task.index)
                job.plan.selectable.pop(task.key, None)
            job.active[task.key] = task
            task.started = time.monotonic()
            try:
                threading.Thread(target=self._run_task, args=(eid, job, task), daemon=True).start()
            except RuntimeError as exc:
                job.active.pop(task.key)
                if job.plan:
                    job.plan.error = exc
                else:
                    progress(f"无法启动重试 {task.key}：{exc}")
                self._changed.notify_all()
                continue
            active.append(task)

    @staticmethod
    def _run_initial(plan, task):
        # 运行中的判定会多次改写 case，只把最终结果按原位置合入批次。
        case = deepcopy(plan.cases[task.index])
        try:
            plan.run_one(case, task.index)
        except Paused:
            set_case_state(task.key, "pending")
            raise
        except Exception as exc:
            reason = f"执行异常：{clean_error(exc)}"
            case.update(verdict="ENV_BLOCKED", block_kind="execution_channel", blocked_reasons=[reason],
                        checks=[{"desc": case.get("assertion"), "ok": None, "note": reason}])
            case.setdefault("facts", {})
            case.setdefault("runIds", [])
            set_case_state(task.key, "done", case["verdict"])
            progress(f"{task.key} {reason}")
        with plan.save_lock:
            plan.cases[task.index] = case
            snapshot_results(plan.cases)

    def _run_task(self, exec_id, job, task):
        cancellation.bind(task.control)
        retry = task.kind == "retry"
        set_log_context(exec_id, retry_key=task.key if retry else None, case_key=task.key)
        try:
            with self._app_context():
                if retry:
                    self.service.run_test(job.skill_id, exec_id=exec_id, retry_batch=job.batch,
                                          retry_scope=task.scope, **task.options)
                else:
                    self._run_initial(job.plan, task)
        except Exception as exc:
            if retry:
                with self._app_context():
                    progress(f"重试 {task.key} 失败，保留原结果：{exc}")
            else:
                with self._changed:
                    job.plan.error = exc
        finally:
            task.control.close()
            cancellation.bind(None)
            set_log_context(None)
            with self._changed:
                job.active.pop(task.key)
                self._changed.notify_all()

    def delete_execution(self, exec_id):
        # 与重试、继续执行共用锁，避免任务已排队但数据库状态还未更新。
        with self._changed:
            if exec_id in self._jobs:
                raise ValueError("任务正在执行或排队，请结束后再删除。")
            self.service.delete_execution(exec_id)

    def is_running(self, exec_id):
        with self._changed:
            return exec_id in self._jobs

    def stop(self, exec_id, case_id=None, queued_only=False):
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
            pending = job.plan.selectable.get(case_id) if job.plan else None
            if pending and pending.kind == "manual":
                pending.kind = "auto"
                self._changed.notify_all()
                return True
            if queued_only:
                return False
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
