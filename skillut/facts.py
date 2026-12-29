# -*- coding: utf-8 -*-
"""P 源硬事实抽取与产物校验。

纪律：禁止文本相等断言；只抽硬事实（JSON 键、表名、状态词）。
success 但抽不到任何硬事实 → FAIL（由 judge 执行），通道不可用才 BLOCKED。
"""
from copy import deepcopy
import hashlib
import json
import re

FENCED_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.S)


def final_reply(content):
    # 会话将过程标签和最终回复串在同一个 content 里。
    text = re.split(r'</(?:think|tool|tool_end)>', content or '')[-1]
    return re.split(r'<(?:think|tool|tool_end)\b', text, maxsplit=1)[0].strip()


def _balanced_objects(text):
    """花括号配平扫描内嵌 JSON（尊重字符串与转义）。"""
    out = []
    depth = 0
    start = None
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            out.append(obj)
                    except ValueError:
                        pass
                    start = None
    return out


def extract_json_objects(text):
    """按序降级：整段 → fenced 块 → 配平扫描。去重保序。"""
    if not text:
        return []
    found = []
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            found.append(obj)
    except ValueError:
        pass
    for m in FENCED_RE.finditer(text):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                found.append(obj)
        except ValueError:
            continue
    if not found:
        found = _balanced_objects(text)
    seen = set()
    out = []
    for obj in found:
        key = json.dumps(obj, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            out.append(obj)
    return out


def extract_skill_output(content, must_contain):
    """通用输出识别（断言规范 §1）：取含 must_contain 全部键的 JSON 对象（最后一个）。

    只在最终回复中选取，缺失时不回退到过程或工具输出。must_contain 为空时取最后一个对象。
    """
    objs = extract_json_objects(final_reply(content))
    if not objs:
        return None
    mc = set(must_contain or [])
    if mc:
        matches = [o for o in objs if mc.issubset(o.keys())]
        return matches[-1] if matches else None
    return objs[-1]


def get_path(obj, path):
    """点路径取值（支持嵌套，如 AS400.加密字段）；取不到返回 None。"""
    cur = obj
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


# 路径只接受字段、数组下标、通配和简单相等过滤。以当前偏移量逐段匹配，
# 不在引号内切分点号或方括号，也不执行路径中的表达式。
_PATH_STEP = re.compile(r"""
    \.([\w-]+)
    | \[\s*
      (?:
          (\*|[0-9]{1,18})
          | ([\w-]+)\s*=\s*
            ("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s\[\]{}="'<>!]+)
      )
      \s*\]
""", re.VERBOSE)


def _path_steps(path):
    if not isinstance(path, str) or not path:
        return None
    if path.startswith("$"):
        path = path[1:]
    elif not path.startswith("["):
        path = "." + path
    steps = []
    pos = 0
    while pos < len(path):
        match = _PATH_STEP.match(path, pos)
        if not match:
            return None
        pos = match.end()
        key, index, field, raw = match.groups()
        if key is not None:
            steps.append(("key", key))
        elif index is not None:
            steps.append(("index", index if index == "*" else int(index)))
        else:
            if raw.startswith("'"):
                value = re.sub(r"\\(['\\])", r"\1", raw[1:-1])
            else:
                try:
                    value = json.loads(raw)
                except ValueError:
                    if raw.startswith('"'):
                        return None
                    value = raw
            steps.append(("filter", (field, value)))
    return steps


def valid_path(path):
    """只检查路径语法，不要求数据中已存在该路径。"""
    return _path_steps(path) is not None


def _path_refs(obj, steps):
    """保留父容器与键，供读取和忽略字段共用。"""
    refs = [([obj], 0)]
    for kind, arg in steps:
        found = []
        for parent, key in refs:
            node = parent[key]
            if kind == "key":
                items = node if isinstance(node, list) else (node,)
                for item in items:
                    if isinstance(item, dict) and arg in item:
                        found.append((item, arg))
            elif not isinstance(node, list):
                continue
            elif kind == "index":
                if arg == "*":
                    found.extend((node, i) for i in range(len(node)))
                elif arg < len(node):
                    found.append((node, arg))
            else:
                field, value = arg
                for i, item in enumerate(node):
                    if not isinstance(item, dict) or field not in item:
                        continue
                    if type(item[field]) is type(value) and item[field] == value:
                        found.append((node, i))
        refs = found
    return refs


def path_values(obj, path):
    """点路径自动投影数组，叶子数组仅在 [*] 时展开。缺失为 []，显式 null 为 [None]。"""
    steps = _path_steps(path)
    if steps is None:
        return []
    return [parent[key] for parent, key in _path_refs(obj, steps)]


def without_paths(obj, paths):
    """返回移除指定字段的副本。数组元素置空，避免后续元素的索引发生偏移。"""
    result = deepcopy(obj)
    refs = []
    # 先定位所有字段，再移除，以免先移除的字段影响其他路径的过滤条件。
    for path in paths:
        steps = _path_steps(path)
        if steps is None:
            continue
        if not steps:
            return None
        refs.extend(_path_refs(result, steps))
    for parent, key in refs:
        if isinstance(parent, dict):
            parent.pop(key, None)
        else:
            parent[key] = None
    return result


def collect_keys(obj, prefix=""):
    keys = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys |= collect_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            keys |= collect_keys(v)
    return keys


def extract_hard_facts(text, must_contain):
    """逐 token 存在性断言：JSON 键命中或原文字面命中。返回 [{token, ok, via}]。"""
    objs = extract_json_objects(text)
    keys = set()
    for o in objs:
        keys |= collect_keys(o)
    checks = []
    for token in must_contain:
        if token in keys:
            checks.append({"token": token, "ok": True, "via": "json键"})
        elif text and token in text:
            checks.append({"token": token, "ok": True, "via": "字面"})
        else:
            checks.append({"token": token, "ok": False, "via": None})
    return checks


def validate_schema(obj, schema):
    """jsonschema draft 2020-12 校验，返回错误消息列表（空=通过）。"""
    import jsonschema
    validator = jsonschema.Draft202012Validator(schema)
    return [f"{'.'.join(str(p) for p in e.absolute_path) or '$'}: {e.message}"
            for e in validator.iter_errors(obj)]


def structure_fingerprint(objs, artifact_names=()):
    """结构指纹：首个 JSON 顶层键集 + 产物清单。非内容相等。"""
    top = sorted(objs[0].keys()) if objs else []
    payload = json.dumps({"keys": top, "artifacts": sorted(artifact_names)}, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 正文拒绝分类
# 实测平台行为（2026-12-14）：未绑定员工提交仍 Running→Succeeded，
# 白名单在会话层生效，agent 在正文声明不可用。status=success ≠ 技能已执行。
# v3.1.1 校准（2026-12-16 误判教训）：去掉裸「不可用/无法执行」等宽泛词——
# 它们会命中「连接器不可用」等依赖故障语境，把正在执行的技能误判为会话不可用。
UNAVAILABLE_MARKERS = (
    "没法执行", "not allowed in this session",
    "技能清单里没有", "没有做任何实际处理",
    "没开放", "直接被拒绝", "还没授权", "不会用别的工具", "可用能力里没有",
    "用不了", "执行权限", "查不到这个技能", "没法按你要的流程",
)
# 技能真实执行的证据（叙述级，弱于结构化输出；用于排除「会话不可用」误判）
EXECUTION_EVIDENCE = (
    "我将按您指定的参数执行", "核验完成", "核对结果", "已按技能流程",
    "本次核验已完成", "load the specified skill",
)
# 平台侧依赖故障标记（技能执行了但外部依赖坏了——哨兵应判 dependency_health）
DEPENDENCY_FAILURE_MARKERS = (
    "missing dataphin segment header", "无法调用", "身份段", "HTTP 400", "HTTP 503",
    "网关拒绝", "连接器当前无法", "未能取得实际数据", "NoPermission", "权限不足",
)
PERMISSION_MARKERS = ("未绑定", "无权限", "权限不足", "allowedSkills", "白名单", "not allowed")
INPUT_REFUSAL_MARKERS = (
    "缺少必填", "参数错误", "参数非法", "INVALID_INPUT", "缺少必要", "输入有误", "无法识别输入",
)


def classify_content(text):
    """正文硬事实分类：不可用 / 权限拒绝 / 输入拒绝 / 执行证据 / 依赖故障。
    只认字面标记，不做语义推断；标记库以真实运行措辞校准并留校准记录。"""
    text = text or ""
    low = text.lower()

    def hit(markers):
        return [m for m in markers if m.lower() in low]

    unavail = hit(UNAVAILABLE_MARKERS)
    perm = hit(PERMISSION_MARKERS)
    inp = hit(INPUT_REFUSAL_MARKERS)
    return {"unavailable": bool(unavail), "permission": bool(perm),
            "input_refusal": bool(inp),
            "executed": bool(hit(EXECUTION_EVIDENCE)),
            "dependency_failure": bool(hit(DEPENDENCY_FAILURE_MARKERS)),
            "evidence": {"unavailable": unavail[:3], "permission": perm[:3], "input_refusal": inp[:3]}}