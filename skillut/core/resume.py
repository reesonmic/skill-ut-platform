"""断点以用例编号匹配。已拿到的运行编号只重新查询，不重复提交。"""
import hashlib
import json
import threading
from dataclasses import dataclass

from skillut import cancellation, progress


class Paused(Exception):
    """执行通道中断，暂停整个队列，等待用户恢复。"""


def transport_error(code):
    return code in ("SEND_FAIL", "POLL_TIMEOUT", "POLL_UNAVAILABLE") or str(code).startswith("EXIT_")


def retryable(case, stopped):
    facts = case.get("facts") or {}
    # 旧版会把未发出的 SEND_FAIL 误判为断言失败，不能只看 verdict。
    return (transport_error(facts.get("errorCode"))
            or (stopped and case.get("block_kind") == "user_stop"))


@dataclass
class ResumePlan:
    checkpoint: dict
    cases: list
    completed: dict

    @property
    def pending(self):
        return [c["case_id"] for c in self.cases if c["case_id"] not in self.completed]


def new_checkpoint(skill, cases, runner):
    # 时间戳只有秒级精度，另存摘要以检测同一秒内的编辑。
    definition = json.dumps([skill["contract"], cases], sort_keys=True, ensure_ascii=False)
    return {"keys": [c["case_id"] for c in cases], "runner": runner, "version": skill["version"],
            "definition": hashlib.sha256(definition.encode()).hexdigest(), "sessions": {}}


def plan_resume(execution, store, to_case):
    if execution["status"] not in ("done", "paused", "stopped", "failed", "error", "blocked"):
        return None
    if execution["mode"] != "execute":
        return None
    results = execution.get("results") or []
    stopped = execution["status"] == "stopped"
    retry = {c["case_id"] for c in results if retryable(c, stopped)}
    if not retry and execution["status"] not in ("paused", "failed", "stopped"):
        return None
    skill = store.get_skill(execution["skill_id"])
    if not skill:
        return None
    if skill["class"] not in ("R", "G") or execution["allow_write"]:
        raise ValueError("涉及写入授权的任务请先核对外部操作，不能自动重提。")
    cp = execution.get("checkpoint") or {}
    runner = cp.get("runner") or store.legacy_runner(execution["id"])
    if runner not in ("chat", "winnexo"):
        raise ValueError("无法确认原执行通道，请检查执行日志。")
    if (skill["updated_at"] > execution["started_at"]
            or cp.get("version", skill["version"]) != skill["version"]):
        raise ValueError("技能或契约已变更，请重新发起测试。")

    # 旧记录的筛选条件可能是具体编号，也可能是模板编号。
    keys = cp.get("keys") or execution["case_filter_json"] or []
    if isinstance(keys, str):
        keys = json.loads(keys)
    if not keys:
        raise ValueError("未保存原用例范围，无法继续。")
    rows = store.list_cases(execution["skill_id"])
    if not cp and all("#" not in key for key in keys) and not any(r["case_key"] in keys for r in rows):
        keys = [r["case_key"] for r in rows if r["template"] in keys]
    key_set = set(keys)
    selected = [r for r in rows if r["case_key"] in key_set]
    if (not keys or len(selected) != len(keys) or len(key_set) != len(keys)
            or {r["case_key"] for r in selected} != key_set
            or any(r["updated_at"] > execution["started_at"] for r in selected)
            or any(c["case_id"] not in key_set for c in results)):
        raise ValueError("原用例已修改、缺失或编号重复，无法继续。")

    # 停止整个任务后，依赖被停止哨兵的用例也需重新调度。
    if any(c["template"] == "C-00" and c["case_id"] in retry for c in results):
        retry.update(c["case_id"] for c in results if c.get("block_kind") == "env_sentinel")
    completed = {c["case_id"]: c for c in results if c.get("verdict") and c["case_id"] not in retry}
    sessions = {k: ids for k, ids in cp.get("sessions", {}).items() if k not in completed}
    for c in results:
        key = c["case_id"]
        if c.get("block_kind") == "user_stop":
            sessions.pop(key, None)
        elif key in retry and c.get("runIds"):
            sessions.setdefault(key, c["runIds"])
    cases = [to_case(row) for row in selected]
    checkpoint = new_checkpoint(skill, cases, runner)
    if cp.get("definition") and cp["definition"] != checkpoint["definition"]:
        raise ValueError("技能契约或用例内容已变更，请重新发起测试。")
    checkpoint["sessions"] = sessions
    plan = ResumePlan(checkpoint, cases, completed)
    return plan if plan.pending else None


class CheckpointRunner:
    """按提交顺序保存每次运行，重复用例（如 C-12）从已有会话重新取证。"""

    def __init__(self, runner, checkpoint, save, lock=None):
        self.runner = runner
        self.checkpoint = checkpoint
        self.save = save
        self.lock = lock or threading.Lock()
        with self.lock:
            self.existing = {key: list(ids) for key, ids in checkpoint["sessions"].items()}

    def __getattr__(self, name):
        return getattr(self.runner, name)

    def submit(self, req):
        key = req["case_id"]
        self.key = key
        if self.existing.get(key):
            run_id = self.existing[key].pop(0)
            progress(f"  {key} 继续查询已提交的会话（{str(run_id)[:8]}）")
            return {"run_id": run_id, "rejected": False, "submit_sec": 0}
        result = self.runner.submit(req)
        if result.get("run_id"):
            with self.lock:
                self.checkpoint["sessions"].setdefault(key, []).append(result["run_id"])
                self.save()
        elif transport_error(result.get("error_code")):
            cancellation.checkpoint()
            raise Paused(f"{key} 发送失败，已暂停后续用例。请检查网络和登录状态后继续。")
        return result

    def poll(self, run_id, timeout_sec):
        result = self.runner.poll(run_id, timeout_sec)
        if result.get("run_id") and result["run_id"] != run_id:
            with self.lock:
                self.checkpoint["sessions"][self.key][-1] = result["run_id"]
                self.save()
        if transport_error(result.get("error_code")):
            cancellation.checkpoint()
            raise Paused(f"{self.key} 查询中断，已保存会话。继续时将查询原会话。")
        return result
