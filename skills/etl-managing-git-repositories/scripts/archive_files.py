"""Archive a manifest of local files to a specified Git repository."""

import argparse
import json
from pathlib import Path, PurePosixPath
import re
import sys
from urllib.parse import urlsplit

from git_archive import ArchiveError, archive


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def text_value(value, label):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{label}须为非空、无控制字符的文本")
    return value


def repository_location(value):
    value = text_value(value, "仓库地址")
    if value.startswith("-") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*::", value):
        raise ValueError("请提供 Git 仓库 URL 或本地仓库路径")
    if "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https", "ssh", "git", "file"}:
            raise ValueError("不支持该 Git 仓库协议")
        if parsed.query or parsed.fragment or parsed.password is not None or (
            parsed.scheme != "ssh" and parsed.username is not None
        ):
            raise ValueError("仓库 URL 请使用不含凭据、查询串和片段的克隆地址")
        if parsed.scheme == "file":
            if parsed.netloc not in {"", "localhost"} or not parsed.path.startswith("/"):
                raise ValueError("本地仓库 file URL 需要绝对路径")
        elif not parsed.hostname:
            raise ValueError("仓库 URL 缺少主机名")
        return value
    if not Path(value).is_absolute() and re.match(r"^(?:[\w.-]+@)?(?:[\w.-]+|\[[0-9a-fA-F:]+\]):.+", value):
        return value
    return str(Path(value).expanduser().resolve())


def prepare_files(entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError("归档文件清单须为非空数组")
    files = []
    destinations = set()
    for entry in entries:
        if isinstance(entry, str):
            entry = {"local_file": entry}
        if not isinstance(entry, dict) or set(entry) - {"local_file", "path"}:
            raise ValueError("清单项只能包含 local_file 和可选的 path，或直接提供本地文件路径")
        source = Path(text_value(entry.get("local_file"), "local_file")).expanduser()
        if not source.is_file():
            raise ValueError(f"本地文件不存在或不是普通文件：{source}")
        target = text_value(entry.get("path", source.name), "仓库内路径")
        parts = target.split("/")
        if ("\\" in target or re.match(r"^[A-Za-z]:", target)
                or any(p in {"", ".", ".."} or p.casefold() == ".git" for p in parts)):
            raise ValueError(f"需要有效的仓库相对文件路径：{target}")
        if target in destinations:
            raise ValueError(f"仓库内路径重复：{target}")
        destinations.add(target)
        files.append({"local_file": str(source.resolve(strict=True)), "path": target})
    for target in destinations:
        if any(str(p) in destinations for p in PurePosixPath(target).parents):
            raise ValueError(f"清单中存在文件与目录冲突：{target}")
    return files


def unique_object(pairs):
    item = {}
    for key, value in pairs:
        if key in item:
            raise ValueError(f"JSON 字段重复：{key}")
        item[key] = value
    return item


def commit_message(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("提交说明须为非空文本且不含空字符")
    return value


def manifest(file_args):
    if not file_args:
        if sys.stdin.isatty():
            raise ValueError("请用 --file 指定文件，或从标准输入传入 JSON 文件清单")
        try:
            entries = json.load(sys.stdin, object_pairs_hook=unique_object)
        except json.JSONDecodeError as exc:
            raise ValueError(f"归档清单不是有效的 JSON 数组，请核对第 {exc.lineno} 行、第 {exc.colno} 列") from exc
        return prepare_files(entries)
    entries = []
    for pair in file_args:
        if len(pair) > 2:
            raise ValueError("每个 --file 接收一个本地路径和一个可选的仓库内路径")
        entry = {"local_file": pair[0]}
        if len(pair) == 2:
            entry["path"] = pair[1]
        entries.append(entry)
    return prepare_files(entries)


def main(argv=None):
    parser = Parser(description="将清单中的文件作为一次提交推送并核验远端内容。", allow_abbrev=False)
    parser.add_argument("--repo", required=True, help="Git 仓库地址或本地仓库路径")
    parser.add_argument("--branch", help="目标分支，默认取远端 HEAD")
    parser.add_argument("--message", default="归档文件", help="提交说明，默认为“归档文件”")
    parser.add_argument("--file", action="append", nargs="+", metavar="PATH",
                        help="本地文件 [仓库内路径]，可重复；省略时从标准输入读取 JSON 数组")
    try:
        args = parser.parse_args(argv)
        repository = repository_location(args.repo)
        branch = text_value(args.branch, "分支名") if args.branch is not None else None
        result = archive(repository, branch, commit_message(args.message), manifest(args.file))
    except ArchiveError as error:
        result = {"status": "failed", "remote_verified": False, "error_code": error.code, "error": str(error)}
    except (ValueError, OSError, RuntimeError) as error:
        result = {"status": "failed", "remote_verified": False, "error_code": "INVALID_INPUT", "error": str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    sys.exit(main())
