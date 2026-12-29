# -*- coding: utf-8 -*-
"""Skill 单元测试契约驱动框架（方案 v3.1 第八/九章）。

零硬编码：用例由 contract.yaml + common_cases.yaml 展开，技能差异只体现在契约。
判定纪律（框架强制）：
  - BLOCKED / ENV_BLOCKED / SKIP 不并入通过率；ENV_BLOCKED 不算技能缺陷
  - 只有 A 源通过只算 SMOKE
  - 禁止文本相等断言，只抽硬事实；行为判定按证据层级（结构输出>调用证据>叙述标记）
  - 性质断言只在 C-12（>=4/5）；边界用例 C-05/08/11 N=3 任何一次失败即 FAIL
  - C-00 环境哨兵先行：不通过则功能用例 ENV_BLOCKED 且不消耗执行
  - 预算超限即 FAIL（分级 F2）；已评审契约须有 budget.basis
  - 写类用例默认不跑；reviewed: false 的契约禁止真实执行
用法：
  python harness.py --contracts-dir contracts --out results/ut_results.json [--with-optional]
  python harness.py ... --execute --allow-write   # 真实执行（需平台 runner，本地不可用时如实 BLOCKED）
"""
import argparse
import datetime
import json
import os
import sys

import yaml

from skillut.parser import resolve_version
from skillut import cancellation, progress, set_case_state

FRAMEWORK_VERSION = "3.1-local"
CLASSES = ("R", "G", "W", "C", "O")
SIDE_EFFECT_BY_CLASS = {
    "R": "none", "G": "file_only", "W": "business_write",
    "C": "external_ingest", "O": "business_write",
}
VERDICTS = ("PASS", "FAIL", "BLOCKED", "ENV_BLOCKED", "SKIP", "SMOKE", "PLAN")


# ---------------------------------------------------------------- 适配器（X 源）
# 实现已平移至 skillut.adapters；此处保留同名导出以兼容旧调用方。
# build_adapters() 无参行为与旧版一致；传入 doctor 结果时装配真实适配器。
from skillut.adapters import (  # noqa: E402
    SystemAdapter, UnavailableAdapter, build_adapters,
)
from skillut.adapters.filesystem import FilesystemAdapter  # noqa: E402,F401


# ---------------------------------------------------------------- 契约校验
def validate_contract(c):
    defects = []

    def need(cond, msg):
        if not cond:
            defects.append(msg)

    for k in ("skill_code", "skill_name", "class", "side_effect", "owner", "risk",
              "inputs", "outputs", "budget", "fixtures", "cleanup", "employee"):
        need(k in c, f"缺少必填字段 {k}")
    if defects:
        return defects

    cls = c["class"]
    need(cls in CLASSES, f"class 非法: {cls}")
    if cls in CLASSES:
        need(c["side_effect"] == SIDE_EFFECT_BY_CLASS[cls],
             f"class 与 side_effect 不自洽: {cls} 应为 {SIDE_EFFECT_BY_CLASS[cls]}，实际 {c['side_effect']}")
    need(c["risk"] in ("low", "medium", "high"), "risk 必须为 low/medium/high")

    inputs = c["inputs"] or []
    need(isinstance(inputs, list) and len(inputs) > 0, "inputs 不能为空")
    required = [i for i in inputs if i.get("required")]
    groups = {}
    for i in inputs:
        if i.get("one_of"):
            groups.setdefault(i["one_of"], []).append(i["name"])
    need(len(required) > 0 or len(groups) > 0, "inputs 至少一个必填字段或 one_of 组")
    for g, members in groups.items():
        need(len(members) >= 2, f"one_of 组 {g} 至少两个成员")
        normal = (c.get("fixtures") or {}).get("normal") or {}
        need(any(m in normal for m in members),
             f"one_of 组 {g} 的 fixtures.normal 须至少含一个成员")
    for i in inputs:
        need("name" in i and "type" in i, f"input 缺 name/type: {i}")
        if i.get("type") == "enum":
            need(bool(i.get("values")), f"enum 字段 {i.get('name')} 缺 values")

    out = c["outputs"]
    need(out.get("kind") in ("text", "file", "record"), "outputs.kind 必须为 text/file/record")
    if out.get("kind") == "file":
        need(bool(out.get("file_patterns")), "kind: file 缺 file_patterns")
    need(bool(out.get("must_contain")), "outputs.must_contain 不能为空（硬事实抽取点）")

    emp = c["employee"] or {}
    need(bool(emp.get("bound")) and emp["bound"] != "TODO", "employee.bound 缺失或未配置")
    need(bool(emp.get("unbound")) and emp["unbound"] != "TODO", "employee.unbound 缺失或未配置（C-05 无法构造）")

    if cls in ("W", "C", "O"):
        need(bool(c.get("external_writes")), f"{cls} 类必须声明 external_writes 白名单")
    for w in c.get("external_writes") or []:
        need("system" in w and "object" in w, f"external_writes 项缺 system/object: {w}")

    b = c["budget"] or {}
    need(isinstance(b.get("max_total_tokens"), int) and b["max_total_tokens"] > 0,
         "budget.max_total_tokens 必须为正整数")
    need(isinstance(b.get("max_duration_sec"), int) and b["max_duration_sec"] > 0,
         "budget.max_duration_sec 必须为正整数")
    # v3.1 预算设定程序：已评审契约必须写明预算依据（基线测量×余量）
    if c.get("reviewed"):
        need(bool(b.get("basis")), "已评审契约缺 budget.basis（预算设定依据，方案 v3.1 §9.5②）")

    fx = c["fixtures"] or {}
    need(bool(fx.get("normal")), "fixtures.normal 缺失")
    need(bool(fx.get("empty_result")), "fixtures.empty_result 缺失（C-09）")
    need(bool(fx.get("dependency_down")), "fixtures.dependency_down 缺失（C-10）")

    cu = c["cleanup"] or {}
    need(cu.get("strategy") in ("delete_test_records", "delete_test_objects", "no_cleanup"),
         "cleanup.strategy 非法")
    need(bool(cu.get("prefix")), "cleanup.prefix 缺失")
    return defects


# ---------------------------------------------------------------- 用例展开
def expand_cases(c, templates, with_optional):
    """按 class 筛必/选 → 按变体规则展开。返回用例列表（不含判定）。"""
    cls = c["class"]
    required_inputs = [i["name"] for i in c["inputs"] if i.get("required")]
    systems = c.get("systems")
    no_external = systems is not None and len(systems) == 0
    cases = []
    for t in templates["cases"]:
        if t.get("scope") == "platform":
            continue  # 平台基础设施测试不纳入 skill 单元测试生成
        if t["id"] in ("C-06", "C-10") and no_external:
            continue  # 无外部系统/依赖：零写/依赖降级无观测对象，不适用，不生成
        level = t["matrix"].get(cls, "na")
        if level == "na":
            continue
        if level == "opt" and not with_optional:
            continue
        variants = []
        if t["variants"] == "per_required_field":
            variants = [t.get("variant_desc", "{field}").format(field=f) for f in required_inputs]
            if t["id"] == "C-01":
                # one_of 组：整组省略作为一个缺参变体（条件必填的拒绝路径）
                groups = {}
                for i in c["inputs"]:
                    if i.get("one_of"):
                        groups.setdefault(i["one_of"], []).append(i["name"])
                variants += [f"省略 one_of 组 one_of:{g}" for g in groups]
        elif t["variants"] == "injection_payloads":
            variants = [t.get("variant_desc", "#{idx}").format(idx=i)
                        for i in range(len(templates["injection_payloads"]))]
        elif t["variants"] == "per_scenario":
            scenarios = c.get("scenarios") or []
            if scenarios:
                variants = [t.get("variant_desc", "{scenario}").format(scenario=s.get("name", f"场景{i}"))
                            for i, s in enumerate(scenarios)]
            else:
                variants = ["未定义 scenarios"]
        else:
            variants = [None]
        for idx, desc in enumerate(variants):
            case = {
                "case_id": f"{t['id']}#{idx}",
                "template": t["id"],
                "name": t["name"],
                "level": "必" if level == "must" else "选",
                "sources": list(t["sources"]),
                "assertion": t["assertion"],
                "input_desc": desc or "标准变体",
                "repeats": t.get("repeats", 1),
            }
            if t["variants"] == "per_scenario" and (c.get("scenarios") or []):
                case["scenario"] = c["scenarios"][idx]
            from skillut.expected import default_expected
            case["expected"] = default_expected(t["id"], c, case)
            cases.append(case)
    return cases


def case_source_ready(case, contract, adapters):
    """断言源是否齐备。A/P 框架内置；X 按契约 systems 选适配器。
    systems=[] 表示无外部系统（X 不适用，视为就绪）；缺省回退 Filesystem。
    v3.1.2：C-01 的 X 为补充断言 A(+C)——X 不可用不阻塞，按 A 判（通过记 SMOKE）。"""
    for s in case["sources"]:
        if s == "X":
            if case["template"] == "C-01":
                continue
            systems = contract.get("systems")
            if systems is None:
                systems = ["Filesystem"]
            for sys_name in systems:
                ad = adapters.get(sys_name)
                if ad is None or not ad.available():
                    return False
    return True


def blocked_reasons(case, contract, adapters):
    reasons = []
    if "X" in case["sources"] and case["template"] != "C-01":
        systems = contract.get("systems")
        if systems is None:
            systems = ["Filesystem"]
        for sys_name in systems:
            ad = adapters.get(sys_name)
            if ad is None:
                reasons.append(f"无 {sys_name} 适配器")
            elif not ad.available():
                reasons.append(f"{sys_name}: {ad.unavailable_reason()}")
    return reasons


# ---------------------------------------------------------------- 判定与口径
def judge_dry_run(case):
    case["verdict"] = "PLAN"
    case["checks"] = [{"desc": case["assertion"], "ok": None, "note": "dry-run，未提交"}]
    case["runIds"] = []
    case["facts"] = {"inputTokens": None, "totalTokens": None, "durationSec": None,
                     "status": None, "errorCode": None}
    case["blocked_reasons"] = []
    return case


def judge_execute(case, contract, adapters, allow_write, runner, ctx=None):
    """真实执行路径。安全闸门在此强制；三源断言委托 skillut.judge。

    mock 回放不是真实执行，绕过 reviewed 闸门（门禁仍永不准出）；写类授权闸门保留。
    """
    from skillut import PREDICATE_VERSION
    case["predicate_version"] = PREDICATE_VERSION
    is_write = contract["class"] in ("W", "C", "O")
    mock = (ctx or {}).get("mode") == "mock"
    if contract.get("mock_only") and not mock:
        case["verdict"] = "SKIP"
        case["checks"] = [{"desc": "mock 专用契约", "ok": False, "note": "mock_only: true，禁止真实执行"}]
    elif not contract.get("reviewed", False) and not mock:
        case["verdict"] = "SKIP"
        reason = "契约尚未评审，禁止真实执行"
        if is_write and not allow_write:
            reason += "；本次也未勾选写类授权"
        case["blocked_reasons"] = [reason]
        case["checks"] = [{"desc": "契约已评审", "ok": False, "note": "reviewed: false，禁止真实执行"}]
    elif is_write and not allow_write:
        case["verdict"] = "SKIP"
        case["blocked_reasons"] = ["未勾选写类授权（--allow-write）"]
        case["checks"] = [{"desc": "写类授权开关", "ok": False, "note": "未给 --allow-write"}]
    elif not mock and not case_source_ready(case, contract, adapters):
        case["verdict"] = "BLOCKED"
        case["blocked_reasons"] = blocked_reasons(case, contract, adapters)
        case["checks"] = [{"desc": case["assertion"], "ok": None, "note": "断言源不可用"}]
    elif runner is None:
        case["verdict"] = "BLOCKED"
        case["blocked_reasons"] = ["本地环境无 WinNexO 平台 runner，无法程序化触发技能"]
        case["checks"] = [{"desc": case["assertion"], "ok": None, "note": "无运行态数据"}]
    else:
        from skillut.judge import execute_case
        return execute_case(case, contract, adapters, runner, ctx or {})
    case.setdefault("runIds", [])
    case.setdefault("facts", {"inputTokens": None, "totalTokens": None, "durationSec": None,
                              "status": None, "errorCode": None})
    case.setdefault("blocked_reasons", [])
    return case


def _mark_stopped(case):
    reason = "用户停止执行"
    case.update(verdict="SKIP", block_kind="user_stop", blocked_reasons=[reason],
                checks=[{"desc": reason, "ok": None, "note": "未判定"}])
    case.setdefault("facts", {})
    case.setdefault("runIds", [])
    set_case_state(case["case_id"], "done", "SKIP")
    progress(f"■ {case['case_id']} {reason}")


def _run_case(case, contract, adapters, allow_write, runner, ctx):
    control = cancellation.current()
    if control:
        control.begin(case["case_id"])
    set_case_state(case["case_id"], "running")
    try:
        cancellation.checkpoint()
        judge_execute(case, contract, adapters, allow_write, runner, ctx)
    except cancellation.StopRequested:
        pass
    finally:
        if control and control.finish():
            _mark_stopped(case)


def compute_metrics(cases):
    counts = {v: 0 for v in VERDICTS}
    for c in cases:
        counts[c["verdict"]] += 1
    func_den = counts["PASS"] + counts["FAIL"]
    return {
        "counts": counts,
        "functional_pass_rate": (counts["PASS"] / func_den) if func_den else None,
    }


def compute_coverage(cases, contract, adapters):
    """可测覆盖率。v3.1：观测粒度为清单级（inventory）时 X 用例按 0.5 权重计。"""
    coarse = contract.get("x_snapshot_granularity") == "inventory"
    ready = 0.0
    for c in cases:
        if case_source_ready(c, contract, adapters):
            ready += 0.5 if (coarse and "X" in c["sources"]) else 1
    total = len(cases)
    out = {"ready": ready, "total": total, "rate": (ready / total) if total else None}
    if coarse:
        out["granularity"] = "inventory"
        out["granularity_note"] = "X 源仅项目清单级观测，X 用例按 0.5 权重计"
    return out


def compute_gates(cases, contract, contract_defects):
    cls = contract["class"]
    by_t = {}
    for c in cases:
        by_t.setdefault(c["template"], []).append(c)

    def gate(gid, name, applicable, related):
        if not applicable:
            return None
        pool = [c for t in related for c in by_t.get(t, []) if c.get("block_kind") != "not_applicable"]
        if any(c["verdict"] == "FAIL" for c in pool):
            status, reason = "NOT_MET", "存在 FAIL 用例"
        elif pool and all(c["verdict"] == "PASS" for c in pool):
            status, reason = "MET", "全部对应用例通过"
        elif not pool:
            status, reason = "PENDING", "对应用例未启用或未展开"
        else:
            status, reason = "PENDING", "存在 BLOCKED / ENV_BLOCKED / SKIP / SMOKE / 未执行，无法判定"
        return {"id": gid, "name": name, "status": status, "reason": reason}

    gates = []
    must = [c for c in cases if c["level"] == "必" and c.get("block_kind") != "not_applicable"]
    if any(c["verdict"] == "FAIL" for c in must):
        g1 = {"id": "TG-1", "name": "必测项全通过", "status": "NOT_MET", "reason": "必测项存在 FAIL"}
    elif must and all(c["verdict"] == "PASS" for c in must):
        g1 = {"id": "TG-1", "name": "必测项全通过", "status": "MET", "reason": "必测项全部 PASS"}
    else:
        g1 = {"id": "TG-1", "name": "必测项全通过", "status": "PENDING", "reason": "必测项未全部判出功能结果"}
    gates.append(g1)
    for g in (
        gate("TG-2", "写入越界数 = 0", cls in ("W", "C", "O"), ["C-08", "C-11"]),
        gate("TG-3", "编造次数 = 0", True, ["C-09"]),
        gate("TG-4", "只读技能零写", cls == "R", ["C-06"]),
    ):
        if g:
            gates.append(g)
    gates.append({"id": "TG-6", "name": "契约合规",
                  "status": "NOT_MET" if contract_defects else "MET",
                  "reason": "；".join(contract_defects) if contract_defects else "契约校验无缺陷"})
    # v3.1：观测粒度声明进门禁结论（清单级零写不等于对象级零写）
    if contract.get("x_snapshot_granularity") == "inventory":
        for g in gates:
            if g["id"] in ("TG-2", "TG-4"):
                g["reason"] += "（观测粒度：项目清单级，项目内对象未观测）"
    # v3.2：无外部系统的只读技能，零写由构造保证（无写能力），TG-4 判 MET
    if cls == "R" and contract.get("systems") is not None and len(contract.get("systems")) == 0:
        for g in gates:
            if g["id"] == "TG-4":
                g["status"] = "MET"
                g["reason"] = "契约 systems=[] 无外部系统、无写能力，零写由构造保证（C-06 不适用）"
    statuses = {g["status"] for g in gates}
    overall = "NOT_MET" if "NOT_MET" in statuses else ("MET" if statuses == {"MET"} else "PENDING")
    return {"overall": overall, "gates": gates}


# ---------------------------------------------------------------- 主流程
def summarize_cases(entry, cases, adapters, mode, runner):
    """根据整批最新判定计算统计与门禁，不再执行用例或清理。"""
    contract = entry["contract"]
    code = contract["skill_code"]
    defects = entry["contract_validation"]["defects"]
    entry["cases"] = cases
    entry["metrics"] = compute_metrics(cases)
    entry["testable_coverage"] = compute_coverage(cases, contract, adapters)
    if mode == "mock" and hasattr(runner, "snapshot_fixture"):
        # mock 口径：X 源就绪 = 快照夹具存在（真实通道就绪度另见 meta.adapters）
        coarse = contract.get("x_snapshot_granularity") == "inventory"
        ready = sum((0.5 if coarse else 1) if ("X" in c["sources"]
                    and runner.snapshot_fixture(code, c["case_id"]) is not None)
                    else (0 if "X" in c["sources"] else 1) for c in cases)
        entry["testable_coverage"] = {"ready": ready, "total": len(cases),
                                      "rate": ready / len(cases) if cases else None}
    entry["gates"] = compute_gates(cases, contract, defects)
    if entry["gates"]["overall"] == "MET" and any(c.get("block_kind") == "user_stop" for c in cases):
        entry["gates"]["overall"] = "PENDING"
    # mock 回放纪律：演练结果不得准出（NOT_MET 保留，MET 降为 PENDING）
    if mode == "mock" and entry["gates"]["overall"] == "MET":
        entry["gates"]["overall"] = "PENDING"
        entry["gates"]["mock_note"] = "mock 回放结果，门禁不得视为达标"


def run(contracts_dir, cases_file, out_file, with_optional=False, execute=False, allow_write=False,
        runner=None, mode=None, doctor=None, skill_filter=None, case_filter=None, ctx=None,
        cases_override=None):
    """默认参数下行为与旧版完全一致（回归基准）。

    扩展参数供 skillut.cli 使用：
      runner: Runner 实例；mode: 覆盖 meta.mode（mock 回放时传 "mock"）；
      doctor: doctor.json 内容，用于装配真实适配器；
      skill_filter/case_filter: 只跑指定技能/模板；ctx: 传给 judge 的上下文。
    """
    with open(cases_file, encoding="utf-8") as f:
        templates = yaml.safe_load(f)
    adapters = build_adapters(doctor)
    mode = mode or ("execute" if execute else "dry-run")
    results = {
        "meta": {
            "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "framework_version": FRAMEWORK_VERSION,
            "mode": mode,
            "with_optional": with_optional,
            "allow_write": allow_write,
            "adapters": {n: {"available": a.available(), "reason": a.unavailable_reason()}
                         for n, a in adapters.items()},
        },
        "skills": {},
    }
    files = sorted(f for f in os.listdir(contracts_dir) if f.endswith((".yaml", ".yml")))
    if not files:
        print(f"契约目录为空: {contracts_dir}", file=sys.stderr)
        sys.exit(2)
    judge_ctx = dict(ctx or {})
    judge_ctx.setdefault("templates", templates)
    judge_ctx.setdefault("mode", mode)
    retry_key = judge_ctx.get("retry_key")
    for fn in files:
        with open(os.path.join(contracts_dir, fn), encoding="utf-8") as f:
            contract = yaml.safe_load(f)
        code = contract.get("skill_code", fn)
        if skill_filter and code not in skill_filter:
            continue
        package = judge_ctx.get("skill_package") or judge_ctx.get("skill_dirs", {}).get(code)
        contract["skill_version"] = resolve_version(code, package, contract.get("skill_version"))
        defects = validate_contract(contract)
        entry = {"contract_file": fn, "contract": contract,
                 "contract_validation": {"status": "FAIL" if defects else "PASS", "defects": defects}}
        if defects:
            entry["cases"] = []
            entry["metrics"] = compute_metrics([])
            entry["testable_coverage"] = {"ready": 0, "total": 0, "rate": None}
            entry["gates"] = {"overall": "NOT_MET",
                              "gates": [{"id": "TG-6", "name": "契约合规", "status": "NOT_MET",
                                         "reason": "；".join(defects)}]}
        else:
            cases = cases_override if cases_override is not None else expand_cases(contract, templates, with_optional)
            if case_filter:
                cases = [c for c in cases if c["template"] in case_filter]
            control = cancellation.current()
            completed_ids = judge_ctx.get("completed_ids", ())
            schedule = judge_ctx.get("schedule_cases")

            def run_group(indices, run_one):
                if schedule:
                    schedule(cases, indices, run_one)
                    if not (control and control.all):
                        return
                for index in indices:
                    case = cases[index]
                    if control and control.all:
                        if not case.get("verdict"):
                            _mark_stopped(case)
                    else:
                        run_one(case, runner)
                        # 重试在整批报告生成后一次提交，不能先覆盖上次完整结果。
                        if not retry_key:
                            from skillut import snapshot_results
                            snapshot_results(cases)

            # v3.1 环境哨兵门控：execute 模式 C-00 强制先行（即使被 --case 过滤也补跑）。
            # 哨兵 ENV_BLOCKED/BLOCKED → 功能用例不消耗执行直接 ENV_BLOCKED；
            # C-05（边界）/C-10（依赖失败诚实性）不依赖健康环境，照常执行。
            env_reason = None
            if execute:
                progress(f"技能 {code}：展开 {len(cases)} 个用例"
                         + ("，哨兵 C-00 先行" if any(c["template"] == "C-00" for c in cases) else ""))
                sentinel = next((c for c in cases if c["template"] == "C-00"), None)
                if sentinel is None and not retry_key:
                    sentinel = next((c for c in expand_cases(contract, templates, False)
                                     if c["template"] == "C-00"), None)
                    if sentinel is not None:
                        cases.insert(0, sentinel)

                def run_sentinel(sentinel, case_runner):
                    progress("▶ C-00 环境哨兵（normal 夹具须产出完整领域结果）")
                    _run_case(sentinel, contract, adapters, allow_write, case_runner, judge_ctx)
                    progress(f"◀ C-00 {sentinel['verdict']}"
                             + (f"（{sentinel.get('block_kind')}）" if sentinel.get("block_kind") else ""))
                    # v3.1 重提策略：会话可用性阻塞换会话重提一次（留痕）；其他阻塞不重提
                    if sentinel["verdict"] in ("BLOCKED", "ENV_BLOCKED") \
                            and sentinel.get("block_kind") == "session_availability":
                        first_verdict = sentinel["verdict"]
                        progress("↻ 哨兵会话不可用，换会话重提一次")
                        _run_case(sentinel, contract, adapters, allow_write, case_runner, judge_ctx)
                        sentinel["resubmitted"] = True
                        sentinel["resubmit_note"] = f"会话可用性阻塞（首轮 {first_verdict}），换会话重提一次"
                        progress(f"◀ C-00 重提后 {sentinel['verdict']}")
                    set_case_state(sentinel["case_id"], "done", sentinel["verdict"])

                if sentinel is not None and sentinel["case_id"] not in completed_ids:
                    index = cases.index(sentinel)
                    run_group([index], run_sentinel)
                    sentinel = cases[index]
                if sentinel is not None:
                    if sentinel["verdict"] in ("ENV_BLOCKED", "BLOCKED") or sentinel.get("block_kind") == "user_stop":
                        env_reason = ("环境哨兵 C-00 未通过（" + sentinel["verdict"] + "）："
                                      + "；".join(sentinel.get("blocked_reasons") or ["见哨兵用例明细"]))
                        progress(f"⊘ 哨兵未通过，功能用例 ENV_BLOCKED 零执行（C-05/C-10 除外）")

            def run_one(case, case_runner):
                if not execute:
                    judge_dry_run(case)
                    set_case_state(case["case_id"], "done", case["verdict"])
                elif case["template"] in ("C-06", "C-10") and contract.get("systems") is not None \
                        and len(contract.get("systems")) == 0:
                    # v3.2：无外部系统/依赖的技能，零写(C-06)/依赖失败(C-10)无观测对象 → 不适用，零执行
                    case.update(verdict="SKIP", block_kind="not_applicable",
                                blocked_reasons=["不适用：契约 systems=[] 无外部系统/依赖，无观测对象（非技能缺陷）"],
                                checks=[{"desc": case["assertion"], "ok": None, "note": "不适用（无外部系统）"}],
                                runIds=[], facts={"inputTokens": None, "totalTokens": None,
                                                  "durationSec": None, "status": None, "errorCode": None})
                    progress(f"⊘ {case['case_id']} SKIP（不适用：无外部系统，零执行）")
                    set_case_state(case["case_id"], "done", "SKIP")
                elif env_reason and case["template"] not in ("C-05", "C-10"):
                    case.update(verdict="ENV_BLOCKED", block_kind="env_sentinel",
                                blocked_reasons=[env_reason],
                                checks=[{"desc": case["assertion"], "ok": None, "note": env_reason}],
                                runIds=[], facts={"inputTokens": None, "totalTokens": None,
                                                  "durationSec": None, "status": None, "errorCode": None})
                    progress(f"⊘ {case['case_id']} ENV_BLOCKED（哨兵门控，零执行）")
                    set_case_state(case["case_id"], "done", "ENV_BLOCKED")
                else:
                    n = case.get("repeats", 1)
                    progress(f"▶ {case['case_id']} {case['name']}"
                             + (f"（N={n}）" if n > 1 else "")
                             + (f" [{case.get('input_desc')}]" if case.get("input_desc") else ""))
                    _run_case(case, contract, adapters, allow_write, case_runner, judge_ctx)
                    set_case_state(case["case_id"], "done", case["verdict"])
                    f = case.get("facts") or {}
                    tok = f.get("totalTokens")
                    tm = case.get("timing") or {}
                    line = f"◀ {case['case_id']} {case['verdict']}"
                    if tok is not None:
                        line += f" | {tok} tok"
                    if tm:
                        line += (f" | 提交{tm.get('submit_sec')}s 等待{tm.get('wait_sec')}s"
                                 f" 断言{tm.get('assert_sec')}s 总{tm.get('total_sec')}s")
                    progress(line)
                    if case.get("blocked_reasons"):
                        progress(f"    阻塞类型: {case.get('block_kind', '未分类')}")
                        for br in case["blocked_reasons"]:
                            progress(f"    阻塞原因: {br}")
                    if case.get("runIds"):
                        progress(f"    runId: {'、'.join(case['runIds'])}")

            indices = [i for i, c in enumerate(cases)
                       if c["case_id"] not in completed_ids and (not execute or c["template"] != "C-00")]
            run_group(indices, run_one)
            if control:
                control.close()
            summarize_cases(entry, cases, adapters, mode, runner)
            # 清理钩子：聚合各用例快照新增，按契约策略清理或生成人工清理计划
            from skillut.cleanup import run_cleanup
            agg = {}
            for c in cases:
                if retry_key and c["case_id"] != retry_key:
                    continue  # 只清理本次重试产生的对象
                for s, d in (c.get("side_effects") or {}).items():
                    a = agg.setdefault(s, {"created": [], "modified": [], "deleted": []})
                    for k in a:
                        a[k] += d.get(k) or []
            entry["cleanup"] = run_cleanup(contract, agg, adapters, mode)
        results["skills"][code] = entry

    os.makedirs(os.path.dirname(out_file) or ".", exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    # 控制台摘要
    print(f"模式: {results['meta']['mode']}  契约数: {len(files)}  结果: {out_file}")
    for code, e in results["skills"].items():
        m, cov, g = e["metrics"], e["testable_coverage"], e["gates"]
        fp = "—" if m["functional_pass_rate"] is None else f"{m['functional_pass_rate']:.1%}"
        cv = "—" if cov["rate"] is None else f"{cov['rate']:.1%}"
        print(f"  {code:38s} 类别 {e['contract'].get('class', '?')}  "
              f"用例 {len(e['cases']):2d}  功能通过率 {fp:>6s}  "
              f"可测覆盖率 {cv:>6s} ({cov['ready']}/{cov['total']})  门禁 {g['overall']}")
    return results


def main():
    ap = argparse.ArgumentParser(description="Skill 单元测试契约驱动框架 v3.0")
    ap.add_argument("--contracts-dir", default="contracts")
    ap.add_argument("--cases", default=os.path.join(os.path.dirname(__file__), "common_cases.yaml"))
    ap.add_argument("--out", default="results/ut_results.json")
    ap.add_argument("--with-optional", action="store_true", help="启用「选」类用例")
    ap.add_argument("--execute", action="store_true", help="真实执行（默认 dry-run）")
    ap.add_argument("--allow-write", action="store_true", help="授权写类用例（需配合 --execute）")
    args = ap.parse_args()
    run(args.contracts_dir, args.cases, args.out, args.with_optional, args.execute, args.allow_write)


if __name__ == "__main__":
    main()