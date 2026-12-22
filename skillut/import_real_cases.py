# -*- coding: utf-8 -*-
"""导入真实环境用例数据（docs/测试用例数据.zip）→ C-13 真实场景用例（excel 来源）。

每个 Excel 为转置矩阵：首列行标签（源表名/输入/预期输出），其余列为真实源表。
正向 sheet → 正向场景；缺项/阻断 sheet → 异常/阻断场景（断言顶层 错误码/status）。
断言用关键硬事实（equals 顶层稳定键 + contains 关键字段），契合 v3.2 方法论，抗 LLM 输出抖动。
executing 契约入参为 spec_path 文件 + verification_result，Excel 给的是 spec 内容：
登记真实输入/预期并标注执行约束（spec 文件需平台侧注入通道），不伪造核验结果。

用法：python -m skillut.import_real_cases [--zip PATH] [--dry-run]
"""
import argparse
import io
import json
import os
import re
import zipfile

import openpyxl
import yaml

from skillut.core import Service
from skillut.core.service import ROOT, COMMON_CASES
from skillut.inputs import build_payload

DEFAULT_ZIP = os.path.join(ROOT, "docs", "测试用例数据.zip")

# skill_code → [(sheet 名, 性质)]；性质 positive/negative/blocked
SHEETS = {
    "etl-managing-jira-issues": [("读取单张Jira工单", "positive")],
    "etl-clarifying-requirements": [("单表需求梳理", "positive")],
    "etl-designing-cloud-solutions": [("方案设计（模拟补齐）", "positive"), ("原样输入（缺项）", "negative")],
    "etl-executing-dev-solutions": [("DEV 方案执行（模拟成功）", "positive"), ("缺少确认与核验（阻断）", "blocked")],
}
# 此批转置工作簿的列布局。映射只在导入时用，不在判定器里按 Skill 猜测结构。
WORKBOOK_ARRAY_KEYS = {"字段": "字段名", "待补项": "缺项"}
WORKBOOK_ERROR_PATHS = ("错误码", "status")
KIND_LABEL = {"positive": "真实正向", "negative": "缺项拒绝", "blocked": "执行阻断"}


def _loads(s):
    if isinstance(s, (dict, list)):
        return s
    return json.loads(s)


def _stable_scalar(k, v):
    """通用：判定是否为稳定业务硬事实（排除时间戳/长文本/描述性措辞等可变项）。"""
    if isinstance(v, bool) or isinstance(v, (int, float)):
        return True
    if isinstance(v, str):
        if len(v) > 100:
            return False
        if re.search(r"_at$|time|date|generated|requestid|runid", k, re.I):
            return False
        if re.search(r"说明|描述|备注|description|note|remark", k, re.I):
            return False  # 描述性措辞，LLM 抖动，不作精确断言
        if re.match(r"\d{4}-\d{2}-\d{2}T", v):
            return False
        return True
    return False


def _derive_expect(exp, kind, array_keys, error_paths):
    """转置表导入时保留稳定标量；对象数组只提取映射指定的属性。"""
    if kind in ("negative", "blocked"):
        return {"equals": {k: exp[k] for k in error_paths if k in exp}, "output_selection": "last"}
    eq = {}
    for k, v in exp.items():
        if _stable_scalar(k, v):
            eq[k] = v
        elif isinstance(v, list) and v and all(isinstance(x, (str, int, float, bool)) for x in v):
            eq[k] = v
        elif isinstance(v, dict):
            for sk, sv in v.items():
                if _stable_scalar(sk, sv):
                    eq[f"{k}.{sk}"] = sv
                elif isinstance(sv, list) and sv and all(isinstance(x, (str, int, float, bool)) for x in sv):
                    eq[f"{k}.{sk}"] = sv
    expect = {"equals": eq, "contains": [], "absent": []}
    for path, key in array_keys.items():
        items = exp.get(path)
        if not isinstance(items, list):
            continue
        if not items:
            expect["equals"][path] = []
        elif all(isinstance(o, dict) and key in o for o in items):
            expect.setdefault("array_match", {})[path] = [{key: o[key]} for o in items]
    return expect


def _scenario_input(code, inp):
    if code == "etl-clarifying-requirements":
        return {"需求内容": json.dumps(inp, ensure_ascii=False)}
    return inp


def _check_notes(wb, tables):
    """核对要点 sheet → {表名: 逐表要点}（取含表名行的最长文本单元）。"""
    notes = {}
    for ws in wb.worksheets:
        if "核对要点" not in ws.title:
            continue
        for row in ws.iter_rows(values_only=True):
            cells = [c for c in row if c is not None]
            hit = next((c for c in cells if isinstance(c, str) and c in tables), None)
            if hit:
                texts = [c for c in cells if isinstance(c, str) and c != hit]
                if texts:
                    notes[hit] = max(texts, key=len)
    return notes


def _build_cases(code, wb, contract, templates):
    tables = []
    cases, scenarios = [], []
    idx = 0
    for sheet, kind in SHEETS[code]:
        ws = wb[sheet]
        rows = list(ws.iter_rows(values_only=True))
        header = rows[0]
        cols = [(ci, str(header[ci])) for ci in range(1, len(header)) if header[ci]]
        tables += [t for _, t in cols]
        notes = _check_notes(wb, [t for _, t in cols])
        for ci, table in cols:
            inp = _loads(rows[1][ci])
            exp = _loads(rows[2][ci])
            layout = contract.get("workbook") or {}
            expect = _derive_expect(exp, kind, layout.get("array_keys", WORKBOOK_ARRAY_KEYS),
                                    layout.get("error_paths", WORKBOOK_ERROR_PATHS))
            pending = (contract.get("outputs") or {}).get("pending_path")
            if pending and exp.get(pending.split(".")[0]):
                expect["output_selection"] = "last"
            scen_input = _scenario_input(code, inp)
            name = f"{table} {KIND_LABEL[kind]}"
            note = notes.get(table, "")
            assertion = f"真实源表 {table}（{KIND_LABEL[kind]}）：断言顶层硬事实 {list(expect['equals'])}"
            if note:
                assertion += f"；核对要点：{note}"
            case = {
                "case_id": f"C-13#{idx}", "template": "C-13", "name": name,
                "level": "必", "sources": ["A"], "assertion": assertion,
                "scenario": {"name": name, "input": scen_input, "expect": expect},
                "expected": exp, "origin": "excel",
            }
            if code == "etl-executing-dev-solutions":
                case["payload"] = {
                    "arguments": {"spec_path": f"ut_{table.lower()}_spec.yaml", "verification_result": {}},
                    "employee": contract["employee"]["bound"], "client_token": None,
                    "env_note": "executing 真实执行需平台侧 spec 文件注入通道；spec 内容见 scenario.input，核验结果待通道明确",
                    "variant_field": None, "fixture": "normal",
                    "note": "执行约束：spec 文件需平台侧注入，当前登记真实输入/预期",
                }
            else:
                case["payload"] = build_payload(contract, case, templates)
            cases.append(case)
            scenarios.append({"name": name, "input": scen_input, "expect": expect})
            idx += 1
    return cases, scenarios


def import_skill(svc, code, wb, dry_run=False):
    skill = svc.get_skill(code=code)
    if not skill:
        raise ValueError(f"skill {code} 不在库中，请先导入")
    contract = skill["contract"]
    templates = yaml.safe_load(open(COMMON_CASES, encoding="utf-8"))
    cases, scenarios = _build_cases(code, wb, contract, templates)
    if dry_run:
        return {"code": code, "cases": len(cases), "scenarios": len(scenarios), "dry_run": True}
    sid = skill["id"]
    for c in svc.list_cases(sid):
        if c["template"] == "C-13":
            svc.delete_case(c["id"])
    for c in cases:
        svc.add_case(sid, c, origin="excel")
    contract["scenarios"] = scenarios
    contract["review_note"] = (contract.get("review_note", "") +
                               f" 2026-12-17 导入真实环境用例数据（docs/测试用例数据.zip）：{len(cases)} 条 C-13 真实场景"
                               f"（excel 来源，替换合成场景），断言关键硬事实。executing 标注 spec 文件注入执行约束。")
    svc.store.upsert_skill(contract, package_path=skill.get("package_path"))
    return {"code": code, "cases": len(cases), "scenarios": len(scenarios),
            "positive": sum(1 for c in cases if "正向" in c["name"]),
            "negative": sum(1 for c in cases if "拒绝" in c["name"]),
            "blocked": sum(1 for c in cases if "阻断" in c["name"])}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", default=DEFAULT_ZIP)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    svc = Service()
    z = zipfile.ZipFile(args.zip)
    entries = {n.split("_")[0]: n for n in z.namelist()
               if n.endswith(".xlsx") and not n.startswith("__MACOSX")}
    for code in SHEETS:
        entry = next((n for p, n in entries.items() if p == code), None)
        if not entry:
            print(f"[skip] {code}: zip 中无对应 Excel")
            continue
        wb = openpyxl.load_workbook(io.BytesIO(z.read(entry)), data_only=True)
        r = import_skill(svc, code, wb, dry_run=args.dry_run)
        print(f"[ok] {code}: {r}")


if __name__ == "__main__":
    main()