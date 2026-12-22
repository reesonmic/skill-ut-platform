# 发布说明 · v1.0.0

发布日期：2026-12-18
首个正式发行版。WinNexO Skill 单元测试平台，契约驱动，CLI + Web + HTTP API 三入口。

## 核心能力
- **三入口**：CLI（`python -m skillut` / `skillut`）、Web 工作台（Flask 服务端渲染）、HTTP API（`/api/*`），共用 Service 与 SQLite。
- **执行通道**：默认 chat（SendAsyncChatMessage 异步会话，平台可见真会话，提示词强制指定技能，思考过程实时日志，failed 即报 + 瞬时重试）；可选 skill run / mock。
- **契约驱动用例**：11 条 skill 实现模板（C-01/02/03/06/07/08/09/10/11/12/13），按副作用五类（R/G/W/C/O）启用。
- **三层断言**：通用模板 + skill 特用（contract.assertion_rules）+ 用例期望（scenario.expect），后两层结构化表单可编辑。判定基于输出 JSON 硬事实（排除 agent 叙述）。
- **真实用例导入**：Excel 真实源表数据替换合成 C-13，通用结构化派生关键业务硬事实。
- **报告与门禁**：PASS/FAIL/BLOCKED/ENV_BLOCKED/SKIP/SMOKE/PLAN；TG-1/2/3/4/6 门禁；token 只记录不评价。
- **持久化**：记录/日志/结果增量落库重启不丢；孤儿运行态启动标记中断。
- **代码态/运行态分离**：代码目录可分发，运行态落 `SKILLUT_HOME`（默认 `~/.skillut`）。

## 配套文档（docs/）
- 方案精简版 / 通用方案 v3.3 / 断言规则规范
- Skill 设计规范（反推）/ 开发指南（落地，含模板 + 参考实现）
- 平台使用说明 / 部署说明

## 安装与启动
```bash
python -m pip install -r requirements.txt
python -m skillut serve --port 8765      # 或双击 启动Web.bat
```
浏览器 http://127.0.0.1:8765 → 环境配置填 winnexo 凭证 → 导入技能 → 执行。

## 运行环境
- Python 3.10+；依赖 flask / pyyaml / openpyxl / jsonschema。
- WinNexO CLI（winnexo）已安装；出口 IP 需在白名单（403 多为 IP 未加白，非 token）。

## 范围与纪律
- 只测 skill 实现；平台测试（C-00/04/05）与不适用用例不纳入；token 只记录。
- 不冒充 PASS；环境故障判 ENV_BLOCKED 非 FAIL；行为＞叙述；不为通过放宽断言。

## 安全
- 分发包**不含**数据库（user_token）、技能包真实凭证（secrets.json / git config.json）、运行产物。
- 接收方运行时自行配置凭证，数据落本地 `~/.skillut`。