# -*- coding: utf-8 -*-
"""服务层：CLI/Web 共用的唯一业务逻辑。

skill 导入/用例管理/执行编排/报告。执行复用 harness 引擎，DB 用例为执行事实源
（cases_override + case.payload 覆盖）。Web 长任务经 jobs 后台线程调用本层。
"""
from contextlib import nullcontext
import json
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile

import yaml

import harness
import render_report
from skillut.cancellation import current
from skillut import parser as skill_parser
from skillut.inputs import build_payload
from skillut.runner import build_runner, clean_error
from .resume import CheckpointRunner, Paused, new_checkpoint, plan_resume
from .store import Store, _now
from .retry_resources import write_scope
from .case_output import save_reply
from .gitstore import build_gitstore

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
    def __init__(self, store_or_db=None):
        from skillut.models import db as _db
        if store_or_db is None:
            store_or_db = _db
        self.store = store_or_db if isinstance(store_or_db, Store) else Store(store_or_db)
        os.makedirs(SKILLS_DIR, exist_ok=True)
        from skillut import set_log_sink, set_result_sink
        set_log_sink(lambda exec_id, line: self.store.append_log(exec_id, line))
        set_result_sink(self._persist_partial)
        # Git 化存储：仓库地址/token 运行态可配置（env / DB settings / 受保护文件）。
        # 未配置则 enabled=False，全链路降级为纯本地，行为与改造前一致。
        self.gitstore = build_gitstore(self.store, RUNTIME_HOME)

    def git_sync_startup(self):
        """启动读路径：拉取产物仓库并物化到本地 DB（缓存重建）。未启用/失败均降级不抛。"""
        gs = self.gitstore
        if not gs or not gs.enabled:
            return {"status": "disabled"}
        try:
            gs.ensure_repo()
            stat = gs.materialize(self.store)
            return {"status": "ok", **stat}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _git_publish(self, method, *args, **kwargs):
        """终态写路径：调用 gitstore 的 publish_* 方法（按名惰性解析），任何异常都吞掉并降级。"""
        gs = self.gitstore
        if not gs or not gs.enabled:
            return None
        try:
            return getattr(gs, method)(*args, **kwargs)
        except Exception:
            return None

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
        """显式迁移优先。普通重导只更新包和版本，保留工作台契约及用例。"""
        existing = None
        if contract_override is not None:
            contract = self._versioned_contract(contract_override, path)
        else:
            parsed = skill_parser.parse_skill(path)
            code = parsed["skill_code"]
            existing = self.store.get_skill(code=code)
            contract = existing["contract"] if existing else None
            if not existing or self._placeholder_contract(contract):
                contract = self._local_contract(code) or contract
            if contract is None:
                contract = self._draft_contract(parsed)
            # 内置契约和工作台契约描述测试规则，技能版本来自本次导入的 SKILL.md。
            contract = dict(contract, skill_version=parsed["skill_version"])
        sid = self.store.upsert_skill(contract, package_path=path)
        # 重导不重建用例，保留原用例 ID 和人工编辑。
        if not existing:
            self.sync_cases(sid)
        self._git_publish("publish_skill", self.store, sid,
                          package_src=path if path and os.path.exists(path) else None)
        return sid

    def import_package(self, path):
        """导入单技能或多技能包（目录或 zip）。

        zip 会解压到 SKILLS_DIR 下持久保存（保证 package_path 长期有效、可被 git 导出）；
        随后逐个发现含 SKILL.md 的技能目录并导入。单个技能解析失败不阻断其余技能。
        返回导入成功的 [skill_id, ...]。
        """
        if not path or not os.path.exists(path):
            raise FileNotFoundError(f"skill 包不存在: {path}")
        roots = self._package_skill_dirs(path)
        if not roots:
            raise ValueError(f"包内未发现可解析的 skill（缺 SKILL.md）：{path}")
        sids, errors = [], []
        for r in roots:
            try:
                sids.append(self.import_skill(r))
            except Exception as e:
                errors.append(f"{os.path.basename(r)}: {e}")
        if not sids:
            raise ValueError("包内所有 skill 均解析失败：" + "；".join(errors))
        return sids

    def _package_skill_dirs(self, path):
        """把包规范化为「单个 skill 目录」列表：zip 先解压，再自顶向下找含 SKILL.md 的目录。"""
        work = path
        if zipfile.is_zipfile(path):
            stem = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.splitext(os.path.basename(path))[0]) or "skill"
            work = os.path.join(SKILLS_DIR, stem)
            if os.path.isdir(work):
                shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work, exist_ok=True)
            with zipfile.ZipFile(path) as z:
                for member in z.namelist():
                    parts = member.replace("\\", "/").split("/")
                    if member.startswith(("/", "\\")) or ".." in parts:  # 防 zip-slip 越界
                        continue
                    z.extract(member, work)
        found = []
        for root, dirs, files in os.walk(work):
            dirs[:] = [d for d in dirs if d not in ("__MACOSX", ".git") and not d.startswith(".")]
            if "SKILL.md" in files:
                found.append(root)
                dirs[:] = []  # 已识别为技能根，不再深入其内部
        found.sort()
        return found

    @staticmethod
    def _placeholder_contract(contract):
        employee = contract.get("employee") or {}
        return (contract.get("contract_version") == "0.1-draft"
                and contract.get("reviewed") is False
                and all(contract.get(k) == "TODO" for k in
                        ("class", "side_effect", "risk", "priority", "owner"))
                and employee.get("bound") == employee.get("unbound") == "TODO"
                and contract.get("systems") == ["TODO"]
                and (contract.get("cleanup") or {}).get("strategy") == "TODO")

    @staticmethod
    def _local_contract(code):
        if not code or os.path.basename(code) != code or code in (".", ".."):
            raise ValueError("技能编码必须是文件名")
        filename = os.path.join(ROOT, "contracts", code + ".yaml")
        if not os.path.isfile(filename):
            return None
        with open(filename, encoding="utf-8") as f:
            contract = yaml.safe_load(f)
        if not isinstance(contract, dict) or contract.get("skill_code") != code:
            raise ValueError(f"契约编码与技能不一致：{code}")
        return contract

    def _draft_contract(self, parsed):
        from skillut.parser import emit_draft
        with tempfile.TemporaryDirectory() as tmp:
            draft, _, _ = emit_draft(parsed, tmp)
            with open(draft, encoding="utf-8") as f:
                return yaml.safe_load(f)

    @staticmethod
    def _versioned_contract(contract, path):
        version = skill_parser.resolve_version(contract["skill_code"], path, contract.get("skill_version"))
        return dict(contract, skill_version=version)

    def list_skills(self):
        # 本地包可能在导入后更新。只刷新读取结果，不改动契约的更新时间和历史报告。
        skills = self.store.list_skills()
        for skill in skills:
            skill["version"] = skill_parser.resolve_version(skill["code"], skill["package_path"], skill["version"])
        return skills

    def get_skill(self, skill_id=None, code=None):
        skill = self.store.get_skill(skill_id, code)
        if skill:
            skill["contract"] = self._versioned_contract(skill["contract"], skill["package_path"])
            skill["version"] = skill["contract"]["skill_version"]
        return skill

    def delete_skill(self, skill_id):
        skill = self.store.get_skill(skill_id)
        code = skill["code"] if skill else None
        self.store.delete_skill(skill_id)
        if code:
            self._git_publish("publish_delete_skill", self.store, code)

    def update_contract(self, skill_id, contract):
        skill = self.store.get_skill(skill_id)
        pkg = skill.get("package_path")
        self.store.upsert_skill(self._versioned_contract(contract, pkg), package_path=pkg)
        self.sync_cases(skill_id)
        self._git_publish("publish_skill", self.store, skill_id,
                          package_src=pkg if pkg and os.path.exists(pkg) else None)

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
        c = self.store.get_case(case_id)
        self.store.update_case(case_id, fields)
        if c and c.get("skill_id"):
            self._git_publish("publish_cases", self.store, c["skill_id"])

    def delete_case(self, case_id):
        c = self.store.get_case(case_id)
        skill_id = c.get("skill_id") if c else None
        self.store.delete_case(case_id)
        if skill_id:
            self._git_publish("publish_cases", self.store, skill_id)

    def delete_cases(self, skill_id, case_ids):
        return self.store.delete_cases(skill_id, case_ids)

    def upload_cases(self, skill_id, cases, origin="excel"):
        ids = []
        for c in cases:
            c.setdefault("case_id", c.get("case_key") or f"UPLOAD#{len(ids)}")
            c.setdefault("level", "必")
            c.setdefault("sources", ["A"])
            c["origin"] = origin
            ids.append(self.store.add_case(skill_id, c))
        self._git_publish("publish_cases", self.store, skill_id)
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

    # ---------------- git 化存储配置（仓库地址/分支/启用入库；token 走受保护文件） ----------------
    def get_git_config(self):
        cfg = self.store.get_setting("gitstore", {}) or {}
        st = self.gitstore.sync_status() if self.gitstore else {}
        return {
            "enabled": bool(cfg.get("enabled")),
            "repo_url": cfg.get("repo_url", ""),
            "branch": cfg.get("branch", "main"),
            "token_set": bool(self.gitstore and self.gitstore.credential),
            "auth": st.get("auth", "none"),
            "status": st,
        }

    def set_git_config(self, cfg):
        cur = self.store.get_setting("gitstore", {}) or {}
        for k in ("enabled", "repo_url", "branch"):
            if k in cfg:
                cur[k] = cfg[k]
        self.store.set_setting("gitstore", cur)
        if "token" in cfg:  # token 绝不入库，只写 RUNTIME_HOME 下受保护文件
            from .gitstore import save_credentials
            save_credentials(RUNTIME_HOME, cfg.get("username"), cfg.get("token"))
        self.gitstore = build_gitstore(self.store, RUNTIME_HOME)  # 重新装配使配置生效
        return self.get_git_config()

    def git_sync_now(self, kind="all", skill_id=None, exec_id=None):
        """手动同步/失败重试。kind: pull|skill|execution|all。异常降级为 error，不抛。"""
        gs = self.gitstore
        if not gs or not gs.enabled:
            return {"status": "disabled"}
        try:
            gs.ensure_repo()
            if kind == "pull":
                return {"status": "ok", **gs.materialize(self.store)}
            if kind == "skill" and skill_id:
                return gs.publish_skill(self.store, skill_id)
            if kind == "execution" and exec_id:
                return gs.publish_execution(self.store, exec_id)
            for s in self.store.list_skills():
                pkg = s.get("package_path")
                gs.export_skill(s, pkg if pkg and os.path.exists(pkg) else None)
                gs.export_cases(s["code"], self.store.list_cases(s["id"]))
            for e in self.store.list_executions(limit=100000):
                ex = self.store.get_execution(e["id"])
                sk = self.store.get_skill(e["skill_id"])
                if ex and sk:
                    gs.export_execution(sk["code"], ex, self.store.get_log_lines(e["id"]))
            gs.rebuild_index(self.store)
            return gs.commit_push("chore: 手动全量同步运行态产物")
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def test_git_connection(self):
        """验证 git 仓库可达且 token（若有）有访问权限。返回 {ok, message}。"""
        gs = self.gitstore
        if not gs or not gs.configured:
            return {"ok": False, "message": "Git 存储未配置（缺仓库地址或认证方式）"}
        return gs.test_connection()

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
    def review_cases(self, execution, skill):
        """仅允许重新发起评审前整批跳过、且定义未变的写类用例。"""
        if (not skill or execution["status"] != "blocked" or execution["mode"] != "execute"
                or skill["class"] not in ("W", "C", "O") or skill["contract"].get("reviewed")
                or skill["contract"].get("mock_only") or skill["updated_at"] > execution["started_at"]):
            return []
        results = execution.get("results") or []
        if not results or any(c.get("verdict") != "SKIP" or c.get("runIds")
                              or not any(check.get("desc") == "契约已评审" and check.get("ok") is False
                                         for check in c.get("checks", [])) for c in results):
            return []
        keys = [c["case_id"] for c in results]
        selected = set(keys)
        rows = [r for r in self.list_cases(skill["id"]) if r["case_key"] in selected]
        if (len(selected) != len(keys) or [r["case_key"] for r in rows] != keys
                or any(r["updated_at"] > execution["started_at"] for r in rows)):
            return []
        return keys

    def review_for_run(self, skill, basis):
        contract = dict(skill["contract"], reviewed=True)
        contract["budget"] = dict(contract.get("budget") or {}, basis=basis)
        defects = harness.validate_contract(contract)
        if defects:
            raise ValueError("；".join(defects))
        # 仅更新评审信息，不重新展开或替换原有用例。
        self.store.upsert_skill(contract, package_path=skill.get("package_path"))

    def resume_plan(self, execution):
        return plan_resume(execution, self.store, _row_to_case)

    def retry_runner(self, execution):
        if execution["mode"] == "dry-run":
            return None
        if execution["mode"] == "mock":
            return "mock"
        return ((execution.get("checkpoint") or {}).get("runner")
                or self.store.legacy_runner(execution["id"]))

    def validate_retry(self, execution, key, runner, allow_write):
        """只重试已有结果的一条用例，批次中的其他用例可以仍在执行。"""
        from skillut import get_cases
        if execution["status"] == "pending" or any(
                c["case_id"] == key and c["status"] != "done" for c in get_cases(execution["id"])):
            raise ValueError("用例正在执行或等待中，请结束后再重试。")
        results = [c for c in execution.get("results") or [] if c.get("case_id") == key]
        if len(results) != 1 or not results[0].get("verdict"):
            raise ValueError("原执行中没有唯一的已结束用例，请刷新后核对。")
        skill = self.get_skill(execution["skill_id"])
        matches = [row for row in self.list_cases(execution["skill_id"]) if row["case_key"] == key]
        if not skill or len(matches) != 1:
            raise ValueError("当前用例已删除或编号重复，请在技能详情中核对。")
        if execution["mode"] != "dry-run":
            original = self.retry_runner(execution)
            if (original and original != runner) or (not original and runner == "mock"):
                raise ValueError("重试需使用原执行器，请刷新后重新确认。")
            if skill["class"] in ("W", "C", "O") and not allow_write:
                raise ValueError("请重新确认本次重试的写类授权。")
        return _row_to_case(matches[0])

    def run_test(self, skill_id, case_filter=None, mode="execute", allow_write=False,
                 execute=True, runner_kind="chat", doctor=None, exec_id=None, case_keys=None,
                 resume_chat=None, resume_plan=None, retry_key=None, retry_batch=None, retry_scope=None,
                 schedule_cases=None):
        skill = self.store.get_skill(skill_id)
        if not skill:
            raise ValueError(f"skill {skill_id} 不存在")
        contract = skill["contract"]
        code = contract["skill_code"]
        if retry_key:
            # 排队时主任务可能还未结束。此处读取最新结果，只替换原位置上的一条。
            previous = self.get_execution(exec_id)
            if not previous or previous["skill_id"] != skill_id or previous["mode"] != mode:
                raise ValueError("原执行或执行模式已变化。")
            target = self.validate_retry(previous, retry_key, runner_kind, allow_write)
            if retry_batch and write_scope(contract, target, mode, runner_kind) != retry_scope:
                raise ValueError("排队期间写入目标已变更，请核对后再试。")
            override = [target if c["case_id"] == retry_key else c for c in previous["results"]]
        elif resume_plan:
            checkpoint = resume_plan.checkpoint
            if new_checkpoint(skill, resume_plan.cases, runner_kind)["definition"] != checkpoint["definition"]:
                raise ValueError("技能契约已变更，请重新发起测试。")
            override = [resume_plan.completed.get(c["case_id"], c) for c in resume_plan.cases]
        else:
            override = [_row_to_case(r) for r in self.store.list_cases(skill_id)]
            if case_keys:
                selected = set(case_keys)
                override = [c for c in override if c["case_id"] in selected]
                if len(case_keys) == 1 and len(override) != 1:
                    raise ValueError("当前用例已删除或编号重复，请在技能详情中核对。")
            elif case_filter:
                override = [c for c in override if c["template"] in set(case_filter)]
            checkpoint = new_checkpoint(skill, override, runner_kind)
        completed = list(resume_plan.completed.values()) if resume_plan else []
        if retry_key:
            completed = [c for c in override if c["case_id"] != retry_key]
        # 仅供服务切换时接管同一条只读测试，已判定的前缀和已发送的会话都不能重提。
        if resume_chat:
            previous = self.store.get_execution(exec_id)
            if (not previous or previous["skill_id"] != skill_id or runner_kind != "chat"
                    or not execute or mode != "execute" or allow_write or contract["class"] != "R"
                    or previous["mode"] != mode or previous["allow_write"]
                    or previous["status"] not in ("running", "failed")):
                raise ValueError("只允许接管原执行中的只读会话")
            completed = previous["results"] or []
            keys = [c["case_id"] for c in override]
            active, session_id = resume_chat
            stored_keys = previous["case_filter_json"] or []
            if isinstance(stored_keys, str):
                stored_keys = json.loads(stored_keys)
            if (not session_id or keys != stored_keys
                    or len(completed) >= len(keys) or keys[len(completed)] != active
                    or any(not c.get("verdict") for c in completed)
                    or keys[:len(completed)] != [c["case_id"] for c in completed]
                    or override[len(completed)]["template"] in ("C-00", "C-04", "C-05", "C-08", "C-11", "C-12")):
                raise ValueError("原执行进度与当前用例不一致，拒绝重复提交")
            override[:len(completed)] = completed
            checkpoint["sessions"][active] = [session_id]
        if exec_id is None:
            exec_id = self.store.create_execution(skill_id, mode, allow_write, case_keys or case_filter)
        if not retry_key:
            self.store.update_execution(exec_id, status="running", error=None, finished_at=None,
                                        checkpoint=checkpoint, metrics=None, gates=None)
        tmpdir = tempfile.mkdtemp(prefix="skillut_run_")
        cdir = os.path.join(tmpdir, "contracts")
        os.makedirs(cdir)
        with open(os.path.join(cdir, f"{code}.yaml"), "w", encoding="utf-8") as f:
            yaml.safe_dump(contract, f, allow_unicode=True, sort_keys=False)
        out = os.path.join(tmpdir, "results.json")
        env_config = self.get_winnexo_config() if execute else None
        checkpoint_lock = threading.Lock()

        def new_runner():
            if not execute:
                return None
            instance = build_runner(runner_kind, fixture_dir=os.path.join(ROOT, "fixtures", "mock_runs"),
                                    env_config=env_config)
            if (not retry_key and mode == "execute" and runner_kind in ("chat", "winnexo")
                    and contract["class"] in ("R", "G") and not allow_write):
                return CheckpointRunner(instance, checkpoint,
                                        lambda: self.store.update_execution(exec_id, checkpoint=checkpoint),
                                        checkpoint_lock)
            return instance

        runner = new_runner()
        skill_dirs = {}
        pkg = skill.get("package_path")
        if pkg and os.path.isdir(pkg):
            skill_dirs[code] = pkg
        elif os.path.isdir(os.path.join(ROOT, "skills", code)):
            skill_dirs[code] = os.path.join(ROOT, "skills", code)
        ctx = {"skill_dirs": skill_dirs, "skill_package": pkg,
               "save_reply": lambda case, content: save_reply(RUNS_DIR, exec_id, case, content)}
        if schedule_cases:
            # 每条并行用例独占执行器，避免会话、轮询和停止请求串到其他用例。
            def schedule(cases, indices, run_one):
                schedule_cases(cases, indices, contract, mode, runner_kind,
                               lambda case, index: run_one(case, runner if index == indices[0] else new_runner()))
            ctx["schedule_cases"] = schedule
        try:
            from skillut import init_cases, progress, set_case_state, set_log_context
            set_log_context(exec_id, retry_key=retry_key)
            if retry_key:
                ctx["retry_key"] = retry_key
                progress(f"重试 {retry_key}，保留原执行 #{exec_id} 的其他 {len(completed)} 条结果")
            if execute:
                progress(f"执行器：{runner_kind}")
            if not retry_key:
                init_cases(exec_id, override)
                for c in completed:
                    set_case_state(c["case_id"], "done", c["verdict"])
            if completed:
                ctx["completed_ids"] = {c["case_id"] for c in completed}
            if resume_chat:
                progress(f"服务切换，保留 {len(completed)} 条已完成结果，继续查询 {active} 原会话")
            if resume_plan:
                self._persist_partial(exec_id, completed)
                progress(f"断点继续：保留 {len(completed)} 条结果，从 {resume_plan.pending[0]} "
                         f"继续执行 {len(resume_plan.pending)} 条用例")
            results = harness.run(cdir, COMMON_CASES, out, with_optional=True, execute=execute,
                                  allow_write=allow_write, runner=runner, mode=mode, doctor=doctor,
                                  skill_filter={code}, case_filter=set(case_filter) if case_filter else None,
                                  ctx=ctx, cases_override=override)
            entry = results["skills"][code]
            if retry_key:
                if entry["contract_validation"]["defects"] or not target.get("verdict"):
                    raise ValueError("契约无效或未获得用例判定，请检查后再试。")
                # 完成判定到关闭停止信号之间仍可能收到停止请求。
                if target.get("block_kind") == "user_stop" or (current() and current().all):
                    progress(f"已停止重试 {retry_key}，保留原结果和报告。")
                    return exec_id
            # 远程调用可并发。仅合并、渲染和提交需要对同一执行串行化。
            with retry_batch.lock if retry_batch else nullcontext():
                if retry_batch and retry_batch.changed:
                    latest = self.store.get_execution(exec_id, refresh=True)["results"]
                    merged = [target if c["case_id"] == retry_key else c for c in latest]
                    harness.summarize_cases(entry, merged, harness.build_adapters(doctor), mode, runner)
                    with open(out, "w", encoding="utf-8") as f:
                        json.dump(results, f, ensure_ascii=False, indent=2)
                self._save_results(exec_id, code, entry, results["meta"], out, mode,
                                   target if retry_key else None, retry_batch)
            if retry_key:
                progress(f"重试 {retry_key} → {target['verdict']}，已更新执行 #{exec_id} 的结果和报告")
            if not retry_batch:
                self.publish_execution(exec_id)
        except Paused as e:
            if retry_key:
                raise
            progress(f"暂停执行：{e}")
            self.store.update_execution(exec_id, status="paused", error=str(e), finished_at=_now())
        except Exception as e:
            if retry_key:
                raise
            self.store.update_execution(exec_id, status="failed", finished_at=_now(), error=str(e))
            self.publish_execution(exec_id)
            raise
        return exec_id

    def publish_execution(self, exec_id):
        self._git_publish("publish_execution", self.store, exec_id)

    def _save_results(self, exec_id, code, entry, meta, out, mode, target, retry_batch):
        with open(REPORT_TEMPLATE, encoding="utf-8") as f:
            template = f.read()
        report_html = render_report.render_one(code, entry, meta, out, template)
        cases = entry["cases"]
        self._annotate_chat_urls([target] if target else cases)
        token_total = sum(c["facts"].get("totalTokens") or 0 for c in cases)
        duration_total = round(sum((c.get("timing") or {}).get("total_sec") or 0 for c in cases), 1)
        # 状态语义：有真实判定才算 done；全阻塞=blocked；执行通道报错=error；异常=failed
        defects = entry["contract_validation"]["defects"]
        if current() and current().all:
            status, err_summary = "stopped", "用户停止了本次执行"
        elif defects:
            status, err_summary = "blocked", "契约校验未通过：" + "；".join(defects)
        elif not cases:
            status, err_summary = "blocked", "没有匹配的测试用例，请检查所选编号"
        elif mode == "dry-run":
            status, err_summary = "done", None
        else:
            real = [c for c in cases if c["verdict"] in ("PASS", "FAIL", "SMOKE")]
            if real:
                status, err_summary = "done", None
            elif any(c.get("block_kind") == "user_stop" for c in cases):
                status, err_summary = "stopped", "用户停止了用例"
            elif any(c.get("block_kind") == "execution_channel" for c in cases):
                status = "error"
                err_summary = next((c["blocked_reasons"][0] for c in cases if c.get("blocked_reasons")),
                                   "执行通道报错，未真实执行")
            else:
                status = "blocked"
                err_summary = next((c["blocked_reasons"][0] for c in cases if c.get("blocked_reasons")),
                                   "环境阻塞，未真实执行")
        self.store.update_execution(
            exec_id, status="running" if retry_batch else status, finished_at=_now(), results=cases,
            metrics=entry["metrics"], gates=entry["gates"], report_html=report_html,
            token_total=token_total, duration_total=duration_total, error=err_summary)
        if retry_batch:
            retry_batch.changed = True
            retry_batch.status = status

    def delete_execution(self, exec_id):
        from skillut import forget_execution
        from .case_output import delete_replies
        results = self.store.delete_execution(exec_id)
        forget_execution(exec_id)
        delete_replies(RUNS_DIR, exec_id, results)

    def list_executions(self, skill_id=None, limit=50):
        return self.store.list_executions(skill_id, limit)

    def get_execution(self, exec_id):
        execution = self.store.get_execution(exec_id)
        if execution and execution.get("metrics"):
            metrics = render_report.current_metrics(execution["metrics"])
            execution["metrics"] = execution["metrics_json"] = metrics
        return execution

    def get_report_html(self, exec_id):
        e = self.store.get_execution(exec_id)
        return render_report.current_report_html(e.get("report_html")) if e else None

    def case_progress(self, exec_id):
        """用例进度（合并内存实时态 + 落库结果）：百分比/耗时/结果/会话URL。"""
        import time
        from skillut import get_cases
        e = self.store.get_execution(exec_id)
        if not e:
            return None
        res_map = {c["case_id"]: c for c in (e.get("results") or [])}
        cases = get_cases(exec_id)
        checkpoint = e.get("checkpoint") or {}
        if e["status"] in ("paused", "failed") and checkpoint.get("keys"):
            names = {r["case_key"]: r["name"] for r in self.list_cases(e["skill_id"])}
            cases = [{"case_id": key, "name": names.get(key), "template": key.split("#")[0],
                      "status": "done" if key in res_map else "pending"} for key in checkpoint["keys"]]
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
            rids = r.get("runIds") or checkpoint.get("sessions", {}).get(c["case_id"], [])
            out.append({
                "case_id": c["case_id"], "name": c.get("name"), "template": c.get("template"),
                "status": status, "verdict": c.get("verdict") or r.get("verdict"),
                "stopped": r.get("block_kind") == "user_stop",
                "percent": pct, "duration_sec": dur,
                "chat_url": self._chat_url(rids[0]) if rids else None,
                "chat_urls": [self._chat_url(x) for x in rids if x],
            })
        return {"skill_id": e["skill_id"], "status": e["status"], "cases": out}

    def load_doctor(self):
        try:
            with open(os.path.join(DATA_DIR, "doctor.json"), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def doctor(self):
        from skillut.doctor import run_doctor
        out = os.path.join(DATA_DIR, "doctor.json")
        return run_doctor(out, skill_root=os.path.join(ROOT, "skills"),
                          winnexo_config=self.get_winnexo_config())
