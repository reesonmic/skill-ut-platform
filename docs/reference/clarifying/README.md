# 参考实现 · clarifying（满足设计规范）

本目录是《Skill 开发指南》的端到端参考实现，展示一个**满足设计规范、经得起强断言**的 skill 如何设计。

## 文件
- `SKILL.md` — 六节符合结构规范的重设计提示词。
- `contract.yaml` — 完整契约 + assertion_rules + 强断言场景。
- `requirement-result.schema.json` — required 键强制（含 源系统）。

## 如何满足设计规范（对照实测缺陷的纠正）

| 实测缺陷 | 规范 | 本实现的纠正 |
|---|---|---|
| 源系统键缺失（#36 FAIL） | 规范1 契约化 | 节5 required 键含 源系统 + schema required 强制 + Step1 系统清单匹配规则 → 每次必出 |
| chat_feedback 待补项=[] 漏列 | 规范2 诚实性 | 节3 Step2 待补项 **checklist 逐项判定**（合并键/历史数据量独立条件）→ 不漏列 |
| 字段保护说明措辞漂移 | 规范1 事实/措辞分离 | 节5 明确 字段保护说明 为描述键（不精确断言）；加密硬事实由 AS400.加密字段 列表断言 |
| 拒绝叙述但实际产出 | 规范5 真实拒绝 | 节4 多源表**硬中断**：只返回错误码，不返回字段结果 |
| 业务事实漂移 | 规范3 确定性 | Step1 字段/加密/源系统用**确定规则**（加密=扫描加密说明列），LLM 限定编排措辞 |

## 如何过强断言
- **C-13 DRULDTA**：equals 16 键（含 源系统=AS400、AS400.加密字段=[4字段]）+ field_count=29 + fields 集合 → 业务事实全确定，PASS。
- **C-13 chat_feedback**：equals（源系统=AI助手 等）+ contains[合并键,历史数据量] + field_count=7 → 待补项完整，PASS。
- **C-12 稳定性 N=5**：业务事实规则化 → ≥4/5 一致。
- **absent[null]**（assertion_rules）：禁 null 占位，适用所有用例。

## 设计→测试闭环
1. 用本契约导入平台 → 生成 C-01~C-13 用例。
2. 导入真实场景（DRULDTA/chat_feedback 回执）→ C-13 强断言。
3. chat 通道跑 → 若 FAIL 按上表定位修哪节。
4. 修设计（非放宽断言）→ 重跑至 PASS。

> 本实现是骨架示范；实际部署需补全 assets 示例与 scripts 确定性逻辑（加密识别/字段映射脚本）。