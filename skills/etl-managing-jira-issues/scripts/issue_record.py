"""Map visible Jira fields to the basic information in the original issue record."""

from datetime import date, datetime, timezone

from jira_client import DEFAULT_BASE_URL


def _custom_value(fields, names, label, known_id, base_url, errors):
    matches = [key for key in fields if names.get(key) == label]
    if len(matches) == 1:
        return fields[matches[0]]
    if (base_url == DEFAULT_BASE_URL and known_id in fields
            and known_id not in names and label not in names.values()):
        return fields[known_id]
    reason = "有多个同名可见字段" if matches else "本次未返回可识别的同名字段"
    errors.append(f"基本信息「{label}」：{reason}，请核对该字段 ID 及原值。")
    return None


def _date_value(value, label, with_time, errors):
    if value is None or value == "":
        return value
    if isinstance(value, str):
        try:
            if len(value) == 10:
                if not with_time:
                    return date.fromisoformat(value).isoformat()
            else:
                # Display the local clock time recorded in Jira.
                text = value.replace("Z", "+00:00")
                if text[-5:-4] in ("+", "-") and text[-4:].isdigit():
                    text = text[:-2] + ":" + text[-2:]
                stamp = datetime.fromisoformat(text)
                return stamp.strftime("%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d")
        except ValueError:
            pass
    errors.append(f"基本信息「{label}」：日期格式无法识别，已保留原值，请核对日期。")
    return value


def _linked_keys(links, errors):
    if not links:
        return links
    keys = []
    if isinstance(links, list):
        for link in links:
            if isinstance(link, dict):
                related = link.get("inwardIssue") or link.get("outwardIssue")
                if isinstance(related, dict) and isinstance(related.get("key"), str) and related["key"]:
                    keys.append(related["key"])
        if len(keys) == len(links):
            return "; ".join(keys)
    errors.append("基本信息「关联工单」：关联记录缺少可识别的工单号，请对照 issuelinks 补齐。")
    return "; ".join(keys) if keys else None


def basic_issue(client, raw, fields):
    """Return the basic record plus evidence gaps. An explicit Jira null is a read value."""
    errors = []
    names = raw.get("names")
    if not isinstance(names, dict):
        names = {}
    base_url = client.base_url.rstrip("/")

    def field(key, label):
        if key not in fields:
            errors.append(f"基本信息「{label}」：本次未返回 {key} 字段，请核对其可见范围及原值。")
        return fields.get(key)

    status = field("status", "状态")
    if status is not None and (not isinstance(status, dict) or "name" not in status):
        errors.append("基本信息「状态」：返回的状态对象缺少名称，请核对状态原值。")
    due = _custom_value(fields, names, "期望完成日期", "customfield_10702", base_url, errors)
    representative = _custom_value(fields, names, "需求用户代表", "customfield_10703", base_url, errors)
    key = raw["key"]
    issue = {
        "key": key,
        "id": raw.get("id"),
        "url": f"{base_url}/browse/{key}",
        "summary": field("summary", "标题"),
        "status": status.get("name", status) if isinstance(status, dict) else status,
        "reporter": field("reporter", "报告人"),
        "assignee": field("assignee", "经办人"),
        "requirement_representative": representative,
        "created": _date_value(field("created", "创建日期"), "创建日期", True, errors),
        "expected_completion_date": _date_value(due, "期望完成日期", False, errors),
        "linked_issues": _linked_keys(field("issuelinks", "关联工单"), errors),
        "read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if isinstance(fields.get("project"), dict) and fields["project"].get("key"):
        issue["project"] = fields["project"]["key"]
    if isinstance(fields.get("issuetype"), dict) and fields["issuetype"].get("name"):
        issue["issue_type"] = fields["issuetype"]["name"]
    if isinstance(fields.get("labels"), list):
        issue["labels"] = fields["labels"]
    return issue, errors
