"""Command-line entry point for the five supported Jira issue operations."""

import argparse
import json
import os
import sys

from issue_reads import READ_PARTS, list_issues, read_issue
from issue_writes import _fields, comment_issue, create_issue, update_issue
from jira_client import DEFAULT_BASE_URL, CredentialError, JiraClient, JiraError, bound_token


ACTIONS = {
    "list": (list_issues, {"project", "status", "label", "issue_type", "limit", "start_at"}),
    "read": (read_issue, {"issue", "include"}),
    "create": (create_issue, {"project", "issue_type", "title", "description", "label", "fields", "attachment"}),
    "update": (update_issue, {"issue", "title", "description", "label", "fields", "status",
                              "transition_id", "transition_fields"}),
    "comment": (comment_issue, {"issue", "body", "comment_id"}),
}
REQUIRED = {"list": (), "read": ("issue",), "create": ("project", "title"),
            "update": ("issue",), "comment": ("issue", "body")}


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


class StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if self.dest in vars(namespace):
            raise ValueError(f"{option_string} 只能指定一次")
        setattr(namespace, self.dest, values)


def field_object(text):
    def reject_constant(name):
        raise ValueError(f"{name} 不是 JSON 数值")

    def unique_keys(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError(f"JSON 对象字段重复：{name}")
            result[name] = value
        return result

    try:
        value = json.loads(text, object_pairs_hook=unique_keys, parse_constant=reject_constant)
        return _fields(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"请提供内联 Jira 字段 JSON 对象：{error}") from error


def parser_for_actions():
    parser = ArgumentParser(description="按业务字段调用 Jira，无需请求文件。",
                            allow_abbrev=False, argument_default=argparse.SUPPRESS)
    parser.add_argument("--action", choices=ACTIONS, required=True, action=StoreOnce)
    parser.add_argument("--issue", action=StoreOnce, help="read、update、comment 的单号或当前 Jira 的浏览链接")
    parser.add_argument("--include", action="append", choices=READ_PARTS,
                        help="read 返回正文、评论或附件内容。可重复选择，默认全部")
    parser.add_argument("--project", action=StoreOnce, help="list 可选、create 必填的项目 Key")
    parser.add_argument("--status", action="append", help="list 筛选状态，可重复；update 的单一目标状态名或 ID")
    parser.add_argument("--label", action="append", help="list 筛选或 create、update 设置的标签，可重复")
    parser.add_argument("--limit", type=int, action=StoreOnce, help="list 返回条数，1 至 1000，默认 50")
    parser.add_argument("--start-at", type=int, action=StoreOnce, help="list 起始偏移，默认 0")
    parser.add_argument("--issue-type", action="append", help="工单类型名称或数字 ID。list 可多选，create 必须指定一个")
    parser.add_argument("--title", action=StoreOnce, help="create 必填或 update 要修改的标题")
    parser.add_argument("--description", action=StoreOnce, help="create、update 的正文")
    parser.add_argument("--fields", type=field_object, action=StoreOnce, metavar="JSON",
                        help="create、update 的额外 Jira 字段，如 '{\"priority\":\"High\"}'")
    parser.add_argument("--attachment", action="append", metavar="FILE", help="create 上传的本地附件路径，可重复")
    parser.add_argument("--transition-id", action=StoreOnce, help="update 可选的流转动作 ID，需同时给出 --status")
    parser.add_argument("--transition-fields", type=field_object, action=StoreOnce, metavar="JSON",
                        help="update 流转页面要求的字段，如 '{\"resolution\":\"Fixed\"}'，需同时给出 --status")
    parser.add_argument("--body", action=StoreOnce, help="comment 必填的评论正文")
    parser.add_argument("--comment-id", action=StoreOnce, help="comment 修改已有评论时指定 ID")
    parser.add_argument("--timeout", type=int, action=StoreOnce, help="单次 HTTP 请求超时秒数，默认 90")
    return parser


def action_data(action, options):
    unexpected = options.keys() - ACTIONS[action][1]
    if unexpected:
        names = ", ".join("--" + k.replace("_", "-") for k in sorted(unexpected))
        raise ValueError(f"{action} 不支持 {names}")
    for name in REQUIRED[action]:
        if not options.get(name, "").strip():
            raise ValueError(f"{action} 需要非空 --{name.replace('_', '-')}")
    data = {k: v for k, v in options.items() if k in {"project", "issue", "limit", "start_at", "body", "comment_id"}}
    if action == "list":
        data["statuses"] = options.get("status", [])
        data["labels"] = options.get("label", [])
        data["issue_types"] = options.get("issue_type", [])
        values = data["statuses"] + data["labels"] + data["issue_types"]
        if not values:
            raise ValueError("list 至少需要一项 --status、--label 或 --issue-type")
        if any(not v.strip() for v in values):
            raise ValueError("状态、标签和工单类型均须为非空字符串")
        if not 1 <= data.get("limit", 50) <= 1000 or data.get("start_at", 0) < 0:
            raise ValueError("--limit 应为 1 至 1000 的整数，--start-at 应为非负整数")
        if "project" in data and not data["project"].strip():
            raise ValueError("--project 应为非空项目 Key")
        return data
    if action == "read" and "include" in options:
        data["include"] = options["include"]
    if action not in {"create", "update"}:
        return data

    explicit = {field: options[flag] for flag, field in (("title", "summary"), ("description", "description"),
                                                         ("label", "labels")) if flag in options}
    if action == "create":
        issue_types = options.get("issue_type", [])
        if len(issue_types) != 1 or not issue_types[0].strip():
            raise ValueError("create 需要且只能指定一个非空 --issue-type")
        issue_type = issue_types[0].strip()
        explicit["issuetype"] = {"id": issue_type} if issue_type.isascii() and issue_type.isdigit() else issue_type
    fields = dict(options.get("fields", {}))
    for name, value in _fields(explicit).items():
        if name in fields and fields[name] != value:
            raise ValueError(f"--fields 中的 {name} 与直接参数冲突")
        fields[name] = value
    if fields:
        data["fields"] = fields
    if action == "create":
        if "attachment" in options:
            if any(not path.strip() for path in options["attachment"]):
                raise ValueError("--attachment 需要非空本地文件路径")
            data["attachments"] = options["attachment"]
        return data

    if "status" in options:
        if len(options["status"]) != 1 or not options["status"][0].strip():
            raise ValueError("update 只接受一个非空 --status")
        data["status"] = options["status"][0].strip()
    for name in ("transition_id", "transition_fields"):
        if name in options:
            if "status" not in data:
                raise ValueError(f"--{name.replace('_', '-')} 需与 --status 同时使用")
            data[name] = options[name]
    if not fields and "status" not in data:
        raise ValueError("update 至少需要要修改的字段或 --status")
    return data


def exit_code(result):
    if result.get("status") in {"PARTIAL", "UNVERIFIED"}:
        return 3
    if result.get("action") == "read" and result.get("complete") is False:
        return 3
    return 0 if result["success"] else 1


def main(argv=None):
    args = argparse.Namespace()
    action = None
    try:
        parser_for_actions().parse_args(argv, namespace=args)
        options = vars(args).copy()
        action = options.pop("action")
        timeout = options.pop("timeout", 90)
        if timeout <= 0:
            raise ValueError("--timeout 应为正整数")
        data = action_data(action, options)
        base_url = os.environ.get("JIRA_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
        client = JiraClient(base_url, bound_token(), timeout=timeout)
        run_action = ACTIONS[action][0]
        result = run_action(client, data)
        if client.retry_failure:
            result = {"success": False, "action": action, "status": "FAILED",
                      "error": str(client.retry_failure), "http_status": client.retry_failure.status,
                      "partial_result": result}
        code = exit_code(result)
    except CredentialError as exc:
        result = {"success": False, "action": getattr(args, "action", action),
                  "status": "CREDENTIAL_MISSING", "error": str(exc)}
        code = 1
    except (ValueError, OSError) as exc:
        result = {"success": False, "action": getattr(args, "action", action), "status": "INVALID_INPUT",
                  "error": str(exc)}
        code = 2
    except JiraError as exc:
        result = {"success": False, "action": action, "status": "FAILED", "http_status": exc.status,
                  "error": str(exc)}
        code = 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
