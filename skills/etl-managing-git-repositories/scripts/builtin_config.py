"""仓库登记表：assets/config.json 登记本技能可直接推送的仓库与凭证。

请求给完整 URL 则直接使用该 URL；给登记名或省略 repository 时使用登记表，
凭证随登记记录一起使用，请求显式 credential 优先。凭证不进入日志或回执。
"""

import json
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[1] / "assets" / "config.json"


def load_registry(path=None):
    """返回 ({登记名: {"repository", "credential"}}, 默认登记名)。未登记返回 ({}, None)。"""
    path = Path(path) if path else CONFIG_PATH
    if not path.is_file():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ValueError(f"仓库登记表 {path.name} 不是有效的 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("仓库登记表须为 JSON 对象")
    raw = data.get("repositories") or {}
    if not isinstance(raw, dict):
        raise ValueError("仓库登记表的 repositories 须为对象")
    repos = {}
    for name, entry in raw.items():
        if isinstance(entry, str):
            repos[name] = entry
            continue
        if not isinstance(entry, dict) or not entry.get("repository"):
            continue
        credential = None
        cred = entry.get("credential")
        if isinstance(cred, dict) and cred.get("token"):
            credential = (cred.get("username") or "oauth2", cred["token"])
        elif isinstance(cred, str) and cred:
            credential = ("oauth2", cred)
        repos[name] = {"repository": entry["repository"], "credential": credential}
    for name, value in repos.items():
        seen = {name}
        while isinstance(value, str):
            if value in seen or value not in repos:
                value = None
                break
            seen.add(value)
            value = repos[value]
        repos[name] = value
    default = data.get("default")
    if isinstance(default, str) and isinstance(repos.get(default), dict):
        return repos, default
    return repos, None
