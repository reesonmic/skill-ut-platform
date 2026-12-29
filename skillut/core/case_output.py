"""单独保存用例的最终回复，避免将大段正文加载到每次进度轮询中。"""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from ..facts import final_reply


def _path(root, exec_id, case):
    identity = json.dumps([exec_id, case['case_id'], case.get('runIds') or []])
    name = hashlib.sha256(identity.encode()).hexdigest()
    return Path(root) / 'case_outputs' / (name + '.txt')


def save_reply(root, exec_id, case, content):
    reply = final_reply(content)
    if not reply:
        return
    path = _path(root, exec_id, case)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(reply.encode())
    os.replace(tmp.name, path)


def delete_replies(root, exec_id, results):
    for case in results:
        if isinstance(case, dict) and case.get("case_id"):
            _path(root, exec_id, case).unlink(missing_ok=True)


def read_reply(root, exec_id, case):
    if not case:
        return '', False
    try:
        return _path(root, exec_id, case).read_text(encoding='utf-8'), True
    except FileNotFoundError:
        return final_reply(case.get('content_excerpt')), False
