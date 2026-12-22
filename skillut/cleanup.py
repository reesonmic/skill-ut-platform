# -*- coding: utf-8 -*-
"""测试数据清理钩子（方案 10.3/10.5）。

纪律：
  - 只清理 ut_ 前缀的本次新增对象，绝不动既有数据
  - 适配器无删除能力时生成清理计划并如实标「需人工清理」，不冒充已清理
  - 清理结果进报告（已清理 / 需人工清理 / 无删除入口 / 无需清理）
"""
import os


def run_cleanup(contract, side_effects, adapters=None, mode="execute"):
    strategy = contract["cleanup"]["strategy"]
    prefix = contract["cleanup"]["prefix"]
    result = {"strategy": strategy, "prefix": prefix, "actions": [], "residual": [],
              "status": "无需清理"}
    if strategy == "no_cleanup":
        return result
    if mode == "mock":
        result["status"] = "mock 回放无真实数据，无需清理"
        return result

    created = {}
    for sys_name, diff in (side_effects or {}).items():
        objs = [o for o in (diff.get("created") or []) if prefix in o]
        if objs:
            created[sys_name] = objs
    if not created:
        result["status"] = "已清理" if strategy != "no_cleanup" else "无需清理"
        result["actions"].append("本次无 ut_ 前缀新增对象")
        return result

    for sys_name, objs in created.items():
        ad = (adapters or {}).get(sys_name)
        if sys_name == "Filesystem" and ad is not None:
            for rel in objs:
                try:
                    os.remove(rel)
                    result["actions"].append(f"已删除 {rel}")
                except OSError as e:
                    result["residual"].append(f"{rel}: {e}")
        else:
            # 只读适配器不执行删除；生成计划交人工
            result["residual"] += [f"{sys_name}: {o}" for o in objs]
            result["actions"].append(f"{sys_name} 无自动删除能力，已生成清理计划")
    result["status"] = "需人工清理" if result["residual"] else "已清理"
    return result