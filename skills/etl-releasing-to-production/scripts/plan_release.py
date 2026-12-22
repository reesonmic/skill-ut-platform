"""按 DEV 交接清单中的 depends_on 排定发布顺序。仅使用标准输入输出。"""

import argparse
import json
import sys
from graphlib import CycleError, TopologicalSorter


ROLE_KIND = {"ddl": "task", "init": "pipeline", "periodic": "pipeline",
             "merge": "task", "support": "task"}
MAX_ATTEMPTS = 4  # 首次执行加三次重试。


def record_failed_attempt(counts, key):
    counts[key] = counts.get(key, 0) + 1
    if counts[key] >= MAX_ATTEMPTS:
        raise ValueError(f"{key} 重试 3 次后仍失败，本批必须返回 failed")


def check_object(value, keys, label):
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError(f"{label} 应包含：{', '.join(sorted(keys))}")
    return value


def array(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} 应为数组")
    return value


def text(value, label):
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{label} 应为非空字符串，且无首尾空白")
    return value


def identifier(value, label):
    value = text(value, label)
    if (value.casefold() in {"null", "none", "unknown", "n/a", "tbd", "todo", "未知", "待填", "待核"}
            or not value.strip(".…?") or "<" in value or ">" in value or "${" in value):
        raise ValueError(f"{label} 应为已查实的 ID")
    return value


def read_graph(rows):
    graph = {}
    kinds = {}
    node_ids = set()
    for row in array(rows, "resources"):
        check_object(row, {"kind", "name", "submit_id", "node_id", "depends_on"}, "资源")
        name = text(row["name"], "资源名")
        kind = text(row["kind"], f"{name}.kind")
        if name in graph or kind not in {"task", "pipeline"}:
            raise ValueError(f"资源重名或类型无效：{name}")
        identifier(row["submit_id"], f"{name}.submit_id")
        node_id = identifier(row["node_id"], f"{name}.node_id")
        if node_id in node_ids:
            raise ValueError(f"多个资源共用节点 ID：{node_id}")
        node_ids.add(node_id)
        deps = [text(dep, f"{name}.depends_on") for dep in array(row["depends_on"], f"{name}.depends_on")]
        if name in deps or len(set(deps)) != len(deps):
            raise ValueError(f"{name} 含自身依赖或重复依赖")
        graph[name] = deps
        kinds[name] = kind
    for name, deps in graph.items():
        missing = set(deps) - graph.keys()
        if missing:
            raise ValueError(f"{name} 的清单内依赖不存在：{', '.join(sorted(missing))}")
    return graph, kinds


def read_roles(bindings, kinds):
    roles = {}
    for row in array(bindings, "bindings"):
        check_object(row, {"name", "role"}, "资源角色")
        name = text(row["name"], "绑定资源名")
        role = text(row["role"], f"{name}.role")
        if name not in kinds or name in roles:
            raise ValueError(f"角色绑定重复或超出本批范围：{name}")
        if role not in ROLE_KIND or ROLE_KIND[role] != kinds[name]:
            raise ValueError(f"{name} 的角色 {role} 与资源类型不符")
        roles[name] = role
    missing = kinds.keys() - roles.keys()
    if missing:
        raise ValueError("缺少已核实的角色：" + ", ".join(sorted(missing)))
    return roles


def plan_release(request):
    # 兼容已有调用方传入的 handoff 和角色绑定。
    wrapped = isinstance(request, dict) and "handoff" in request
    if wrapped:
        check_object(request, {"handoff", "bindings"}, "内部规划输入")
    handoff = check_object(request["handoff"] if wrapped else request,
                           {"target_table", "sync_mode", "project_id", "resources"}, "交接清单")
    text(handoff["target_table"], "target_table")
    identifier(handoff["project_id"], "project_id")
    mode = text(handoff["sync_mode"], "sync_mode")
    if mode not in {"full", "delta"}:
        raise ValueError("sync_mode 必须为 full 或 delta")
    graph, kinds = read_graph(handoff["resources"])
    if wrapped:
        read_roles(request["bindings"], kinds)
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError("发布依赖成环：" + " → ".join(exc.args[1])) from exc
    return {"groups": [{"phase": "release", "resources": order}]}


def shard_key(item):
    return tuple(text(item.get(field), field) for field in ("name", "shard", "scope"))


def check_initialization(request):
    check_object(request, {"approved_shards", "results"}, "初始化核验输入")
    approved = {}
    versions = {}
    for item in array(request["approved_shards"], "approved_shards"):
        check_object(item, {"name", "shard", "scope", "table", "prod_node_id", "prod_version"}, "获批分片")
        key = shard_key(item)
        if key in approved:
            raise ValueError(f"获批分片重复：{key}")
        approved[key] = {"write_table": text(item["table"], "table"),
                         "prod_node_id": identifier(item["prod_node_id"], "prod_node_id"),
                         "prod_version": identifier(item["prod_version"], "prod_version")}
        if versions.setdefault(key[0], approved[key]) != approved[key]:
            raise ValueError(f"同一获批初始化管道的版本或写入目标冲突：{key[0]}")
    if not approved:
        raise ValueError("增量初始化缺少已核实的获批分片清单")
    if len({binding["write_table"] for binding in approved.values()}) != 1:
        raise ValueError("获批分片的生产暂存表不一致")

    events = []
    request_instances = {}
    for item in array(request["results"], "results"):
        if not isinstance(item, dict) or not isinstance(item.get("action"), str):
            raise ValueError("results 中的事件缺少 action")
        if item["action"] != "initialize":
            continue
        key = shard_key(item)
        if key not in approved:
            raise ValueError(f"初始化回执超出本批获批范围：{key}")
        instance = identifier(item["instance_id"], "instance_id") if "instance_id" in item else None
        request_id = identifier(item["request_id"], "request_id") if "request_id" in item else None
        if request_id and instance:
            if request_instances.setdefault((key, request_id), instance) != instance:
                raise ValueError(f"同一分片请求对应多个实例：{key}")
        events.append((key, item, request_id, instance))

    last_attempt = {}
    failed_attempts = set()
    failure_counts = {}
    instance_owners = {}
    succeeded = {}
    for index, (key, item, request_id, instance) in enumerate(events):
        status = text(item.get("status"), "初始化状态")
        if status not in {"succeeded", "reused", "failed", "unknown", "running"}:
            raise ValueError(f"未知初始化状态：{status}")
        for field, expected in approved[key].items():
            if (field in item or status in {"succeeded", "reused"}) and item.get(field) != expected:
                raise ValueError(f"{key} 的 {field} 与本次获批对象不符")
        actual_instance = instance or request_instances.get((key, request_id))
        if actual_instance and instance_owners.setdefault(actual_instance, key) != key:
            raise ValueError(f"不同分片共用实例：{actual_instance}")
        # 请求回执可能先于实例号返回。只有同一请求或同一实例的终态能消除不确定性。
        attempt = ("instance", actual_instance) if actual_instance else ("request", request_id or index)
        if (key, attempt) in failed_attempts:
            raise ValueError(f"已失败实例出现重复或冲突终态：{key}")
        if key in last_attempt:
            previous, prior_status = last_attempt[key]
            if attempt != previous and prior_status != "failed":
                raise ValueError(f"原尝试尚未明确失败，出现不同初始化尝试：{key}")
            if attempt == previous and prior_status in {"failed", "succeeded", "reused"}:
                if prior_status == "failed" or status != "reused":
                    raise ValueError(f"初始化实例存在重复或冲突终态：{key}")
        last_attempt[key] = (attempt, status)
        if status == "failed":
            failed_attempts.add((key, attempt))
            record_failed_attempt(failure_counts, key)
        if status in {"succeeded", "reused"}:
            responses = array(item.get("responses"), "responses")
            if not instance or item.get("write_verified") is not True or not responses:
                raise ValueError(f"缺少分片实例、写入核验或平台回执：{key}")
            for response in responses:
                check_object(response, {"operation", "payload"}, "平台回执")
                text(response["operation"], "回执操作")
            succeeded[key] = instance
    missing = approved.keys() - succeeded.keys()
    if missing:
        raise ValueError("仍有分片未核实写入成功：" + ", ".join(map(str, sorted(missing))))
    return {"verified_shards": [{"name": name, "shard": shard, "scope": scope, "instance_id": succeeded[(name, shard, scope)]}
                                for name, shard, scope in approved]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-init", action="store_true", help="检查本批全部获批初始化分片的写入回执")
    args = parser.parse_args()
    try:
        request = json.load(sys.stdin)
        plan = check_initialization(request) if args.check_init else plan_release(request)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
