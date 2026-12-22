"""Jira REST v2 writes with receipts scoped to the issue and the requested action."""

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from jira_client import JiraError


NAMED = {"issuetype", "priority", "assignee", "reporter", "resolution", "security"}
NAMED_LISTS = {"components", "versions", "fixVersions"}
CONTENT = {"summary", "description", "environment", "duedate", "labels", "timetracking"}


def _fields(raw):
    if not isinstance(raw, dict):
        raise ValueError("fields 应为 Jira 字段对象")
    fields = {}
    for name, value in raw.items():
        if name == "affectedVersions":
            name = "versions"
        if name in fields:
            raise ValueError(f"字段重复：{name}")
        if name in NAMED:
            if isinstance(value, str) and value.strip():
                value = {"name": value}
            if value is not None and not (isinstance(value, dict) and any(
                value.get(key) for key in ("id", "name", "key", "accountId")
            )):
                raise ValueError(f"{name} 需要名称或 Jira 标识对象")
        elif name in NAMED_LISTS:
            if not isinstance(value, list):
                raise ValueError(f"{name} 应为列表")
            value = [{"name": item} if isinstance(item, str) else item for item in value]
            if any(not isinstance(item, dict) or not (item.get("name") or item.get("id")) for item in value):
                raise ValueError(f"{name} 需要列出有效的名称或 ID")
        elif name == "summary":
            if not isinstance(value, str) or not value.strip():
                raise ValueError("summary 应为非空字符串")
        elif name == "labels":
            if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                raise ValueError("labels 应为标签字符串列表，清空时使用空列表")
        elif name not in CONTENT and not re.fullmatch(r"customfield_[0-9]+", name):
            raise ValueError(f"不支持通过 fields 写入 {name}。状态通过顶层 status 办理。")
        fields[name] = value
    return fields


def _matches(actual, wanted):
    """Jira expands requested identifiers into objects with extra metadata."""
    if isinstance(wanted, dict):
        if not isinstance(actual, dict) or not wanted:
            return actual == wanted
        for key, value in wanted.items():
            if key not in actual:
                return False
            if key == "id" and str(actual[key]).isdigit() and str(value).isdigit():
                if str(actual[key]) != str(value):
                    return False
            elif not _matches(actual[key], value):
                return False
        return True
    if isinstance(wanted, list):
        return (isinstance(actual, list) and len(actual) == len(wanted)
                and all(_matches(item, expected) for item, expected in zip(actual, wanted)))
    if isinstance(actual, bool) or isinstance(wanted, bool):
        return actual is wanted
    return actual == wanted


def _field_matches(name, actual, wanted):
    if not isinstance(actual, list) or not isinstance(wanted, list):
        return _matches(actual, wanted)
    custom_options = name.startswith("customfield_") and all(
        isinstance(item, dict) and not set(item).isdisjoint({"id", "key", "value", "name", "accountId"})
        for item in wanted
    )
    if name not in NAMED_LISTS and name != "labels" and not custom_options:
        return _matches(actual, wanted)
    remaining = actual.copy()
    for item in wanted:
        match = next((i for i, value in enumerate(remaining) if _matches(value, item)), None)
        if match is None:
            return False
        remaining.pop(match)
    return not remaining


def _read_fields(client, key, names):
    issue = client.get(f"/issue/{key}", {"fields": ",".join(names)})
    if not isinstance(issue, dict) or issue.get("key") != key or not isinstance(issue.get("fields"), dict):
        raise JiraError(None, "读回的工单标识或字段结构不匹配")
    return {name: issue["fields"][name] for name in names if name in issue["fields"]}


def _unverified_fields(observed, wanted):
    return [name for name, value in wanted.items()
            if name not in observed or not _field_matches(name, observed[name], value)]


def _error(exc, step, status):
    return {"step": step, "status": status, "http_status": exc.status, "error": str(exc)}


def _write_failed(exc):
    return "FAILED" if exc.status and 400 <= exc.status < 500 and exc.status != 408 else "UNVERIFIED"


def _target(client, action, key):
    return {"action": action, "key": key, "browse_url": f"{client.base_url.rstrip('/')}/browse/{key}"}


def _attachment_inputs(names):
    if not isinstance(names, list):
        raise ValueError("附件需要以文件路径列表提供")
    files = []
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("附件路径不能为空")
        path = Path(name).expanduser()
        if not path.is_file() or any(ord(ch) < 32 or ord(ch) == 127 for ch in path.name):
            raise ValueError(f"附件须为可读的普通文件，且文件名不能包含控制字符：{path.name}")
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
        files.append((path, {"filename": path.name, "size": size, "status": "NOT_ATTEMPTED"}))
    return files


def _verify_upload(client, key, path, result):
    try:
        receipt = client.upload_attachment(key, path)
    except JiraError as exc:
        result.update(status=_write_failed(exc), http_status=exc.status, error=str(exc))
        return
    except (OSError, ValueError) as exc:
        result.update(status="UNVERIFIED", error=str(exc))
        return
    item = receipt[0] if isinstance(receipt, list) and len(receipt) == 1 else None
    if not isinstance(item, dict) or not item.get("id"):
        result.update(status="UNVERIFIED", error="上传回执缺少唯一的附件 ID")
        return
    result["id"] = str(item["id"])
    try:
        attached = _read_fields(client, key, ["attachment"]).get("attachment")
    except JiraError as exc:
        result.update(status="UNVERIFIED", http_status=exc.status, error=str(exc))
        return
    if isinstance(attached, list) and any(
        isinstance(entry, dict) and str(entry.get("id")) == result["id"]
        and entry.get("filename") == path.name and entry.get("size") == result["size"]
        for entry in attached
    ):
        result["status"] = "UPLOADED"
    else:
        result.update(status="UNVERIFIED", error="原单附件清单未匹配到本次附件的 ID、文件名和大小")


def create_issue(client, data):
    project = data.get("project")
    nested = (data.get("jira") or {}).get("project")
    if project and nested and project != nested:
        raise ValueError("project 与 jira.project 不一致")
    project = project or nested
    if not isinstance(project, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", project):
        raise ValueError("请提供目标项目 Key")
    fields = _fields(data.get("fields"))
    if "summary" not in fields or not fields.get("issuetype"):
        raise ValueError("建单需提供非空 fields.summary 和 fields.issuetype")
    fields["project"] = {"key": project.upper()}
    result = {"action": "create", "project": project.upper(), "summary": fields["summary"],
              "requested_at": datetime.now(timezone.utc).isoformat()}
    files = _attachment_inputs(data.get("attachments", []))
    if files:
        result["attachments"] = [item for _, item in files]
    try:
        receipt = client.post("/issue", {"fields": fields})
    except JiraError as exc:
        return {**result, "success": False, **_error(exc, "create", _write_failed(exc))}
    key = receipt.get("key") if isinstance(receipt, dict) else None
    if not isinstance(key, str) or not re.fullmatch(re.escape(project.upper()) + r"-[1-9][0-9]*", key):
        return {**result, "success": False, "status": "UNVERIFIED", "step": "create",
                "returned_key": key, "error": "建单回执缺少匹配项目的工单号，应先核查原请求"}
    result.update(_target(client, "create", key))
    try:
        observed = _read_fields(client, key, fields)
    except JiraError as exc:
        return {**result, "success": False, **_error(exc, "create_readback", "UNVERIFIED")}
    mismatch = _unverified_fields(observed, fields)
    if mismatch:
        return {**result, "success": False, "status": "UNVERIFIED", "step": "create_readback",
                "fields": observed, "unverified_fields": mismatch}
    for path, item in files:
        _verify_upload(client, key, path, item)
        if item["status"] != "UPLOADED":
            return {**result, "success": False, "status": "PARTIAL", "step": "attachments",
                    "fields": observed, "error": "工单已创建，部分附件待处理；请按已返回的单号核对附件。"}
    return {**result, "success": True, "status": "CREATED", "fields": observed}


def _edit_fields(client, key, fields):
    try:
        before = _read_fields(client, key, fields)
    except JiraError as exc:
        return _error(exc, "fields_lookup", "FAILED")
    missing = [name for name in fields if name not in before]
    if missing:
        return {"status": "FAILED", "step": "fields_lookup", "missing_fields": missing,
                "error": "未能读到目标字段，未提交字段修改"}
    changed = {name: value for name, value in fields.items() if not _field_matches(name, before[name], value)}
    if not changed:
        return {"status": "NOOP", "fields": before}
    write_error = None
    try:
        client.put(f"/issue/{key}", {"fields": changed})
    except JiraError as exc:
        if _write_failed(exc) == "FAILED":
            return _error(exc, "fields_write", "FAILED")
        write_error = _error(exc, "fields_write", "UNVERIFIED")
    try:
        observed = _read_fields(client, key, fields)
    except JiraError as exc:
        return {**_error(exc, "fields_readback", "UNVERIFIED"), "attempted_fields": list(changed)}
    details = {"fields": observed, "attempted_fields": list(changed)}
    if write_error:
        details["write_error"] = write_error
    mismatch = _unverified_fields(observed, fields)
    if mismatch:
        return {**details, "status": "UNVERIFIED", "step": "fields_readback", "unverified_fields": mismatch}
    return {**details, "status": "UPDATED"}


def _is_status(status, target):
    return isinstance(status, dict) and any(
        status.get(key) is not None and str(status[key]).casefold() == target.casefold() for key in ("id", "name")
    )


def _transition_evidence(client, key, fields):
    snapshot = _read_fields(client, key, ["status", *fields])
    evidence = {"observed_status": snapshot.pop("status", None)}
    if fields:
        evidence["observed_fields"] = snapshot
        missing = _unverified_fields(snapshot, fields)
        if missing:
            evidence["unverified_fields"] = missing
    return evidence


def _transition(client, key, target, transition_id, fields):
    path = f"/issue/{key}/transitions"
    requested = {"requested_status": target}
    if transition_id:
        requested["requested_transition_id"] = transition_id
    if fields:
        requested["requested_fields"] = fields
    try:
        before = _transition_evidence(client, key, fields)
        current = before["observed_status"]
        if not isinstance(current, dict) or not (current.get("id") or current.get("name")):
            raise JiraError(None, "无法取得当前状态")
        if _is_status(current, target):
            if before.get("unverified_fields"):
                return {**requested, **before, "status": "UNVERIFIED", "step": "status_lookup",
                        "error": "已处于目标状态，但指定的流转字段未全部匹配，未再次提交流转"}
            return {**requested, **before, "status": "NOOP"}
        listing = client.get(path)
        if not isinstance(listing, dict) or not isinstance(listing.get("transitions"), list):
            raise JiraError(None, "未取得可用流转列表")
    except JiraError as exc:
        return {**requested, **_error(exc, "status_lookup", "FAILED")}
    options = [{"id": item.get("id"), "name": item.get("name"), "to": item.get("to")}
               for item in listing["transitions"] if isinstance(item, dict)]
    matches = [item for item in options if item["id"] and _is_status(item["to"], target)
               and (transition_id is None or str(item["id"]) == transition_id)]
    if len(matches) != 1:
        return {**requested, "status": "FAILED", "step": "status_lookup",
                "error": "未找到与目标状态及指定条件匹配的唯一可用流转", "available_transitions": options}
    transition = matches[0]
    details = {**requested, "transition": transition}
    payload = {"transition": {"id": str(transition["id"])}}
    if fields:
        payload["fields"] = fields
    try:
        client.post(path, payload)
    except JiraError as exc:
        if _write_failed(exc) == "FAILED":
            return {**details, **_error(exc, "status_write", "FAILED")}
        details["write_error"] = _error(exc, "status_write", "UNVERIFIED")
    try:
        evidence = _transition_evidence(client, key, fields)
    except JiraError as exc:
        return {**details, **_error(exc, "status_readback", "UNVERIFIED")}
    expected_id = transition["to"].get("id")
    actual = evidence["observed_status"]
    reached = (isinstance(actual, dict) and str(actual.get("id")) == str(expected_id)
               if expected_id is not None else _is_status(actual, target))
    if not reached or evidence.get("unverified_fields"):
        return {**details, **evidence, "status": "UNVERIFIED", "step": "status_readback"}
    return {**details, **evidence, "status": "TRANSITIONED"}


def update_issue(client, data):
    key = client.issue_key(data.get("issue"))
    fields = _fields(data.get("fields", {}))
    status = data.get("status")
    if status is None and ("transition_fields" in data or "transition_id" in data):
        raise ValueError("transition_fields 和 transition_id 只能与目标 status 一起使用")
    if "status" in data and (type(status) not in (int, str) or not str(status).strip()):
        raise ValueError("status 应为目标状态名或 ID")
    transition_fields = _fields(data.get("transition_fields", {}))
    for name in fields.keys() & transition_fields.keys():
        if not _field_matches(name, fields[name], transition_fields[name]):
            raise ValueError(f"fields 与 transition_fields 为 {name} 指定了不同的值")
    transition_id = None
    if "transition_id" in data:
        transition_id = str(data["transition_id"])
        if not re.fullmatch(r"[1-9][0-9]*", transition_id):
            raise ValueError("transition_id 应为正整数 ID")
    if not fields and status is None:
        raise ValueError("修改工单需提供 fields 或 status")
    steps = {}
    result = {**_target(client, "update", key), "steps": steps}
    if fields:
        steps["fields"] = _edit_fields(client, key, fields)
        if steps["fields"]["status"] not in {"UPDATED", "NOOP"}:
            if status is not None:
                steps["status"] = {"status": "NOT_ATTEMPTED", "requested_status": str(status)}
            return {**result, "success": False, "status": steps["fields"]["status"]}
    if status is not None:
        steps["status"] = _transition(client, key, str(status).strip(), transition_id, transition_fields)
        outcome = steps["status"]["status"]
        if outcome not in {"TRANSITIONED", "NOOP"}:
            partial = steps.get("fields", {}).get("status") == "UPDATED"
            return {**result, "success": False, "status": "PARTIAL" if partial else outcome}
    changed = any(step["status"] != "NOOP" for step in steps.values())
    return {**result, "success": True, "status": "UPDATED" if changed else "NOOP"}


def _read_comment(client, path, comment_id):
    comment = client.get(f"{path}/{comment_id}")
    if not isinstance(comment, dict) or str(comment.get("id")) != comment_id or "body" not in comment:
        raise JiraError(None, "评论读回缺少匹配的 ID 或正文")
    return comment


def comment_issue(client, data):
    key = client.issue_key(data.get("issue"))
    body = data.get("body")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("评论需要非空字符串 body")
    path = f"/issue/{key}/comment"
    result = _target(client, "comment", key)
    result["requested_at"] = datetime.now(timezone.utc).isoformat()
    result["body_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    editing = "comment_id" in data
    if editing:
        comment_id = str(data["comment_id"])
        if not re.fullmatch(r"[1-9][0-9]*", comment_id):
            raise ValueError("comment_id 应为正整数 ID")
        result["comment_id"] = comment_id
        try:
            before = _read_comment(client, path, comment_id)
        except JiraError as exc:
            return {**result, "success": False, **_error(exc, "comment_lookup", "FAILED")}
        if before["body"] == body:
            return {**result, "success": True, "status": "NOOP", "comment": before}
        try:
            client.put(f"{path}/{comment_id}", {"body": body})
        except JiraError as exc:
            if _write_failed(exc) == "FAILED":
                return {**result, "success": False, **_error(exc, "comment_edit", "FAILED")}
            result["write_error"] = _error(exc, "comment_edit", "UNVERIFIED")
    else:
        try:
            receipt = client.post(path, {"body": body})
        except JiraError as exc:
            return {**result, "success": False, **_error(exc, "comment_add", _write_failed(exc))}
        comment_id = str(receipt.get("id", "")) if isinstance(receipt, dict) else ""
        if not re.fullmatch(r"[1-9][0-9]*", comment_id):
            return {**result, "success": False, "status": "UNVERIFIED", "step": "comment_add",
                    "error": "追加评论后未取得有效评论 ID，须核实本次请求"}
        result["comment_id"] = comment_id
    try:
        observed = _read_comment(client, path, comment_id)
    except JiraError as exc:
        return {**result, "success": False, **_error(exc, "comment_readback", "UNVERIFIED")}
    if observed["body"] != body:
        return {**result, "success": False, "status": "UNVERIFIED", "step": "comment_readback",
                "comment": observed, "error": "该评论的实际正文与请求不一致"}
    return {**result, "success": True, "status": "UPDATED" if editing else "ADDED", "comment": observed}
