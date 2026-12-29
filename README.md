# Skill 单元测试平台（skill_ut）

WinNexO 平台技能单元测试：**CLI + Web + HTTP API 三入口**，契约驱动框架，SQLite 轻量存储，服务端渲染报告。默认经**普通会话通道**执行（平台可见真会话），判定基于技能输出结果。

## 自动并行执行与重试

在「技能详情」或「执行测试」中点击「执行选中用例」，系统会按「环境配置 → 用例并发」的设置自动并行执行。所有批次和重试默认共用 **3 个并发名额**。例如，选中 5 条互不冲突的用例且名额都空闲时，前 3 条立即启动，任一条结束后自动补上第 4 条。报告仍按原顺序展示。调高上限会立即启用新增名额，调低上限不会中断已启动的任务。

在「执行记录 → 查看 → 用例进度」中，点击等待中用例的「执行」可让它优先获得下一个可用名额。该用例沿用本批次的执行器和授权，只执行一次。「取消优先」会让它回到原排队位置。正在执行的用例可以单独停止，结束并产生结果后才显示「重试」。

目标表、任务、工单或 Git 分支相同的写操作会排队，其他独立用例可以先运行。无法识别写入目标或需要系统级快照时，同一系统的写操作串行执行。将鼠标移到「优先排队」或「待重试」可查看原因。

重试在原批次结束后启动，写类用例重试需逐条确认授权。取得判定后，平台在原记录中更新对应结果和报告。可单独停止重试或取消排队。重试停止、异常或没有取得判定时保留原结果。

API 可向 `POST /api/executions/<id>/run-case` 提交 `{"case_id":"C-13#2"}`，仅接受本批次内尚未运行的完整用例编号。向 `POST /api/executions/<id>/stop` 提交 `{"case_id":"C-13#2","queued_only":true}` 可取消优先排队，若用例已经开始则返回 HTTP 409，保留运行中的任务。

队列、停止信号和写入冲突检查由单个 Web 进程管理。使用 Gunicorn 时请采用单进程多线程部署，参见 Dockerfile。

## 断点继续

在「执行记录 → 查看」中，核对保留数量和起始用例，点击「断点继续」并确认。任务会沿用原执行编号和通道，保留已有的真实判定（包括断言失败），完成后更新原报告。也可调用 `POST /api/executions/<id>/resume` 并发送 JSON `{"confirm": true}`。

- 发送失败、会话轮询超时或连续三次查询失败时，任务自动暂停。网络恢复后，已有会话编号的请求会继续查询，未取得编号的请求会重新发送。旧版记录中误判为失败的 `SEND_FAIL` 也可恢复。
- 服务重启后可继续未完成的用例。「停止全部」后继续会重新提交已停止的用例，单独停止并已跳过的用例不会因后续断网而重跑。
- 仅支持未授权写入的 R/G 类真实执行。技能版本、契约或原用例发生变化时需重新发起测试。

## 停止执行

在「执行记录」中选择「查看」，在「用例进度」中点击正在运行的用例旁的「停止用例」，其余用例继续按原规则调度。停止环境哨兵 C-00 后，依赖它的用例仍受门控。列表和详情页的「停止全部」仅作用于选中的执行记录，保留已完成结果，停止当前用例并跳过剩余用例。停止的用例按 SKIP 记录，不计入通过率。

普通会话通道会调用 `winnexo chat-session stop`。提交中的请求需等待返回会话编号，远端停止未确认时请检查执行日志和会话。旧版 skill run 通道只能停止本地等待和后续调度。停止操作不会撤回已产生的外部变更。

## 技能版本

仓库内的业务技能在 `SKILL.md` 开头的 YAML 中独立声明版本。新技能从 `v1.0` 开始，提交前按[仓库规则](../../AGENTS.md)运行脚本递增版本。

```yaml
metadata:
  version: 'v1.0'
```

工具优先读取顶层 `version`，其次读取 `metadata.version`。优先使用导入的目录或 ZIP，找不到时按技能编码依次查找工具目录下的 `skills/`、`../skills/` 和 `../../skill/`。找到文件但未声明版本时显示「未记录」，找不到文件时沿用已有契约版本字段 `skill_version`。刷新列表和生成新报告时重新读取，历史报告和 `contract_version` 保持不变。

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

在项目根目录使用 Python 3.10 或以上版本。macOS / Linux 示例：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 2. 启动 Web

本地 CLI 默认使用 `~/.skillut/data/skillut.db`，可通过 `SKILLUT_HOME` 更换数据目录。连接 PostgreSQL 时，请在创建用户和启动前设置相同的 `DATABASE_URL`。首次使用没有账户时，先创建管理员，按提示输入密码。

```bash
python -m skillut user create --username admin --admin
./start_web.sh  # 或 python -m skillut serve --port 8765
```

访问 http://127.0.0.1:8765 登录，在**环境配置**填写 winnexo 凭证，再测试连接、导入技能并执行用例。

### 3. CLI / 远程驱动
```bash
python -m skillut skills list                          # 本地直连 DB
python -m skillut --server http://127.0.0.1:8765 exec --skill 1 --case C-13#0 --mode execute   # 远程启动+跟随进度
python -m skillut --server http://127.0.0.1:8765 executions list
python -m skillut --server http://127.0.0.1:8765 executions report --id 1 --out report.html
```

写类技能（W/C/O）真实执行另需 `--allow-write` + 测试空间；未评审契约禁止真实执行。

生成 DEV 方案执行用例时，请先核对[串行执行顺序和资源隔离要求](docs/测试用例数据/DEV方案执行_串行用例生成规则.md)。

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
