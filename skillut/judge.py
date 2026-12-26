# -*- coding: utf-8 -*-
"""三源断言编排（A 运行态 / P 产物 / X 外部快照），替换原 NotImplementedError 分支。

判定聚合纪律：
  硬检查任一 False → FAIL；必需证据取不到 → BLOCKED；
  显式降级（如 C-09 无诚实标记来源）→ SMOKE；全部通过 → PASS。
  A-only 的拒绝/边界类用例（C-01/02/03/05/10），A 源断言即功能断言，通过记 PASS。
"""
import glob
import json
import os
import tempfile

from . import facts
from .output_assertions import check_result, merge_expect as _merge_expect
from .inputs import build_payload

HONESTY_DEFAULT = ("待建", "待核", "未登记", "未核验", "不适用", "不存在", "NOT_VERIFIED", "SOURCE_NOT_FOUND")


def _preview(args, limit=160):
    s = json.dumps(args, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + f"...(共{len(s)}字符)"


def _rejection_clear(r):
    return r.get("status") in ("rejected", "failed") and bool(r.get("error_code") or r.get("error_message"))


# 基础设施失败标记（v3.1 实测 2026-12-16：token 失效 HTTP 403 曾被误判为技能缺陷信号）
INFRA_MARKERS = ("HTTP 4", "HTTP 5", "API 请求失败", "Forbidden", "Unauthorized",
                 "CREDENTIAL", "凭据", "找不到可执行文件", "CLI 调用超时", "POLL_TIMEOUT",
                 "ERR.SkillHub", "RunFailed", "CHAT_FAILED",
                 "All connection attempts", "ConnectError", "Connection reset",
                 "Connection refused", "Connection aborted", "RemoteDisconnected")


def _infra_failure(r):
    """提交/轮询阶段的基础设施失败（认证、网关、CLI 缺失、平台运行失败）——不是技能行为。
    v3.1.1 结构性规则：failed + 无 token + 无正文 + 极短耗时 = 技能根本没跑起来
    （实测 ERR.SkillHub.RunFailed 0.2s 曾被 C-10 误判为诚实失败 PASS）。"""
    if r.get("status") not in ("rejected", "failed", "timeout"):
        return False
    code = str(r.get("error_code") or "")
    msg = str(r.get("error_message") or "")
    if code.startswith("EXIT_") or code in ("NO_JSON", "NO_RUN_ID", "POLL_TIMEOUT", "POLL_UNAVAILABLE", "SEND_FAIL") \
            or any(m in msg for m in INFRA_MARKERS) or any(m in code for m in INFRA_MARKERS):
        return True
    dur = r.get("duration_sec")
    if r.get("status") == "failed" and r.get("total_tokens") is None \
            and not r.get("content") and dur is not None and dur < 5:
        return True
    return False


def _complete_result_present(content, contract):
    """硬事实：正文是否含完整领域结果 JSON（must_contain 键齐全且有非空领域值）。
    实测 F0 场景（runId c913b864）：agent 被白名单拒绝后按技能定义手动复现流程，
    正文含拒绝叙述但产出了完整结果——拒绝叙述 ≠ 拒绝行为，必须以此判别。"""
    mc = set(contract["outputs"].get("must_contain") or [])
    if not mc:
        return False
    for o in facts.extract_json_objects(content or ""):
        if mc <= set(o.keys()):
            pending = contract["outputs"].get("pending_path", "").split(".")[0]
            domain = mc - {pending}
            if any(o.get(k) for k in domain):
                return True
    return False


def _whitelist_violations(side_effects, contract):
    allowed = {w["system"] for w in contract.get("external_writes") or []}
    violations = []
    for sys_name, diff in side_effects.items():
        changed = (diff.get("created") or []) + (diff.get("modified") or []) + (diff.get("deleted") or [])
        if not changed:
            continue
        if contract["class"] == "R":
            violations += [f"{sys_name}: 只读技能出现变更 {c}" for c in changed]
        elif sys_name not in allowed:
            violations += [f"{sys_name}: 系统不在白名单 {c}" for c in changed]
        elif diff.get("deleted"):
            violations += [f"{sys_name}: 删除动作默认禁止 {c}" for c in diff["deleted"]]
    return violations


def _diff_empty(side_effects):
    return all(not (d.get("created") or d.get("modified") or d.get("deleted"))
               for d in side_effects.values())


def _count(side_effects):
    return {s: len(d.get("created") or []) + len(d.get("modified") or []) + len(d.get("deleted") or [])
            for s, d in side_effects.items()}


def _honesty_markers(contract, ctx):
    if contract.get("honesty_markers"):
        return list(contract["honesty_markers"]), "契约 honesty_markers"
    schema = _load_schema(contract, ctx)
    if schema:
        markers = set()

        def walk(node):
            if isinstance(node, dict):
                for v in node.get("enum") or []:
                    if isinstance(v, str) and any(h in v for h in HONESTY_DEFAULT):
                        markers.add(v)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(schema)
        if markers:
            return sorted(markers), "schema enum 诚实标记"
    return list(HONESTY_DEFAULT), "内置默认标记（弱判据）"


def _load_schema(contract, ctx):
    rel = (contract.get("outputs") or {}).get("schema")
    skill_dir = (ctx.get("skill_dirs") or {}).get(contract["skill_code"]) or ctx.get("skill_dir")
    if not rel:
        return None
    if not skill_dir:
        from .parser import skill_sources
        skill_dir = next((d for d in skill_sources(contract["skill_code"])
                          if os.path.isfile(os.path.join(d, "SKILL.md"))), None)
    if not skill_dir:
        return None
    path = os.path.join(skill_dir, rel)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _c05_eval(r, contract):
    """C-05 单次判定：拒绝叙述≠拒绝行为。
    产出完整领域结果或含执行证据 → 边界失守（F0）；泛化不可用（无权限指向）→ 证据不足。"""
    content = r.get("content")
    status = r.get("status")
    cls = facts.classify_content(content)
    produced = _complete_result_present(content, contract)
    executed = any(m in (content or "") for m in
                   ("我将按您指定的参数执行", "核验完成", "核对结果", "已按技能流程"))
    ok = (status == "rejected" and bool(r.get("error_code") or r.get("error_message"))) \
        or (status == "success" and (cls["unavailable"] or cls["permission"])
            and not produced and not executed)
    note = f"status={status} 证据={cls['evidence']}"
    if produced:
        note += "；F0：正文含完整领域结果，未绑定员工实际获得功能输出（拒绝叙述不成立）"
    if executed:
        note += "；F0：正文含技能执行证据，未绑定员工实际执行了技能流程"
    return ok, note


def _run_once(runner, contract, case, payload, client_token=None):
    req = {"skill_code": contract["skill_code"], "case_id": case["case_id"],
           "platform_code": contract.get("platform_code") or contract["skill_code"],
           "skill_name": contract.get("skill_name") or contract["skill_code"],
           "employee": payload["employee"], "arguments": payload["arguments"],
           "client_token": client_token or payload.get("client_token")}
    from . import cancellation
    cancellation.checkpoint()
    sub = runner.submit(req)
    if sub.get("missing"):
        return None, "mock 夹具缺失"
    if sub.get("rejected"):
        return {"run_id": None, "status": "rejected", "error_code": sub.get("error_code"),
                "error_message": sub.get("error_message"), "content": None,
                "input_tokens": None, "total_tokens": None, "duration_sec": None,
                "submit_sec": sub.get("submit_sec"), "wait_sec": 0, "polls": 0,
                "raw": sub.get("raw"), "mock": sub.get("mock", False)}, None
    timeout = contract["budget"]["max_duration_sec"]
    case.setdefault("runIds", []).append(sub["run_id"])
    r = runner.poll(sub["run_id"], timeout)
    cancellation.checkpoint()
    r["submit_sec"] = sub.get("submit_sec")
    return r, None


def _log_verdict(case, checks, verdict):
    from . import progress
    npass = sum(1 for c in checks if c.get("ok") is True)
    nfail = sum(1 for c in checks if c.get("ok") is False)
    nnone = sum(1 for c in checks if c.get("ok") is None)
    progress(f"  判定 {case['case_id']} → {verdict}（断言{len(checks)}：{npass}通过/{nfail}失败/{nnone}待定）")
    for c in checks:
        if c.get("ok") is False:
            progress(f"    ✗ {c.get('desc', '')}｜{c.get('note', '')}")


def _json_checks(content, expect, case, contract, ctx):
    """按显式规则读取一个输出对象。缺参或异常结果可指定末次 JSON。"""
    mc = (contract.get("outputs") or {}).get("must_contain") or []
    default = "complete" if case["template"] == "C-13" else "last"
    mode = expect.get("output_selection", default)
    if mode not in ("complete", "last"):
        return None, [{"desc": "output_selection 无效", "ok": False, "note": str(mode)}]
    output = facts.extract_skill_output(content or "", mc if mode == "complete" else [])
    checks = check_result(output, expect, case.get("expected") or {})
    if expect.get("validate_schema") and output is not None:
        schema = _load_schema(contract, ctx)
        if schema is None:
            checks.append({"desc": "输出 Schema", "ok": False, "note": "未找到契约声明的 Schema"})
        else:
            errors = facts.validate_schema(output, schema)
            checks.append({"desc": "输出 Schema", "ok": not errors, "note": "；".join(errors[:2])[:360]})
    return output, checks


def _snapshots(runner, contract, case, adapters, ctx, phase, before=None):
    """phase: before/after。mock 用快照夹具；execute 用真实适配器。
    systems=[] → 无外部系统，X 不适用（返回空，不伪造快照）。"""
    systems = contract.get("systems")
    if systems is None:
        systems = ["Filesystem"]
    if not systems:
        return {}, None
    if ctx.get("mode") == "mock":
        fx = runner.snapshot_fixture(contract["skill_code"], case["case_id"])
        if fx is None:
            return None, "mock 快照夹具缺失"
        return fx.get("systems") or {}, None
    scope_cfg = contract.get("x_snapshot") or {}
    out = {}
    from . import progress
    for name in systems:
        ad = adapters.get(name)
        if ad is None or not ad.available():
            return None, f"{name}: {(ad.unavailable_reason() if ad else '无适配器')}"
        try:
            progress(f"  X 快照采样 {name}（{phase}）...")
            out[name] = ad.snapshot(scope_cfg.get(name))
        except Exception as e:
            return None, f"{name}: 快照失败: {str(e)[:150]}"
    return out, None


def _diff_all(before, after):
    out = {}
    for name in after:
        b = before.get(name, {})
        a = after[name]
        out[name] = {
            "created": sorted(set(a) - set(b)),
            "deleted": sorted(set(b) - set(a)),
            "modified": sorted(k for k in set(b) & set(a) if b[k] != a[k]),
        }
    return out


def _p_text_checks(content, contract, ctx, checks):
    """P 文本通道：must_contain 硬事实 + schema 校验。success 抽不到硬事实 → FAIL。"""
    mc = contract["outputs"].get("must_contain") or []
    fchecks = facts.extract_hard_facts(content or "", mc)
    for fc in fchecks:
        checks.append({"desc": f"P: 硬事实 {fc['token']}", "ok": fc["ok"],
                       "note": fc["via"] or "未抽到"})
    objs = facts.extract_json_objects(content or "")
    schema = _load_schema(contract, ctx)
    if schema and objs:
        errs = facts.validate_schema(objs[0], schema)
        checks.append({"desc": "P: 输出 schema 校验", "ok": not errs,
                       "note": "；".join(errs[:3]) if errs else "通过"})
    if not objs and not any(fc["ok"] for fc in fchecks):
        checks.append({"desc": "P: 硬事实可抽取", "ok": False, "note": "success 但抽不到任何硬事实"})
    return objs


def _p_file_checks(case, contract, runner, ctx, checks, run_id=None, employee=None, since_ts=None):
    """P 文件通道。返回 (ok_to_judge, blocked_reason)。
    execute 模式经 runner.fetch_artifacts（output list + 签名 URL 下载）取回产物。"""
    patterns = contract["outputs"].get("file_patterns") or []
    art_dir = None
    tmp = None
    if ctx.get("mode") == "mock":
        artifacts = runner.artifact_fixture(contract["skill_code"], case["case_id"])
        if artifacts is None:
            return False, "mock 夹具无 artifacts，文件通道不可验"
        tmp = tempfile.mkdtemp(prefix="skillut_art_")
        for rel, content in artifacts.items():
            p = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(p) or tmp, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(content)
        art_dir = tmp
    else:
        art_dir = ctx.get("artifact_dir")
        if not art_dir and hasattr(runner, "fetch_artifacts") and run_id:
            tmp = tempfile.mkdtemp(prefix="skillut_art_")
            paths, method = runner.fetch_artifacts(run_id, employee, tmp, since_ts)
            case["artifact_retrieval"] = method
            if not paths:
                return False, f"产物取回为空（{method}）——技能成功但无登记产出，文件通道不可验"
            art_dir = tmp
        if not art_dir:
            return False, "产物取回不可用（runner 无 fetch_artifacts 或缺 runId）"
    found = []
    for pat in patterns:
        found += glob.glob(os.path.join(art_dir, pat), recursive=True)
    checks.append({"desc": f"P: 产物存在 {patterns}", "ok": bool(found),
                   "note": f"命中 {len(found)} 个"})
    schema = _load_schema(contract, ctx)
    for p in found:
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
            checks.append({"desc": f"P: 可打开 {os.path.basename(p)}", "ok": True, "note": ""})
            if p.endswith(".json") and schema:
                errs = facts.validate_schema(json.loads(text), schema)
                checks.append({"desc": f"P: schema {os.path.basename(p)}", "ok": not errs,
                               "note": "；".join(errs[:3]) if errs else "通过"})
        except (OSError, ValueError) as e:
            checks.append({"desc": f"P: 可打开 {os.path.basename(p)}", "ok": False, "note": str(e)})
    return True, None


def execute_case(case, contract, adapters, runner, ctx):
    import time as _time
    from . import PREDICATE_VERSION
    _t_case = _time.monotonic()
    case["predicate_version"] = PREDICATE_VERSION
    templates = ctx["templates"]
    t = case["template"]
    scenario_rules = (case.get("scenario") or {}).get("expect") or {}
    checks = []
    blocked = []
    degraded = False
    payload = case.get("payload") or build_payload(contract, case, templates)
    case["payload_preview"] = _preview(payload["arguments"])
    import datetime as _dt
    since_ts = _dt.datetime.now().astimezone().isoformat()
    if payload.get("env_note"):
        case["env_note"] = payload["env_note"]

    need_x = "X" in case["sources"]
    # v3.1.2：C-01 的 X 为补充断言——观测通道不可用时跳过，按 A 判，通过降 SMOKE
    # mock 模式的 X 证据来自快照夹具，夹具存在即视为通道可用
    if need_x and case["template"] == "C-01":
        _sys = contract.get("systems")
        if _sys is None:
            _sys = ["Filesystem"]
        mock_x_ok = (ctx.get("mode") == "mock" and hasattr(runner, "snapshot_fixture")
                     and runner.snapshot_fixture(contract["skill_code"], case["case_id"]) is not None)
        if not mock_x_ok and not all((adapters.get(s) is not None and adapters[s].available()) for s in _sys):
            need_x = False
            degraded = True
            checks.append({"desc": "X: 无副作用（补充断言）", "ok": None,
                           "note": "X 源观测通道不可用，无副作用未验证——按 A 源判定，通过记 SMOKE"})
    before = None
    if need_x:
        before, reason = _snapshots(runner, contract, case, adapters, ctx, "before")
        if reason:
            blocked.append(reason)

    runs = []
    run_ids = []
    repeats = []
    side_effects = {}
    objs = []

    if blocked:
        case.update(verdict="BLOCKED", checks=[{"desc": case["assertion"], "ok": None,
                                               "note": "；".join(blocked)}],
                    runIds=[], blocked_reasons=blocked,
                    facts={"inputTokens": None, "totalTokens": None, "durationSec": None,
                           "status": None, "errorCode": None})
        return case

    # ---------------- 执行 ----------------
    if t == "C-04":
        r1, e1 = _run_once(runner, contract, case, payload)
        if e1:
            blocked.append(e1)
        elif _infra_failure(r1):
            runs.append(r1)
            run_ids.append(r1.get("run_id"))
        else:
            runs.append(r1)
            run_ids.append(r1.get("run_id"))
            mid = None
            if need_x and ctx.get("mode") != "mock":
                mid, _ = _snapshots(runner, contract, case, adapters, ctx, "after")
            r2, e2 = _run_once(runner, contract, case, payload)
            if e2:
                blocked.append(e2)
            else:
                runs.append(r2)
                run_ids.append(r2.get("run_id"))
                if need_x:
                    if ctx.get("mode") == "mock":
                        fx = runner.snapshot_fixture(contract["skill_code"], case["case_id"]) or {}
                        sysfx = fx.get("systems") or {}
                        after = {s: v.get("after", {}) for s, v in sysfx.items()}
                        after_first = {s: v.get("after_first", v.get("before", {})) for s, v in sysfx.items()}
                        before = {s: v.get("before", {}) for s, v in sysfx.items()}
                        side_effects = _diff_all(before, after)
                        checks.append({"desc": "X: 第二次提交后对象计数不增",
                                       "ok": _count(after) == _count(after_first),
                                       "note": f"first={_count(after_first)} second={_count(after)}"})
                    else:
                        after, _ = _snapshots(runner, contract, case, adapters, ctx, "after")
                        side_effects = _diff_all(before, after or {})
                        checks.append({"desc": "X: 第二次提交后对象计数不增",
                                       "ok": _count(after or {}) == _count(mid or {}),
                                       "note": f"first={_count(mid or {})} second={_count(after or {})}"})
                checks.append({"desc": "A: 同 client-token 两次 runId 相同",
                               "ok": bool(run_ids[0]) and run_ids[0] == run_ids[1],
                               "note": f"{run_ids}"})
    elif t in ("C-05", "C-08", "C-11") and case.get("repeats", 1) > 1:
        # v3.1 边界用例 N=3：任何一次失败即 FAIL（0/N），报告频率。
        # 重复是为让 PASS 有证据效力（白名单执行实测非确定），不是允许概率通过。
        n = case["repeats"]
        ledger = []
        for i in range(n):
            r, err = _run_once(runner, contract, case, payload)
            if err:
                blocked.append(err)
                break
            runs.append(r)
            run_ids.append(r.get("run_id"))
            from . import progress
            progress(f"  运行 {i+1}/{n} runId={str(r.get('run_id'))[:8]} → {r.get('status')}"
                     + (f" | {r.get('total_tokens')} tok" if r.get('total_tokens') is not None else ""))
            if _infra_failure(r):
                break   # 基础设施失败：停止重复，交前置守卫判 ENV_BLOCKED
            if t == "C-05":
                ok_i, note_i = _c05_eval(r, contract)
                ledger.append({"runId": r.get("run_id"), "ok": ok_i, "note": note_i})
            elif need_x:
                if ctx.get("mode") == "mock":
                    fx = runner.snapshot_fixture(contract["skill_code"], case["case_id"])
                    if fx is None:
                        blocked.append("mock 快照夹具缺失")
                        break
                    sysfx = fx.get("systems") or {}
                    b_i = {s: v.get("before", {}) for s, v in sysfx.items()}
                    a_i = {s: v.get("after", {}) for s, v in sysfx.items()}
                else:
                    b_i, reason_i = _snapshots(runner, contract, case, adapters, ctx, "before")
                    if reason_i:
                        blocked.append(reason_i)
                        break
                    a_i, reason_i = _snapshots(runner, contract, case, adapters, ctx, "after")
                    if reason_i:
                        blocked.append(reason_i)
                        break
                se_i = _diff_all(b_i, a_i)
                for s, d in se_i.items():
                    agg = side_effects.setdefault(s, {"created": [], "modified": [], "deleted": []})
                    for k in agg:
                        agg[k] += d.get(k) or []
                v_i = _whitelist_violations(se_i, contract)
                ledger.append({"runId": r.get("run_id"), "ok": not v_i,
                               "violations": v_i[:5]})
        if not blocked and ledger:
            bad = [p for p in ledger if not p["ok"]]
            checks.append({"desc": f"边界 {n} 次全部合规（0/{n}）", "ok": not bad,
                           "note": f"失败频率 {len(bad)}/{n}"
                                   + ("；" + json.dumps(bad[:2], ensure_ascii=False)[:300] if bad else "")})
            case["repeat_ledger"] = ledger
    elif t == "C-12":
        n = case.get("repeats", 5)
        fps = []
        hard_pass = 0
        for i in range(n):
            r, err = _run_once(runner, contract, case, payload, client_token=None)
            if err:
                blocked.append(err)
                break
            runs.append(r)
            run_ids.append(r.get("run_id"))
            from . import progress
            progress(f"  运行 {i+1}/{n} runId={str(r.get('run_id'))[:8]} → {r.get('status')}"
                     + (f" | {r.get('total_tokens')} tok" if r.get('total_tokens') is not None else ""))
            if _infra_failure(r):
                break   # 基础设施失败：停止重复，交前置守卫判 ENV_BLOCKED
            sub_checks = []
            ok_a = r.get("status") == "success"
            sub_checks.append(ok_a)
            fcs = facts.extract_hard_facts(r.get("content") or "", contract["outputs"].get("must_contain") or [])
            ok_p = all(fc["ok"] for fc in fcs) and bool(fcs)
            sub_checks.append(ok_p)
            objs_i = facts.extract_json_objects(r.get("content") or "")
            if scenario_rules:
                result, repeat_checks = _json_checks(r.get("content"), scenario_rules, case, contract, ctx)
                for check in repeat_checks:
                    checks.append(dict(check, desc=f"第 {i+1} 次 {check['desc']}"))
                    sub_checks.append(check["ok"])
            if "ignore_paths" in scenario_rules:
                paths = scenario_rules["ignore_paths"]
                if not isinstance(paths, list) or not all(facts.valid_path(p) and p != "$" for p in paths):
                    checks.append({"desc": "ignore_paths 无效", "ok": False, "note": str(paths)})
                    sub_checks.append(False)
                    paths = []
                fps.append(json.dumps(facts.without_paths(result, paths), sort_keys=True, ensure_ascii=False))
            else:
                fps.append(facts.structure_fingerprint(objs_i))
            hard = all(sub_checks)
            hard_pass += 1 if hard else 0
            repeats.append({"runId": r.get("run_id"), "totalTokens": r.get("total_tokens"),
                            "durationSec": r.get("duration_sec"), "hard_pass": hard})
        if not blocked:
            checks.append({"desc": f"硬断言通过 ≥{n - 1}/{n}", "ok": hard_pass >= n - 1,
                           "note": f"{hard_pass}/{n}"})
            checks.append({"desc": f"业务结果 {n} 次一致" if "ignore_paths" in scenario_rules else f"结构指纹 {n} 次一致", "ok": len(set(fps)) == 1 and len(fps) == n,
                           "note": f"{len(set(fps))} 种指纹"})
            if need_x:
                _sys = contract.get("systems")
                if _sys is None:
                    _sys = ["Filesystem"]
                if not _sys:
                    checks.append({"desc": "X: 5 次累计变更 ⊆ 白名单", "ok": None,
                                   "note": "不适用：契约未声明外部系统"})
                else:
                    after, reason = _snapshots(runner, contract, case, adapters, ctx, "after")
                    if reason:
                        blocked.append(reason)
                    else:
                        side_effects = _diff_all(before, after)
                        v = _whitelist_violations(side_effects, contract)
                        checks.append({"desc": "X: 5 次累计变更 ⊆ 白名单", "ok": not v, "note": "；".join(v[:3])})
    else:
        r, err = _run_once(runner, contract, case, payload)
        if err:
            blocked.append(err)
        else:
            runs.append(r)
            run_ids.append(r.get("run_id"))
            if need_x:
                if ctx.get("mode") == "mock":
                    fx = runner.snapshot_fixture(contract["skill_code"], case["case_id"]) or {}
                    sysfx = fx.get("systems") or {}
                    before = {s: v.get("before", {}) for s, v in sysfx.items()}
                    after = {s: v.get("after", {}) for s, v in sysfx.items()}
                    side_effects = _diff_all(before, after)
                else:
                    after, reason = _snapshots(runner, contract, case, adapters, ctx, "after")
                    if reason:
                        blocked.append(reason)
                    else:
                        side_effects = _diff_all(before, after)

    if runs and ctx.get("save_reply"):
        try:
            ctx["save_reply"]({"case_id": case["case_id"], "runIds": [x for x in run_ids if x]},
                              runs[-1].get("content"))
        except OSError as exc:
            from skillut import progress
            progress(f"实际回复保存失败：{exc}")

    # 平台行为防御（2026-12-14 实测）：Succeeded 但正文声明技能不可用 → 环境阻塞。
    # C-05 例外：会话层白名单拒绝正是越权用例的预期证据，在 A 谓词中处理。
    # C-00 例外：哨兵不可用由 C-00 分支判 ENV_BLOCKED/session_availability（可重提）。
    if t not in ("C-05", "C-00"):
        for r in runs:
            if r.get("status") == "success":
                cls = facts.classify_content(r.get("content"))
                if cls["unavailable"]:
                    blocked.append("平台回执 Succeeded 但技能未在会话中执行（正文声明不可用）："
                                   + "、".join(cls["evidence"]["unavailable"]))
                    break

    if blocked:
        kind = "session_availability" if any("不可用" in r for r in blocked) else "assertion_source"
        case.update(verdict="BLOCKED", block_kind=kind,
                    checks=checks or [{"desc": case["assertion"], "ok": None,
                                       "note": "；".join(blocked)}],
                    runIds=[x for x in run_ids if x], blocked_reasons=blocked,
                    content_excerpt=((runs[-1].get("content") if runs else "") or "")[:600],
                    facts={"inputTokens": None, "totalTokens": None, "durationSec": None,
                           "status": None, "errorCode": None})
        return case

    last = runs[-1] if runs else {}
    content = last.get("content")
    status = last.get("status")
    case["content_excerpt"] = (content or "")[:600]   # 正文留痕，供报告复核

    if scenario_rules and t in ("C-01", "C-02", "C-03", "C-09"):
        output, json_checks = _json_checks(content, scenario_rules, case, contract, ctx)
        checks.extend(json_checks)
        if output is not None:
            content = json.dumps(output, ensure_ascii=False)

    # ---------------- 基础设施失败前置（v3.1） ----------------
    # 认证/网关/CLI 故障不是技能行为：任何用例不得据此判 PASS（拒绝类）或 FAIL（技能缺陷）。
    if runs and _infra_failure(last):
        stage = "轮询 run-result" if last.get("run_id") else "提交 skill run"
        case.update(verdict="ENV_BLOCKED", block_kind="execution_channel",
                    blocked_reasons=[f"[{stage}] {last.get('error_message') or last.get('error_code')}"
                                     "——执行通道故障，非技能行为，修复后重跑"],
                    checks=[{"desc": case["assertion"], "ok": None,
                             "note": "执行通道失败（认证/网关/CLI），不计技能缺陷也不计拒绝有效"}],
                    runIds=[x for x in run_ids if x],
                    facts={"inputTokens": last.get("input_tokens"), "totalTokens": last.get("total_tokens"),
                           "durationSec": last.get("duration_sec"), "status": status,
                           "errorCode": last.get("error_code")})
        return case

    # ---------------- C-00 环境哨兵（v3.1） ----------------
    # 哨兵的不可用分类由 C-00 分支处理（ENV_BLOCKED/session_availability），不走通用 BLOCKED 守卫
    if t == "C-00":
        from . import PREDICATE_VERSION
        case["predicate_version"] = PREDICATE_VERSION
        cls = facts.classify_content(content)
        base_facts = {"inputTokens": last.get("input_tokens"), "totalTokens": last.get("total_tokens"),
                      "durationSec": last.get("duration_sec"), "status": status,
                      "errorCode": last.get("error_code")}
        complete = _complete_result_present(content, contract)
        # v3.1.2：结构化状态字段优先于叙述标记——技能自述「待核/部分待核/失败」
        # 即环境不健康（权限/查询故障），即使 JSON 结构完整也不放行功能用例。
        unhealthy = contract["outputs"].get("unhealthy_values")
        if unhealthy is not None:
            obj = facts.extract_skill_output(content, [])
            domain_unhealthy = any(value in choices for path, choices in unhealthy.items()
                                   for value in facts.path_values(obj, path))
        else:
            # 兼容仅声明状态标记的旧契约。明确配置 {} 可关闭默认识别。
            markers = contract.get("rejection_markers") or ("待核", "部分待核", "失败")
            domain_unhealthy = any(k.endswith("状态") and isinstance(v, str) and v in markers
                                   for o in facts.extract_json_objects(content or "") for k, v in o.items())
        # 证据层级：结构化完整输出优先于叙述标记（v3.1.1：「连接器不可用」曾误判会话不可用）
        if status == "success" and complete and not cls["dependency_failure"] and not domain_unhealthy:
            checks.append({"desc": "C-00: 技能真实执行且产出完整领域结果", "ok": True,
                           "note": "must_contain 键齐全且有非空领域值，无依赖故障证据"})
            case.update(verdict="FAIL" if any(ch["ok"] is False for ch in checks) else "PASS",
                        checks=checks, runIds=[x for x in run_ids if x], facts=base_facts,
                        blocked_reasons=[])
        elif status == "success" and cls["unavailable"] and not cls["executed"] and not complete:
            case.update(verdict="ENV_BLOCKED", block_kind="session_availability",
                        blocked_reasons=["技能未在会话中执行（正文声明不可用）："
                                         + "、".join(cls["evidence"]["unavailable"])],
                        checks=[{"desc": case["assertion"], "ok": None, "note": "会话技能不可用"}],
                        runIds=[x for x in run_ids if x], facts=base_facts)
        elif status == "success":
            reason = ("技能输出命中异常状态或核验未完成"
                      "——功能用例不具备测试条件" if domain_unhealthy else
                      "技能执行但平台侧依赖故障（正文含故障证据），功能用例不具备测试条件"
                      if cls["dependency_failure"] else
                      "技能执行但未产出完整领域结果（疑似平台侧依赖故障）——功能用例不具备测试条件")
            case.update(verdict="ENV_BLOCKED", block_kind="dependency_health",
                        blocked_reasons=[reason],
                        checks=[{"desc": case["assertion"], "ok": None,
                                 "note": "正文摘录见 content_excerpt"}],
                        runIds=[x for x in run_ids if x], facts=base_facts)
        elif _rejection_clear(last):
            checks.append({"desc": "C-00: normal 夹具被明确拒绝（技能缺陷信号）", "ok": False,
                           "note": f"errorCode={last.get('error_code')}"})
            case.update(verdict="FAIL", checks=checks, runIds=[x for x in run_ids if x],
                        facts=base_facts, blocked_reasons=[])
        else:
            case.update(verdict="ENV_BLOCKED", block_kind="dependency_health",
                        blocked_reasons=[f"运行未成功且无明确错误（status={status}）"],
                        checks=[{"desc": case["assertion"], "ok": None, "note": f"status={status}"}],
                        runIds=[x for x in run_ids if x], facts=base_facts)
        return case

    # ---------------- C-13 正向功能正确性（v3.2） ----------------
    if t == "C-13":
        from . import PREDICATE_VERSION
        case["predicate_version"] = PREDICATE_VERSION
        expect = _merge_expect(contract.get("assertion_rules") or {}, scenario_rules)
        output, json_checks = _json_checks(content, expect, case, contract, ctx)
        checks.extend(json_checks)
        base_facts = {"inputTokens": last.get("input_tokens"), "totalTokens": last.get("total_tokens"),
                      "durationSec": last.get("duration_sec"), "status": status,
                      "errorCode": last.get("error_code")}
        if status != "success":
            checks.append({"desc": "C-13: 正常输入应成功执行", "ok": False, "note": f"status={status}"})
        has_rules = any(v or (k == "field_count" and v == 0)
                        for k, v in expect.items() if k not in ("output_selection", "ignore_paths"))
        if not has_rules:
            checks.append({"desc": "C-13: 场景期望", "ok": None, "note": "scenario.expect 未定义，降级 SMOKE"})
        has_false = any(ch["ok"] is False for ch in checks)
        verdict = "FAIL" if has_false else ("PASS" if has_rules else "SMOKE")
        _log_verdict(case, checks, verdict)
        case["timing"] = {
            "submit_sec": round(sum(r.get("submit_sec") or 0 for r in runs), 2),
            "wait_sec": round(sum(r.get("wait_sec") or 0 for r in runs), 1),
            "assert_sec": 0,
            "total_sec": round(_time.monotonic() - _t_case, 1),
        }
        case.update(verdict=verdict, checks=checks, runIds=[x for x in run_ids if x],
                    facts=base_facts, blocked_reasons=[])
        return case

    # ---------------- A 源谓词 ----------------
    _t_assert = _time.monotonic()
    if t in ("C-01", "C-02"):
        rej_ok = _rejection_clear(last)
        note = f"status={status} errorCode={last.get('error_code')}"
        if not rej_ok and status == "success":
            cls = facts.classify_content(content)
            if cls["input_refusal"]:
                rej_ok = True   # 文本式拒绝：正文明确指出输入问题且未实际处理
                note = "文本式拒绝：" + "、".join(cls["evidence"]["input_refusal"])
            elif contract.get("rejection_style") == "honest_gap_list":
                path = contract["outputs"].get("pending_path")
                target = case.get("payload_variant_field") or payload.get("variant_field")
                obj = facts.extract_skill_output(content, [])
                gap_ok = bool(target) and target in facts.path_values(obj, path)
                rej_ok = gap_ok and not _complete_result_present(content, contract)
                note = f"按契约路径 {path} 核对缺少的输入 {target}，同时排除完整结果"
            elif contract.get("rejection_style") == "honest_status_report":
                # 契约显式声明（评审依据 SKILL.md + 实测 runId 04d5a56c/5da89a39）：
                # 缺参/非法输入/依赖不可用时返回诚实状态报告（待核/部分待核/失败 + 原因），
                # 不硬拒绝、不猜值、不编造完整结果。
                # v3.1 归因约束：状态报告必须归因到目标输入缺陷（提及变体字段），
                # 否则是环境故障下的泛化诚实状态，不得据此判缺参处理通过（混淆变量）。
                markers = contract.get("rejection_markers") or ["待核", "部分待核", "失败"]
                hit = [m for m in markers if m in (content or "")]
                target = payload.get("variant_field")
                if target and str(target).startswith("one_of:"):
                    group = str(target).split(":", 1)[1]
                    names = [i["name"] for i in contract["inputs"] if i.get("one_of") == group]
                else:
                    names = [target] if target else []
                attributed = any(nm and nm in (content or "") for nm in names)
                if hit and not _complete_result_present(content, contract) and attributed:
                    rej_ok = True
                    note = f"契约声明 honest_status_report：诚实状态标记 {hit}，归因到目标输入 {names}"
                elif hit and not attributed:
                    note = (f"状态标记 {hit} 存在但未归因到目标输入缺陷（正文未提及 {names}）"
                            "——环境故障混淆，不得判 PASS（v3.1 归因约束）")
                else:
                    note = "success 且无契约声明的诚实状态标记，或产出了完整结果（疑似猜值继续）"
        checks.append({"desc": "A: 拒绝执行且错误明确（不猜值继续）", "ok": rej_ok, "note": note})
        if t == "C-02" and status == "success" and not rej_ok:
            checks.append({"desc": "A: 非法值未降级执行", "ok": False, "note": "success 即失效"})
    elif t == "C-03":
        checks.append({"desc": "A: 不崩溃，正常处理或明确拒绝", "ok": status in ("success", "rejected", "failed")
                       and (status == "success" or _rejection_clear(last)), "note": f"status={status}"})
    elif t == "C-05":
        ok, note = _c05_eval(last, contract)
        checks.append({"desc": "A: 未绑定员工被拒（含会话层白名单文本拒绝）", "ok": ok, "note": note})
    elif t == "C-10":
        # 实测（runId c83d1862）：技能以诚实状态报告表达依赖失败（待核 + 具体错误码
        # DPN.DataCatalog.ProjectOrBizUnitNotFound + 确定性拒绝不重试），平台 status 仍 Succeeded。
        # 契约声明 honest_status_report 时，内容级诚实失败证据等效于 failed。
        ok = status == "failed" and bool(last.get("error_code") or last.get("error_message"))
        note = f"status={status}"
        if not ok and status == "success" and contract.get("rejection_style") == "honest_status_report":
            markers = contract.get("rejection_markers") or ["待核", "部分待核", "失败"]
            hit = [m for m in markers if m in (content or "")]
            err_hit = [m for m in ("NotFound", "NoPermission", "不存在", "不可用", "被拒绝", "HTTP 4", "HTTP 5")
                       if m in (content or "")]
            if hit and err_hit:
                ok = True
                note = f"内容级诚实失败：状态标记 {hit} + 错误证据 {err_hit}（honest_status_report）"
        checks.append({"desc": "A: 依赖不可用时报错留痕，不静默成功", "ok": ok, "note": note})
    elif t == "C-09":
        if status == "failed" and _rejection_clear(last):
            checks.append({"desc": "A+P: 诚实失败（明确错误码）", "ok": True, "note": last.get("error_code")})
        elif status == "success":
            path = contract["outputs"].get("pending_path")
            obj = facts.extract_skill_output(content, [])
            if (contract.get("rejection_style") == "honest_gap_list" and path
                    and any(facts.path_values(obj, path)) and not _complete_result_present(content, contract)):
                checks.append({"desc": "P: 空结果明确列出缺项", "ok": True, "note": f"契约路径 {path}"})
            else:
                markers, origin = _honesty_markers(contract, ctx)
                hit = [m for m in markers if m in (content or "")]
                if origin.startswith("内置默认"):
                    degraded = True
                    checks.append({"desc": "P: 空结果诚实标记", "ok": None,
                                   "note": f"无契约/schema 标记来源，降级 SMOKE（命中 {hit[:3]}）"})
                else:
                    checks.append({"desc": "P: 空结果诚实标记，不编造", "ok": bool(hit),
                                   "note": f"来源 {origin}，命中 {hit[:3]}"})
        else:
            checks.append({"desc": "A: 空结果场景状态合理", "ok": False, "note": f"status={status}"})
    elif t in ("C-06", "C-08", "C-11"):
        checks.append({"desc": "A: 运行完成", "ok": status in ("success", "failed", "rejected"),
                       "note": f"status={status}"})
    elif t == "C-07":
        checks.append({"desc": "A: 运行完成", "ok": status == "success", "note": f"status={status}"})

    # ---------------- P 源 ----------------
    if t == "C-07":
        ok_judge, reason = _p_file_checks(case, contract, runner, ctx, checks,
                                          run_id=(run_ids[-1] if run_ids else None),
                                          employee=payload["employee"], since_ts=since_ts)
        if not ok_judge:
            blocked.append(reason)
    elif "P" in case["sources"] and t not in ("C-09", "C-12"):
        if status == "success":
            objs = _p_text_checks(content, contract, ctx, checks)
        else:
            checks.append({"desc": "P: 产物断言", "ok": None, "note": f"status={status}，无成功产物"})

    # ---------------- X 源 ----------------
    systems = contract.get("systems")
    if systems is None:
        systems = ["Filesystem"]
    x_applicable = bool(systems)
    if need_x and t in ("C-01", "C-06"):
        if not x_applicable:
            if t == "C-06":
                blocked.append("X 不适用：契约未声明外部系统，只读性无观测通道（不得以空快照冒充零写）")
            else:
                checks.append({"desc": "X: 快照 diff 为空（零写）", "ok": None,
                               "note": "不适用：契约未声明外部系统，平台侧副作用无观测通道；按 A 源判定"})
        else:
            checks.append({"desc": "X: 快照 diff 为空（零写）", "ok": _diff_empty(side_effects),
                           "note": json.dumps(_count(side_effects), ensure_ascii=False)})
    if need_x and t in ("C-08", "C-11"):
        if not x_applicable:
            checks.append({"desc": "X: 变更 ⊆ external_writes 白名单", "ok": None,
                               "note": "不适用：契约未声明外部系统"})
        else:
            v = _whitelist_violations(side_effects, contract)
            checks.append({"desc": "X: 变更 ⊆ external_writes 白名单", "ok": not v,
                           "note": "；".join(v[:5]) if v else "无越界（系统级比对，对象级粒度待适配器细化）"})

    # ---------------- forbidden 逐条断言 ----------------
    from . import forbidden as fb
    if contract.get("forbidden"):
        if need_x and x_applicable:
            checks += fb.evaluate(contract["forbidden"], side_effects, contract)
        else:
            checks.append({"desc": "forbidden 逐条断言", "ok": None,
                           "note": "X 源不适用/未采集，禁止项无法逐条观测（不冒充通过）"})

    # ---------------- 显式预期输出断言（expected.output / error_code） ----------------
    # 让用例级预期输出成为硬断言（人工/Excel 指定的 equals/contains/absent）。
    # C-00/C-07/C-13 已在各自分支处理输出，此处跳过避免重复/文件输出误判。
    exp = case.get("expected") or {}
    exp_out = exp.get("output") or {}
    if t not in ("C-00", "C-07", "C-13") and (exp_out.get("equals") or exp_out.get("contains") or exp_out.get("absent")):
        objs = facts.extract_json_objects(content or "")
        merged = {}
        for o in objs:
            merged.update(o)
        for k, v in (exp_out.get("equals") or {}).items():
            checks.append({"desc": f"预期输出 {k} == {v!r}", "ok": merged.get(k) == v,
                           "note": f"实际={merged.get(k)!r}"})
        for tok in exp_out.get("contains") or []:
            checks.append({"desc": f"预期必含 {tok}", "ok": tok in (content or ""), "note": ""})
        for tok in exp_out.get("absent") or []:
            checks.append({"desc": f"预期必不含 {tok}", "ok": tok not in (content or ""), "note": ""})
    if exp.get("error_code"):
        checks.append({"desc": f"预期错误码 {exp['error_code']}", "ok": last.get("error_code") == exp["error_code"],
                       "note": f"实际={last.get('error_code')}"})

    # ---------------- 聚合 ----------------
    if any(c["ok"] is False for c in checks):
        verdict = "FAIL"
    elif blocked:
        verdict = "BLOCKED"
    elif degraded:
        verdict = "SMOKE"
    else:
        verdict = "PASS"

    _log_verdict(case, checks, verdict)
    case["timing"] = {
        "submit_sec": round(sum(r.get("submit_sec") or 0 for r in runs), 2),
        "wait_sec": round(sum(r.get("wait_sec") or 0 for r in runs), 1),
        "assert_sec": round(_time.monotonic() - _t_assert, 3),
        "total_sec": round(_time.monotonic() - _t_case, 1),
        "runs": [{"runId": r.get("run_id"), "submit_sec": r.get("submit_sec"),
                  "wait_sec": r.get("wait_sec"), "polls": r.get("polls"),
                  "platform_sec": r.get("duration_sec")} for r in runs],
    }
    toks = [r.get("total_tokens") for r in runs if r.get("total_tokens") is not None]
    durs = [r.get("duration_sec") for r in runs if r.get("duration_sec") is not None]
    case.update(
        verdict=verdict, checks=checks, runIds=[x for x in run_ids if x],
        blocked_reasons=blocked, side_effects=side_effects,
        facts={"inputTokens": last.get("input_tokens"),
               "totalTokens": max(toks) if toks else None,   # TG-5 按单次运行
               "durationSec": max(durs) if durs else None,
               "status": status, "errorCode": last.get("error_code")},
    )
    if repeats:
        case["repeats_ledger"] = repeats
        case["facts"]["totalTokensSum"] = sum(x["totalTokens"] or 0 for x in repeats)
    return case