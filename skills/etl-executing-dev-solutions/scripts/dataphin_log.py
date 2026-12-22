"""Append a Dataphin request before dispatch and its receipt after return."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import uuid


SKILL = Path(__file__).resolve().parent.parent.name
MASK = "[已脱敏]"
CREDENTIALS = {
    "authorization", "proxyauthorization", "cookie", "setcookie", "password", "passwd",
    "accesstoken", "refreshtoken", "securitytoken", "sessiontoken", "authtoken", "token",
    "accesskey", "accesskeyid", "accesskeysecret", "secretaccesskey", "clientsecret",
    "apikey", "xapikey", "xacssecuritytoken", "privatekey", "secretkey", "ak", "sk",
    "密码", "口令", "访问密钥", "访问令牌", "会话令牌", "密钥",
}
AUTH_LINE = re.compile(r"(?im)^([ \t]*(?:proxy-authorization|authorization|set-cookie|cookie)[ \t]*:[ \t]*)[^\r\n]*")
AUTH_PARAM = re.compile(r"(?i)([?&](?:password|access[_-]?token|refresh[_-]?token|security[_-]?token|"
                        r"signature|access[_-]?key[_-]?secret|api[_-]?key|token)=)[^&#\s]*")
HEADER_VALUE = re.compile(r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s,;\"']+")
SECRET_VALUE = re.compile(r"""(?ix)(?<![\w-])((?:access[_-]?key(?:[_-]?(?:id|secret))?|secret[_-]?key|
                          client[_-]?secret|access[_-]?token|refresh[_-]?token|security[_-]?token|
                          api[_-]?key|password|passwd|AK|SK|密码|口令|访问密钥|访问令牌)\s*[:=]\s*)
                          (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;\x26\x23]+)""")
COOKIE_VALUE = re.compile(r"(?i)\b((?:set-cookie|cookie)\s*:\s*)[^\r\n]*")
USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]*://[^\s/:@]+:)[^\s/@]+(?=@)")


def credential(key):
    return re.sub(r"[-_\s]", "", key).casefold() in CREDENTIALS


class Number(str):
    """Keep the platform's JSON number literal, including arbitrary decimal precision."""


def redact(value):
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        header = value.get("name", value.get("key"))
        return {key: MASK if credential(key) or (
            key == "value" and isinstance(header, str) and credential(header)
        ) else redact(item) for key, item in value.items()}
    if not isinstance(value, str) or isinstance(value, Number):
        return value
    if value.lstrip().startswith(("{", "[")):
        try:
            nested = json.loads(value, parse_float=Number, parse_int=Number)
        except ValueError:
            pass
        else:
            cleaned = redact(nested)
            return value if cleaned == nested else render(cleaned)
    for pattern in (AUTH_LINE, HEADER_VALUE, COOKIE_VALUE, AUTH_PARAM, SECRET_VALUE, USERINFO):
        value = pattern.sub(lambda m: m[1] + MASK, value)
    return value


def render(value, level=0):
    if isinstance(value, Number):
        return str(value)
    if isinstance(value, (dict, list)) and value:
        pad = "  " * level
        if isinstance(value, list):
            left, right = "[", "]"
            rows = [render(item, level + 1) for item in value]
        else:
            left, right = "{", "}"
            rows = [json.dumps(key, ensure_ascii=False) + ": " + render(item, level + 1)
                    for key, item in value.items()]
        return left + "\n" + pad + "  " + (",\n" + pad + "  ").join(rows) + "\n" + pad + right
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def append(path, event):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as out:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(out, fcntl.LOCK_EX)
        if os.fstat(out.fileno()).st_size == 0:
            out.write(f"# {SKILL} · Dataphin API 调用日志\n")
        out.write(event)
        out.flush()
        os.fsync(out.fileno())


def node_filename_part(name):
    if not name.strip():
        raise argparse.ArgumentTypeError("节点名称不能为空")
    # Escape filename separators and reserved characters without merging distinct names.
    return re.sub(r'[%/\\<>:"|?*\x00-\x1f\x7f]', lambda m: f"%{ord(m[0]):02X}", name)


def write_event(path, title, call_id, payload):
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    block = "\n".join("    " + line for line in render(redact(payload)).split("\n"))
    append(path, f"\n## {title}\n\n时间：{timestamp}  调用号：{call_id}\n\n{block}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="本次运行的产物目录")
    parser.add_argument("--node-name", required=True, type=node_filename_part, help="调用本 Skill 的工作流节点名称")
    commands = parser.add_subparsers(dest="phase", required=True)
    commands.add_parser("init", help="创建日志或沿用现有记录")
    commands.add_parser("begin", help="从标准输入读取实际入参，输出调用号").add_argument("api")
    end = commands.add_parser("end", help="从标准输入读取完整的响应或错误")
    end.add_argument("call_id", type=uuid.UUID)
    end.add_argument("status", choices=["ok", "error", "unknown"])
    args = parser.parse_args()
    path = args.output_dir / f"{SKILL}+{args.node_name}.md"
    if args.phase == "init":
        append(path, "")
        print(path)
        return

    payload = json.load(sys.stdin, parse_float=Number, parse_int=Number)
    if args.phase == "begin":
        if not re.fullmatch(r"[\w./: -]+", args.api) or not args.api.strip():
            raise ValueError("API 名称无效")
        call_id = uuid.uuid4()
        title = "请求 · " + args.api
    else:
        call_id = args.call_id
        title = "返回 · " + args.status
    write_event(path, title, call_id, payload)
    if args.phase == "begin":
        print(call_id)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RecursionError) as exc:
        # Input can include secrets. Only give the failure category on stderr.
        print(f"Dataphin 调用日志写入失败（{type(exc).__name__}）。请核对目录权限和输入 JSON。", file=sys.stderr)
        sys.exit(1)
