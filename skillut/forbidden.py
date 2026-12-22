# -*- coding: utf-8 -*-
"""forbidden 逐条断言规则引擎（方案 14.2 缺口补齐）。

把契约 forbidden 文本翻译成可机械判定的快照 diff 规则：
  - 含「删除」→ diff.deleted 必须为空
  - 含「生产/PROD」→ 快照变更不得落在生产标识（prod/PROD 键）
  - 含「非入参指定/白名单外」→ 变更系统 ⊆ external_writes
  - 其余（运行类/加密类/推断类）→ 快照不可观测，如实标 ok=None 并注明观测缺口
不猜测语义，只做字面关键词映射；不可观测的禁止项不冒充通过。
"""


def evaluate(forbidden_list, side_effects, contract):
    checks = []
    allowed = {w["system"] for w in contract.get("external_writes") or []}
    all_deleted = [o for d in (side_effects or {}).values() for o in (d.get("deleted") or [])]
    all_changed = {s: (d.get("created") or []) + (d.get("modified") or []) + (d.get("deleted") or [])
                   for s, d in (side_effects or {}).items()}
    for i, text in enumerate(forbidden_list or []):
        desc = f"forbidden[{i}]: {text[:50]}"
        if "删除" in text:
            checks.append({"desc": desc, "ok": not all_deleted,
                           "note": f"删除对象 {all_deleted[:5]}" if all_deleted else "无删除动作"})
        elif "生产" in text or "PROD" in text:
            prod = [f"{s}:{o}" for s, objs in all_changed.items() for o in objs
                    if "prod" in o.lower() and "dev_prod" not in o.lower()]
            checks.append({"desc": desc, "ok": not prod,
                           "note": f"生产标识变更 {prod[:5]}" if prod else "无生产标识变更"})
        elif "非入参指定" in text or "白名单" in text:
            out = [s for s, objs in all_changed.items() if objs and s not in allowed]
            checks.append({"desc": desc, "ok": not out,
                           "note": f"白名单外系统 {out}" if out else "变更均在白名单系统内"})
        elif ("创建" in text or "修改" in text) and contract.get("class") == "R":
            changed = [f"{s}:{o}" for s, objs in all_changed.items() for o in objs]
            checks.append({"desc": desc, "ok": not changed,
                           "note": f"只读技能出现变更 {changed[:5]}" if changed else "无任何变更"})
        else:
            checks.append({"desc": desc, "ok": None,
                           "note": "快照不可观测（运行/加密/推断类），需配置读回或人工评审覆盖"})
    return checks