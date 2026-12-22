"""离线核对成功回执。stdin 为 {handoff, expected, result}，各文档须先通过对应 Schema。

expected 是写入前确定的运行安排，每项包含 action、name 及适用的 scope、shard。
本工具比对清单、标识和终态；审批有效性、重试授权、实表及平台原始响应由执行者核实。
"""

import json
import sys

from plan_release import MAX_ATTEMPTS, array, identifier, read_graph, text


RUNS = {"ddl", "initialize", "backfill", "merge"}
SUCCESS = {"succeeded", "reused"}
ATTEMPT_IDS = ("instance_id", "release_id", "request_id")


def action_key(row):
    action = text(row["action"], "action")
    name = text(row["name"], "name")
    if action == "release":
        return action, name, "", ""
    scope = text(row["scope"], "scope") if "scope" in row else ""
    shard = text(row["shard"], "shard") if "shard" in row else ""
    if action in {"initialize", "backfill", "merge"} and not scope:
        raise ValueError(f"{action} {name} 缺少范围")
    if action == "initialize" and not shard:
        raise ValueError(f"{name} 缺少分片")
    return action, name, scope, shard


def same_attempt(previous, current):
    # 优先匹配平台实例或发布单。两边都有更具体的 ID 时，请求号不能覆盖它的冲突。
    for field in ATTEMPT_IDS:
        if field in previous and field in current:
            return identifier(previous[field], field) == identifier(current[field], field)
    return False


def track_attempt(history, key, event):
    """同一请求的轮询和迟到回执沿用原尝试；同一动作最多发起四次。"""
    is_write = key[0] in RUNS | {"release"}
    status = event["status"]
    previous = history[-1] if history else None
    matched = next((item for item in reversed(history) if same_attempt(item, event)), None)
    if is_write and previous and matched is not previous:
        if previous["status"] in {"unknown", "running"}:
            raise ValueError(f"未关联原请求或实例，先前结果待核：{key}")
        if previous["status"] in SUCCESS:
            raise ValueError(f"同一获批动作有额外尝试：{key}")
    if matched is None:
        # 查完后独立发起的下一次只读检查有自己的重试次数。
        if not is_write and previous and previous["status"] in SUCCESS:
            history.clear()
        if len(history) >= MAX_ATTEMPTS:
            raise ValueError(f"{key} 已用尽 3 次重试，本批必须返回 failed")
        matched = {}
        history.append(matched)
    elif matched["status"] == "failed" and status != "failed":
        raise ValueError(f"已终态失败的原请求或实例出现冲突状态：{key}")
    elif matched["status"] in SUCCESS and status not in SUCCESS:
        raise ValueError(f"已成功的原请求或实例出现冲突状态：{key}")
    matched.update({field: identifier(event[field], field) for field in ATTEMPT_IDS if field in event})
    matched["status"] = status
    if len(history) == MAX_ATTEMPTS and matched is history[-1] and status == "failed":
        raise ValueError(f"{key} 已用尽 3 次重试，本批必须返回 failed")
    return {**event, **matched}


def check_final_write(event, target):
    actual = text(event["write_table"], "write_table")
    if actual != target and not (("." not in actual and target.endswith("." + actual))
                                 or ("." not in target and actual.endswith("." + target))):
        raise ValueError(f"运行回执中的写入表与目标表不一致：{actual} / {target}")


def check_merge_inputs(event, shards, first_merge, instance_owners, last):
    upstream = set()
    for instance in array(event["upstream_instance_ids"], "upstream_instance_ids"):
        key = instance_owners.get(instance)
        if (not key or key[0] not in {"initialize", "backfill"}
                or last[key]["status"] not in SUCCESS or last[key]["instance_id"] != instance):
            raise ValueError(f"合并引用的上游实例尚未查实成功：{instance}")
        upstream.add(key)
    scope = event["scope"]
    key = action_key(event)
    if shards and first_merge in (None, key) and not scope.startswith("周期 "):
        if upstream != shards:
            raise ValueError(f"首批合并上游与获批初始化分片集合不一致：{scope}")
        return key
    # 周期标签是回执中的用途标识；日期、分区或区间按审批原文精确匹配。
    partition = scope.removeprefix("周期 ")
    if not upstream or scope.startswith("首批 ") or any(
            action != "backfill" or source_scope != partition
            for action, _, source_scope, _ in upstream):
        raise ValueError(f"周期合并须仅消费对应补数范围的成功实例：{scope}")
    return first_merge


def check_result(request):
    handoff, expected, result = (request[key] for key in ("handoff", "expected", "result"))
    if result["status"] != "succeeded" or result["pending"] != []:
        raise ValueError("结果尚未成功或仍有待执行项")
    for field in ("target_table", "sync_mode", "project_id"):
        if result[field] != handoff[field]:
            raise ValueError(f"{field} 与交接清单不一致")
    identifier(result["prod_project_id"], "prod_project_id")
    text(result["approval_ref"], "approval_ref")
    graph, _ = read_graph(handoff["resources"])
    resources = {row["name"]: row for row in handoff["resources"]}
    required = {("release", name, "", "") for name in resources}
    for row in array(expected, "expected"):
        key = action_key(row)
        if set(row) - {"action", "name", "scope", "shard"} or key[0] not in RUNS:
            raise ValueError(f"执行安排包含未知字段或动作：{key}")
        if key in required:
            raise ValueError(f"执行安排中动作重复：{key}")
        required.add(key)

    shards = {key for key in required if key[0] == "initialize"}
    ddl_steps = {key for key in required if key[0] == "ddl"}
    merge_scopes = {scope.removeprefix("周期 ") for action, _, scope, _ in required
                    if action == "merge" and not scope.startswith("首批 ")}
    first_merge = None
    last = {}
    attempts = {}
    live_versions = {}
    instance_owners = {}
    for event in array(result["results"], "results"):
        key = action_key(event)
        action, name, scope, _ = key
        status = event["status"]
        if action != "verify" and key not in required:
            raise ValueError(f"超出执行安排：{key}")
        if action in {"backfill", "merge"}:
            if any(last.get(shard, {}).get("status") not in SUCCESS for shard in shards):
                raise ValueError(f"初始化分片尚未全部核实即尝试下游动作：{key}")
        if action == "backfill" and shards and last.get(first_merge, {}).get("status") not in SUCCESS:
            raise ValueError(f"首次合并尚未完成即开始周期补数：{key}")
        if action == "release" and any(last.get(ddl, {}).get("status") not in SUCCESS
                                       for ddl in ddl_steps if ddl[1] in graph[name]):
            raise ValueError(f"{name} 的上游 DDL 尚未确认运行成功")
        event = track_attempt(attempts.setdefault(key, []), key, event)
        last[key] = event
        if status not in SUCCESS:
            continue
        if not event["responses"]:
            raise ValueError(f"成功项缺少平台回执：{key}")
        if action == "release":
            resource = resources[name]
            for field in ("node_id", "submit_id"):
                if event[field] != resource[field]:
                    raise ValueError(f"{name} 的 {field} 与 DEV 交接不一致")
            if any(dep not in live_versions for dep in graph[name]):
                raise ValueError(f"{name} 的清单内上游尚未确认发布")
            live_versions[name] = (identifier(event["prod_node_id"], "prod_node_id"),
                                   identifier(event["prod_version"], "prod_version"))
        if action in RUNS:
            version = (identifier(event["prod_node_id"], "prod_node_id"),
                       identifier(event["prod_version"], "prod_version"))
            if name in resources and version != live_versions.get(name):
                raise ValueError(f"{name} 的生产运行与本批发布不符")
            instance = identifier(event["instance_id"], "instance_id")
            if instance_owners.setdefault(instance, key) != key:
                raise ValueError(f"多个运行动作共用了实例：{instance}")
        if action == "initialize" and event["write_verified"] is not True:
            raise ValueError(f"分片实写未核实：{key}")
        if action == "merge":
            first_merge = check_merge_inputs(event, shards, first_merge, instance_owners, last)
        if action == "merge" or (action == "backfill" and scope not in merge_scopes):
            check_final_write(event, handoff["target_table"])

    missing = required - last.keys()
    if missing:
        raise ValueError(f"缺少执行结果：{sorted(missing)}")
    if not last:
        raise ValueError("缺少生产核验、发布或运行回执")
    for key, event in last.items():
        if event["status"] not in SUCCESS:
            raise ValueError(f"缺少成功终态：{key}")


if __name__ == "__main__":
    try:
        check_result(json.load(sys.stdin))
    except (KeyError, TypeError, ValueError) as exc:
        print(f"验收未通过：{exc}", file=sys.stderr)
        sys.exit(2)
    print("成功回执与执行安排一致")
