# -*- coding: utf-8 -*-
"""执行器：Runner 协议 + CliRunner（配置驱动命令映射）+ MockRunner（只回放，不编造）。

RunResult 统一结构（dict）：
  run_id / status(success|failed|rejected|running|timeout) / error_code / error_message
  content / input_tokens / total_tokens / duration_sec / raw / mock
token 字段取不到时为 None（未采集），绝不造数。
"""
import json
import os
import shutil
import subprocess
import time

import yaml

from . import cancellation


def _poll_command(cmd, *, timeout, env):
    """中止本地查询进程，避免等待 CLI 的完整超时。"""
    cancellation.checkpoint()
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace", env=env) as proc:
        deadline = time.monotonic() + timeout
        try:
            while True:
                cancellation.checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    stdout, stderr = proc.communicate(timeout=min(0.25, remaining))
                    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


# ---------------------------------------------------------------- 点路径取值
def get_path(obj, path):
    """a.b[0].c / a.b[*].c（[*] 对每个元素取剩余路径后拼接文本）。取不到返回 None。"""
    if not path:
        return None
    parts = path.split(".")
    cur = obj
    for i, part in enumerate(parts):
        star = part.endswith("[*]")
        idx = None
        key = part[:-3] if star else part
        if "[" in key and key.endswith("]"):
            key, n = key[:-1].split("[", 1)
            idx = int(n)
        if key:
            if not isinstance(cur, dict) or key not in cur:
                return None
            cur = cur[key]
        if idx is not None:
            if not isinstance(cur, list) or idx >= len(cur):
                return None
            cur = cur[idx]
        if star:
            if not isinstance(cur, list):
                return None
            rest = ".".join(parts[i + 1:])
            vals = []
            for x in cur:
                v = get_path(x, rest) if rest else (x.get("text", "") if isinstance(x, dict) else str(x))
                if v is not None:
                    vals.append(str(v))
            return "\n".join(vals)
    return cur


TRANSIENT_MARKERS = ("ConnectError", "All connection attempts", "timed out", "Timeout",
                     "HTTP 5", "HTTP 403", "upstream", "Connection reset", "RemoteDisconnected",
                     "Connection aborted", "Connection refused", "EOF", "502", "503", "504")


def _is_transient(err):
    return any(m in (err or "") for m in TRANSIENT_MARKERS)


def clean_error(msg):
    """从原始错误（含 HTML/JSON 噪声）提取人读摘要：HTTP 码 + 定性。"""
    import re
    msg = str(msg or "")
    # IP 白名单拦截（Tengine HTML 403）——与鉴权 403 区分，避免误导成 token 问题
    if "IP ACL" in msg or "not in whitelist" in msg or ("403" in msg and "<html" in msg.lower()):
        return "HTTP 403 IP 白名单拦截（出口 IP 未加白，需走 VPN 或管理员加白；非 token 问题）"
    m = re.search(r"HTTP\s*(\d{3})", msg)
    code = m.group(1) if m else None
    meaning = {"401": "未认证", "403": "鉴权失败或无权限（检查 token/权限）",
               "404": "接口不存在", "429": "限流", "500": "平台内部错误",
               "502": "网关错误", "503": "网关上游不可用", "504": "网关超时"}.get(code, "")
    if code:
        return f"HTTP {code} {meaning}".strip()
    plain = re.sub(r"<[^>]+>", " ", msg)
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain[:120]


def load_profile(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _cmd_preview(cmd):
    """命令预览：截断长参数（arguments JSON），遮盖 token 值，供日志展示。"""
    parts, mask_next = [], False
    for tok in cmd:
        s = str(tok)
        if mask_next:
            parts.append("***"); mask_next = False; continue
        if s in ("--client-token", "--user-token"):
            mask_next = True
        if len(s) > 60:
            s = s[:57] + f"…({len(s)}字符)"
        parts.append(s)
    return " ".join(parts)


def _duration(data, fields, fallback):
    """耗时优先取平台 startedAt/finishedAt 差值（真实运行时长），取不到用轮询墙钟。"""
    import datetime
    s = get_path(data, fields.get("started_at", "startedAt"))
    e = get_path(data, fields.get("finished_at", "finishedAt"))
    if s and e:
        try:
            d = (datetime.datetime.fromisoformat(e) - datetime.datetime.fromisoformat(s)).total_seconds()
            if d >= 0:
                return round(d, 1)
        except ValueError:
            pass
    return fallback


def _parse_multi_json(text):
    """winnexo CLI 实测输出为多段拼接 JSON（状态段 + 数据段）。逐段 raw_decode 后合并。"""
    dec = json.JSONDecoder()
    objs = []
    idx, n = 0, len(text)
    while idx < n:
        while idx < n and text[idx] in " \r\n\t":
            idx += 1
        if idx >= n:
            break
        try:
            obj, end = dec.raw_decode(text, idx)
        except ValueError:
            break
        if isinstance(obj, dict):
            objs.append(obj)
        idx = end
    if not objs:
        return None
    merged = {}
    for o in objs:
        merged.update(o)
    return merged


# ---------------------------------------------------------------- CliRunner
class CliRunner:
    """配置驱动：命令模板与结果字段映射全部来自 profile yaml，接新 CLI 不改代码。"""

    def __init__(self, profile, env_config=None):
        self.p = profile
        self.env_config = env_config or {}
        # 配置页指定的二进制路径优先于 profile 默认
        self.binary = self.env_config.get("binary") or profile.get("binary", "winnexo")

    def _subprocess_env(self):
        env = os.environ.copy()
        mapping = {"server_domain": "WINNEXO_SERVER_DOMAIN", "user_token": "WINNEXO_USER_TOKEN",
                   "tenant_id": "WINNEXO_DEFAULT_TENANT_ID", "employee": "WINNEXO_DEFAULT_DIGITAL_EMPLOYEE_NAME"}
        for k, var in mapping.items():
            v = self.env_config.get(k)
            if v:
                env[var] = str(v)
        return env

    def available(self):
        if os.path.isfile(self.binary):
            return True, ""
        exe = shutil.which(self.binary)
        if not exe:
            return False, f"找不到 {self.binary}（未安装或在配置页指定完整路径）"
        return True, ""

    def _render(self, cmd, mapping):
        out = []
        skip_next = False
        for i, tok in enumerate(cmd):
            if skip_next:
                skip_next = False
                continue
            if not isinstance(tok, str):
                out.append(str(tok))
                continue
            rendered = tok
            for k, v in mapping.items():
                rendered = rendered.replace("{" + k + "}", "" if v is None else str(v))
            # 可选参数：值为 None 时整对丢弃（如 --client-token）
            if tok.startswith("--") and i + 1 < len(cmd):
                nxt = cmd[i + 1]
                if isinstance(nxt, str) and "{" in nxt:
                    key = nxt.strip("{}")
                    if mapping.get(key) is None:
                        skip_next = True
                        continue
            out.append(rendered)
        return out

    def _exec(self, cmd, timeout=120, quiet=False):
        # 方案纪律：暂时性故障（连接抖动/网关 5xx/瞬时 403/超时）退避重试，最多 3 次。
        # 真鉴权/输入错误不重试。持续故障重试耗尽后如实返回失败 → ENV_BLOCKED。
        from . import progress
        preview = _cmd_preview(cmd)
        binname = os.path.basename(self.binary)
        last = (None, "", -1)
        for attempt in range(3):
            cancellation.checkpoint()
            if not quiet:
                progress(f"    → CLI[{attempt + 1}/3]: {binname} {preview}")
            _t = time.monotonic()
            try:
                if quiet:
                    r = _poll_command([self.binary] + cmd, timeout=timeout, env=self._subprocess_env())
                else:
                    r = subprocess.run([self.binary] + cmd, capture_output=True, text=True,
                                       timeout=timeout, encoding="utf-8", errors="replace",
                                       env=self._subprocess_env())
            except FileNotFoundError:
                if not quiet:
                    progress(f"    ← 找不到可执行文件 {self.binary}")
                return None, f"找不到可执行文件 {self.binary}", -1
            except subprocess.TimeoutExpired:
                if not quiet:
                    progress(f"    ← CLI 超时（>{timeout}s）")
                last = (None, "CLI 调用超时", -1)
                if attempt < 2:
                    cancellation.wait(1 + attempt * 2)
                    continue
                return last
            el = round(time.monotonic() - _t, 2)
            data = _parse_multi_json(r.stdout) if r.stdout else None
            err = (r.stderr or r.stdout or "").strip()
            last = (data, err, r.returncode)
            # CLI 有时 exit 0 仍带 {status:error} JSON——按响应内容判瞬时故障，不能只看退出码
            api_err = ""
            if isinstance(data, dict) and data.get("status") == "error":
                api_err = str(data.get("error") or data.get("message") or "")
            if not quiet:
                st = data.get("status") if isinstance(data, dict) else None
                progress(f"    ← CLI exit={r.returncode} 耗时{el}s" + (f" status={st}" if st else ""))
            transient = _is_transient(err) or _is_transient(api_err)
            if r.returncode == 0 and not transient:
                return last
            if not transient:
                return last
            if attempt < 2:
                if not quiet:
                    progress(f"    ↻ 瞬时故障，退避重试（{clean_error(api_err or err)}）")
                cancellation.wait(1 + attempt * 2)
        return last

    def submit(self, req):
        """req: {skill_code, platform_code, employee, arguments(dict), client_token, model, case_id}"""
        mapping = {
            "skill_code": req.get("platform_code") or req["skill_code"],
            "employee": req.get("employee"),
            "arguments_json": json.dumps(req.get("arguments") or {}, ensure_ascii=False),
            "client_token": req.get("client_token"),
            "model": req.get("model") or self.p.get("model", "quick"),
        }
        cmd = self._render(self.p["commands"]["submit"], mapping)
        from . import progress
        progress(f"  提交 skill run（employee={req.get('employee')} model={mapping['model']} "
                 f"arguments={len(mapping['arguments_json'])}字符）")
        _t0 = time.monotonic()
        data, err, code = self._exec(cmd)
        submit_sec = round(time.monotonic() - _t0, 2)
        rej = self.p.get("submit_reject") or {}
        ok_value = str(rej.get("ok_value", "200"))
        # 实测 submit 成功响应无 Code 字段（{status:"success", data:{runId}}）；
        # 字段不存在必须保持 None，不得 str(None) 成 "None" 误判为拒绝
        raw_code = get_path(data, rej.get("code_path", "Code")) if data else None
        code_val = str(raw_code) if raw_code is not None else None
        status_err = bool(data) and get_path(data, "status") == "error"
        if code != 0 or status_err or (code_val is not None and code_val != ok_value):
            emsg = clean_error((get_path(data, "errorMessage") if data else None)
                               or (get_path(data, "message") if data else None) or err)
            ecode = (get_path(data, rej.get("error_code_path", "errorCode")) if data else None) or f"EXIT_{code}"
            progress(f"  ✗ 提交被拒（{submit_sec}s）：{ecode} {emsg}")
            return {"rejected": True, "submit_sec": submit_sec, "error_code": ecode,
                    "error_message": emsg, "raw": data}
        if data is None:
            progress(f"  ✗ 提交无 JSON 返回（{submit_sec}s）：{clean_error(err)}")
            return {"rejected": True, "submit_sec": submit_sec, "error_code": "NO_JSON", "error_message": clean_error(err), "raw": None}
        run_id = get_path(data, self.p["fields"]["run_id"])
        if not run_id:
            progress(f"  ✗ 提交成功但无 runId（{submit_sec}s）")
            return {"rejected": True, "submit_sec": submit_sec, "error_code": "NO_RUN_ID", "error_message": clean_error(err), "raw": data}
        progress(f"  ✓ 提交成功 runId={run_id}（{submit_sec}s）")
        return {"rejected": False, "run_id": run_id, "submit_sec": submit_sec, "raw": data}

    def poll(self, run_id, timeout_sec):
        from . import progress
        f = self.p["fields"]
        smap = self.p.get("status_map") or {}
        interval = (self.p.get("polling") or {}).get("interval_sec", 5)
        start = time.monotonic()
        last = None
        polls = 0
        seen_logs = set()
        last_pmsg = None
        progress(f"  轮询 run-result（runId={str(run_id)[:8]}，间隔{interval}s，预算{timeout_sec}s）")
        while True:
            cancellation.checkpoint()
            polls += 1
            cmd = self._render(self.p["commands"]["poll"], {"run_id": run_id})
            _t = time.monotonic()
            data, err, code = self._exec(cmd, quiet=True)
            ex = round(time.monotonic() - _t, 2)
            elapsed = round(time.monotonic() - start, 1)
            if data is None:
                progress(f"    轮询#{polls} exit={code} 本次{ex}s 累计{elapsed}s → 无JSON（{clean_error(err)}）")
                return {"run_id": run_id, "status": "failed", "error_code": f"EXIT_{code}",
                        "error_message": clean_error(err), "content": None, "input_tokens": None,
                        "total_tokens": None, "duration_sec": round(time.monotonic() - start, 1),
                        "raw": None, "mock": False}
            last = data
            # winnexo 技能内部执行过程（--include-logs）：增量打印新日志与进度，避免重复
            for lg in (get_path(data, f.get("logs", "logs")) or []):
                if not isinstance(lg, dict):
                    continue
                key = (lg.get("time"), lg.get("message"))
                if key in seen_logs:
                    continue
                seen_logs.add(key)
                progress(f"    [winnexo {lg.get('level', 'INFO')}] {lg.get('message', '')}")
            pmsg = get_path(data, f.get("progress_message", "progressMessage"))
            prog = get_path(data, f.get("progress", "progress"))
            if pmsg and pmsg != last_pmsg:
                progress(f"    [winnexo 进度{'' if prog is None else ' ' + str(prog)}] {pmsg}")
                last_pmsg = pmsg
            raw_status = get_path(data, f["status"])
            status = smap.get(raw_status, "running")
            progress(f"    轮询#{polls} exit={code} 本次{ex}s 累计{elapsed}s → {raw_status}")
            if status != "running":
                progress(f"  ✓ 轮询结束：{status}（共{polls}次，等待{elapsed}s）")
                return {"run_id": run_id, "status": status,
                        "error_code": get_path(data, f.get("error_code", "errorCode")),
                        "error_message": get_path(data, f.get("error_message", "errorMessage")),
                        "content": get_path(data, f.get("content", "result.content[*].text")),
                        "input_tokens": get_path(data, f.get("input_tokens", "usage.inputTokens")),
                        "total_tokens": get_path(data, f.get("total_tokens", "usage.totalTokens")),
                        "duration_sec": _duration(data, f, round(time.monotonic() - start, 1)),
                        "wait_sec": round(time.monotonic() - start, 1), "polls": polls,
                        "raw": data, "mock": False}
            if time.monotonic() - start > timeout_sec:
                progress(f"  ✗ 轮询超时（{elapsed}s > {timeout_sec}s 预算）")
                return {"run_id": run_id, "status": "timeout", "error_code": "POLL_TIMEOUT",
                        "error_message": f"轮询超过 {timeout_sec}s 预算", "content": None,
                        "input_tokens": None, "total_tokens": None,
                        "duration_sec": round(time.monotonic() - start, 1), "raw": last, "mock": False}
            cancellation.wait(interval)

    def get_skill(self, skill_code):
        cmd = self._render(self.p["commands"]["get"], {"skill_code": skill_code})
        return self._exec(cmd)

    def health(self):
        return self._exec(self.p["commands"].get("health", ["health", "--json"]))

    def binds(self, employee, bind_status):
        cmd = self._render(self.p["commands"]["binds"],
                           {"employee": employee, "bind_status": bind_status})
        return self._exec(cmd)

    def fetch_artifacts(self, run_id, employee, dest_dir, since_ts=None):
        """P 源文件通道：output list 定位产出 → fileInfo.path 签名 URL 下载。

        定位顺序：--task-execution-id 精确匹配 → 员工+时间窗过滤（如实记录匹配方式）。
        返回 (本地文件路径列表, 匹配方式说明)；取不到返回 ([], 原因)。
        """
        import urllib.request
        os.makedirs(dest_dir, exist_ok=True)
        items = []
        method = None
        cmd = self._render(self.p["commands"].get(
            "outputs", ["output", "list", "--task-execution-id", "{run_id}", "--json"]), {"run_id": run_id})
        data, err, code = self._exec(cmd)
        if code == 0 and data and (data.get("items") or []):
            items = data["items"]
            method = "task-execution-id 精确匹配"
        elif employee:
            cmd = self._render(self.p["commands"].get(
                "outputs_by_employee",
                ["output", "list", "-o", "{employee}", "--page-size", "50", "--json"]), {"employee": employee})
            data, err, code = self._exec(cmd)
            if code == 0 and data:
                cand = data.get("items") or []
                if since_ts:
                    cand = [x for x in cand if (x.get("gmtCreate") or "") >= since_ts]
                items = cand
                method = f"员工+时间窗过滤（since {since_ts}）"
        if not items:
            return [], method or "output list 无匹配产出"
        paths = []
        for out in items:
            for oi in out.get("outputItems") or []:
                fi = oi.get("fileInfo") or {}
                url = fi.get("path")
                name = fi.get("name") or oi.get("itemName") or oi.get("outputItemId")
                if not url:
                    continue
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "skillut"})
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        content = resp.read()
                    safe = "".join(ch for ch in name if ch not in '\\/:*?"<>|')
                    p = os.path.join(dest_dir, safe)
                    with open(p, "wb") as f:
                        f.write(content)
                    paths.append(p)
                except Exception as e:
                    return paths, f"{method}；下载失败 {name}: {e}"
        return paths, method or "已下载"


# ---------------------------------------------------------------- MockRunner
class MockRunner:
    """只回放 fixtures/mock_runs/<skill>/<case_id>.json 的预置序列。

    夹具缺失 → 如实 BLOCKED，绝不即兴编造结果。所有回放结果带 mock: true。
    """

    def __init__(self, fixture_dir):
        self.dir = fixture_dir
        self._cache = {}
        self._seq = {}

    def available(self):
        if not os.path.isdir(self.dir):
            return False, f"mock 夹具目录不存在: {self.dir}"
        return True, ""

    def _fixture(self, skill_code, case_id):
        key = (skill_code, case_id)
        if key not in self._cache:
            path = os.path.join(self.dir, skill_code, case_id.replace("#", "_") + ".json")
            if not os.path.isfile(path):
                self._cache[key] = None
            else:
                with open(path, encoding="utf-8") as f:
                    self._cache[key] = json.load(f)
        return self._cache[key]

    def snapshot_fixture(self, skill_code, case_id):
        path = os.path.join(self.dir, skill_code, case_id.replace("#", "_") + ".snap.json")
        if not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def artifact_fixture(self, skill_code, case_id):
        fx = self._fixture(skill_code, case_id)
        return (fx or {}).get("artifacts")

    def submit(self, req):
        fx = self._fixture(req["skill_code"], req["case_id"])
        if fx is None:
            return {"missing": True}
        key = (req["skill_code"], req["case_id"])
        seq = self._seq.get(key, 0)
        runs = fx.get("runs") or []
        if seq >= len(runs):
            return {"missing": True}
        self._seq[key] = seq + 1
        entry = runs[seq]
        if entry.get("rejected"):
            return {"rejected": True, "error_code": entry.get("error_code"),
                    "error_message": entry.get("error_message"), "raw": entry, "mock": True}
        return {"rejected": False, "run_id": entry["run_id"], "raw": entry, "mock": True}

    def poll(self, run_id, timeout_sec):
        for fx in self._cache.values():
            for entry in (fx or {}).get("runs") or []:
                if entry.get("run_id") == run_id:
                    status = {"Succeeded": "success", "Failed": "failed",
                              "Cancelled": "failed", "Running": "running"}.get(entry.get("status"), "failed")
                    return {"run_id": run_id, "status": status,
                            "error_code": entry.get("error_code"),
                            "error_message": entry.get("error_message"),
                            "content": entry.get("content"),
                            "input_tokens": entry.get("input_tokens"),
                            "total_tokens": entry.get("total_tokens"),
                            "duration_sec": entry.get("duration_sec"),
                            "raw": entry, "mock": True}
        return {"run_id": run_id, "status": "failed", "error_code": "MOCK_NOT_FOUND",
                "error_message": "回放库中无该 runId", "content": None,
                "input_tokens": None, "total_tokens": None, "duration_sec": None,
                "raw": None, "mock": True}


# ---------------------------------------------------------------- ChatRunner
class ChatRunner:
    """普通会话通道（SendAsyncChatMessage 异步发送 + 轮询会话消息）。

    创建平台可见的真聊天会话（sessionId 即 /chat?chat_id=）。技能由绑定员工 agent 在会话中调起。
    异步发送立即返回 sessionId，避开 CLI --no-stream 阻塞等待的网关 504；轮询 chat-session get 等助手消息完成。
    """

    def __init__(self, profile, env_config=None):
        self.p = profile
        self.env_config = env_config or {}
        self.binary = self.env_config.get("binary") or profile.get("binary", "winnexo")
        self.domain = (self.env_config.get("server_domain") or "https://winnexo.amwaynet.com.cn/").rstrip("/")
        self.tenant = self.env_config.get("tenant_id") or "10002"
        self.token = self.env_config.get("user_token") or ""
        self._last_session = None
        self.model = self.env_config.get("model") or profile.get("model", "quick")

    def available(self):
        if not self.token:
            return False, "未配置 user_token（环境配置页填写）"
        exe = self.binary if os.path.isfile(self.binary) else shutil.which(self.binary)
        if not exe:
            return False, f"找不到 {self.binary}（轮询会话需 CLI）"
        return True, ""

    def _subprocess_env(self):
        env = os.environ.copy()
        for k, var in {"server_domain": "WINNEXO_SERVER_DOMAIN", "user_token": "WINNEXO_USER_TOKEN",
                       "tenant_id": "WINNEXO_DEFAULT_TENANT_ID", "employee": "WINNEXO_DEFAULT_DIGITAL_EMPLOYEE_NAME"}.items():
            v = self.env_config.get(k)
            if v:
                env[var] = str(v)
        return env

    def _build_message(self, req):
        args = req.get("arguments") or {}
        skill = req.get("skill_name") or req.get("skill_code")
        str_vals = [v for v in args.values() if isinstance(v, str)]
        params = str_vals[0] if (len(args) == 1 and str_vals) else json.dumps(args, ensure_ascii=False)
        return f'这是skill的单元测试，请使用【{skill}】技能处理下面的请求，如果需要读取空间资料，改成prismx vfs read "winnexo://my_resources/数据上云工程师/<文件名>"：{params}'

    def submit(self, req):
        import urllib.request
        import urllib.parse
        from . import progress
        msg = self._build_message(req)
        url = f"{self.domain}/openapi/sendAsyncChatMessage?tenantId={self.tenant}"
        form = {"content": msg, "digitalEmployeeName": json.dumps([req.get("employee")]),
                "model": req.get("model") or self.model, "contentType": "Text", "workMode": "work"}
        data = urllib.parse.urlencode(form).encode("utf-8")
        hdr = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.token:
            hdr["Authorization"] = "Bearer " + self.token
        progress(f"  发送会话消息（employee={req.get('employee')} model={form['model']} 消息{len(msg)}字符）")
        _t0 = time.monotonic()
        m = None
        for attempt in range(3):
            cancellation.checkpoint()
            try:
                r = urllib.request.Request(url, data=data, method="POST", headers=hdr)
                with urllib.request.urlopen(r, timeout=60) as resp:
                    m = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as e:
                emsg = clean_error(str(e))
                if _is_transient(emsg) and attempt < 2:
                    progress(f"    ↻ 发送瞬时故障，退避重试（{emsg}）")
                    cancellation.wait(1 + attempt * 2)
                    continue
                return {"rejected": True, "submit_sec": round(time.monotonic() - _t0, 2),
                        "error_code": "SEND_FAIL", "error_message": emsg, "raw": None}
        sid = m.get("sessionId")
        if not sid:
            return {"rejected": True, "submit_sec": round(time.monotonic() - _t0, 2),
                    "error_code": str(m.get("code") or "NO_SESSION"),
                    "error_message": clean_error(m.get("message") or "无 sessionId"), "raw": m}
        self._last_req = req
        self._last_session = sid
        progress(f"  ✓ 会话已创建 sessionId={sid}（异步发送 {round(time.monotonic() - _t0, 2)}s）")
        return {"rejected": False, "run_id": sid, "submit_sec": round(time.monotonic() - _t0, 2), "raw": m}

    def poll(self, run_id, timeout_sec):
        from . import progress
        attempts = 0
        sid = run_id
        while True:
            attempts += 1
            try:
                cancellation.checkpoint()
                res = self._poll_session(sid, timeout_sec)
            except cancellation.StopRequested:
                self._stop_session(sid)
                raise
            if res["status"] != "failed":
                return res
            content = res.get("content") or ""
            if _is_transient(content) and attempts < 3 and sid == self._last_session:
                progress(f"  ↻ 会话瞬时故障，重发重试（{clean_error(content)}）")
                sub = self.submit(self._last_req)
                if sub.get("rejected"):
                    return res
                sid = sub["run_id"]
                continue
            return res

    def _stop_session(self, sid):
        from . import progress
        try:
            result = subprocess.run([self.binary, "chat-session", "stop", "-s", str(sid)],
                                    capture_output=True, timeout=10, env=self._subprocess_env())
            if result.returncode == 0:
                progress(f"  已发送停止会话请求 sessionId={sid}")
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
        progress(f"  远端停止未确认，请检查 WinNexo 会话 sessionId={sid}")

    def _poll_session(self, run_id, timeout_sec):
        from . import progress
        interval = (self.p.get("polling") or {}).get("interval_sec", 5)
        start = time.monotonic()
        polls = 0
        last_len = 0
        query_errors = 0
        progress(f"  轮询会话消息（sessionId={str(run_id)[:8]}，间隔{interval}s，预算{timeout_sec}s）")
        while True:
            cancellation.checkpoint()
            polls += 1
            try:
                r = _poll_command([self.binary, "chat-session", "get", "-s", run_id, "-l", "10", "--json"],
                                  env=self._subprocess_env(), timeout=60)
                data = _parse_multi_json(r.stdout) if r.returncode == 0 and r.stdout else None
            except (OSError, subprocess.TimeoutExpired):
                data = None
            elapsed = round(time.monotonic() - start, 1)
            if not data or data.get("status") == "error":
                query_errors += 1
                if query_errors >= 3:
                    return {"run_id": run_id, "status": "failed", "error_code": "POLL_UNAVAILABLE",
                            "error_message": "连续三次无法查询会话", "duration_sec": elapsed}
                cancellation.wait(interval)
                continue
            query_errors = 0
            d = data.get("data") or data
            msgs = d.get("messages") or []
            assistant = [m for m in msgs if m.get("role") == "assistant"]
            if assistant:
                last = assistant[0]
                st = last.get("status")
                content = last.get("content") or ""
                if len(content) > last_len:
                    delta = content[last_len:].strip()
                    if delta:
                        progress(f"    [会话过程] {delta[:800]}")
                    last_len = len(content)
                if st == "completed":
                    sess_md = (d.get("session") or {}).get("metadata") or {}
                    tok = (sess_md.get("context_usage") or {}).get("totalTokens")
                    progress(f"  ✓ 会话完成（共{polls}次，等待{elapsed}s，输出{len(content)}字符）")
                    return {"run_id": run_id, "status": "success", "error_code": None, "error_message": None,
                            "content": content, "input_tokens": None, "total_tokens": tok,
                            "duration_sec": elapsed, "wait_sec": elapsed, "polls": polls,
                            "raw": data, "mock": False, "session_id": run_id}
                if st == "failed":
                    progress(f"  ✗ 助手消息失败（{elapsed}s）：{clean_error(content)}")
                    return {"run_id": run_id, "status": "failed", "error_code": "CHAT_FAILED",
                            "error_message": clean_error(content), "content": content,
                            "input_tokens": None, "total_tokens": None, "duration_sec": elapsed,
                            "wait_sec": elapsed, "polls": polls, "raw": data, "mock": False, "session_id": run_id}
            else:
                progress(f"    轮询#{polls} 累计{elapsed}s → 暂无助手消息")
            if elapsed > timeout_sec:
                progress(f"  ✗ 会话轮询超时（{elapsed}s > {timeout_sec}s）")
                return {"run_id": run_id, "status": "timeout", "error_code": "POLL_TIMEOUT",
                        "error_message": f"会话轮询超过 {timeout_sec}s", "content": None,
                        "input_tokens": None, "total_tokens": None, "duration_sec": elapsed,
                        "raw": data, "mock": False, "session_id": run_id}
            cancellation.wait(interval)


def build_runner(kind, profile_path=None, fixture_dir=None, env_config=None):
    if kind == "mock":
        return MockRunner(fixture_dir or "fixtures/mock_runs")
    profile = load_profile(profile_path or os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "fixtures", "runner_profiles", "winnexo.yaml"))
    if kind == "winnexo":
        return CliRunner(profile, env_config=env_config)
    if kind == "chat":
        return ChatRunner(profile, env_config=env_config)
    raise ValueError(f"未知 runner: {kind}")