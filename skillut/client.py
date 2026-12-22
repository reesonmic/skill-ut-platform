# -*- coding: utf-8 -*-
"""平台 HTTP 客户端：CLI 远程驱动运行中的 Web 平台（/api/*）。

仅用 stdlib urllib。平台不可达/HTTP 错误抛 PlatformError，CLI 如实报错退出。
"""
import json
import urllib.error
import urllib.request

DEFAULT_SERVER = "http://127.0.0.1:8765"


class PlatformError(Exception):
    pass


class PlatformClient:
    def __init__(self, base_url=DEFAULT_SERVER, timeout=300):
        self.base = (base_url or DEFAULT_SERVER).rstrip("/")
        self.timeout = timeout

    def _req(self, method, path, body=None):
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                if "application/json" in resp.headers.get("Content-Type", ""):
                    return json.loads(raw)
                return raw
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(raw).get("error", raw)
            except ValueError:
                msg = raw
            raise PlatformError(f"HTTP {e.code}: {msg}")
        except urllib.error.URLError as e:
            raise PlatformError(f"无法连接平台 {self.base}（{e.reason}）。请确认平台已 serve 启动。")

    # skills
    def skills_list(self):
        return self._req("GET", "/api/skills")["skills"]

    def skill_get(self, sid):
        return self._req("GET", f"/api/skills/{sid}")

    def skill_import(self, path):
        return self._req("POST", "/api/skills/import", {"path": path})["skill_id"]

    def skill_delete(self, sid):
        return self._req("DELETE", f"/api/skills/{sid}")

    def skill_contract(self, sid, contract):
        return self._req("POST", f"/api/skills/{sid}/contract", {"contract": contract})

    # cases
    def cases_list(self, sid):
        return self._req("GET", f"/api/skills/{sid}/cases")["cases"]

    def case_get(self, cid):
        return self._req("GET", f"/api/cases/{cid}")["case"]

    def cases_upload(self, sid, cases, origin="manual"):
        return self._req("POST", f"/api/skills/{sid}/cases", {"cases": cases, "origin": origin})["ids"]

    def case_update(self, cid, fields):
        return self._req("PUT", f"/api/cases/{cid}", {"fields": fields})

    def case_delete(self, cid):
        return self._req("DELETE", f"/api/cases/{cid}")

    # executions
    def exec_start(self, skill_id, case_keys=None, case_filter=None, mode="execute",
                   runner="chat", allow_write=False):
        return self._req("POST", "/api/executions",
                         {"skill_id": skill_id, "case_keys": case_keys or [],
                          "case_filter": case_filter or [], "mode": mode,
                          "runner": runner, "allow_write": allow_write})["exec_id"]

    def exec_list(self, skill_id=None):
        q = f"?skill={skill_id}" if skill_id else ""
        return self._req("GET", "/api/executions" + q)["executions"]

    def exec_get(self, eid):
        return self._req("GET", f"/api/executions/{eid}")

    def exec_status(self, eid):
        return self._req("GET", f"/api/executions/{eid}/status")

    def exec_log(self, eid):
        return self._req("GET", f"/api/executions/{eid}/log")

    def exec_cases(self, eid):
        return self._req("GET", f"/api/executions/{eid}/cases")

    def exec_report(self, eid):
        return self._req("GET", f"/api/executions/{eid}/report")

    # config / doctor
    def config_get(self):
        return self._req("GET", "/api/config")["config"]

    def config_set(self, cfg):
        return self._req("POST", "/api/config", {"config": cfg})

    def config_test(self, cfg=None):
        return self._req("POST", "/api/config/test", {"config": cfg})["result"]

    def doctor_get(self):
        return self._req("GET", "/api/doctor")["doctor"]

    def doctor_run(self):
        return self._req("POST", "/api/doctor/run")["doctor"]