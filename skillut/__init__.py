# -*- coding: utf-8 -*-
"""skillut: Skill 单元测试平台（CLI 工具链 + 静态报告站）。

模块：parser(解析) / inputs(用例物化) / runner(执行) / facts(硬事实) /
      judge(三源断言) / adapters(X 源) / cli(入口)
方法论与判定纪律见《Skill单元测试通用方案_v3.0.html》。
"""
__version__ = "0.2.0"
# 谓词版本：重判审计用（方案 v3.1 §9.5⑤）。谓词变更须契约评审并更新此版本。
PREDICATE_VERSION = "3.3.1-20261229"

# 实时执行日志：后台任务线程绑定 exec_id，progress 同时写入内存日志供 Web 轮询。
import threading
_log_lock = threading.Lock()
_log_registry = {}
_local = threading.local()
_log_sink = None  # 由 Service 注册：progress 同步落库，重启后日志不丢
_result_sink = None  # 由 Service 注册：每用例完成增量落库结果，中断保留已完成部分


def set_log_sink(fn):
    global _log_sink
    _log_sink = fn


def set_result_sink(fn):
    global _result_sink
    _result_sink = fn


def snapshot_results(cases):
    """每用例完成后增量持久化已完成结果，进程中断也不丢已跑部分。"""
    exec_id = getattr(_local, "exec_id", None)
    if exec_id is None or _result_sink is None:
        return
    done = [c for c in cases if c.get("verdict")]
    try:
        _result_sink(exec_id, done)
    except Exception:
        pass


def set_log_context(exec_id, retry_key=None, case_key=None):
    _local.exec_id = exec_id
    _local.retry_key = retry_key
    _local.log_label = f"重试 {retry_key}" if retry_key else case_key
    if exec_id is not None:
        with _log_lock:
            _log_registry.setdefault(exec_id, [])


def get_log(exec_id):
    with _log_lock:
        return list(_log_registry.get(exec_id, []))


# 每用例进度状态：pending → running → done(verdict)，供 Web 进度条展示。
_case_registry = {}


def init_cases(exec_id, cases):
    if exec_id is None:
        return
    with _log_lock:
        _case_registry[exec_id] = [
            {"case_id": c.get("case_id"), "name": c.get("name"), "template": c.get("template"),
             "status": "pending", "verdict": None} for c in cases]


def set_case_state(case_id, status, verdict=None):
    import time
    exec_id = getattr(_local, "exec_id", None)
    # 重试的运行状态由 JobManager 叠加展示，不重写主批次的进度。
    if exec_id is None or getattr(_local, "retry_key", None):
        return
    with _log_lock:
        rows = _case_registry.setdefault(exec_id, [])
        for r in rows:
            if r["case_id"] == case_id:
                if status == "running" and r["status"] != "running":
                    r["t0"] = time.time()
                r["status"] = status
                if verdict is not None:
                    r["verdict"] = verdict
                if status == "done" and r.get("t0"):
                    r["elapsed_sec"] = round(time.time() - r["t0"], 1)
                return
        rows.append({"case_id": case_id, "name": case_id, "template": case_id.split("#")[0],
                     "status": status, "verdict": verdict,
                     "t0": time.time() if status == "running" else None})


def forget_execution(exec_id):
    with _log_lock:
        _case_registry.pop(exec_id, None)
        _log_registry.pop(exec_id, None)


def clear_cases(exec_id):
    with _log_lock:
        _case_registry.pop(exec_id, None)


def get_cases(exec_id):
    with _log_lock:
        return [dict(r) for r in _case_registry.get(exec_id, [])]


def progress(msg):
    """实时进度输出（带时间戳，立即 flush）；绑定 exec_id 时同步写入内存日志。"""
    import datetime
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    label = getattr(_local, "log_label", None)
    prefix = f"[{label}] " if label else ""
    line = f"[{ts}] {prefix}{msg}"
    print(line, flush=True)
    exec_id = getattr(_local, "exec_id", None)
    if exec_id is not None:
        with _log_lock:
            _log_registry.setdefault(exec_id, []).append(line)
        if _log_sink is not None:
            try:
                _log_sink(exec_id, line)
            except Exception:
                pass