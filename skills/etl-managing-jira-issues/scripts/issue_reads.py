"""Read-only Jira operations for one list filter or one issue."""

from datetime import datetime, timezone
from urllib.parse import quote

from attachment_text import attachment_format, extract_text
from issue_record import basic_issue
from jira_client import JiraError, MAX_ATTACHMENT_BYTES
from jira_description import format_description

READ_PARTS = ("description", "comments", "attachments")


def _values(data, field):
    values = data.get(field, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError(f"{field} 需要非空字符串组成的数组")
    return list(dict.fromkeys(v.strip() for v in values))


def _quoted(value):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError("JQL 筛选值必须是无控制字符的非空文本")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _in_clause(field, values):
    return field + " IN (" + ", ".join(_quoted(v) for v in values) + ")"


def _query(client, data):
    statuses = _values(data, "statuses")
    labels = _values(data, "labels")
    issue_types = _values(data, "issue_types")
    if not (statuses or labels or issue_types):
        raise ValueError("至少提供一项 statuses、labels 或 issue_types")
    if "jql" in data:
        raise ValueError("请通过状态、标签或工单类型指定筛选条件")
    config = data.get("jira") or {}
    if not isinstance(config, dict):
        raise ValueError("jira 必须是对象")
    if data.get("project") and config.get("project") and data["project"] != config["project"]:
        raise ValueError("project 与 jira.project 不一致")
    project = data.get("project") or config.get("project")
    clauses = ["project = " + _quoted(project)] if project else []
    if statuses:
        catalog = client.get("/status")
        if not isinstance(catalog, list) or any(not isinstance(s, dict) or not s.get("id")
                                                or not isinstance(s.get("name"), str) for s in catalog):
            raise JiraError(None, "Jira 状态目录缺少有效的状态名称或 ID")
        ids = []
        for name in statuses:
            matches = [str(s["id"]) for s in catalog if s.get("id") is not None and
                       (str(s["id"]) == name or str(s.get("name", "")).casefold() == name.casefold())]
            if not matches:
                raise ValueError(f"当前 Jira 状态目录中找不到 {name}")
            ids.extend(matches)
        clauses.append(_in_clause("status", dict.fromkeys(ids)))
    if labels:
        clauses.append(_in_clause("labels", labels))
    if issue_types:
        clauses.append(_in_clause("issuetype", issue_types))
    return " AND ".join(clauses) + " ORDER BY key ASC", {
        "statuses": statuses, "labels": labels, "issue_types": issue_types, "project": project
    }


def _page(data, name, offset):
    if not isinstance(data, dict) or data.get("startAt") != offset:
        raise JiraError(None, "Jira 分页返回的起始偏移与请求不一致")
    rows = data.get(name)
    total = data.get("total")
    if not isinstance(rows, list) or type(total) is not int or total < 0:
        raise JiraError(None, f"Jira 分页响应缺少合法的 {name} 或 total")
    if not rows and offset < total:
        raise JiraError(None, "尚未达到 total，Jira 已返回空页")
    if rows and offset + len(rows) > total:
        raise JiraError(None, "Jira 页内容与总数不一致")
    return rows, total


def _issue_page(client, jql, cursor, count, seen):
    response = client.get("/search", {"jql": jql, "startAt": cursor, "maxResults": count,
                                      "fields": "summary,status,labels,issuetype"})
    records, total = _page(response, "issues", cursor)
    if len(records) > count:
        raise JiraError(None, "Jira 返回条数超过本次请求范围")
    page = {}
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("key"), str) or not record["key"]:
            raise JiraError(None, "Jira 搜索结果缺少工单编号")
        key = record["key"]
        fields = record.get("fields")
        if not isinstance(fields, dict) or any(
            not isinstance(fields.get(name) or {}, dict) for name in ("status", "issuetype")
        ):
            raise JiraError(None, "Jira 搜索结果缺少合法的字段结构")
        if key in seen or key in page:
            raise JiraError(None, "Jira 分页重复返回工单，请重新查询当前范围")
        page[key] = {"key": key, "summary": fields.get("summary"),
                     "status": (fields.get("status") or {}).get("name"),
                     "issue_type": (fields.get("issuetype") or {}).get("name"),
                     "labels": fields.get("labels"), "url": f"{client.base_url}/browse/{key}"}
    return page, total


def list_issues(client, data):
    start = data.get("start_at", 0)
    limit = data.get("limit", 50)
    if type(start) is not int or start < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("start_at 须为非负整数，limit 须为 1 至 1000 的整数")
    jql, filters = _query(client, data)
    issues = []
    seen = set()
    cursor = start
    total = None
    failure = {}
    while len(issues) < limit:
        count = min(100, limit - len(issues))
        try:
            page, total = _issue_page(client, jql, cursor, count, seen)
        except JiraError as exc:
            if not issues:
                raise
            failure = {"status": "PARTIAL", "error": str(exc), "http_status": exc.status}
            break
        issues.extend(page.values())
        seen.update(page)
        cursor += len(page)
        if cursor >= total:
            break
    complete = not failure and cursor >= total
    return {"success": not failure, "action": "list", "issues": issues, "filters": filters,
            "start_at": start, "returned": len(issues), "total": total, "complete": complete,
            "next_start_at": None if complete else cursor, **failure}


def _comments(client, key):
    comments = []
    seen = set()
    error = None
    try:
        while True:
            offset = len(comments)
            response = client.get(f"/issue/{key}/comment",
                                  {"startAt": offset, "maxResults": 100, "orderBy": "created"})
            rows, total = _page(response, "comments", offset)
            for comment in rows:
                ident = comment.get("id") if isinstance(comment, dict) else None
                if not isinstance(ident, (str, int)) or not ident or str(ident) in seen or comment.get("body") is None:
                    raise JiraError(None, "Jira 评论缺少 ID、正文或在多页中重复")
                seen.add(str(ident))
                comments.append({field: comment[field] for field in ("id", "author", "created", "updated", "body")
                                 if field in comment})
            if len(comments) >= total:
                break
    except JiraError as exc:
        error = f"评论从第 {len(comments) + 1} 条起未读全。原因：{exc}。待补该位置起的可见评论。"

    def created_at(comment):
        value = comment.get("created")
        if not isinstance(value, str):
            return float("inf")
        # Jira REST v2 commonly writes offsets as +0800; Python 3.10 expects +08:00.
        if len(value) >= 5 and value[-5] in "+-" and value[-4:].isdigit():
            value = value[:-2] + ":" + value[-2:]
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return timestamp.timestamp()
        except (ValueError, OverflowError, OSError):
            return float("inf")

    return sorted(comments, key=created_at), error


def _attachment(client, raw):
    raw = raw if isinstance(raw, dict) else {}
    name, mime, size = raw.get("filename"), raw.get("mimeType"), raw.get("size")
    ident = raw.get("id")
    result = {"id": ident if type(ident) in (str, int) else None,
              "filename": name if isinstance(name, str) else None, "text": None}
    try:
        if not isinstance(name, str) or not name.strip() or (mime is not None and not isinstance(mime, str)):
            raise ValueError("附件缺少有效文件名或类型")
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError("附件大小无效")
        if size is not None and size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"附件超过下载上限 {MAX_ATTACHMENT_BYTES // (1024 ** 2)} MiB")
        download = raw.get("content")
        if not isinstance(download, str) or not download.strip():
            raise ValueError("附件元数据缺少下载地址")
        content = client.attachment(download)
        if size is not None and len(content) != size:
            raise ValueError("下载字节数与 Jira 记录的附件大小不一致")
        suffix = attachment_format(name, mime, content)
        if not suffix:
            raise ValueError("暂不支持此附件格式")
        text, warning = extract_text(content, suffix)
        result["text"] = text if text or not warning else None
        if warning:
            result["error"] = warning
    except Exception as exc:
        # Isolate a failed download or parser so other attachments can still be read.
        result["error"] = str(exc) or type(exc).__name__
    if "error" in result and result["id"] is not None:
        result["url"] = f"{client.base_url}/rest/api/2/attachment/{quote(str(result['id']), safe='')}"
    return result


def read_issue(client, data):
    requested = data.get("include", list(READ_PARTS))
    if not isinstance(requested, list) or not requested or any(x not in READ_PARTS for x in requested):
        raise ValueError("include 请选择 description、comments、attachments 中的一项或多项")
    included = [part for part in READ_PARTS if part in requested]
    key = client.issue_key(data.get("issue"))
    field_query = ["*all", "-comment", "-worklog"]  # Discover custom fields by name and fetch comments separately.
    if "description" not in included:
        field_query.append("-description")
    if "attachments" not in included:
        field_query.append("-attachment")
    raw = client.get(f"/issue/{key}", {"fields": ",".join(field_query), "expand": "names"})
    if not isinstance(raw, dict) or raw.get("key") != key or not isinstance(raw.get("fields"), dict):
        raise JiraError(None, "Jira 返回的工单号或字段结构与请求不符")
    fields = raw["fields"]
    issue, errors = basic_issue(client, raw, fields)
    result = {"success": True, "action": "read", "included": included, "issue": issue}
    if "description" in included:
        if "description" in fields:
            result["description"] = format_description(fields["description"])
        else:
            errors.append("Jira 未返回 description 字段，请核对正文的可见范围。")
    if "comments" in included:
        result["comments"], comment_error = _comments(client, key)
        if comment_error:
            errors.append(comment_error)
    if "attachments" in included:
        raw_attachments = fields.get("attachment")
        if isinstance(raw_attachments, list):
            result["attachments"] = []
            for item in raw_attachments:
                if client.retry_failure:
                    break
                result["attachments"].append(_attachment(client, item))
        else:
            result["attachments"] = []
            errors.append("Jira 未返回有效的附件清单，请核对可见范围。")
    if errors:
        result["errors"] = errors
    result["complete"] = not errors and all("error" not in item for item in result.get("attachments", []))
    return result
