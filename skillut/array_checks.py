"""显式数组断言。array_match 按样例部分匹配，match_by 按唯一键完整核对。"""
from collections import deque

from . import facts


def json_equal(a, b):
    """逐层比较类型和值，避免 Python 将 false 当成 0。"""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _array(obj, path, source):
    if not facts.valid_path(path):
        raise ValueError("数组路径无效")
    values = facts.path_values(obj, path)
    if len(values) != 1 or not isinstance(values[0], list):
        raise ValueError(f"{source}中未找到唯一的数组")
    return values[0]


def _matches(value, expected):
    if isinstance(expected, dict) and "one_of" in expected:
        options = expected["one_of"]
        if len(expected) != 1 or not isinstance(options, list) or not options:
            raise ValueError("one_of 需要非空的候选值数组")
        return any(json_equal(value, option) for option in options)
    return json_equal(value, expected)


def _row_matches(row, pattern):
    if not isinstance(pattern, dict) or "one_of" in pattern:
        return _matches(row, pattern)
    if not pattern or not all(isinstance(p, str) and p.strip() for p in pattern):
        raise ValueError("匹配项需要非空的属性路径")
    return isinstance(row, dict) and all(
        any(_matches(v, expected) for v in facts.path_values(row, path))
        for path, expected in pattern.items())


def _assign(start, candidates, owners):
    """找一条增广路径，让已匹配的宽松条件可以让位给更具体的条件。"""
    queue = deque([start])
    parent = {start: None}
    while queue:
        item = queue.popleft()
        for row in candidates[item]:
            if row not in owners:
                owners[row] = item
                while item != start:
                    item, row = parent[item]
                    owners[row] = item
                return True
            previous = owners[row]
            if previous not in parent:
                parent[previous] = (item, row)
                queue.append(previous)
    return False


def _array_match(actual, patterns):
    if not isinstance(patterns, list):
        raise ValueError("array_match 的预期值必须是数组")
    if len(actual) != len(patterns):
        raise ValueError(f"期望 {len(patterns)} 项，实际 {len(actual)} 项")
    candidates, owners = [], {}
    for i, pattern in enumerate(patterns):
        candidates.append([j for j, row in enumerate(actual) if _row_matches(row, pattern)])
        if not _assign(i, candidates, owners):
            raise ValueError(f"第 {i+1} 个预期项没有可单独匹配的输出项")


def _index(rows, key, source):
    index = {}
    for i, row in enumerate(rows, 1):
        values = facts.path_values(row, key) if isinstance(row, dict) else []
        if len(values) != 1 or not isinstance(values[0], (str, int, float, bool)) or values[0] == "":
            raise ValueError(f"{source}第 {i} 项缺少有效的唯一键 {key}")
        identity = (type(values[0]), values[0])
        if identity in index:
            raise ValueError(f"{source}第 {i} 项的 {key} 重复")
        index[identity] = row
    return index


def _match_by(actual, expected, spec):
    if isinstance(spec, str):
        spec = {"key": spec}
    if not isinstance(spec, dict) or set(spec) - {"key", "ignore"}:
        raise ValueError("match_by 需要键名或包含 key、ignore 的对象")
    key, ignore = spec.get("key"), spec.get("ignore", [])
    if not facts.valid_path(key) or key == "$":
        raise ValueError("match_by 需要有效的唯一键路径")
    if (not isinstance(ignore, list) or key.removeprefix("$.").split(".")[0] in ignore
            or not all(isinstance(k, str) and k.strip() and "." not in k and "[" not in k for k in ignore)):
        raise ValueError("ignore 只能列出唯一键以外的顶层属性")
    ignored = set(ignore)
    left = _index(expected, key, "预期")
    right = _index(actual, key, "输出")
    if left.keys() != right.keys():
        raise ValueError(f"按 {key} 对齐缺少 {len(left.keys()-right.keys())} 项，"
                         f"多出 {len(right.keys()-left.keys())} 项")
    for i, (identity, row) in enumerate(left.items(), 1):
        item = right[identity]
        for attr in sorted((row.keys() | item.keys()) - ignored):
            if attr not in row or attr not in item:
                reason = "多出" if attr not in row else "缺少"
                raise ValueError(f"对照预期第 {i} 项，输出{reason} {attr}")
            if not json_equal(row[attr], item[attr]):
                raise ValueError(f"预期第 {i} 项的 {attr} 值不一致")


def check_arrays(output, rules, reference):
    """按配置的数组路径返回检查结果，不对其他字段或数组推断规则。"""
    if rules is None:
        return []
    if not isinstance(rules, dict):
        return [{"desc": "数组断言", "ok": False, "note": "断言规则必须是对象"}]
    checks = []
    for mode, label in (("array_match", "数组逐项匹配"), ("match_by", "数组按键核对")):
        if mode not in rules:
            continue
        paths = rules[mode]
        if not isinstance(paths, dict) or not paths:
            checks.append({"desc": label, "ok": False, "note": f"{mode} 需要数组路径和规则"})
            continue
        for path, spec in paths.items():
            note = ""
            try:
                actual = _array(output, path, "输出")
                if mode == "array_match":
                    _array_match(actual, spec)
                else:
                    _match_by(actual, _array(reference, path, "预期"), spec)
            except ValueError as exc:
                note = str(exc)
            checks.append({"desc": f"{path} {label}", "ok": not note, "note": note})
    return checks
