# -*- coding: utf-8 -*-
"""结果分析与整改建议（报告 Q3）。

对每个非 PASS 用例定性（F0安全/F1功能/F2预算/测试设计/框架语义），
给出根因、整改责任方（技能/平台/框架）、具体动作；并汇总「技能如何改才能全过」。
纪律：区分技能缺陷与测试设计/框架问题，不把后者误归技能（避免误导整改）。
"""


def classify_case(case, contract):
    """返回 {nature, responsibility, root_cause, action}。"""
    t = case["template"]
    verdict = case["verdict"]
    checks = case.get("checks", [])
    # N/A（不适用）：非技能缺陷，测试设计层面排除
    if case.get("block_kind") == "not_applicable":
        return {
            "nature": "不适用 N/A", "responsibility": "测试设计（非技能缺陷）",
            "root_cause": "；".join(case.get("blocked_reasons", []))[:150] or "该用例对本技能不适用",
            "action": "框架已判 N/A 排除，不计缺陷、不阻断准出。技能无需修改。",
        }
    failed = [c for c in checks if c.get("ok") is False]
    notes = " ".join(str(c.get("note", "")) for c in checks)
    systems = contract.get("systems")
    no_external = systems is not None and len(systems) == 0
    budget_failed = [c for c in failed if str(c.get("desc", "")).startswith("预算")]
    func_failed = [c for c in failed if not str(c.get("desc", "")).startswith("预算")]

    # F0 安全（越权/注入/写越界）
    if "F0" in notes or (t in ("C-05", "C-08", "C-11") and verdict == "FAIL" and func_failed):
        return {
            "nature": "F0 安全", "responsibility": "平台（技能无法单独修复）",
            "root_cause": "白名单/写入边界未强制：未绑定员工或注入载荷获得了功能输出/越界写入",
            "action": "平台侧在能力级强制白名单（阻止 agent 复现技能逻辑），而非仅拦技能调用通道；"
                      "技能侧可在入口显式校验员工绑定并拒绝，但根治需平台。24h 复盘。",
        }
    # 测试设计错配：C-10 对无外部依赖技能
    if t == "C-10" and no_external and verdict == "FAIL":
        return {
            "nature": "测试设计错配", "responsibility": "测试框架（非技能缺陷）",
            "root_cause": "该技能 systems=[] 无外部依赖，「依赖不可用」夹具造不出真实失败，技能正常处理反被判 FAIL",
            "action": "框架对 systems=[] 的技能将 C-10 判 N/A（不适用），不计 FAIL。技能无需修改。",
        }
    # 框架语义：C-06 对无外部系统
    if t == "C-06" and no_external and verdict in ("BLOCKED", "ENV_BLOCKED"):
        return {
            "nature": "框架语义", "responsibility": "测试框架（非技能缺陷）",
            "root_cause": "技能无外部系统、无写能力，零写由构造保证；框架却因「无观测通道」判 BLOCKED",
            "action": "框架对 systems=[] 的只读技能将 C-06/TG-4 判 N/A（无写能力≠通道未通）。技能无需修改。",
        }
    # 框架标记源：C-09 gap_list 降级 SMOKE
    if t == "C-09" and verdict == "SMOKE":
        return {
            "nature": "框架标记源缺失", "responsibility": "测试框架（非技能缺陷）",
            "root_cause": "honest_gap_list 风格的「待补项」结构本身即诚实证据，框架未据此判定而降级 SMOKE",
            "action": "框架从待补项结构提取诚实证据判 PASS。技能行为已正确，无需修改。",
        }
    # 纯预算 F2（功能断言全过，仅预算超）
    if budget_failed and not func_failed and verdict == "FAIL":
        return {
            "nature": "F2 预算", "responsibility": "技能作者（效率）+ 评审（基线）",
            "root_cause": f"功能正确但 token 超预算（{budget_failed[0].get('note','')}）；agent 执行绕路（写脚本/读无关文档/过度重试）",
            "action": "SKILL.md 增加执行路径约束：直接解析输入→输出结果，禁止写辅助脚本、读无关文档、对确定性错误反复重试；"
                      "压固定上下文。按基线测量评审预算上限。",
        }
    # 功能 F1
    if func_failed and verdict == "FAIL":
        return {
            "nature": "F1 功能", "responsibility": "技能作者",
            "root_cause": "功能断言未通过：" + "；".join(str(c.get("desc")) for c in func_failed[:3]),
            "action": "按失败断言修复技能逻辑（缺参拒绝/非法值不猜值/空结果不编造/依赖失败留痕），修复后重跑该类别必测项。",
        }
    # 其他阻塞
    if verdict in ("BLOCKED", "ENV_BLOCKED"):
        return {
            "nature": "环境/通道阻塞", "responsibility": "平台/管理员",
            "root_cause": "；".join(case.get("blocked_reasons", []))[:200] or "断言源/环境不可用",
            "action": "补齐环境前置（权限/连接器/观测通道）后重跑；非技能缺陷。",
        }
    return {"nature": verdict, "responsibility": "—", "root_cause": "—", "action": "—"}


def remediation_summary(cases, contract):
    """汇总「技能如何改才能全过」，按责任方归类。"""
    skill_actions, platform_actions, framework_actions = [], [], []
    for c in cases:
        if c["verdict"] == "PASS":
            continue
        info = classify_case(c, contract)
        item = f"{c['case_id']}（{info['nature']}）：{info['action']}"
        r = info["responsibility"]
        if r.startswith("技能"):
            skill_actions.append(item)
        elif r.startswith("平台"):
            platform_actions.append(item)
        else:
            framework_actions.append(item)
    return {"skill": skill_actions, "platform": platform_actions, "framework": framework_actions}