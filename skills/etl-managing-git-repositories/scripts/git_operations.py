"""Dispatch one Git operation supplied as a JSON object on standard input."""

import json
import sys

from archive_files import commit_message, prepare_files, repository_location, text_value, unique_object
from builtin_config import load_registry
from git_archive import ArchiveError, archive
from push_commits import push_commits


def _credential(value):
    """HTTP 凭证：{"username": "...", "token": "..."} 对象，或直接传令牌字符串。"""
    if value is None:
        return None
    if isinstance(value, str):
        return ("oauth2", value)
    if isinstance(value, dict):
        token = value.get("token")
        if not token:
            raise ValueError("credential 须包含 token")
        return (value.get("username") or "oauth2", token)
    raise ValueError("credential 须为 {\"username\", \"token\"} 对象或令牌字符串")


def push(request):
    has_files = "files" in request
    if has_files == ("local_repo" in request):
        raise ValueError("push 须在 files 文件清单和 local_repo 本地仓库中选择一项")
    allowed = {"operation", "repository", "branch", "credential"}
    allowed.update({"files", "message"} if has_files else {"local_repo", "source_ref"})
    unknown = request.keys() - allowed
    if unknown:
        raise ValueError("当前 push 输入不支持字段：" + "、".join(sorted(unknown)))
    credential = _credential(request.get("credential"))
    repos, default = load_registry()
    value = request.get("repository")
    if value is not None:
        value = text_value(value, "仓库地址")
        if value in repos:
            entry = repos[value]
            repository = entry["repository"]
            credential = credential or entry["credential"]
        else:
            repository = repository_location(value)
    elif default:
        entry = repos[default]
        repository = entry["repository"]
        credential = credential or entry["credential"]
    else:
        raise ValueError("请提供 repository（完整地址或登记名），或在 assets/config.json 登记默认仓库")
    branch = text_value(request["branch"], "目标分支") if "branch" in request else None
    if has_files:
        files = prepare_files(request["files"])
        return archive(repository, branch, commit_message(request.get("message", "推送文件")), files,
                       credential=credential)
    local_repo = text_value(request["local_repo"], "本地仓库路径")
    source = text_value(request.get("source_ref", "HEAD"), "源引用")
    return push_commits(repository, branch, local_repo, source, credential=credential)


OPERATIONS = {"push": push}


def main():
    operation = None
    try:
        if len(sys.argv) != 1 or sys.stdin.isatty():
            raise ValueError("请通过标准输入传入一个包含 operation 的 JSON 对象")
        request = json.load(sys.stdin, object_pairs_hook=unique_object)
        if not isinstance(request, dict):
            raise ValueError("Git 操作请求须为 JSON 对象")
        operation = text_value(request.get("operation"), "operation")
        if operation not in OPERATIONS:
            raise ArchiveError("UNSUPPORTED_OPERATION", f"暂不支持 {operation}，可用操作：{', '.join(OPERATIONS)}")
        result = OPERATIONS[operation](request)
    except (ArchiveError, ValueError, OSError, RuntimeError) as exc:
        code = exc.code if isinstance(exc, ArchiveError) else "INVALID_INPUT"
        result = {"status": "failed", "remote_verified": False, "error_code": code, "error": str(exc)}
    if operation is not None:
        result = {"operation": operation, **result}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    sys.exit(main())
