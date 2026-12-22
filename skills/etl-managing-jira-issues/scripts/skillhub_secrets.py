"""SkillHub secret helper (与 s2 / s3 同一套机制).

技能包内 .skillhub/secrets.json 只保存「逻辑键 → 环境变量名」的映射，
绝不含明文令牌；实际令牌值由平台按会话注入 .qwen/request-env.json。
"""

import json
import os
from pathlib import Path

_REQUEST_ENV_FILENAME = "request-env.json"
_SESSION_WORK_DIR_ENV = "CODE_AGENT_CURRENT_SESSION_WORK_DIR"


def _find_manifest_path() -> Path:
    helper_dir = Path(__file__).resolve().parent
    for current in (helper_dir, *helper_dir.parents):
        manifest_path = current / ".skillhub" / "secrets.json"
        if manifest_path.exists():
            return manifest_path
    raise FileNotFoundError("SkillHub secret manifest not found")


def _request_env_under(base: Path) -> Path | None:
    """Return request-env.json at base/.qwen or base itself (when base is .qwen), else None."""
    candidates = [base / ".qwen" / _REQUEST_ENV_FILENAME]
    if base.name == ".qwen":
        candidates.append(base / _REQUEST_ENV_FILENAME)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _walk_up_for_request_env(root: Path) -> Path | None:
    for current in (root, *root.parents):
        found = _request_env_under(current)
        if found is not None:
            return found
    return None


def _session_work_dir_request_env() -> Path | None:
    """Anchor on the CodeAgent session work dir (independent of process cwd)."""
    work_dir = os.environ.get(_SESSION_WORK_DIR_ENV, "").strip()
    if not work_dir:
        return None
    return _request_env_under(Path(work_dir))


def _find_request_env_path() -> Path:
    # 1. Session work dir anchor: stable even when the script runs from outside
    #    the injected session directory (e.g. the published skill directory).
    anchored = _session_work_dir_request_env()
    if anchored is not None:
        return anchored

    # 2. Fallback: walk up from the process cwd and from this script's directory.
    checked: list[str] = [f"${_SESSION_WORK_DIR_ENV}"]
    for root in (Path.cwd(), Path(__file__).resolve().parent):
        checked.append(str(root))
        found = _walk_up_for_request_env(root)
        if found is not None:
            return found

    raise FileNotFoundError(
        "CodeAgent request-env.json not found (checked: "
        + ", ".join(checked)
        + " and their ancestor directories)"
    )


def read_skill_secret(name: str) -> str:
    manifest_path = _find_manifest_path()
    with manifest_path.open("r", encoding="utf-8") as manifest_file:
        env_name = json.load(manifest_file).get("secrets", {}).get(name)
    if not env_name:
        raise KeyError(f"SkillHub secret not found: {name}")
    request_env_path = _find_request_env_path()
    with request_env_path.open("r", encoding="utf-8") as request_env_file:
        request_env = json.load(request_env_file)
    value = request_env.get(env_name)
    if value is None:
        value = request_env.get(env_name.lower())
    if value is None:
        raise KeyError(f"SkillHub secret value not found in request-env.json: {name}")
    return value
