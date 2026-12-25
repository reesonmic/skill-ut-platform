# 多机协作 Git 化存储方案

> 版本：v0.1（草案，待评审）
> 日期：2026-12-22
> 范围：在现有单机 Git 化存储（[运行态Git化存储方案](运行态Git化存储方案.md)）基础上，支持多台电脑连接同一产物仓库，实现 skill / 用例 / 报告的实时同步，并发写入不丢数据、不冲突。
> 状态：方案先行，确认后再改实现。

---

## 1. 现状评估（单机方案在多机场景下的缺陷）

当前单机 Git 化存储方案已实现"git 权威 + 本地 SQLite 缓存 + 终态同步"模型，但在多机并发场景下有 4 个硬伤：

| 问题 | 根因 | 多机后果 |
|---|---|---|
| **执行 ID 碰撞** | `exec_id` 是 SQLite 自增整数，两台机器各自的 id=3 是不同执行，但写入同一个 git 路径 `executions/demo-skill/3/` | 后推送的覆盖先推送的，报告丢失 |
| **index.json 重写冲突** | 每次操作 `rebuild_index()` 全量重写 `index.json`，两台机器并发推送必有冲突，rebase 取本地覆盖远端 | index 缺失另一方条目，`materialize` 漏数据 |
| **cases.yaml 单文件冲突** | 两个机器同时修改同一 skill 的用例列表，同一文件冲突时取本地（`--theirs`） | 一方的用例被静默丢弃 |
| **无自动拉取** | 只在启动时 pull 一次，运行时没有后台同步 | B 永远看不到 A 的新数据，直到手动操作或重启 |

---

## 2. 设计目标

1. **多机并发写入零冲突**：同一仓库可被多台机器同时推送，不同机器的执行、报告自动隔离，不互相覆盖。
2. **实时同步**：一台机器的变更（导入 skill、执行完成、修改用例）在另一台机器上可被感知，无需重启。
3. **数据合并智能**：用例变更有明确的合并规则（不是简单地取任一方）；契约冲突能被标记需要人工仲裁。
4. **不改现有主流程**：import / run_test / upload_cases 等业务方法签名不变，钩子内部适配。

---

## 3. 架构改动

### 3.1 机器标识

每台运行平台代码的电脑需要一个**全局唯一的机器 ID**，用于标识"谁写的"。

```python
# machine_id 解析优先级
SKILLUT_MACHINE_ID  >  hostname  >  UUID4 生成并持久化到本地 DB
```

- 环境变量 `SKILLUT_MACHINE_ID`：显式设置（推荐，如 `A-PC`、`B-PC`）。
- 自动：取 `platform.node()` 作为前缀（如 `DESKTOP-ABC`），若与其他机器无歧义即可用。
- 首次启动时生成 `UUID4` 并存入本地 DB `settings.machine_id`，保证稳定性。

### 3.2 执行 ID 改为全局唯一

```
当前：exec_id = SQLite 自增整数（如 1, 2, 3）
改为：exec_id = "{machine_id}-{local_seq}"（如 "A-PC-0003"）
```

- `machine_id` 保证跨机唯一（前缀不同）。
- `local_seq` 继续用自增整数，保证单机内有序。
- git 路径变为 `executions/<skill_code>/<machine_id>-<seq>/`，**天然互斥，永不碰撞**。

**影响**：
- `store.executions.id` 列类型从 `INTEGER PRIMARY KEY AUTOINCREMENT` 改为 `TEXT PRIMARY KEY`。
- `create_execution()` 返回值从整数变为字符串。
- 前端 URL 中 `exec_id` 参数从 `<int>` 改为 `<string>`（Flask 路由 `/<int:exec_id>` → `/<string:exec_id>`，兼容已存链接需重定向）。
- **迁移**：已有整数 id 统一加前缀 `local-`，如 `1` → `local-0001`。

### 3.3 index.json 改为派生

```
当前：每次操作 rebuild_index() 全量重写 index.json
改为：删除 index.json，materialize 时直接从目录结构推导
```

物料化时遍历：
- `skills/<code>/meta.json` → 重建 skills 表
- `skills/<code>/cases.yaml` → 重建 test_cases 表
- `executions/<code>/<exec_id>/meta.json` → 重建 executions 表

**好处**：彻底消除 index.json 并发冲突；读路径变慢（需要遍历文件）但可接受（启动时一次，目录通常 < 100 个技能）。

**trade-off**：没有全局列表缓存。可选方案——写一个简单的 `index.db.json` 放入 git（很少冲突），并在冲突时自动重建。建议先不加，测实际性能后再看。

### 3.4 后台自动拉取

```python
# 新增 skillut/core/sync_watcher.py
class SyncWatcher(threading.Thread):
    def __init__(self, service, interval=60):
        """每 interval 秒 git pull + materialize 新数据。"""
        ...
    def run(self):
        while self._running:
            self._do_sync()   # git pull → materialize（仅新增，Upsert 语义不删本地）
            time.sleep(self.interval)
```

- `create_app()` 启动时启动一个后台线程。
- 默认间隔 60 秒（可通过环境变量 `SKILLUT_GIT_SYNC_INTERVAL` 调整）。
- **写保护**：`_do_sync()` 在获取 git 锁之后、pull 之前检查是否有本地未推送数据（`_pending > 0`），有则先推送再 pull。
- 失败降级：网络问题不崩溃，下个周期重试。
- 前端在状态 API 中暴露 `last_pull_at` 和 `next_pull_in_sec`，页面显示"上次同步：30 秒前"。

### 3.5 用例合并策略（cases.yaml）

用例变更按 **case_id** 做合并决策：

| 场景 | 规则 |
|---|---|
| A 新增用例 X，B 无操作 | X 保留 |
| A 删用例 Y，B 无操作 | Y 删除 |
| A 改用例 Z 的 name，B 改 Z 的 assertion | **合并**：name 取 A 版，assertion 取 B 版（逐字段 merge） |
| A 和 B 同时改 Z 的同一字段 | **B 赢**（后推送的覆盖先推送的），在日志中记录冲突警告 |
| A 和 B 各自新增了同 case_id 的用例 | 保留两个（改为不同 case_id，如 `C-01` 和 `C-01-conflict-B`） |

合并在 `materialize` 阶段自动执行：读到 workdir 中的 `cases.yaml` 时，与本地 DB 已有用例做 diff，按规则合并后写入。

**为什么不直接用 git 三级合并**：git 的三级合并是基于行级的，对 YAML 结构化数据不友好。逐 case_id 做业务级合并更准确。

### 3.6 契约文件冲突（contract.yaml）

`contract.yaml` 是人工编写的"可评审文档"（有 `reviewed: true` 字段），不应自动改。

- 推送时若检测到远端同文件有更新 → **不出自动冲突解决**，而是标记 `conflict_on: contract.yaml` 并**跳过推送该文件**。
- 启动 / pull 时若工作树里 `contract.yaml` 有冲突标记 → 在 Web 页面显示"契约文件有冲突，请手动解决"。
- 提供 API `GET /api/gitstore/conflicts` 列出当前冲突文件。

---

## 4. 数据流（多机）

```
机器 A                             产物仓库 (GitHub)                       机器 B
───────                            ────────────────                       ───────
执行测试完成
  → export_execution(A-PC-0005)
  → commit_push()
  → git push ──────────────────→   main 有新提交
                                                                    [SyncWatcher 60s 定时]
                                                                      ← git pull
                                                                      ← materialize
                                                                         → A 的执行 #5 出现
                                                                      Web 页面自动刷新
                                                                      (轮询 / SSE / 手动 F5)

机器 A 新增用例
  → cases.yaml 推送 ──────────→    main
                                                                    ← pull + 用例合并
                                                                      → 机器 B 上同技能列表更新
```

---

## 5. 代码改动清单

### 5.1 新增模块

| 文件 | 说明 |
|---|---|
| `skillut/core/sync_watcher.py` | 后台定时拉取线程（pull + materialize 增量） |
| `skillut/core/merge_cases.py` | 用例逐字段合并引擎 |

### 5.2 修改模块

| 文件 | 改动 |
|---|---|
| `skillut/core/store.py` | `executions.id` 从整数改为文本；`create_execution` 返回 `<mid>-<seq>`；新增 `get_setting`/`set_setting` 的 `machine_id` 读写 |
| `skillut/core/service.py` | `__init__` 确认 machine_id；`run_test` 终端用文本 id 调用 `publish_execution`；`materialize` 调用 cases 合并引擎 |
| `skillut/core/gitstore.py` | `export_execution` / `materialize` / `rebuild_index` 适配新路径；`_resolve_rebase` 对 contract.yaml 做保守处理（冲突时弹框） |
| `skillut/web/app.py` | `create_app` 启动 SyncWatcher；Web 路由 `<int:exec_id>` → `<string:exec_id>` |
| `skillut/web/api.py` | 同上适配；新增 `/api/gitstore/conflicts`；状态 API 加入同步信息 |
| `skillut/web/templates/*.html` | 执行链接从 `/executions/3` 改为 `/executions/A-PC-0003`；同步状态指示器 |
| `skillut/cli.py` | `executions` 子命令参数类型适配 |

### 5.3 迁移

- `store.__init__` 检测旧整数 id 执行记录，统一加前缀 `local-`。
- 首次启动自动执行。

---

## 6. 分期交付

### P1 — 零碰撞基础
- machine_id 注册与持久化
- exec_id 改为 `<machine_id>-<seq>`（store / web / gitstore 全链路适配）
- index.json 改为派生产物（materialize 从目录推导）
- 迁移现有整数 exec_id → `local-<id>`
- **验收**：两台机器（用不同 `SKILLUT_MACHINE_ID`）同时各跑一次执行，确认 git 路径无碰撞、物化后双方都能看到对方的报告。

### P2 — 智能合并 & 冲突标注
- cases.yaml 逐字段合并引擎 + materialize 集成
- contract.yaml 冲突检测 + API 暴露
- **验收**：A 改用例名字、B 改同一个用例的断言 `→` 合并后两者都在。A 和 B 同时改同一字段 `→` B 的值生效，日志有冲突告警。A 和 B 同时改契约 `→` 冲突被标记。

### P3 — 实时同步
- SyncWatcher 后台线程
- Web 同步状态指示器
- 环境变量 `SKILLUT_GIT_SYNC_INTERVAL`
- **验收**：A 上完成一次执行 `→` B 在 60 秒内自动出现该执行及报告。

---

## 7. 风险与缓解

| 风险 | 缓解 |
|---|---|
| `exec_id` 改为文本后，旧硬编码 `<int:exec_id>` 的链接可能 404 | 路由兼容两种格式；旧链接自动重定向 |
| 目录遍历 materialize 慢 | 实测技能数 < 100 时应 < 1s；若卡慢再加 `index.db.json` 缓存文件 |
| SyncWatcher pull 与本地写操作竞争 | 共用 gitstore 的 `_lock`；pull 在读锁、写在写锁 |
| 多机网络不同步（某台离线很久） | 恢复后 push 本地 pending 再 pull；如分叉太大可手动 reset |

---

## 8. 待确认项

1. **机器命名**：用环境变量 `SKILLUT_MACHINE_ID` 还是自动取 hostname？自动取在重名机器（如两台 `DESKTOP-ABC`）上有风险。建议强制要求环境变量或首次启动交互式输入。
2. **自动拉取间隔**：60 秒合适吗？还是 30 秒？间隔太短 git 操作频繁可能触发 GitHub 限流；太长体验差。
3. **contract.yaml 冲突行为**：当前方案是"不自动合，标记冲突"。是否接受？还是需要自动处理（如强制取一方）？
4. **报告/结果文件是否会过大**：多机递归推送可能导致 GitHub 仓库体积膨胀，需要定期归档/清理策略吗？
5. **是否需要在多机方案落地前先把当前单机 Git 化存储跑稳、修复现有问题**（如 token 配置页的测试连接按钮还未添加）？