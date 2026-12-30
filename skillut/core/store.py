# -*- coding: utf-8 -*-
"""存储层（PostgreSQL / SQLAlchemy）。CLI/Web 共用。

原 SQLite + 线程锁版本已替换。接口契约保持与 service.py 的调用方完全一致。
新增 `close()` 方法供测试清理。
"""
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field

from datetime import datetime, timezone

from sqlalchemy import text as sa_text

from skillut.models import db, Skill, TestCase, Execution, ExecutionLog, Setting
from ..parser import resolve_version


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _parse_dt(value):
    """字符串时间 → datetime（PG DateTime 列需要 datetime 对象）；已是 datetime 原样返回。"""
    if isinstance(value, datetime) or value is None:
        return value
    if isinstance(value, str) and value.strip():
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
    return None


def _model_to_dict(instance):
    """SQLAlchemy 模型实例转普通 dict（与旧 sqlite3.Row 行为一致）。"""
    if instance is None:
        return None
    out = {}
    for attr in instance.__mapper__.column_attrs:
        col = attr.columns[0]
        val = getattr(instance, attr.key)
        if isinstance(val, datetime):
            val = val.strftime("%Y-%m-%d %H:%M:%S")
        out[col.name] = val
    return out


@dataclass
class RetryBatch:
    """整批重试持有执行记录，各工作线程仅在合并结果时互斥。"""
    status: str
    changed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


class Store:
    def __init__(self, db_instance=None):
        self._db = db_instance or db
        self._log_lock = threading.Lock()

    # ---------------- settings ----------------
    def get_setting(self, key, default=None):
        s = Setting.query.get(key)
        if not s or s.value is None:
            return default
        try:
            return json.loads(s.value)
        except (ValueError, TypeError):
            return s.value

    def set_setting(self, key, value):
        v = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        s = Setting.query.get(key)
        if s:
            s.value = v
        else:
            self._db.session.add(Setting(key=key, value=v))
        self._db.session.commit()

    # ---------------- skills ----------------
    def upsert_skill(self, contract, package_path=None):
        code = contract["skill_code"]
        now = _now()
        cj = json.dumps(contract, ensure_ascii=False)
        sk = Skill.query.filter_by(code=code).first()
        if sk:
            sk.name = contract.get("skill_name")
            sk.version = contract.get("skill_version")
            sk.class_ = contract.get("class")
            sk.side_effect = contract.get("side_effect")
            sk.contract_json = cj
            if package_path is not None:
                sk.package_path = package_path
            sk.updated_at = now
        else:
            sk = Skill(code=code, name=contract.get("skill_name"),
                       version=contract.get("skill_version"),
                       class_=contract.get("class"),
                       side_effect=contract.get("side_effect"),
                       contract_json=cj, package_path=package_path,
                       created_at=now, updated_at=now)
            self._db.session.add(sk)
        self._db.session.commit()
        return sk.id

    @staticmethod
    def _refresh_version(row):
        version = resolve_version(row["code"], row["package_path"], row["version"])
        if version != row["version"]:
            row["version"] = version
            contract = json.loads(row["contract_json"]) if isinstance(row["contract_json"], str) else row["contract_json"]
            contract["skill_version"] = version
            row["contract_json"] = json.dumps(contract, ensure_ascii=False)
        return row

    def list_skills(self):
        return [self._refresh_version(_model_to_dict(s))
                for s in Skill.query.order_by(Skill.code).all()]

    def get_skill(self, skill_id=None, code=None):
        if skill_id is not None:
            sk = Skill.query.get(skill_id)
        else:
            sk = Skill.query.filter_by(code=code).first()
        if not sk:
            return None
        out = self._refresh_version(_model_to_dict(sk))
        out["contract"] = json.loads(out["contract_json"]) if isinstance(out["contract_json"], str) else out["contract_json"]
        return out

    def delete_skill(self, skill_id):
        Skill.query.filter_by(id=skill_id).delete()
        self._db.session.commit()

    # ---------------- test_cases ----------------
    def replace_cases(self, skill_id, cases):
        TestCase.query.filter_by(skill_id=skill_id).delete()
        now = _now()
        for c in cases:
            self._db.session.add(TestCase(
                skill_id=skill_id, case_key=c.get("case_id"), template=c.get("template"),
                name=c.get("name"), level=c.get("level"),
                sources_json=c.get("sources", []),
                assertion=c.get("assertion"),
                payload_json=c.get("payload"),
                scenario_json=c.get("scenario"),
                expected_json=c.get("expected"),
                origin=c.get("origin", "ai"), created_at=now, updated_at=now))
        self._db.session.commit()

    def add_case(self, skill_id, case):
        now = _now()
        tc = TestCase(skill_id=skill_id, case_key=case.get("case_id"),
                      template=case.get("template"), name=case.get("name"),
                      level=case.get("level", "必"), sources_json=case.get("sources", []),
                      assertion=case.get("assertion"), payload_json=case.get("payload"),
                      scenario_json=case.get("scenario"), expected_json=case.get("expected"),
                      origin=case.get("origin", "manual"), created_at=now, updated_at=now)
        self._db.session.add(tc)
        self._db.session.commit()
        return tc.id

    def list_cases(self, skill_id):
        rows = TestCase.query.filter_by(skill_id=skill_id).order_by(TestCase.id).all()
        out = []
        for r in rows:
            d = _model_to_dict(r)
            d["sources"] = r.sources_json or []
            d["payload"] = r.payload_json
            d["scenario"] = r.scenario_json
            d["expected"] = r.expected_json
            out.append(d)
        return out

    def get_case(self, case_id):
        tc = TestCase.query.get(case_id)
        if not tc:
            return None
        d = _model_to_dict(tc)
        d["sources"] = tc.sources_json or []
        d["payload"] = tc.payload_json
        d["scenario"] = tc.scenario_json
        d["expected"] = tc.expected_json
        return d

    def update_case(self, case_id, fields):
        tc = TestCase.query.get(case_id)
        if not tc:
            return
        if "case_key" in fields:
            tc.case_key = fields["case_key"]
        if "template" in fields:
            tc.template = fields["template"]
        if "name" in fields:
            tc.name = fields["name"]
        if "level" in fields:
            tc.level = fields["level"]
        if "assertion" in fields:
            tc.assertion = fields["assertion"]
        if "origin" in fields:
            tc.origin = fields["origin"]
        if "payload" in fields:
            tc.payload_json = fields["payload"]
        if "scenario" in fields:
            tc.scenario_json = fields["scenario"]
        if "expected" in fields:
            tc.expected_json = fields["expected"]
        if "sources" in fields:
            tc.sources_json = fields["sources"]
        tc.updated_at = _now()
        self._db.session.commit()

    def delete_case(self, case_id):
        TestCase.query.filter_by(id=case_id).delete()
        self._db.session.commit()

    def delete_cases(self, skill_id, case_ids):
        deleted = TestCase.query.filter(
            TestCase.skill_id == skill_id, TestCase.id.in_(case_ids)).delete(synchronize_session=False)
        if deleted != len(case_ids):
            self._db.session.rollback()
            raise ValueError("所选用例已变更，本次未删除任何用例。请刷新后重新选择。")
        self._db.session.commit()
        return deleted

    # ---------------- executions ----------------
    def create_execution(self, skill_id, mode, allow_write, case_filter):
        now = _now()
        ex = Execution(skill_id=skill_id, status="pending", mode=mode,
                       allow_write=allow_write,
                       case_filter_json=case_filter,
                       started_at=now)
        self._db.session.add(ex)
        self._db.session.commit()
        return ex.id

    def update_execution(self, exec_id, **fields):
        ex = self._db.session.get(Execution, exec_id)
        if not ex:
            return
        for k, v in fields.items():
            if k == "results":
                ex.results_json = v
            elif k == "metrics":
                ex.metrics_json = v
            elif k == "gates":
                ex.gates_json = v
            elif k == "checkpoint":
                ex.checkpoint_json = v
            elif k in ("started_at", "finished_at"):
                setattr(ex, k, _parse_dt(v))
            else:
                setattr(ex, k, v)
        self._db.session.commit()

    @contextmanager
    def retrying(self, exec_id):
        """占用原执行，保留上次完整结果，直到新结果与报告一起提交。"""
        session = self._db.session
        row = session.get(Execution, exec_id)
        if not row or row.status in ("pending", "running"):
            raise ValueError("执行不存在或仍在运行中。")
        batch = RetryBatch(row.status)
        query = Execution.query.filter_by(id=exec_id)
        if query.filter_by(status=batch.status).update(
                {"status": "running"}, synchronize_session=False) != 1:
            session.rollback()
            raise ValueError("原执行已变化，请刷新后重试。")
        session.commit()
        try:
            yield batch
        finally:
            # 只在所有重试退场后释放批次。若全被取消或失败，恢复原状态。
            session.rollback()
            query.filter_by(status="running").update({"status": batch.status}, synchronize_session=False)
            session.commit()

    def get_execution(self, exec_id, *, refresh=False):
        ex = self._db.session.get(Execution, exec_id, populate_existing=refresh)
        if not ex:
            return None
        e = _model_to_dict(ex)
        for k in ("results", "metrics", "gates"):
            raw = getattr(ex, f"{k}_json", None)
            e[k] = raw if raw is not None else None
        e["checkpoint"] = ex.checkpoint_json
        return e

    def delete_execution(self, exec_id):
        session = self._db.session
        row = session.get(Execution, exec_id)
        if row is None:
            raise LookupError("执行记录不存在")
        results = row.results_json or []
        try:
            count = Execution.query.filter(
                Execution.id == exec_id,
                Execution.status.notin_(("pending", "running", "queued")),
            ).delete(synchronize_session=False)
            if not count:
                raise ValueError("任务正在执行或排队，请结束后再删除。")
            ExecutionLog.query.filter_by(exec_id=exec_id).delete(synchronize_session=False)
            session.commit()
        except Exception:
            session.rollback()
            raise
        return results

    def claim_resume(self, execution):
        """乐观锁：仅当状态与完成时间未变时把执行重置为 pending，防并发重复恢复。"""
        ex = self._db.session.get(Execution, execution["id"])
        current = _model_to_dict(ex) if ex else None
        if (not current or current["status"] != execution["status"]
                or current["finished_at"] != execution["finished_at"]):
            raise ValueError("执行状态已变化，请刷新页面。")
        ex.status = "pending"
        ex.finished_at = None
        ex.error = None
        self._db.session.commit()

    def list_executions(self, skill_id=None, limit=50):
        q = Execution.query.order_by(Execution.id.desc())
        if skill_id is not None:
            q = q.filter_by(skill_id=skill_id)
        rows = q.limit(limit).all()
        return [{k: v for k, v in _model_to_dict(r).items()
                 if k not in ("results_json", "metrics_json", "gates_json",
                              "report_html")} for r in rows]

    def restore_execution(self, exec_id, skill_id, cbase=None, eid_dir=None, meta=None):
        """从产物仓库文件恢复一条执行记录（保留原 exec_id），供 gitstore.materialize 重建缓存。"""
        meta = meta or {}
        results_json = report_html = None
        logs = []
        if cbase and eid_dir:
            d = os.path.join(cbase, eid_dir)
            rj = os.path.join(d, "results.json")
            if os.path.isfile(rj):
                with open(rj, encoding="utf-8") as f:
                    try:
                        results_json = json.load(f)  # JSON 列需对象，不是字符串
                    except ValueError:
                        results_json = None
            rp = os.path.join(d, "report.html")
            if os.path.isfile(rp):
                with open(rp, encoding="utf-8") as f:
                    report_html = f.read()
            lg = os.path.join(d, "logs.txt")
            if os.path.isfile(lg):
                with open(lg, encoding="utf-8") as f:
                    logs = f.read().splitlines()
        metrics = meta.get("metrics")
        gates = meta.get("gates")
        cf = meta.get("case_filter")

        ex = Execution(
            skill_id=skill_id, status=meta.get("status"), mode=meta.get("mode"),
            allow_write=bool(meta.get("allow_write")),
            case_filter_json=cf,
            started_at=_parse_dt(meta.get("started_at")),
            finished_at=_parse_dt(meta.get("finished_at")),
            results_json=results_json, report_html=report_html,
            metrics_json=metrics, gates_json=gates,
            token_total=meta.get("token_total"), duration_total=meta.get("duration_total"),
            error=meta.get("error"))
        if exec_id is not None:
            ex.id = exec_id
        self._db.session.add(ex)
        # 恢复执行日志
        if logs:
            for i, line in enumerate(logs):
                self._db.session.add(ExecutionLog(exec_id=ex.id, seq=i, line=line))
        self._db.session.commit()
        return 1

    # ---------------- execution logs ----------------
    def append_log(self, exec_id, line):
        if exec_id is None:
            return
        # 同一执行的重试共用日志主键 (exec_id, seq)，取号与落库必须连续完成。
        with self._log_lock:
            session = self._db.session
            try:
                last = session.query(db.func.max(ExecutionLog.seq)).filter_by(exec_id=exec_id).scalar()
                session.add(ExecutionLog(exec_id=exec_id, seq=(last or 0) + 1, line=line))
                session.commit()
            except Exception:
                session.rollback()
                raise

    def get_log_lines(self, exec_id):
        rows = (ExecutionLog.query
                .filter_by(exec_id=exec_id)
                .order_by(ExecutionLog.seq)
                .all())
        return [r.line for r in rows]

    def legacy_runner(self, exec_id):
        """没有断点信息的执行只认框架日志，不从会话正文猜测执行器。"""
        line = ExecutionLog.line
        marker = (self._db.session.query(line).filter(
            ExecutionLog.exec_id == exec_id,
            line.like("[__:__:__] 执行器：%") |
            line.like("[__:__:__]   发送会话消息%") |
            line.like("[__:__:__]   提交 skill run%"))
            .order_by(ExecutionLog.seq).limit(1).scalar())
        if not marker:
            return None
        message = marker[11:].lstrip()
        if message.startswith("执行器："):
            return message.removeprefix("执行器：")
        return "chat" if message.startswith("发送会话消息") else "winnexo"

    def interrupt_stale_executions(self):
        """启动时把孤儿 running/pending（旧进程线程已亡）置为 failed。"""
        now = _now()
        count = (Execution.query
                 .filter(Execution.status.in_(["running", "pending"]))
                 .update({"status": "failed", "finished_at": now,
                          "error": "服务重启中断（后台线程随旧进程退出），请重新执行"},
                         synchronize_session=False))
        self._db.session.commit()
        return count

    def close(self):
        self._db.session.remove()
