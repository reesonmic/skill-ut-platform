# -*- coding: utf-8 -*-
"""Jira X 源适配器：复用 skill 包内 jira_client.py 的只读能力（JQL 搜索）。

凭证经 SkillHub/环境变量注入（JIRA_TOKEN_REQUIREMENT），本文件不含任何凭证值。
"""
import hashlib
import json
import os
import sys


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


class JiraAdapter:
    name = "Jira"

    def __init__(self, config):
        self.scripts_dir = config.get("scripts_dir")
        self.base_url = config.get("base_url") or os.environ.get("JIRA_BASE_URL")
        self._client = None
        self._probe = None

    def _get_client(self):
        if self._client is None:
            if self.scripts_dir and self.scripts_dir not in sys.path:
                sys.path.insert(0, self.scripts_dir)
            import jira_client  # skill 包内模块
            token = jira_client.bound_token()
            self._client = jira_client.JiraClient(self.base_url, token)
        return self._client

    def available(self):
        if self._probe is None:
            try:
                client = self._get_client()
                client.get("myself")
                self._probe = (True, "")
            except Exception as e:
                self._probe = (False, f"Jira 不可用: {type(e).__name__}: {str(e)[:200]}")
        return self._probe[0]

    def unavailable_reason(self):
        self.available()
        return self._probe[1]

    def snapshot(self, scope):
        """scope: {jql} 或 {project} → {工单key: 字段摘要hash}。只读搜索。"""
        scope = scope or {}
        jql = scope.get("jql")
        if not jql and scope.get("project"):
            jql = f'project = "{scope["project"]}"'
        if not jql:
            raise ValueError("Jira 快照需要 x_snapshot.Jira.jql 或 project")
        client = self._get_client()
        out = {}
        start = 0
        while True:
            data = client.get("search", {"jql": jql, "startAt": start, "maxResults": 100,
                                         "fields": "summary,status,updated,labels"})
            for issue in data.get("issues") or []:
                f = issue.get("fields") or {}
                out[issue["key"]] = _hash({
                    "summary": f.get("summary"),
                    "status": (f.get("status") or {}).get("name"),
                    "updated": f.get("updated"),
                    "labels": f.get("labels"),
                })
            start += len(data.get("issues") or [])
            if start >= data.get("total", 0) or not data.get("issues"):
                break
        return out

    def diff(self, before, after):
        created = sorted(set(after) - set(before))
        deleted = sorted(set(before) - set(after))
        modified = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        return {"created": created, "modified": modified, "deleted": deleted}