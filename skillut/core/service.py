# -*- coding: utf-8 -*-
"""服务层：CLI/Web 共用的唯一业务逻辑。

skill 导入/用例管理/执行编排/报告。执行复用 harness 引擎，DB 用例为执行事实源
（cases_override + case.payload 覆盖）。Web 长任务经 jobs 后台线程调用本层。
"""
import json
import os
import tempfile
import time

import yaml

import harness
import render_report
from skillut import parser as skill_parser
from skillut.inputs import build_payload
from skillut.runner import build_runner, clean_error
from .store import Store, _now

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 代码态/运行态分离：代码与资产在 ROOT（开发态，可分发）；运行态（DB/上传/结果）落 RUNTIME_HOME，
# 不写进代码目录。SKILLUT_HOME 可自定义运行态根，默认 ~/.skillut。
RUNTIME_HOME = os.environ.get("SKILLUT_HOME") or os.path.join(os.path.expanduser("~"), ".skillut")
DATA_DIR = os.path.join(RUNTIME_HOME, "data")
RUNS_DIR = os.path.join(RUNTIME_HOME, "runs")
DB_PATH = os.path.join(DATA_DIR, "skillut.db")
SKILLS_DIR = os.path.join(DATA_DIR, "skills")
COMMON_CASES = os.path.join(ROOT, "common_cases.yaml")
REPORT_TEMPLATE = os.path.join(ROOT, "report_template.html")


def _templates():
    with open(COMMON_CASES, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _row_to_case(r):
    return {
        "case_id": r["case_key"], "template": r["template"], "name": r["name"],
        "level": r["level"], "sources": r.get("sources", []), "assertion": r.get("assertion"),
        "payload": r.get("payload"), "scenario": r.get("scenario"),
        "expected": r.get("expected"), "origin": r.get("origin", "ai"),
        "input_desc": (r.get("scenario") or {}).get("name", "标准变体"),
        "repeats": 3 if r["template"] in ("C-05", "C-08", "C-11") else (5 if r["template"] == "C-12" else 1),
    }


class Service:
    def __init__(self, store=None):
        self.store = store or Store(DB_PATH)
        os.makedirs(SKILLS_DIR, exist_ok=True)
        from skillut import set_log_sink, set_result_sink
        set_log_sink(lambda exec_id, line: self.store.append_log(exec_id, line))
        set_result_sink(self._persist_partial)

    def _persist_partial(self, exec_id, cases):
        self._annotate_chat_urls(cases)
        token_total = sum((c.get("facts") or {}).get("totalTokens") or 0 for c in cases)
        duration_total = round(sum((c.get("timing") or {}).get("total_sec") or 0 for c in cases), 1)
        self.store.update_execution(exec_id, results=cases,
                                    token_total=token_total, duration_total=duration_total)

    def _chat_url(self, run_id):
        if not run_id:
            return None
        cfg = self.get_winnexo_config()
        domain = (cfg.get("server_domain") or "https://winnexo.amwaynet.com.cn/").rstrip("/")
        tenant = cfg.get("tenant_id") or "10002"
        return f"{domain}/chat?tenant_id={tenant}&chat_id={run_id}"

    def _annotate_chat_urls(self, cases):
        for c in cases:
            rids = c.get("runIds") or []
            c["chat_url"] = self._chat_url(rids[0]) if rids else None
            c["chat_urls"] = [self._chat_url(r) for r in rids if r]

    # ---------------- skills ----------------
    def import_skill(self, path, contract_override=None):
        """从 skill 包导入；contract_override 用于迁移已评审契约。"""
        if contract_override is not None:
            contract = contract_override
            pkg = path
        else:
            parsed = skill_parser.parse_skill(path)
            contract = self._draft_contract(parsed)
            pkg = path
        sid = self.store.upsert_skill(contract, package_path=pkg)
        self.sync_cases(sid)
        return sid

    def _draft_contract(self, parsed):
        # 复用 parser 的草稿生成逻辑（与 CLI parse 一致）
        import io
        from skillut.parser import emit_draft
        tmp = tempfile.mkdtemp()
        draft, _, _ = emit_draft(parsed, tmp)
        with open(draft, encoding="utf-8") as f:
            return yaml.safe_load(f)

    def list_skills(self):
        return self.store.list_skills()

    def get_skill(self, skill_id=None, code=None):
        return self.store.get_skill(skill_id, code)

    def delete_skill(self, skill_id):
        self.store.delete_skill(skill_id)

    def update_contract(self, skill_id, contract):
        skill = self.store.get_skill(skill_id)
        self.store.upsert_skill(contract, package_path=skill.get("package_path"))
        self.sync_cases(skill_id)

    # ---------------- cases ----------------
    def sync_cases(self, skill_id):
        """按契约展开 AI 用例（含 payload），保留 manual/excel 用例。"""
        skill = self.store.get_skill(skill_id)
        contract = skill["contract"]
        templates = _templates()
        existing = self.store.list_cases(skill_id)
        keep = [c for c in existing if c.get("origin") in ("manual", "excel")]
        for c in keep:
            c.setdefault("case_id", c.get("case_key"))
        ai_cases = harness.expand_cases(contract, templates, True)
        # 已有人工/导入的 C-13 真实场景时，跳过 AI C-13 展开，避免重复与「未定义 scenarios」占位
        if any(c.get("template") == "C-13" for c in keep):
            ai_cases = [c for c in ai_cases if c.get("template") != "C-13"]
        for c in ai_cases:
            try:
                c["payload"] = build_payload(contract, c, templates)
            except Exception:
                c["payload"] = None
            c["origin"] = "ai"
        self.store.replace_cases(skill_id, ai_cases + keep)
        return len(ai_cases) + len(keep)

    def list_cases(self, skill_id):
        return self.store.list_cases(skill_id)

    def get_case(self, case_id):
        return self.store.get_case(case_id)

    def add_case(self, skill_id, case, origin="manual"):
        case["origin"] = origin
        return self.store.add_case(skill_id, case)

    def update_case(self, case_id, fields):
        self.store.update_case(case_id, fields)

    def delete_case(self, case_id):
        self.store.delete_case(case_id)

    def upload_cases(self, skill_id, cases, origin="excel"):
        ids = []
        for c in cases:
            c.setdefault("case_id", c.get("case_key") or f"UPLOAD#{len(ids)}")
            c.setdefault("level", "必")
            c.setdefault("sources", ["A"])
            c["origin"] = origin
            ids.append(self.store.add_case(skill_id, c))
        return ids

    # ---------------- winnexo 环境配置 ----------------
    def get_winnexo_config(self):
        cfg = self.store.get_setting("winnexo", {}) or {}
        return {
            "binary": cfg.get("binary", ""),
            "server_domain": cfg.get("server_domain", "https://winnexo.amwaynet.com.cn/"),
            "user_token": cfg.get("user_token", ""),
            "tenant_id": cfg.get("tenant_id", ""),
            "employee": cfg.get("employee", ""),
        }

    def set_winnexo_config(self, cfg):
        self.store.set_setting("winnexo", cfg)

    def test_connection(self, cfg=None):
        from skillut.runner import CliRunner, load_profile
        cfg = cfg or self.get_winnexo_config()
        profile = load_profile(os.path.join(ROOT, "fixtures", "runner_profiles", "winnexo.yaml"))
        runner = CliRunner(profile, env_config=cfg)
        ok, reason = runner.available()
        if not ok:
            return {"ok": False, "stage": "binary", "message": reason}
        data, err, code = runner.health()
        if code == 0 and isinstance(data, dict) and str(data.get("Code")) == "200":
            return {"ok": True, "stage": "health", "message": "连接成功",
                    "tenant": data.get("tenantId"), "employee": data.get("digitalEmployeeName"),
                    "user": data.get("userId")}
        return {"ok": False, "stage": "health", "message": clean_error(err or "健康检查失败")}

    # ---------------- execution ----------------
    def run_test(self, skill_id, case_filter=None, mode="execute", allow_write=False,
                 execute=True, runner_kind="chat", doctor=None, exec_id=None, case_keys=None):
        skill = self.store.get_skill(skill_id)
        if not skill:
            raise ValueError(f"skill {skill_id} 不存在")
        contract = skill["contract"]
        code = contract["skill_code"]
        rows = self.store.list_cases(skill_id)
        override = [_row_to_case(r) for r in rows]
        if case_keys:
            override = [c for c in override if c["case_id"] in set(case_keys)]
        elif case_filter:
            override = [c for c in override if c["template"] in set(case_filter)]
        if exec_id is None:
            exec_id = self.store.create_execution(skill_id, mode, allow_write, case_keys or case_filter)
        self.store.update_execution(exec_id, status="running")
        tmpdir = tempfile.mkdtemp(prefix="skillut_run_")
        cdir = os.path.join(tmpdir, "contracts")
        os.makedirs(cdir)
        with open(os.path.join(cdir, f"{code}.yaml"), "w", encoding="utf-8") as f:
            yaml.safe_dump(contract, f, allow_unicode=True, sort_keys=False)
        out = os.path.join(tmpdir, "results.json")
        runner = None
        if execute:
            runner = build_runner(runner_kind, fixture_dir=os.path.join(ROOT, "fixtures", "mock_runs"),
                                  env_config=self.get_winnexo_config())
        skill_dirs = {}
        pkg = skill.get("package_path")
        if pkg and os.path.isdir(pkg):
            skill_dirs[code] = pkg
        elif os.path.isdir(os.path.join(ROOT, "skills", code)):
            skill_dirs[code] = os.path.join(ROOT, "skills", code)
        ctx = {"skill_dirs": skill_dirs}
        try:
            from skillut import init_cases, set_log_context
            set_log_context(exec_id)
            init_cases(exec_id, override)
            results = harness.run(cdir, COMMON_CASES, out, with_optional=True, execute=execute,
                                  allow_write=allow_write, runner=runner, mode=mode, doctor=doctor,
                                  skill_filter={code}, case_filter=set(case_filter) if case_filter else None,
                                  ctx=ctx, cases_override=override)
            entry = results["skills"][code]
            with open(REPORT_TEMPLATE, encoding="utf-8") as f:
                template = f.read()
            report_html = render_report.render_one(code, entry, results["meta"], out, template)
            cases = entry["cases"]
            self._annotate_chat_urls(cases)
            token_total = sum(c["facts"].get("totalTokens") or 0 for c in cases)
            duration_total = round(sum((c.get("timing") or {}).get("total_sec") or 0 for c in cases), 1)
            # 状态语义：有真实判定才算 done；全阻塞=blocked；执行通道报错=error；异常=failed
            if mode == "dry-run":
                status, err_summary = "done", None
            else:
                real = [c for c in cases if c["verdict"] in ("PASS", "FAIL", "SMOKE")]
                if real:
                    status, err_summary = "done", None
                elif any(c.get("block_kind") == "execution_channel" for c in cases):
                    status = "error"
                    err_summary = next((c["blocked_reasons"][0] for c in cases if c.get("blocked_reasons")),
                                       "执行通道报错，未真实执行")
                else:
                    status = "blocked"
                    err_summary = next((c["blocked_reasons"][0] for c in cases if c.get("blocked_reasons")),
                                       "环境阻塞，未真实执行")
            self.store.update_execution(
                exec_id, status=status, finished_at=_now(), results=cases,
                metrics=entry["metrics"], gates=entry["gates"], report_html=report_html,
                token_total=token_total, duration_total=duration_total, error=err_summary)
        except Exception as e:
            self.store.update_execution(exec_id, status="failed", finished_at=_now(), error=str(e))
            raise
        return exec_id

    def list_executions(self, skill_id=None, limit=50):
        return self.store.list_executions(skill_id, limit)

    def get_execution(self, exec_id):
        return self.store.get_execution(exec_id)

    def get_report_html(self, exec_id):
        e = self.store.get_execution(exec_id)
        return e.get("report_html") if e else None

    def case_progress(self, exec_id):
        """用例进度（合并内存实时态 + 落库结果）：百分比/耗时/结果/会话URL。"""
        import time
        from skillut import get_cases
        e = self.store.get_execution(exec_id)
        if not e:
            return None
        res_map = {c["case_id"]: c for c in (e.get("results") or [])}
        cases = get_cases(exec_id)
        if not cases and e.get("results"):
            cases = [{"case_id": c["case_id"], "name": c.get("name"), "template": c.get("template"),
                      "status": "done", "verdict": c["verdict"]} for c in e["results"]]
        out = []
        for c in cases:
            r = res_map.get(c["case_id"]) or {}
            status = c.get("status") or ("done" if r else "pending")
            if status == "done":
                dur = (r.get("timing") or {}).get("total_sec")
                if dur is None:
                    dur = c.get("elapsed_sec")
                pct = 100
            elif status == "running":
                t0 = c.get("t0")
                dur = round(time.time() - t0, 1) if t0 else None
                pct = None
            else:
                dur, pct = None, 0
            rids = r.get("runIds") or []
            out.append({
                "case_id": c["case_id"], "name": c.get("name"), "template": c.get("template"),
                "status": status, "verdict": c.get("verdict") or r.get("verdict"),
                "percent": pct, "duration_sec": dur,
                "chat_url": self._chat_url(rids[0]) if rids else None,
                "chat_urls": [self._chat_url(x) for x in rids if x],
            })
        return {"status": e["status"], "cases": out}

    def doctor(self):
        from skillut.doctor import run_doctor
        out = os.path.join(DATA_DIR, "doctor.json")
        return run_doctor(out, skill_root=os.path.join(ROOT, "skills"),
                          winnexo_config=self.get_winnexo_config())