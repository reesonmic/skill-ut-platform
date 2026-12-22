# -*- coding: utf-8 -*-
"""Git X 源适配器：ls-remote 取 refs 快照（对远端只读）。"""
import shutil
import subprocess


class GitAdapter:
    name = "Git"

    def __init__(self, config):
        self.timeout = config.get("timeout_sec", 60)
        self._probe = None

    def available(self):
        if self._probe is None:
            if not shutil.which("git"):
                self._probe = (False, "PATH 中找不到 git")
            else:
                self._probe = (True, "")
        return self._probe[0]

    def unavailable_reason(self):
        self.available()
        return self._probe[1]

    def snapshot(self, scope):
        """scope: {repository} → {ref: sha}。"""
        scope = scope or {}
        repo = scope.get("repository")
        if not repo:
            raise ValueError("Git 快照需要 x_snapshot.Git.repository")
        r = subprocess.run(["git", "ls-remote", repo], capture_output=True, text=True,
                           timeout=self.timeout, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"ls-remote 失败: {(r.stderr or '').strip()[:200]}")
        out = {}
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 2:
                out[parts[1]] = parts[0]
        return out

    def diff(self, before, after):
        created = sorted(set(after) - set(before))
        deleted = sorted(set(before) - set(after))
        modified = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        return {"created": created, "modified": modified, "deleted": deleted}