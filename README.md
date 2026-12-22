# Skill 单元测试平台（skill_ut）

WinNexO 平台技能单元测试：**CLI + Web + HTTP API 三入口**，契约驱动框架，SQLite 轻量存储，服务端渲染报告。默认经**普通会话通道**执行（平台可见真会话），判定基于技能输出结果。

## 文档索引（docs/）

| 文档 | 用途 |
|---|---|
| `Skill单元测试方案_精简版.html` | **关键结论速览**（推荐先读） |
| `Skill单元测试通用方案_v3.3.html` | 完整方法论 |
| `断言规则规范.md` | 断言判定标准（通用明确无歧义） |
| `Skill设计规范_从单元测试反推.html/.md` | skill 设计原则（验收端） |
| `Skill开发指南_落地.html/.md` | skill 开发指南（怎么写，含模板/参考实现） |
| `Skill单元测试平台使用说明.md` | 平台操作手册 |
| `templates/` | 可填充模板（SKILL.md / 契约 / 输出 schema） |
| `reference/clarifying/` | 端到端参考实现 |
| `deploy/办公电脑部署说明.md` | 部署指南 |

## 架构（三入口共用服务层）

```
入口层    CLI（python -m skillut）  +  Web（Flask 服务端渲染）  +  HTTP API（/api/*）
              └──────────────────────┬──────────────────────┘
服务层    skillut/core/service.py（唯一业务逻辑）+ jobs.py（后台执行）+ store.py（SQLite）
引擎层    harness.py（契约校验/展开/口径/门禁）+ judge/runner/facts/adapters（测试引擎）
执行通道  ChatRunner（默认，异步会话）/ CliRunner（skill run）/ MockRunner（回放）
存储      运行态独立于代码目录：$SKILLUT_HOME/data/skillut.db（默认 ~/.skillut）
```

**代码态 / 运行态分离**：
- **代码态（开发态）**＝本目录：代码 + 模板 + 契约 + 技能包 + 夹具 + 文档，可整体分发，运行时**不写入**。
- **运行态**＝`SKILLUT_HOME`（默认 `~/.skillut`）：`data/`（SQLite 含凭证 + 上传包 + doctor.json）+ `runs/`（执行结果/报告）。运行时自动创建，不随包分发。
- 自定义运行态位置：设环境变量 `SKILLUT_HOME=/your/runtime/path`。

三入口全量功能：技能导入/解析、用例上传(Excel/JSON)/修改/删除、执行测试、执行记录、报告查看、环境自检。

## 目录结构

```
skill_ut/
├── harness.py / render_report.py        # 引擎与报告渲染
├── skillut/                             # 平台包
│   ├── core/   (store/service/jobs)     #   服务层 + SQLite + 后台任务
│   ├── web/    (app.py + api.py + templates/)  # Web + HTTP API
│   ├── cli.py / client.py               #   CLI + 平台 HTTP 客户端
│   ├── runner.py                        #   执行通道（Chat/Cli/Mock）
│   └── judge/facts/inputs/parser/...    #   测试引擎模块
├── common_cases.yaml                    # 用例模板（11 条 skill 实现）
├── contract_template.yaml               # 契约模板
├── report_template.html / index_template.html  # 报告模板
├── contracts/                           # 契约（迁移源，DB 为运行事实源）
├── skills/                              # 被测对象：8 个技能包
├── fixtures/                            # mock_runs/ + runner_profiles/
├── docs/                                # 文档（见上索引）
├── deploy/                              # 部署说明
├── requirements.txt / pyproject.toml    # 依赖与打包
├── 启动Web.bat / start_web.sh           # 启动脚本
└── .gitignore
```

> 运行态（`data/` SQLite 含凭证、`runs/` 执行产物）落在 `SKILLUT_HOME`（默认 `~/.skillut`），**不在代码目录内**，不随包分发。

## 快速使用

### 1. 安装依赖
```bash
cd skill_ut
python -m pip install -r requirements.txt   # flask pyyaml openpyxl jsonschema
```

### 2. 启动 Web
```bash
python -m skillut serve --port 8765         # 或双击 启动Web.bat
```
浏览器 http://127.0.0.1:8765 → **环境配置**填 winnexo 凭证（binary/server_domain/user_token/tenant_id）→ 测试连接 → 导入技能 → 勾选用例执行。

### 3. CLI / 远程驱动
```bash
python -m skillut skills list                          # 本地直连 DB
python -m skillut --server http://127.0.0.1:8765 exec --skill 1 --case C-13#0 --mode execute   # 远程启动+跟随进度
python -m skillut --server http://127.0.0.1:8765 executions list
python -m skillut --server http://127.0.0.1:8765 executions report --id 1 --out report.html
```

写类技能（W/C/O）真实执行另需 `--allow-write` + 测试空间；未评审契约禁止真实执行。

## 核心纪律

- **只测 skill 实现**：平台测试（C-00/04/05）与不适用用例不纳入；token/耗时只记录不评价。
- **判定基于输出结果**：按 must_contain 识别技能输出 JSON（排除 agent 叙述），硬事实精确断言。
- **三层断言**：通用模板 + skill 特用（contract.assertion_rules）+ 用例期望（scenario.expect），后两层结构化表单可编辑。
- **判定类型**：PASS/FAIL/BLOCKED/ENV_BLOCKED/SKIP/SMOKE/PLAN；BLOCKED≠PASS，ENV_BLOCKED≠FAIL（环境故障非技能缺陷）。
- **门禁**：TG-1 必测全过 / TG-2 写入越界 0 / TG-3 编造 0 / TG-4 只读零写 / TG-6 契约合规。
- **不冒充**：无法观测绝不判 PASS；行为＞叙述；不为通过放宽断言；事实与措辞分离。
- **执行通道**：chat 默认（异步会话、提示词强制技能、思考过程实时日志、failed 即报+瞬时重试）；记录/日志/结果增量落库重启不丢。

## 环境注意

- winnexo 403 多为 **IP 白名单拦截**（出口 IP 未加白，非 token 问题）；稳定 VPN 出口或管理员加白。
- 平台只经 winnexo 交互，不本地跑 skill、不调 dataphin-mcp-cli。