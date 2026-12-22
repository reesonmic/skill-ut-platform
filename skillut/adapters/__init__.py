# -*- coding: utf-8 -*-
"""X 源适配器注册表。

v3.1.2 通道约束：测试平台只经 winnexo CLI 与平台交互。
Dataphin 断言不调用本地 dataphin-mcp-cli——副作用观测须由平台侧能力提供，
能力就绪前如实 UnavailableAdapter（X 用例 BLOCKED/SMOKE，不冒充证据）。
"""
from .filesystem import FilesystemAdapter

DEFAULT_REASONS = {
    "CRM": "结构化查询 409 ERR.CollaborationGroup.ScopeRequired：空间业务范围未配置",
    "Dataphin": "X 源观测通道未定义：不经本地 dataphin-mcp-cli，待平台侧副作用观测能力（工具日志/查询接口）",
    "Jira": "执行环境到 Jira 测试空间的连通性未验证；测试账号未开通",
    "Git": "Git 测试仓库未登记；执行环境连通性未验证",
    "KnowledgeBase": "语义读取 403：当前身份无法读取语义上下文",
}


class SystemAdapter:
    name = "Base"

    def available(self):
        raise NotImplementedError

    def unavailable_reason(self):
        return ""

    def snapshot(self, scope):
        raise NotImplementedError

    def diff(self, before, after):
        raise NotImplementedError


class UnavailableAdapter(SystemAdapter):
    def __init__(self, name, reason):
        self.name = name
        self._reason = reason

    def available(self):
        return False

    def unavailable_reason(self):
        return self._reason


def _diff_dicts(before, after):
    created = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    modified = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    return {"created": created, "modified": modified, "deleted": deleted}


def build_adapters(doctor=None):
    """doctor: results/doctor.json 的 systems 段 {name: {available, reason, config}}。"""
    adapters = {"Filesystem": FilesystemAdapter()}
    systems = (doctor or {}).get("systems", {})
    for name, default_reason in DEFAULT_REASONS.items():
        info = systems.get(name)
        if info and info.get("available"):
            adapters[name] = _build_real(name, info.get("config") or {})
        else:
            reason = (info or {}).get("reason") or default_reason
            adapters[name] = UnavailableAdapter(name, reason)
    return adapters


def _build_real(name, config):
    if name == "Dataphin":
        # v3.1.2：禁止本地 dataphin-mcp-cli 断言通道，即使 doctor 误标可用也拒绝装配
        return UnavailableAdapter(name, DEFAULT_REASONS["Dataphin"])
    if name == "Jira":
        from .jira import JiraAdapter
        return JiraAdapter(config)
    if name == "Git":
        from .git import GitAdapter
        return GitAdapter(config)
    # CRM / KnowledgeBase 通道未通，即使 doctor 标可用也如实拒绝装配
    return UnavailableAdapter(name, f"{name} 适配器尚未实现（通道未通）")