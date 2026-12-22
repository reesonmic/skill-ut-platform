# -*- coding: utf-8 -*-
"""doctor：环境自检。结论如实（可用/不可用+具体原因），直接喂给适配器注册表。

不输出任何凭证值，只报告凭证来源是否存在。
"""
import datetime
import importlib
import os
import shutil
import subprocess
import sys

SKILL_ROOT_DEFAULT = "skills"


def _dep(name):
    try:
        importlib.import_module(name)
        return {"available": True, "reason": ""}
    except ImportError as e:
        return {"available": False, "reason": str(e)}


def _probe_cmd(cmd, timeout=20, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return -1, "命令不存在"
    except subprocess.TimeoutExpired:
        return -1, f"探测超时({timeout}s)"


def run_doctor(out_file, skill_root=SKILL_ROOT_DEFAULT, git_repo=None, deep=False, winnexo_config=None):
    # 环境自检只检查 winnexo 连接性。其他系统（Dataphin/Jira/Git/CRM/KnowledgeBase）
    # 一律经 winnexo 在平台侧访问，本机不直连，故不做本机连通探测。
    systems = {}
    systems["Filesystem"] = {"available": True, "reason": "本地产物断言（非外部系统）", "config": {}}
    _via_winnexo = "经 winnexo 在平台侧访问，本机不直连；X 源副作用观测能力待平台提供（工具日志/查询接口）"
    for name in ("Dataphin", "Jira", "Git", "CRM", "KnowledgeBase"):
        systems[name] = {"available": False, "reason": _via_winnexo, "config": {}}

    # WinNexO runner（唯一执行通道；优先用配置页指定的二进制路径与凭证）
    wc = winnexo_config or {}
    binary = wc.get("binary") or "winnexo"
    probe_env = os.environ.copy()
    for k, var in (("server_domain", "WINNEXO_SERVER_DOMAIN"), ("user_token", "WINNEXO_USER_TOKEN"),
                   ("tenant_id", "WINNEXO_DEFAULT_TENANT_ID"), ("employee", "WINNEXO_DEFAULT_DIGITAL_EMPLOYEE_NAME")):
        if wc.get(k):
            probe_env[var] = str(wc[k])
    runner_info = {"binary": binary, "available": False, "reason": "", "credentials": {}}
    exe = binary if os.path.isfile(binary) else shutil.which(binary)
    if not exe:
        runner_info["reason"] = f"找不到 {binary}（未安装；可在配置页指定完整路径）"
    else:
        runner_info["path"] = exe
        code, out = _probe_cmd([exe, "health", "--json"], timeout=20, env=probe_env)
        runner_info["health"] = {"exit": code, "ok": code == 0, "output_head": out.strip()[:200]}
        if code == 0:
            runner_info["available"] = True
        else:
            from skillut.runner import clean_error
            runner_info["reason"] = f"health 探测失败：{clean_error(out)}"
    for var in ("WINNEXO_SERVER_DOMAIN", "WINNEXO_USER_TOKEN",
                "WINNEXO_DEFAULT_TENANT_ID", "WINNEXO_DEFAULT_DIGITAL_EMPLOYEE_NAME"):
        runner_info["credentials"][var] = "present" if os.environ.get(var) else "absent"
    cfg = os.path.expanduser("~/.winnexo/config.json")
    runner_info["config_file"] = "present" if os.path.isfile(cfg) else "absent"

    result = {
        "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "deps": {n: _dep(n) for n in ("yaml", "jsonschema")},
        "channel_note": "环境自检只检查 winnexo 连接性（唯一执行通道）。Dataphin/Jira/Git 等系统经 winnexo 在平台侧访问，"
                        "本机不直连，无需本机连通；X 源副作用观测能力待平台提供。",
        "systems": systems,
        "runner": runner_info,
    }
    os.makedirs(os.path.dirname(out_file) or ".", exist_ok=True)
    import json
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"doctor 结果: {out_file}")
    print(f"  执行通道（唯一检查项）:")
    print(f"    [{'OK ' if runner_info['available'] else 'BLOCK'}] winnexo  {runner_info['reason'][:90]}")
    print(f"  其他系统经 winnexo 访问，本机不直连（X 源观测能力待平台提供）")
    return result