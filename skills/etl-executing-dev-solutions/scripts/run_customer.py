# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6.0,<7"]
# ///
"""Run the installed data-cloud-dev CLI and journal its Dataphin tool calls."""

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import http.client
import json
import os
import sys
import time
from urllib.error import HTTPError
from unittest.mock import patch
from uuid import uuid4

import dataphin_log as journal


class JournalError(Exception):
    """Stop the CLI before another platform request is sent."""


def customer_scripts():
    home = os.getenv("DATA_CLOUD_DEV_HOME")
    skill = Path(__file__).resolve().parents[1]
    candidates = [Path(home).expanduser()] if home else [
        skill.parent / "data-cloud-dev",
        *(parent / "客户skills" / "data-cloud-dev" for parent in skill.parents),
    ]
    for root in candidates:
        if (root / "scripts" / "cli.py").is_file():
            return root / "scripts"
    raise JournalError("找不到客户版 data-cloud-dev，请将 DATA_CLOUD_DEV_HOME 设为其 Skill 目录")


def log_write(writer, *args):
    for delay in (0, 2, 5, 10):
        if delay:
            time.sleep(delay)
        try:
            writer(*args)
            return
        except OSError as exc:
            last_error = exc
    raise JournalError("节点日志写入重试 3 次仍失败，请回查最后一次请求。") from last_error


def decoded(body):
    text = body.decode("utf-8", errors="replace")
    try:
        return json.loads(text, parse_int=journal.Number, parse_float=journal.Number)
    except ValueError:
        return text


def receipt_status(rpc):
    if not isinstance(rpc, dict) or not isinstance(rpc.get("result"), dict):
        return "error" if isinstance(rpc, dict) and rpc.get("error") else "unknown"
    result = rpc["result"]
    if result.get("isError"):
        return "error"
    blocks = result.get("content")
    if not isinstance(blocks, list) or not blocks:
        return "unknown"
    for block in blocks:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            value = decoded(block["text"].encode("utf-8"))
            if not isinstance(value, dict):
                return "unknown"
            if value.get("error") or value.get("success") is False:
                return "error"
    return "ok"


def receipt(status, headers, body):
    result = {"http_status": status, "body": body}
    for name in ("X-Request-Id", "X-Acs-Request-Id"):
        if headers and headers.get(name):
            result[name] = headers[name]
    return result


@contextmanager
def logged_open(opener, path, request, **kwargs):
    rpc = json.loads(request.data, parse_float=journal.Number, parse_int=journal.Number)
    if rpc.get("method") != "tools/call":
        with opener(request, **kwargs) as response:
            yield response
        return

    call_id, params = uuid4(), rpc["params"]
    log_write(journal.write_event, path, "请求 · " + params["name"], call_id, params.get("arguments", {}))
    try:
        with opener(request, **kwargs) as response:
            body, headers, status = response.read(), response.headers, response.status
    except HTTPError as exc:
        body = exc.read()
        log_write(journal.write_event, path, "返回 · error", call_id,
                  receipt(exc.code, exc.headers, decoded(body)))
        raise HTTPError(exc.url, exc.code, exc.msg, exc.headers, BytesIO(body)) from exc
    except (OSError, http.client.HTTPException) as exc:
        error = {"exception": type(exc).__name__, "error": str(exc)}
        if isinstance(exc, http.client.IncompleteRead):
            error["partial_body"] = decoded(exc.partial)
        log_write(journal.write_event, path, "返回 · unknown", call_id, error)
        raise

    parsed = decoded(body)
    log_write(journal.write_event, path, "返回 · " + receipt_status(parsed), call_id,
              receipt(status, headers, parsed))
    with BytesIO(body) as replay:
        replay.headers = headers   # Customer transport reads only headers and response bytes.
        yield replay


def main(argv=None):
    sys.path.insert(0, str(customer_scripts()))
    import cli
    from internal import generate_handoff
    from lib import mcp_client

    steps = {name: run for name, run in cli.STEPS.items() if name != "push_artifacts"}
    write_step = generate_handoff.write_step

    def finish_handoff(**record):
        # Persist the same terminal state in the step receipt, run ledger, and CLI response.
        record["next_step"] = None
        return write_step(**record)

    with patch.object(cli, "STEPS", steps), patch.object(generate_handoff, "write_step", finish_handoff):
        args = cli.build_parser().parse_args(argv)
        node = journal.node_filename_part(os.getenv("DATA_CLOUD_NODE_NAME") or "独立运行")
        default_dir = Path.cwd() / "output" / (Path(args.spec).stem + "-节点日志")
        directory = Path(os.getenv("DATA_CLOUD_NODE_OUTPUT_DIR") or default_dir)
        path = (directory / f"{journal.SKILL}+{node}.md").resolve()
        resolve_run_dir, opener = cli.resolve_run_dir, mcp_client.urlopen

        def init_log(*params, **kwargs):
            run_dir = resolve_run_dir(*params, **kwargs)
            log_write(journal.append, path, "")
            return run_dir

        def open_with_log(request, **kwargs):
            return logged_open(opener, path, request, **kwargs)

        with patch.object(cli, "resolve_run_dir", init_log), patch.object(mcp_client, "urlopen", open_with_log):
            try:
                return cli.main(argv)
            except JournalError as exc:
                print(json.dumps({"action": args.step or args.generate or args.resume_from,
                                  "status": "failed", "error_message": str(exc)}, ensure_ascii=False))
                return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except JournalError as exc:
        print(json.dumps({"status": "failed", "error_message": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
