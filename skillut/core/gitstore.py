# -*- coding: utf-8 -*-
"""运行态 Git 化存储客户端（方案：docs/运行态Git化存储方案.md）。

模型：独立产物仓库为唯一权威存储；本地 SQLite 为运行态缓存。
  读路径：pull(fetch+reset) → materialize(工作树文件 → DB)
  写路径：终态 export_*(DB → 工作树文件) → commit_push(add/commit/rebase/push/远端校验)

纪律：
  * token 只从 env SKILLUT_GIT_TOKEN 或 RUNTIME_HOME/git_credentials.json 读取，
    绝不入 DB / 产物仓库 / 代码仓库 / 日志 / 异常串（_scrub 强制清洗）。
  * 所有写 git 操作在单一 RLock 下串行，避免后台执行线程与 Web 请求竞争工作树。
  * 执行期增量落库只写 DB、不碰 git；仅终态由 service 调用 publish_* 同步。
  * 同步失败降级为 pending + last_error，绝不抛断主业务流程。

仓库地址/分支/启用开关/token 均运行态可配置，见 build_gitstore()。
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit, urlunsplit

import yaml

SCHEMA_VERSION = 1
_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _safe(name):
    """把任意 skill_code / exec_id 清洗成安全的单段路径名。"""
    s = _SAFE_RE.sub("_", str(name if name is not None else "_")).strip(".")
    return s or "_"


def _maybe_json(v):
    if v is None:
        return None
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (ValueError, TypeError):
        return None


def _auth_url(repo_url, credential):
    """HTTPS 且带凭据时把 token 拼进一次性远端 URL（不写入 .git/config）；SSH 原样返回。"""
    if not repo_url:
        return repo_url
    if repo_url.startswith("git@") or repo_url.startswith("ssh://"):
        return repo_url
    if credential and repo_url.startswith("https://"):
        user, token = credential
        parts = urlsplit(repo_url)
        netloc = f"{quote(user or 'oauth2', safe='')}:{quote(token, safe='')}@{parts.hostname}"
        if parts.port:
            netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    return repo_url


def _resolve_credential(runtime_home):
    """token 优先级：env SKILLUT_GIT_TOKEN > RUNTIME_HOME/git_credentials.json。username 取文件。"""
    username = None
    token = os.environ.get("SKILLUT_GIT_TOKEN") or None
    path = os.path.join(runtime_home, "git_credentials.json")
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                username = d.get("username")
                token = token or d.get("token")
        except (ValueError, OSError):
            pass
    if not token:
        return None
    return (username or "oauth2", token)


def save_credentials(runtime_home, username, token):
    """把 token 写入受保护文件（RUNTIME_HOME 下，天然不在代码仓库内）。token 为空则删除文件。"""
    os.makedirs(runtime_home, exist_ok=True)
    path = os.path.join(runtime_home, "git_credentials.json")
    if not token:
        if os.path.isfile(path):
            os.remove(path)
        return path
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"username": username or "oauth2", "token": token}, f, ensure_ascii=False)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


class GitStoreError(Exception):
    def __init__(self, message, code="GIT_ERROR"):
        super().__init__(message)
        self.code = code


class GitStore:
    def __init__(self, repo_url=None, workdir=None, branch="main", credential=None, enabled=False):
        self.repo_url = repo_url or None
        self.branch = branch or "main"
        self.workdir = workdir or None
        self.credential = credential
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._last_push_at = None
        self._last_error = None
        self._pending = 0

    # ---------------- 状态 ----------------
    @property
    def configured(self):
        return bool(self.repo_url and self.workdir)

    @property
    def enabled(self):
        return bool(self._enabled and self.configured)

    def sync_status(self):
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "repo_url": self._mask_repo(),
            "branch": self.branch,
            "auth": "ssh" if self._is_ssh() else ("token" if self.credential else "none"),
            "last_push_at": self._last_push_at,
            "last_error": self._last_error,
            "pending": self._pending,
        }

    def test_connection(self):
        """用 ls-remote 验证仓库可达、认证有效（仅只读探测，不写任何数据）。异常均降级为错误描述。"""
        if not self.configured:
            return {"ok": False, "message": "仓库地址未配置"}
        if not self.repo_url:
            return {"ok": False, "message": "仓库地址为空"}
        try:
            proc = self._git(["ls-remote", self._remote(), f"refs/heads/{self.branch}"], check=False,
                             cwd=self.workdir if self.workdir and os.path.isdir(self.workdir) else tempfile.gettempdir())
            if proc.returncode != 0:
                err = self._scrub((proc.stderr or proc.stdout).strip() or "")
                return {"ok": False, "message": err}
            parts = proc.stdout.split()
            remote_head = parts[0] if parts else None
            return {"ok": True, "message": f"仓库可达，分支 {self.branch}" +
                    (f"，远端 HEAD={remote_head}" if remote_head else "（空仓库，无提交）")}
        except GitStoreError as e:
            return {"ok": False, "message": str(e)}
        except Exception as e:
            return {"ok": False, "message": str(e)}

    def _is_ssh(self):
        return bool(self.repo_url) and (self.repo_url.startswith("git@") or self.repo_url.startswith("ssh://"))

    def _mask_repo(self):
        # repo_url 从不内嵌凭据（token 走一次性 URL），此处仍防御性掩码
        return re.sub(r"://[^/@\s]+@", "://***@", self.repo_url or "")

    def _scrub(self, text):
        if not text:
            return text or ""
        out = text
        if self.credential and self.credential[1]:
            out = out.replace(self.credential[1], "***")
        return re.sub(r"://[^/@\s]+@", "://***@", out)

    # ---------------- git 原语 ----------------
    def _git(self, args, check=True, cwd=None):
        cwd = cwd or self.workdir
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.setdefault("GIT_AUTHOR_NAME", "skillut")
        env.setdefault("GIT_AUTHOR_EMAIL", "skillut@localhost")
        env.setdefault("GIT_COMMITTER_NAME", "skillut")
        env.setdefault("GIT_COMMITTER_EMAIL", "skillut@localhost")
        proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        if check and proc.returncode != 0:
            raise GitStoreError(self._scrub((proc.stderr or proc.stdout).strip()) or f"git {' '.join(args)} 失败")
        return proc

    def _remote(self):
        return _auth_url(self.repo_url, self.credential)

    def _abs(self, rel):
        return os.path.join(self.workdir, *rel.split("/"))

    def _head_sha(self):
        p = self._git(["rev-parse", "HEAD"], check=False)
        return p.stdout.strip() if p.returncode == 0 else None

    def ensure_repo(self):
        """首次 init/clone；已存在则 fetch。空远端会生成初始提交使分支诞生。"""
        with self._lock:
            if not self.configured:
                raise GitStoreError("Git 存储未配置（缺 repo_url 或 workdir）", "NOT_CONFIGURED")
            os.makedirs(self.workdir, exist_ok=True)
            if not os.path.isdir(os.path.join(self.workdir, ".git")):
                self._git(["init", "-q", "-b", self.branch])
            self.pull()

    def pull(self):
        """读路径：拉取远端并对齐本地工作树；远端为空则确保本地有初始提交。返回是否拉到远端分支。"""
        with self._lock:
            proc = self._git(["fetch", "--no-tags", self._remote(), self.branch], check=False)
            if proc.returncode == 0 and self._git(["rev-parse", "--verify", "-q", "FETCH_HEAD"], check=False).returncode == 0:
                self._git(["checkout", "-q", "-B", self.branch, "FETCH_HEAD"], check=False)
                self._git(["reset", "--hard", "-q", "FETCH_HEAD"], check=False)
                self._git(["clean", "-fdq"], check=False)
                return True
            self._ensure_initial_commit()
            return False

    def _ensure_initial_commit(self):
        if self._git(["rev-parse", "--verify", "-q", "HEAD"], check=False).returncode == 0:
            return
        self._write_manifest()
        if not os.path.isfile(self._abs("index.json")):
            self._write_json("index.json", {"schema": SCHEMA_VERSION, "generated_at": _now_iso(), "skills": []})
        self._git(["add", "-A"])
        self._git(["commit", "-q", "-m", "chore: 初始化产物仓库"], check=False)

    def _write_manifest(self):
        self._write_json("manifest.json", {"schema": SCHEMA_VERSION, "generated_at": _now_iso()})

    def commit_push(self, message):
        """add -A → commit → rebase 远端 → push → 远端校验。失败降级为 error，不抛。"""
        with self._lock:
            if not self.enabled:
                self._pending += 1
                return {"status": "skipped", "reason": "disabled"}
            try:
                if not os.path.isdir(os.path.join(self.workdir, ".git")):
                    self.ensure_repo()
                self._git(["add", "-A"])
                if not self._git(["status", "--porcelain"], check=False).stdout.strip():
                    return {"status": "clean"}
                self._git(["commit", "-q", "-m", message])
                self._rebase_and_push()
                self._last_push_at = _now_iso()
                self._last_error = None
                if self._pending:
                    self._pending = 0
                return {"status": "pushed", "commit": self._head_sha(), "remote_verified": True}
            except GitStoreError as e:
                self._last_error = f"[{e.code}] {e}"
                self._pending += 1
                return {"status": "error", "error": str(e), "code": e.code}

    def _rebase_and_push(self):
        fetch = self._git(["fetch", "--no-tags", self._remote(), self.branch], check=False)
        if fetch.returncode == 0 and self._git(["rev-parse", "--verify", "-q", "FETCH_HEAD"], check=False).returncode == 0:
            rb = self._git(["rebase", "FETCH_HEAD"], check=False)
            if rb.returncode != 0:
                self._resolve_rebase()
        push = self._git(["push", self._remote(), f"HEAD:refs/heads/{self.branch}"], check=False)
        if push.returncode != 0:
            raise GitStoreError(self._scrub((push.stderr or push.stdout).strip()) or "push 失败", "PUSH_FAILED")
        self._verify_remote()

    def _resolve_rebase(self):
        """冲突时取本地刚导出的版本（rebase 中 theirs=我们的提交）；无法解决则 abort 报错。"""
        conf = self._git(["diff", "--name-only", "--diff-filter=U"], check=False)
        paths = [p for p in conf.stdout.splitlines() if p.strip()]
        if not paths:
            self._git(["rebase", "--abort"], check=False)
            raise GitStoreError("rebase 冲突但无法定位冲突文件", "CONFLICT")
        self._git(["checkout", "--theirs", "--", *paths], check=False)
        self._git(["add", "-A", "--", *paths], check=False)
        cont = self._git(["-c", "core.editor=true", "rebase", "--continue"], check=False)
        if cont.returncode != 0:
            self._git(["rebase", "--abort"], check=False)
            raise GitStoreError("rebase 冲突自动解决失败，已 abort，本地数据完好待重试", "CONFLICT")

    def _verify_remote(self):
        local = self._head_sha()
        ls = self._git(["ls-remote", self._remote(), f"refs/heads/{self.branch}"], check=False)
        if ls.returncode != 0:
            raise GitStoreError(self._scrub((ls.stderr or ls.stdout).strip()) or "ls-remote 失败", "VERIFY_FAILED")
        parts = ls.stdout.split()
        remote = parts[0] if parts else None
        if not local or remote != local:
            raise GitStoreError(f"远端校验失败 local={local} remote={remote}", "VERIFY_FAILED")

    # ---------------- 写文件原语 ----------------
    def _write_text(self, rel, text):
        path = self._abs(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        return rel

    def _write_json(self, rel, obj):
        return self._write_text(rel, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")

    def _write_yaml(self, rel, obj):
        return self._write_text(rel, yaml.safe_dump(obj, allow_unicode=True, sort_keys=False))

    def _copy_file(self, src, rel):
        path = self._abs(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        shutil.copy2(src, path)
        return rel

    def _sync_dir(self, src, rel_dir):
        dest = self._abs(rel_dir)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        out = []
        for root, _, files in os.walk(dest):
            for fn in files:
                rel = os.path.relpath(os.path.join(root, fn), self.workdir).replace(os.sep, "/")
                out.append(rel)
        return out

    # ---------------- 导出（DB/文件 → 工作树） ----------------
    def export_skill(self, skill_row, package_src=None):
        code = _safe(skill_row["code"])
        base = f"skills/{code}"
        contract = skill_row.get("contract")
        if contract is None:
            contract = _maybe_json(skill_row.get("contract_json")) or {}
        meta = {
            "code": skill_row["code"], "name": skill_row.get("name"), "version": skill_row.get("version"),
            "class": skill_row.get("class"), "side_effect": skill_row.get("side_effect"),
            "created_at": skill_row.get("created_at"), "updated_at": skill_row.get("updated_at"),
            "has_package": bool(package_src),
        }
        paths = [self._write_json(f"{base}/meta.json", meta),
                 self._write_yaml(f"{base}/contract.yaml", contract)]
        if package_src and os.path.isdir(package_src):
            paths += self._sync_dir(package_src, f"{base}/package")
        elif package_src and os.path.isfile(package_src):
            paths.append(self._copy_file(package_src, f"{base}/package/{os.path.basename(package_src)}"))
        return paths

    def export_cases(self, skill_code, case_rows):
        code = _safe(skill_code)
        cases = [{
            "case_id": r.get("case_key"), "template": r.get("template"), "name": r.get("name"),
            "level": r.get("level"), "sources": r.get("sources", []), "assertion": r.get("assertion"),
            "payload": r.get("payload"), "scenario": r.get("scenario"), "expected": r.get("expected"),
            "origin": r.get("origin", "ai"),
        } for r in case_rows]
        return [self._write_yaml(f"skills/{code}/cases.yaml",
                                 {"skill_code": skill_code, "count": len(cases), "cases": cases})]

    def export_execution(self, skill_code, exec_row, logs=None):
        code = _safe(skill_code)
        eid = _safe(exec_row["id"])
        base = f"executions/{code}/{eid}"
        meta = {
            "exec_id": exec_row["id"], "skill_code": skill_code, "status": exec_row.get("status"),
            "mode": exec_row.get("mode"), "allow_write": bool(exec_row.get("allow_write")),
            "case_filter": _maybe_json(exec_row.get("case_filter_json")),
            "started_at": exec_row.get("started_at"), "finished_at": exec_row.get("finished_at"),
            "token_total": exec_row.get("token_total"), "duration_total": exec_row.get("duration_total"),
            "error": exec_row.get("error"), "metrics": _maybe_json(exec_row.get("metrics_json")),
            "gates": _maybe_json(exec_row.get("gates_json")),
        }
        paths = [self._write_json(f"{base}/meta.json", meta)]
        results = _maybe_json(exec_row.get("results_json"))
        if results is not None:
            paths.append(self._write_json(f"{base}/results.json", results))
        if exec_row.get("report_html"):
            paths.append(self._write_text(f"{base}/report.html", exec_row["report_html"]))
        if logs:
            paths.append(self._write_text(f"{base}/logs.txt", "\n".join(logs) + "\n"))
        return paths

    def rebuild_index(self, store):
        skills = []
        for s in store.list_skills():
            execs = [{"exec_id": e["id"], "status": e["status"], "finished_at": e.get("finished_at"),
                      "token_total": e.get("token_total"), "duration_total": e.get("duration_total"),
                      "error": e.get("error")} for e in store.list_executions(s["id"], limit=100000)]
            skills.append({"code": s["code"], "name": s.get("name"), "version": s.get("version"),
                           "class": s.get("class"), "executions": execs})
        return self._write_json("index.json",
                                {"schema": SCHEMA_VERSION, "generated_at": _now_iso(), "skills": skills})

    # ---------------- 高层发布（service 终态调用；失败不抛） ----------------
    def publish_skill(self, store, skill_id, package_src=None):
        with self._lock:
            if not self.enabled:
                self._pending += 1
                return {"status": "skipped", "reason": "disabled"}
            s = store.get_skill(skill_id)
            if not s:
                return {"status": "error", "error": f"skill {skill_id} 不存在"}
            self.export_skill(s, package_src)
            self.export_cases(s["code"], store.list_cases(skill_id))
            self.rebuild_index(store)
            return self.commit_push(f"skill: 同步 {s['code']}（契约+用例）")

    def publish_cases(self, store, skill_id):
        with self._lock:
            if not self.enabled:
                self._pending += 1
                return {"status": "skipped", "reason": "disabled"}
            s = store.get_skill(skill_id)
            if not s:
                return {"status": "error", "error": f"skill {skill_id} 不存在"}
            self.export_cases(s["code"], store.list_cases(skill_id))
            self.rebuild_index(store)
            return self.commit_push(f"cases: 同步 {s['code']} 用例")

    def publish_execution(self, store, exec_id):
        with self._lock:
            if not self.enabled:
                self._pending += 1
                return {"status": "skipped", "reason": "disabled"}
            e = store.get_execution(exec_id)
            if not e:
                return {"status": "error", "error": f"execution {exec_id} 不存在"}
            skill = store.get_skill(e["skill_id"])
            code = skill["code"] if skill else f"skill_{e['skill_id']}"
            self.export_execution(code, e, store.get_log_lines(exec_id))
            self.rebuild_index(store)
            return self.commit_push(f"report: 同步 {code} 执行 #{exec_id}（{e.get('status')}）")

    def publish_delete_skill(self, store, skill_code):
        with self._lock:
            if not self.enabled:
                self._pending += 1
                return {"status": "skipped", "reason": "disabled"}
            code = _safe(skill_code)
            for rel in (f"skills/{code}", f"executions/{code}"):
                p = self._abs(rel)
                if os.path.isdir(p):
                    shutil.rmtree(p)
            self.rebuild_index(store)
            return self.commit_push(f"skill: 删除 {skill_code}")

    # ---------------- 读路径：工作树 → DB ----------------
    def materialize(self, store):
        """把产物仓库内容 upsert 进本地 DB（缓存重建）。additive：不删本地多出的实体，避免丢未推送数据。"""
        with self._lock:
            n_skill = n_exec = 0
            skills_dir = self._abs("skills")
            if os.path.isdir(skills_dir):
                for code_dir in sorted(os.listdir(skills_dir)):
                    base = os.path.join(skills_dir, code_dir)
                    cpath = os.path.join(base, "contract.yaml")
                    if not os.path.isfile(cpath):
                        continue
                    with open(cpath, encoding="utf-8") as f:
                        contract = yaml.safe_load(f)
                    if not isinstance(contract, dict) or "skill_code" not in contract:
                        continue
                    pkg = os.path.join(base, "package")
                    sid = store.upsert_skill(contract, package_path=pkg if os.path.isdir(pkg) else None)
                    n_skill += 1
                    cases_path = os.path.join(base, "cases.yaml")
                    if os.path.isfile(cases_path):
                        with open(cases_path, encoding="utf-8") as f:
                            doc = yaml.safe_load(f) or {}
                        store.replace_cases(sid, doc.get("cases") or [])
            exec_dir = self._abs("executions")
            if os.path.isdir(exec_dir):
                for code_dir in os.listdir(exec_dir):
                    cbase = os.path.join(exec_dir, code_dir)
                    if not os.path.isdir(cbase):
                        continue
                    for eid_dir in os.listdir(cbase):
                        meta_path = os.path.join(cbase, eid_dir, "meta.json")
                        if not os.path.isfile(meta_path):
                            continue
                        with open(meta_path, encoding="utf-8") as f:
                            meta = json.load(f)
                        skill = store.get_skill(code=meta.get("skill_code"))
                        if not skill:
                            continue
                        n_exec += store.restore_execution(meta.get("exec_id"), skill["id"], cbase=cbase,
                                                          eid_dir=eid_dir, meta=meta)
            return {"skills": n_skill, "executions": n_exec}


def build_gitstore(store=None, runtime_home=None):
    """按优先级装配 GitStore：env > DB settings.gitstore > 默认(disabled)。"""
    rh = runtime_home or os.environ.get("SKILLUT_HOME") or os.path.join(os.path.expanduser("~"), ".skillut")
    settings = {}
    if store is not None:
        try:
            settings = store.get_setting("gitstore", {}) or {}
            if not isinstance(settings, dict):
                settings = {}
        except Exception:
            settings = {}

    def pick(env_key, cfg_key, default=None):
        v = os.environ.get(env_key)
        if v not in (None, ""):
            return v
        v = settings.get(cfg_key)
        if v not in (None, ""):
            return v
        return default

    def as_bool(v):
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    return GitStore(
        repo_url=pick("SKILLUT_GIT_REPO", "repo_url"),
        workdir=pick("SKILLUT_GIT_WORKDIR", "workdir", os.path.join(rh, "repo")),
        branch=pick("SKILLUT_GIT_BRANCH", "branch", "main"),
        credential=_resolve_credential(rh),
        enabled=as_bool(pick("SKILLUT_GIT_ENABLED", "enabled", False)),
    )
