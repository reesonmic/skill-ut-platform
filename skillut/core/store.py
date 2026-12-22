# -*- coding: utf-8 -*-
"""轻量存储层（SQLite 单文件）。CLI/Web 共用。

表：skills（待测技能+契约）、test_cases（用例）、executions（执行记录+结果+报告）。
线程安全：background job 与 web 请求并发访问，用锁串行化写。
"""
import json
import os
import sqlite3
import threading
import time

from ..parser import resolve_version

SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT,
    version TEXT,
    class TEXT,
    side_effect TEXT,
    contract_json TEXT NOT NULL,
    package_path TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS test_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id INTEGER NOT NULL,
    case_key TEXT NOT NULL,
    template TEXT,
    name TEXT,
    level TEXT,
    sources_json TEXT,
    assertion TEXT,
    payload_json TEXT,
    scenario_json TEXT,
    expected_json TEXT,
    origin TEXT DEFAULT 'ai',
    created_at TEXT,
    updated_at TEXT,
    FOREIGN KEY(skill_id) REFERENCES skills(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id INTEGER NOT NULL,
    status TEXT DEFAULT 'pending',
    mode TEXT,
    allow_write INTEGER DEFAULT 0,
    case_filter_json TEXT,
    checkpoint_json TEXT,
    started_at TEXT,
    finished_at TEXT,
    results_json TEXT,
    report_html TEXT,
    metrics_json TEXT,
    gates_json TEXT,
    token_total INTEGER,
    duration_total REAL,
    error TEXT,
    FOREIGN KEY(skill_id) REFERENCES skills(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_cases_skill ON test_cases(skill_id);
CREATE INDEX IF NOT EXISTS idx_exec_skill ON executions(skill_id);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS execution_logs (
    exec_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    line TEXT,
    PRIMARY KEY(exec_id, seq)
);
"""


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, db_path):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript("PRAGMA foreign_keys=ON;" + SCHEMA)
        self._conn.commit()
        # 迁移：旧库补 expected_json 列
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(test_cases)")]
        if "expected_json" not in cols:
            self._conn.execute("ALTER TABLE test_cases ADD COLUMN expected_json TEXT")
            self._conn.commit()
        cols = [r[1] for r in self._conn.execute("PRAGMA table_info(executions)")]
        if "checkpoint_json" not in cols:
            self._conn.execute("ALTER TABLE executions ADD COLUMN checkpoint_json TEXT")
            self._conn.commit()

    def _exec(self, sql, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur

    def _query(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    # ---------------- settings ----------------
    def get_setting(self, key, default=None):
        r = self._query("SELECT value FROM settings WHERE key=?", (key,))
        if not r:
            return default
        try:
            return json.loads(r[0]["value"])
        except (ValueError, TypeError):
            return r[0]["value"]

    def set_setting(self, key, value):
        v = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        self._exec("INSERT INTO settings(key,value) VALUES(?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, v))

    # ---------------- skills ----------------
    def upsert_skill(self, contract, package_path=None):
        code = contract["skill_code"]
        now = _now()
        version = resolve_version(code, package_path, contract.get("skill_version"))
        contract = dict(contract, skill_version=version)
        cj = json.dumps(contract, ensure_ascii=False)
        existing = self._query("SELECT id FROM skills WHERE code=?", (code,))
        if existing:
            sid = existing[0]["id"]
            self._exec("UPDATE skills SET name=?,version=?,class=?,side_effect=?,contract_json=?,"
                       "package_path=COALESCE(?,package_path),updated_at=? WHERE id=?",
                       (contract.get("skill_name"), contract.get("skill_version"),
                        contract.get("class"), contract.get("side_effect"), cj, package_path, now, sid))
        else:
            cur = self._exec("INSERT INTO skills(code,name,version,class,side_effect,contract_json,"
                             "package_path,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                             (code, contract.get("skill_name"), contract.get("skill_version"),
                              contract.get("class"), contract.get("side_effect"), cj, package_path, now, now))
            sid = cur.lastrowid
        return sid

    @staticmethod
    def _refresh_version(row):
        version = resolve_version(row["code"], row["package_path"], row["version"])
        if version != row["version"]:
            row["version"] = version
            contract = json.loads(row["contract_json"])
            contract["skill_version"] = version
            row["contract_json"] = json.dumps(contract, ensure_ascii=False)
        return row

    def list_skills(self):
        return [self._refresh_version(row) for row in self._query("SELECT * FROM skills ORDER BY code")]

    def get_skill(self, skill_id=None, code=None):
        if skill_id is not None:
            r = self._query("SELECT * FROM skills WHERE id=?", (skill_id,))
        else:
            r = self._query("SELECT * FROM skills WHERE code=?", (code,))
        if not r:
            return None
        s = self._refresh_version(r[0])
        s["contract"] = json.loads(s["contract_json"])
        return s

    def delete_skill(self, skill_id):
        self._exec("DELETE FROM skills WHERE id=?", (skill_id,))

    # ---------------- test_cases ----------------
    def replace_cases(self, skill_id, cases):
        self._exec("DELETE FROM test_cases WHERE skill_id=?", (skill_id,))
        now = _now()
        for c in cases:
            self._exec("INSERT INTO test_cases(skill_id,case_key,template,name,level,sources_json,"
                       "assertion,payload_json,scenario_json,expected_json,origin,created_at,updated_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (skill_id, c.get("case_id"), c.get("template"), c.get("name"), c.get("level"),
                        json.dumps(c.get("sources", []), ensure_ascii=False), c.get("assertion"),
                        json.dumps(c.get("payload"), ensure_ascii=False) if c.get("payload") else None,
                        json.dumps(c.get("scenario"), ensure_ascii=False) if c.get("scenario") else None,
                        json.dumps(c.get("expected"), ensure_ascii=False) if c.get("expected") else None,
                        c.get("origin", "ai"), now, now))

    def add_case(self, skill_id, case):
        now = _now()
        cur = self._exec("INSERT INTO test_cases(skill_id,case_key,template,name,level,sources_json,"
                         "assertion,payload_json,scenario_json,expected_json,origin,created_at,updated_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (skill_id, case.get("case_id"), case.get("template"), case.get("name"),
                          case.get("level", "必"), json.dumps(case.get("sources", []), ensure_ascii=False),
                          case.get("assertion"),
                          json.dumps(case.get("payload"), ensure_ascii=False) if case.get("payload") else None,
                          json.dumps(case.get("scenario"), ensure_ascii=False) if case.get("scenario") else None,
                          json.dumps(case.get("expected"), ensure_ascii=False) if case.get("expected") else None,
                          case.get("origin", "manual"), now, now))
        return cur.lastrowid

    def list_cases(self, skill_id):
        rows = self._query("SELECT * FROM test_cases WHERE skill_id=? ORDER BY id", (skill_id,))
        for r in rows:
            r["sources"] = json.loads(r["sources_json"] or "[]")
            r["payload"] = json.loads(r["payload_json"]) if r["payload_json"] else None
            r["scenario"] = json.loads(r["scenario_json"]) if r["scenario_json"] else None
            r["expected"] = json.loads(r["expected_json"]) if r.get("expected_json") else None
        return rows

    def get_case(self, case_id):
        r = self._query("SELECT * FROM test_cases WHERE id=?", (case_id,))
        if not r:
            return None
        c = r[0]
        c["sources"] = json.loads(c["sources_json"] or "[]")
        c["payload"] = json.loads(c["payload_json"]) if c["payload_json"] else None
        c["scenario"] = json.loads(c["scenario_json"]) if c["scenario_json"] else None
        c["expected"] = json.loads(c["expected_json"]) if c.get("expected_json") else None
        return c

    def update_case(self, case_id, fields):
        now = _now()
        sets, args = [], []
        for k in ("case_key", "template", "name", "level", "assertion", "origin"):
            if k in fields:
                sets.append(f"{k}=?"); args.append(fields[k])
        if "payload" in fields:
            sets.append("payload_json=?"); args.append(json.dumps(fields["payload"], ensure_ascii=False))
        if "scenario" in fields:
            sets.append("scenario_json=?"); args.append(json.dumps(fields["scenario"], ensure_ascii=False))
        if "expected" in fields:
            sets.append("expected_json=?"); args.append(json.dumps(fields["expected"], ensure_ascii=False))
        if "sources" in fields:
            sets.append("sources_json=?"); args.append(json.dumps(fields["sources"], ensure_ascii=False))
        sets.append("updated_at=?"); args.append(now)
        args.append(case_id)
        self._exec(f"UPDATE test_cases SET {','.join(sets)} WHERE id=?", args)

    def delete_case(self, case_id):
        self._exec("DELETE FROM test_cases WHERE id=?", (case_id,))

    def delete_cases(self, skill_id, case_ids):
        # 同一事务内检查删除数量。旧页面的 ID 失效或跨技能时整批回滚。
        with self._lock, self._conn:
            cur = self._conn.executemany(
                "DELETE FROM test_cases WHERE skill_id=? AND id=?",
                ((skill_id, cid) for cid in case_ids))
            if cur.rowcount != len(case_ids):
                raise ValueError("用例列表已变化，本次未删除任何用例。请刷新后重新选择。")
            return cur.rowcount

    # ---------------- executions ----------------
    def create_execution(self, skill_id, mode, allow_write, case_filter):
        cur = self._exec("INSERT INTO executions(skill_id,status,mode,allow_write,case_filter_json,started_at) "
                         "VALUES(?,?,?,?,?,?)",
                         (skill_id, "pending", mode, int(allow_write),
                          json.dumps(case_filter) if case_filter else None, _now()))
        return cur.lastrowid

    def update_execution(self, exec_id, **fields):
        sets, args = [], []
        for k, v in fields.items():
            if k in ("results", "metrics", "gates", "checkpoint"):
                sets.append(f"{k}_json=?"); args.append(json.dumps(v, ensure_ascii=False) if v is not None else None)
            else:
                sets.append(f"{k}=?"); args.append(v)
        args.append(exec_id)
        self._exec(f"UPDATE executions SET {','.join(sets)} WHERE id=?", args)

    def get_execution(self, exec_id):
        r = self._query("SELECT * FROM executions WHERE id=?", (exec_id,))
        if not r:
            return None
        e = r[0]
        for k in ("results", "metrics", "gates"):
            e[k] = json.loads(e[f"{k}_json"]) if e.get(f"{k}_json") else None
        e["checkpoint"] = json.loads(e.pop("checkpoint_json") or "null")
        return e

    def legacy_runner(self, exec_id):
        rows = self._query("SELECT line FROM execution_logs WHERE exec_id=? AND "
                           "(line LIKE '[__:__:__]   发送会话消息%' OR line LIKE '[__:__:__]   提交 skill run%') "
                           "ORDER BY seq LIMIT 1", (exec_id,))
        if rows:
            return "chat" if "发送会话消息" in rows[0]["line"] else "winnexo"
        return None

    def claim_resume(self, execution):
        cur = self._exec("UPDATE executions SET status='pending', finished_at=NULL, error=NULL "
                         "WHERE id=? AND status=? AND finished_at IS ?",
                         (execution["id"], execution["status"], execution["finished_at"]))
        if cur.rowcount != 1:
            raise ValueError("执行状态已变化，请刷新页面。")

    def list_executions(self, skill_id=None, limit=50):
        if skill_id is not None:
            return self._query("SELECT id,skill_id,status,mode,started_at,finished_at,token_total,"
                               "duration_total,error FROM executions WHERE skill_id=? ORDER BY id DESC LIMIT ?",
                               (skill_id, limit))
        return self._query("SELECT id,skill_id,status,mode,started_at,finished_at,token_total,"
                           "duration_total,error FROM executions ORDER BY id DESC LIMIT ?", (limit,))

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
                    results_json = f.read()
            rp = os.path.join(d, "report.html")
            if os.path.isfile(rp):
                with open(rp, encoding="utf-8") as f:
                    report_html = f.read()
            lg = os.path.join(d, "logs.txt")
            if os.path.isfile(lg):
                with open(lg, encoding="utf-8") as f:
                    logs = f.read().splitlines()
        metrics_json = json.dumps(meta.get("metrics"), ensure_ascii=False) if meta.get("metrics") is not None else None
        gates_json = json.dumps(meta.get("gates"), ensure_ascii=False) if meta.get("gates") is not None else None
        cf = meta.get("case_filter")
        cf_json = json.dumps(cf, ensure_ascii=False) if cf is not None else None
        cols = ("skill_id,status,mode,allow_write,case_filter_json,started_at,finished_at,results_json,"
                "report_html,metrics_json,gates_json,token_total,duration_total,error")
        vals = (skill_id, meta.get("status"), meta.get("mode"), int(meta.get("allow_write") or 0), cf_json,
                meta.get("started_at"), meta.get("finished_at"), results_json, report_html, metrics_json,
                gates_json, meta.get("token_total"), meta.get("duration_total"), meta.get("error"))
        if exec_id is None:
            ph = ",".join("?" * len(vals))
            exec_id = self._exec(f"INSERT INTO executions({cols}) VALUES({ph})", vals).lastrowid
        else:
            ph = ",".join("?" * (len(vals) + 1))
            self._exec(f"INSERT OR REPLACE INTO executions(id,{cols}) VALUES({ph})", (exec_id, *vals))
        if logs:
            with self._lock:
                self._conn.execute("DELETE FROM execution_logs WHERE exec_id=?", (exec_id,))
                for i, line in enumerate(logs):
                    self._conn.execute("INSERT INTO execution_logs(exec_id,seq,line) VALUES(?,?,?)",
                                       (exec_id, i, line))
                self._conn.commit()
        return 1

    # ---------------- execution logs（持久化实时日志，重启不丢） ----------------
    def append_log(self, exec_id, line):
        if exec_id is None:
            return
        with self._lock:
            seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq),-1)+1 FROM execution_logs WHERE exec_id=?", (exec_id,)).fetchone()[0]
            self._conn.execute("INSERT INTO execution_logs(exec_id,seq,line) VALUES(?,?,?)",
                               (exec_id, seq, line))
            self._conn.commit()

    def get_log_lines(self, exec_id):
        rows = self._query("SELECT line FROM execution_logs WHERE exec_id=? ORDER BY seq", (exec_id,))
        return [r["line"] for r in rows]

    def interrupt_stale_executions(self):
        """启动时把孤儿 running/pending（旧进程线程已亡）置为 failed，避免永久卡「运行中」。"""
        now = _now()
        cur = self._exec("UPDATE executions SET status='failed', finished_at=?, "
                         "error='服务重启导致执行中断，已保留完成的结果' "
                         "WHERE status IN ('running','pending')", (now,))
        return cur.rowcount
