"""根据实际写入目标判断两条重试能否并行。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class WriteScope:
    systems: frozenset[str]
    targets: frozenset[str] = frozenset()
    project: str = ""

    def conflicts(self, other: "WriteScope") -> bool:
        if self.systems and other.systems and self.systems.isdisjoint(other.systems):
            return False
        # 未知目标、跨系统写入或 X 快照占用整个相关系统。
        if not self.targets or not other.targets:
            return True
        if self.project and other.project and self.project != other.project:
            return False
        return not self.targets.isdisjoint(other.targets)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _key(value):
    return str(value).strip().casefold() if type(value) in (str, int) else ""


def _keys(obj, *names):
    return {_key(obj.get(name)) for name in names} - {""}


def write_scope(contract, case, mode, runner) -> WriteScope | None:
    if mode != "execute" or runner == "mock" or contract.get("class") not in ("W", "C", "O"):
        return None

    systems = {_key(_mapping(w).get("system")) for w in contract.get("external_writes") or []} - {""}
    snapshot = "X" in (case.get("sources") or [])
    if not systems or snapshot:
        systems.update(_key(s) for s in contract.get("systems") or [])
        systems.discard("")
    systems = frozenset(systems)
    if snapshot or len(systems) != 1:
        return WriteScope(systems)

    args = _mapping(_mapping(case.get("payload")).get("arguments"))
    if not args:
        args = _mapping(_mapping(case.get("scenario")).get("input"))
    targets = _keys(args, "resource_id", "target_id")
    project = ""
    if "dataphin" in systems:
        spec = _mapping(args.get("handoff")) or _mapping(args.get("spec")) or args
        project = (_key(_mapping(args.get("approval")).get("prod_project_id"))
                   or _key(_mapping(args.get("verification_result")).get("project_id"))
                   or _key(spec.get("project_id")) or _key(_mapping(spec.get("req")).get("project_id")))
        targets.update(_keys(spec, "cloud_table", "target_table"))
        resources = spec.get("resources") or []
        if not isinstance(resources, list):
            return WriteScope(systems)
        for resource in resources:
            ids = _keys(_mapping(resource), "name", "id", "node_id", "resource_id")
            if not ids:
                return WriteScope(systems)
            targets.update(ids)
    elif "jira" in systems:
        targets.update(_keys(args, "issue", "issue_key", "issue_id"))
    elif "git" in systems:
        repository = _key(args.get("repository")).rstrip("/").removesuffix(".git")
        branch = _key(args.get("branch")).removeprefix("refs/heads/")
        if repository and branch:
            targets.add(f"{repository}#{branch}")
    return WriteScope(systems, frozenset(targets), project)
