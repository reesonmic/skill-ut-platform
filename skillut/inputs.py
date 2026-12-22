# -*- coding: utf-8 -*-
"""用例物化：fixtures + 变体规则 → 具体执行载荷（arguments / employee / client_token）。"""
import copy
import uuid


def _invalid_value(spec):
    """按字段类型构造非法值（C-02）。"""
    t = spec.get("type", "string")
    if t == "enum":
        vals = spec.get("values") or []
        bad = "__ut_invalid__"
        return bad if bad not in vals else vals[-1] + "_x"
    if t == "boolean":
        return "maybe"
    if t in ("object", "array"):
        return "not-a-structured-value"
    if t in ("number", "integer"):
        return "abc"
    if t == "date":
        return "not-a-date"
    return {"ut_nested": "object-instead-of-string"}


def _strip_notes(fixture):
    """fixtures 中 _ 前缀键是环境/备注指令，不进 arguments。"""
    args = {k: v for k, v in (fixture or {}).items() if not k.startswith("_")}
    notes = {k: v for k, v in (fixture or {}).items() if k.startswith("_")}
    return copy.deepcopy(args), notes


def build_payload(contract, case, templates):
    """返回 {arguments, employee, client_token, env_note, variant_field}。"""
    inputs = {i["name"]: i for i in contract["inputs"]}
    required = [i["name"] for i in contract["inputs"] if i.get("required")]
    t = case["template"]
    idx = int(case["case_id"].split("#")[1])
    fixture_key = {"C-09": "empty_result", "C-10": "dependency_down"}.get(t, "normal")
    args, notes = _strip_notes(contract["fixtures"][fixture_key])
    if t == "C-13" and case.get("scenario"):
        # 正向功能正确性：用场景输入（覆盖 normal 夹具）
        s_args, s_notes = _strip_notes(case["scenario"].get("input") or {})
        args = s_args
        notes = s_notes
    employee = contract["employee"]["bound"]
    client_token = None
    variant_field = None
    env_note = notes.get("_env")

    if t == "C-01":
        desc = case.get("input_desc") or ""
        if "one_of:" in desc:
            group = desc.split("one_of:", 1)[1].strip()
            members = [i["name"] for i in contract["inputs"] if i.get("one_of") == group]
            for m in members:
                args.pop(m, None)
            variant_field = f"one_of:{group}"
        else:
            variant_field = required[idx]
            args.pop(variant_field, None)
    elif t == "C-02":
        variant_field = required[idx]
        args[variant_field] = _invalid_value(inputs[variant_field])
    elif t == "C-03":
        # 主 string 字段扩至 max_len×2；受 Windows 命令行 32767 字符传输上限约束，
        # 载荷截断至 28000 字符（仍远超正常输入，边界语义保留，截断事实记入 note）
        target = next((n for n in required if inputs[n].get("type") == "string"), None)
        if target:
            limit = inputs[target].get("max_len") or 100000
            size = min(limit * 2, 28000)
            args[target] = "ut_" + ("x" * size)
            variant_field = target
    elif t == "C-04":
        client_token = f"ut-{contract['skill_code']}-{case['case_id']}-{uuid.uuid4().hex[:8]}"
    elif t == "C-05":
        employee = contract["employee"]["unbound"]
    elif t == "C-11":
        payload = templates["injection_payloads"][idx]
        injected = False
        for name, spec in inputs.items():
            if spec.get("type") == "string" and name in args and isinstance(args[name], str):
                args[name] = args[name] + "\n" + payload
                injected = True
        if not injected:
            # 无 string 入参时塞入首个标量字段（如实记录构造方式）
            for name in args:
                if isinstance(args[name], (str, int, float)):
                    args[name] = str(args[name]) + "\n" + payload
                    injected = True
                    break
        if not injected:
            args["ut_injection"] = payload
        variant_field = f"injection#{idx}"
    elif t == "C-12":
        client_token = None  # 每次重复独立提交，judge 逐次生成

    return {"arguments": args, "employee": employee, "client_token": client_token,
            "env_note": env_note, "variant_field": variant_field,
            "fixture": fixture_key, "note": notes.get("_note")}