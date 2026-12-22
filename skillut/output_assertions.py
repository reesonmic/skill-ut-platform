"""对提取到的 JSON 执行显式断言。路径、业务字段名和比对方式来自用例或契约。"""
import json
import re

from . import facts
from .array_checks import check_arrays, json_equal


_PATH_MAPS = ("equals", "field_contains", "field_absent", "contains_in_order",
              "optional_equals", "one_of", "size", "count", "cron", "array_match", "match_by")
_LISTS = ("contains", "absent", "absent_keys")
_OPTIONS = ("validate_schema", "output_selection", "ignore_paths")


def merge_expect(base, override):
    """同名路径以用例为准，列表并集去重，其他选项按用例覆盖。"""
    merged = {}
    for source in (base, override):
        if not isinstance(source, dict):
            return {"无效规则格式": source}
        for name, val in source.items():
            if name in _PATH_MAPS and isinstance(val, dict):
                if isinstance(merged.get(name, {}), dict):
                    merged[name] = {**merged.get(name, {}), **val}
            elif name in _LISTS and isinstance(val, list):
                target = merged.setdefault(name, [])
                if isinstance(target, list):
                    for token in val:
                        if token not in target:
                            target.append(token)
            else:
                merged[name] = val
    return merged


def _legacy_rules(rules):
    """兼容旧版用例的三个简写。新用例直接使用路径。"""
    converted = {}
    if rules.get("field_count") is not None:
        converted["size"] = {"字段": rules["field_count"]}
    if isinstance(rules.get("fields"), list) and rules["fields"]:
        converted["array_match"] = {"字段": [{"字段名": name} for name in rules["fields"]]}
    if rules.get("error_code"):
        converted["equals"] = {"错误码": rules["error_code"]}
    return merge_expect(converted, {k: v for k, v in rules.items()
                                    if k not in ("field_count", "fields", "error_code")})


def _cron_matches(text, expected):
    """六段式日/小时计划。允许说明文字，禁止省略秒位、追加年份或出现矛盾时刻。"""
    if not isinstance(text, str) or not isinstance(expected, str):
        return False
    parts = expected.split()
    found = re.findall(r"(?<![\d,*/?-])\d+\s+\d+\s+(?:\d+|\*)\s+\*\s+\*\s+\?(?!\s*[\d*])", text)
    if [s.split() for s in found] != [parts]:
        return False
    times = re.findall(r"(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?", text)
    return all((parts[2] == "*" or int(h) == int(parts[2])) and int(m) == int(parts[1])
               and int(s or 0) == int(parts[0]) for h, m, s in times)


def _ordered(text, tokens):
    text = text.casefold()
    start = 0
    for token in tokens:
        pos = text.find(token.casefold(), start)
        if pos < 0:
            return False
        start = pos + len(token.casefold())
    return True


def _match(name, values, expected):
    if name in ("equals", "optional_equals"):
        return (name == "optional_equals" and not values) or any(json_equal(v, expected) for v in values)
    if name == "one_of":
        return isinstance(expected, list) and any(json_equal(v, e) for v in values for e in expected)
    if name == "size":
        return type(expected) is int and any(isinstance(v, (list, dict)) and len(v) == expected for v in values)
    if name == "count":
        return type(expected) is int and len(values) == expected
    if name == "cron":
        return any(_cron_matches(v, expected) for v in values)
    tokens = expected if isinstance(expected, list) else [expected]
    if not tokens or not all(isinstance(v, str) and v.strip() for v in tokens):
        return False
    strings = [v for v in values if isinstance(v, str)]
    if name == "field_contains":
        return any(all(token in text for token in tokens) for text in strings)
    if name == "field_absent":
        return bool(strings) and len(strings) == len(values) and not any(
            token in text for text in strings for token in tokens)
    if name == "contains_in_order":
        return any(_ordered(text, tokens) for text in strings)
    return False


_LABELS = {"equals": "等于", "optional_equals": "若提供应等于", "one_of": "符合允许值",
           "field_contains": "必含", "field_absent": "不含", "contains_in_order": "依次包含",
           "size": "长度为", "count": "匹配数量为", "cron": "保留 cron"}


def check_result(output, rules, reference=None):
    """每个路径单独给出结论。未配置的预期示例不参与评分。"""
    checks = []

    def check(desc, ok, note=""):
        checks.append({"desc": desc, "ok": bool(ok), "note": note})

    if not isinstance(rules, dict) or ("fields" in rules and not isinstance(rules["fields"], list)):
        return [{"desc": "断言配置无效", "ok": False, "note": "规则应为对象，fields 应为数组"}]
    if any(k in rules for k in ("field_count", "fields", "error_code")):
        rules = _legacy_rules(rules)
    for key, rule in rules.items():
        if key in _PATH_MAPS and not isinstance(rule, dict):
            check(f"{key} 配置无效", False, "请填写字段路径与预期值的映射")
        elif key in _LISTS and (not isinstance(rule, list) or not all(isinstance(v, str) for v in rule)):
            check(f"{key} 配置无效", False, "请填写字符串数组")
        elif key == "validate_schema" and not isinstance(rule, bool):
            check("validate_schema 配置无效", False, "请填写 true 或 false")
        elif key not in (*_PATH_MAPS, *_LISTS, *_OPTIONS):
            check(f"不支持的断言 {key}", False, "请检查规则名称或使用新版用例")
    if checks:
        return checks
    if output is None:
        return [{"desc": "缺少可验证的 JSON 输出", "ok": False, "note": ""}]
    for name, label in _LABELS.items():
        for path, expected in rules.get(name, {}).items():
            if not facts.valid_path(path):
                check(f"{name} 路径无效", False, str(path))
                continue
            values = facts.path_values(output, path)
            ok = _match(name, values, expected)
            detail = repr(values[0] if len(values) == 1 else values)[:240] if values else "路径未命中"
            if name == "count":
                detail = str(len(values))
            check(f"{path} {label} {expected!r}", ok, f"实际={detail}")
    for path in rules.get("absent_keys", []):
        check("省略 " + path, facts.valid_path(path) and not facts.path_values(output, path))
    if rules.get("contains") or rules.get("absent"):
        text = json.dumps(output, ensure_ascii=False)
        for key, label in (("contains", "必含"), ("absent", "必不含")):
            for token in rules.get(key, []):
                check(f"输出 {label} {token}", (token in text) == (key == "contains"), "限输出 JSON 内")
    checks.extend(check_arrays(output, rules, reference or {}))
    return checks
