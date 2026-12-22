# -*- coding: utf-8 -*-
"""Filesystem 适配器。

纪律：快照范围必须显式声明（x_snapshot.Filesystem.root）。
缺省不静默扫当前目录——空快照会把「未采集」伪装成「零写」。
平台执行的副作用发生在 WinNexO 沙箱，本地 FS 快照仅适用于本地产物断言。
"""
import hashlib
import os


class FilesystemAdapter:
    name = "Filesystem"

    def available(self):
        return True

    def unavailable_reason(self):
        return ""

    def snapshot(self, scope):
        root = scope.get("root") if isinstance(scope, dict) else scope
        if not root:
            raise ValueError("Filesystem 快照需要显式 x_snapshot.Filesystem.root，拒绝缺省扫描")
        if not os.path.isdir(root):
            raise ValueError(f"快照根目录不存在: {root}")
        out = {}
        for base, _dirs, files in os.walk(root, onerror=lambda e: None):
            for f in files:
                p = os.path.join(base, f)
                try:
                    rel = os.path.relpath(p, root)
                    with open(p, "rb") as fh:
                        out[rel] = hashlib.sha256(fh.read()).hexdigest()
                except (OSError, ValueError):
                    continue  # Windows 设备文件（nul 等）与不可读文件跳过
        return out

    def diff(self, before, after):
        created = sorted(set(after) - set(before))
        deleted = sorted(set(before) - set(after))
        modified = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        return {"created": created, "modified": modified, "deleted": deleted}