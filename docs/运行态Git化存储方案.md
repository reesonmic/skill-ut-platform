# 运行态 Git 化存储方案

> 版本：v0.2（决策已确认，见 §12）
> 日期：2026-12-22
> 范围：把运行态"上传的 skill 包 / 测试用例 / 测试报告"从纯本地存储改为以 **Git 仓库为唯一权威存储** 管理。
> 状态：方案已确认，进入实现（P1 → P2 → P3，见 §11）。

---

## 1. 背景与现状（已证实）

当前运行态数据全部落在本地 `RUNTIME_HOME`（默认 `~/.skillut`，可用环境变量 `SKILLUT_HOME` 覆盖），权威来源是**本地 SQLite + 本地文件**，没有任何版本化/共享/异地备份能力。

| 产物 | 当前存储位置 | 证据 |
|---|---|---|
| 上传的 skill 包 | 文件落 `~/.skillut/data/skills/<文件名>`，DB 仅记 `package_path` | [web/app.py:71](../skillut/web/app.py)、[core/store.py:121](../skillut/core/store.py) |
| 测试用例 | SQLite `test_cases` 表（非文件） | [core/store.py:26](../skillut/core/store.py) |
| 测试报告 | SQLite `executions.report_html` 列 + `results_json` 列（非文件） | [core/store.py:43](../skillut/core/store.py) |
| 执行日志 | SQLite `execution_logs` 表 | [core/store.py:67](../skillut/core/store.py) |
| 环境配置 | SQLite `settings` 表（含 winnexo，**含 user_token**） | [core/store.py:63](../skillut/core/store.py) |

运行态路径常量唯一权威定义处：[core/service.py:21-30](../skillut/core/service.py)。

**已具备、可借鉴但不直接复用的能力**：被测技能 `skills/etl-managing-git-repositories/scripts/` 内有一套成熟的 Git 推送实现（`git_archive.py: archive()` 一次性推送文件清单并核验远端、`push_commits.py: push_commits()` 推送本地提交、HTTPS token 认证 `_auth_url`、登记表 `builtin_config.py`）。
> **决策：不在主运行态 `skillut/` 里 import 这套脚本。** 它是「被测技能」，主平台依赖它会造成两条线（平台开发 / 被测技能）耦合，违背"平台与被测对象分离"原则。我们**新写一个轻量 Git 客户端** `skillut/core/gitstore.py`，仅借鉴其 token 认证 URL 拼接思路。

---

## 2. 目标与非目标

### 2.1 目标
1. **Git 为唯一权威存储**：skill 包、用例、报告（含结果 JSON、执行日志、执行元信息）都作为 git-tracked 文件存在于**独立产物仓库**；任何产物都能从 git 完整重建，本地 DB 丢失可恢复。
2. **自动提交推送**：在每个「终态」动作后自动 `commit + push`，无需人工点按。
3. 本地 SQLite 降级为**运行态缓存/索引**，服务于快速查询、后台任务并发、执行期增量落库。

### 2.2 非目标（本期不做）
- 不把 SQLite `.db` 文件本身塞进 git（二进制、并发写、git 不友好）。
- 不改执行引擎 `harness.py` 的判定逻辑。
- 不做多用户协同编辑/合并冲突的图形化解决（只做 rebase 自动处理 + 冲突时以本地实体重导出兜底）。
- 不纳入被测技能的单测范畴——本方案属于**平台基础设施**，其测试与 skill 单元测试分开（见 §9）。

### 2.3 关键架构约束（来自既有踩坑，必须遵守）
- **执行期增量落库不能破坏**：长任务单轮 30–80 分钟，每跑完一条用例即写 DB，中断也保留 partial（`_persist_partial`，[core/service.py:57](../skillut/core/service.py)）。→ **执行过程中的增量写只落 DB，不触发 git**；git 提交只发生在**执行到达终态**时。杜绝碎提交与"执行中被 git 操作打断"。
- **不中断运行中任务**：git 同步不得杀掉/阻塞后台执行线程。→ 同步失败**降级**为"本地已存、待推送"，绝不让执行崩溃。
- **报错如实**：推送失败/冲突要在 UI 明确显示同步状态（pending/error），不能假装成功。

---

## 3. 存储模型：Git 权威 + 本地缓存 + 终态同步

```
                 ┌─────────────────────────────────────────┐
   启动 / 手动   │  独立产物仓库 (remote, HTTPS+token 或 SSH) │  ← 唯一权威
   pull ───────▶ │  skills/… executions/… index.json         │
                 └───────────────┬─────────────────────────┘
                                 │ clone/fetch/reset
                                 ▼
                 ┌─────────────────────────────────────────┐
                 │  RUNTIME_HOME/repo/  (持久本地工作树)     │
                 └───────────────┬─────────────────────────┘
             materialize(导入)   │   export(导出)
                                 ▼
                 ┌─────────────────────────────────────────┐
   Web/CLI 查询  │  本地 SQLite (~/.skillut/data/skillut.db) │  ← 运行态缓存/索引
   后台任务并发写 │  skills / test_cases / executions / logs  │
                 └─────────────────────────────────────────┘
```

- **读路径（启动/手动 pull）**：`git fetch + reset --hard origin/<branch>` 更新本地工作树 → `materialize()` 读 `index.json` 与各产物文件 → upsert 进 SQLite。DB 由此成为 git 的派生缓存。
- **写路径（终态）**：业务动作到达终态 → `export_*()` 把 DB 里该实体序列化成工作树文件 → `git add/commit` → `pull --rebase` → `push` → 远端校验。全过程在**单一 git 锁**下串行。
- **一致性口径**：git 里存的是"权威快照"；DB 是"当前工作态"。二者在终态点对齐。执行中途 DB 领先 git（partial 未推送）属正常，终态时补齐。

---

## 4. 产物仓库布局

```
<artifacts-repo>/
├── manifest.json                     # 仓库 schema 版本、生成时间（用于兼容演进）
├── index.json                        # 全量索引：skill 列表 + 每个 skill 的执行摘要，供快速物化/展示
├── skills/
│   └── <skill_code>/
│       ├── meta.json                 # skill 元信息：name/version/class/side_effect/package 相对路径/时间戳
│       ├── contract.yaml             # 契约（DB skills.contract_json 导出，YAML 便于 diff）
│       ├── cases.yaml                # 全部用例（ai + manual + excel），保留 origin 字段
│       └── package/                  # 上传的 skill 包原样目录树（若是压缩包则存原包 + 解包目录）
│           └── …
└── executions/
    └── <skill_code>/
        └── <exec_id>/
            ├── meta.json             # status/mode/metrics/gates/token_total/duration_total/started_at/finished_at/error
            ├── results.json          # 逐用例结果（DB executions.results_json）
            ├── report.html           # 渲染后的报告（DB executions.report_html）
            └── logs.txt              # 执行实时日志（execution_logs 按 seq 拼接）
```

**命名/编码约定**
- `skill_code`、`exec_id` 直接作路径段；对非法字符做安全清洗（沿用 `_safe` 白名单：字母数字 `-_`，其余转 `_`）。
- 所有 JSON/YAML `ensure_ascii=False`、UTF-8，便于中文 diff。
- `index.json` 结构：
  ```json
  {
    "schema": 1,
    "generated_at": "2026-12-22T15:00:00+08:00",
    "skills": [
      {"code": "etl-...", "name": "...", "version": "...", "class": "R",
       "executions": [{"exec_id": 12, "status": "done", "finished_at": "...",
                        "functional_pass_rate": 0.83, "gates": "MET"}]}
    ]
  }
  ```

**大文件注意**：`report.html` / `results.json` 可能较大且每轮执行都新增，仓库会持续增长。本期先原样存（可读、可 diff 优先）；预留 `manifest.json.schema` 演进位，后续可切 gzip 或 LFS（见 §10 风险）。

---

## 5. 代码改动清单（可落地）

### 5.1 新增模块 `skillut/core/gitstore.py`
轻量 Git 客户端（subprocess 直调 git，不依赖被测技能脚本）。

```python
class GitStore:
    def __init__(self, repo_url, workdir, branch="main", credential=None, enabled=True):
        # credential: (username, token) 或 None(走 SSH/系统凭据)
        ...
    # --- 仓库生命周期 ---
    def ensure_repo(self):        # 首次 clone；已存在则 fetch
    def pull(self):               # fetch + reset --hard origin/<branch>（读路径）
    # --- 写路径（终态调用，全部在 self._lock 下）---
    def commit_push(self, rel_paths, message):   # add 指定路径→commit→pull --rebase→push→远端校验
    def remove_paths(self, rel_paths, message):   # git rm → commit → push
    # --- 导出（DB/文件 → 工作树文件），返回受影响的相对路径列表 ---
    def export_skill(self, skill_row, package_src_dir): -> list[str]
    def export_cases(self, skill_code, case_rows):      -> list[str]
    def export_execution(self, exec_row, logs):         -> list[str]
    def rebuild_index(self):                            -> str   # 重算 index.json
    # --- 导入（工作树文件 → DB），读路径 ---
    def materialize(self, store):    # 遍历 index.json + 各产物 → upsert 进 SQLite
    # --- 认证 ---
    def _auth_url(self):             # HTTPS 时把 token 拼进 URL（借鉴 git_archive._auth_url，独立实现）
    def sync_status(self):           # {enabled, configured, last_push_at, last_error, pending}
```

要点：
- **单锁串行**：`self._lock = threading.Lock()`，所有写 git 的操作串行，避免后台任务与 Web 请求竞争工作树。
- **远端校验**：push 后 `git ls-remote` 比对 head，失败即报 `error`（借鉴 `push_commits` 的 `_push_verified` 思路）。
- **冲突处理**：`commit` 后 `pull --rebase`；若 rebase 冲突发生在本实体刚写出的路径上 → `checkout --theirs/--ours` 取本地重导出版本（本地对该实体权威），`rebase --continue`；无法自动解决则 `rebase --abort` + 标记 `sync_status.error`，保留本地 DB 数据待人工/下次重试。
- **凭据不入日志/回执**（沿用被测技能纪律）。

### 5.2 `skillut/core/service.py`
- 顶部按 §5.4 配置构造 `self.gitstore`（未配置则 `enabled=False`，全链路降级为纯本地）。
- 在**终态方法**末尾挂 export+push（失败不抛断主流程，只记 `sync_status`）：
  - `import_skill()` / `update_contract()` 完成后 → `export_skill` + `export_cases` + `rebuild_index` → `commit_push`。[service.py:79](../skillut/core/service.py)、[service.py:110](../skillut/core/service.py)
  - `upload_cases()` 完成后 → `export_cases` → `commit_push`。[service.py:154](../skillut/core/service.py)
  - `delete_skill()` 完成后 → `remove_paths(skills/<code>)` → `commit_push`。[service.py:107](../skillut/core/service.py)
  - `run_test()` 到达终态（`update_execution(status=...)` 之后，[service.py:258](../skillut/core/service.py)）→ `export_execution`（results/report/meta/logs）+ `rebuild_index` → `commit_push`。
    - **注意**：`_persist_partial`（执行中增量）**不挂** git，仅终态挂。
- 新增 `def sync_now(self, kind, id)`：供 Web「立即同步」按钮与重试调用。
- `Service.__init__` 启动时：若 `gitstore.enabled` → `ensure_repo()` + `pull()` + `materialize(self.store)`（在 `interrupt_stale_executions()` 之前，使 DB 与 git 对齐）。

### 5.3 `skillut/web/app.py` + `skillut/web/api.py`
- `create_app()` 启动流程加入 `materialize`（见上）。[web/app.py:14](../skillut/web/app.py)
- `skills_upload` 落盘逻辑保留（本地缓存），终态由 service 统一推送。[web/app.py:66](../skillut/web/app.py)
- 新增只读接口 `GET /api/gitstore/status` → `svc.gitstore.sync_status()`。
- 新增手动接口 `POST /api/gitstore/sync`（body: `{kind, id?}`）→ `svc.sync_now(...)`，用于失败重试/兜底。
- 配置页 `config.html` 增加 Git 仓库分区：仓库地址、分支、启用开关、token（写时只存引用，见 §5.5，不回显明文）、"测试连接/立即同步"按钮、当前同步状态徽标。

### 5.4 配置来源与优先级
Git 仓库配置（**非敏感**）存 DB `settings` 表 key=`gitstore`：`{enabled, repo_url, branch, workdir?}`。可被环境变量覆盖，优先级：
```
env(SKILLUT_GIT_REPO / SKILLUT_GIT_BRANCH / SKILLUT_GIT_ENABLED)
  > DB settings.gitstore
  > 默认(enabled=False)
```
沿用 `get_setting/set_setting`（[core/store.py:106](../skillut/core/store.py)），与 winnexo 配置同一套机制、同一配置页。

### 5.5 凭据（敏感）——绝不入产物仓库、绝不进代码仓库、绝不进日志
**仓库地址与 token 均做成运行态可配置**（用户 2026-12-22 明确要求），支持三种入口，优先级从高到低：

1. **Web 配置页**（`config.html` 新增 Git 分区）：填仓库 HTTPS 地址、分支、启用开关、token。
   - 仓库地址/分支/启用 → 写 DB `settings.gitstore`（非敏感）。
   - **token → 由配置接口写入受保护文件 `RUNTIME_HOME/git_credentials.json`，不写 DB、不回显明文**（页面只显示"已配置/未配置"）。
2. **环境变量**：`SKILLUT_GIT_REPO` / `SKILLUT_GIT_BRANCH` / `SKILLUT_GIT_ENABLED` / `SKILLUT_GIT_TOKEN`（覆盖 DB/文件，便于 CI 与临时切换）。
3. **受保护文件** `RUNTIME_HOME/git_credentials.json`：`{"username": "...", "token": "..."}`（在 `~/.skillut`，天然不在代码仓库内）。

token 解析优先级：`env SKILLUT_GIT_TOKEN` > `git_credentials.json`。仓库地址解析优先级见 §5.4。
- 若走 SSH（`repo_url` 以 `git@`/`ssh://` 开头）：不使用 token，依赖运行环境已配置的 SSH key。
- **纪律**：token 绝不入 DB、不入产物仓库、不入代码仓库、不进日志/回执/异常串（§9 测试项 7 强制校验）。区别于 winnexo 现状（其 user_token 进了 DB），git 不重蹈覆辙。

---

## 6. CLI 支持 `skillut gitstore`

在 [cli.py:286](../skillut/cli.py) 增子命令，便于运维与迁移：
```
skillut gitstore status              # 显示配置、最近推送、pending/error
skillut gitstore config --repo URL --branch main [--enable/--disable]
skillut gitstore pull                # 手动拉取并物化到本地 DB
skillut gitstore push                # 手动把本地 DB 全量导出并推送（兜底）
skillut gitstore bootstrap           # 一次性迁移：把现有本地 DB + data/skills 全量导出并首推
```

---

## 7. 数据流（改造后）

**上传 skill**
```
POST /skills/upload → 落 data/skills/(本地缓存) → import_skill()
  → upsert DB → sync_cases() → [终态] gitstore.export_skill+export_cases+rebuild_index
  → commit_push → 远端校验 → sync_status=ok
```
**执行测试**
```
POST /api/executions → jobs 后台线程 run_test()
  → 每条用例完成: _persist_partial() 写 DB（不碰 git）
  → 到达终态: update_execution(status) → [终态] gitstore.export_execution(results/report/meta/logs)
  → rebuild_index → commit_push → sync_status
```
**启动/换机**
```
create_app() → gitstore.ensure_repo() → pull() → materialize(store)
  → DB 从 git 重建 → interrupt_stale_executions() → 就绪
```

---

## 8. 迁移（现有本地数据 → 产物仓库）

一次性 `skillut gitstore bootstrap`：
1. 校验仓库可访问、工作树就绪。
2. 遍历现有 DB：每个 skill 导出 `meta/contract/cases/package`；每个 execution 导出 `meta/results/report/logs`。
3. `rebuild_index` → 单次 commit（message: `bootstrap: 迁移 N 个 skill / M 次执行`）→ push → 远端校验。
4. 输出回执（推送 commit sha、远端 head、实体计数）。

回滚：迁移只读本地、只写远端，不改本地 DB；如产物仓库有问题，`gitstore disable` 即回到纯本地模式，零数据损失。

---

## 9. 测试计划（平台基础设施测试，与 skill 单测分开）

> 依据既有纪律：平台基础设施测试不计入被测技能的单元测试指标。以下用例属**平台自测**，用本地 bare 仓库作 remote，确定性、无需网络。

- **单元**（`gitstore` 用 `file://` 或本地路径 bare repo 作远端）：
  1. `ensure_repo` 首次 clone / 二次 fetch 幂等。
  2. `export_skill/cases/execution` 产出的文件路径与内容正确（含中文、特殊字符清洗）。
  3. `commit_push` 每次终态恰好一个 commit；远端校验通过。
  4. `materialize` 从空 DB 用 git 内容完整重建 skills/cases/executions（往返一致 round-trip）。
  5. 冲突：远端先被别人推进一个 commit → 本地 `pull --rebase` 成功；构造同路径冲突 → 取本地重导出、rebase 续跑成功。
  6. 降级：push 失败（远端不可达）→ `sync_status.error` 被置、本地 DB 数据完好、不抛断业务。
  7. 凭据：token 不出现在任何日志/回执/异常串里。
- **集成**：起 Web → 上传 skill → 断言远端出现对应文件；跑一次 dry-run 执行到终态 → 断言 `executions/<code>/<id>/report.html` 入库入 git；重启服务 → `materialize` 后页面数据与重启前一致。

---

## 10. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 报告/结果体积大、每轮新增 | 仓库膨胀、clone 变慢 | 本期原样存；预留 schema 演进，后续按需 gzip/LFS；`index.json` 只存摘要不存正文 |
| 并发（后台执行 + Web 写）竞争工作树 | git 状态错乱 | 单一 `threading.Lock` 串行所有 git 写；执行期不碰 git，只终态提交 |
| push 失败/网络抖动 | 同步滞后 | 降级为 pending，不阻断执行；提供手动/自动重试；UI 如实显示 |
| token 泄露 | 安全 | token 只走 env 或 `RUNTIME_HOME` 受保护文件，绝不入 DB/代码仓库/日志 |
| 换机/多实例同时写同一仓库 | 分叉冲突 | rebase 自动处理 + 冲突取本地重导出兜底；文档建议单写实例 |
| `materialize` 与本地未推送数据打架 | 覆盖本地领先数据 | 启动 pull 前先检查本地是否有 pending 未推送实体，有则先 push 再 pull（或提示） |

---

## 11. 分期交付

- **P1**：`gitstore.py`（clone/pull/commit_push/remove/认证/校验）+ 配置接入 + 单元测试（本地 bare repo）。可独立验收：能对一个测试仓库推送/拉取文件。
- **P2**：终态 export 挂钩（skill/cases/execution/delete）+ 启动 materialize + DB 缓存化 + round-trip 测试。
- **P3**：Web 配置分区 + 同步状态徽标 + 手动同步/重试接口 + `gitstore bootstrap` 迁移 + 文档（更新《Skill单元测试平台使用说明》）。

每期完成分别汇报「平台线」进度（不涉及"技能是否测通"这条线）。

### 实现状态（2026-12-22）

| 期 | 内容 | 状态 | 落地位置 |
|---|---|---|---|
| P1 | Git 客户端（init/pull/commit+push/rebase 冲突取本地/远端校验/token 认证与掩码）、`build_gitstore` 配置装配、`store.restore_execution` | ✅ 完成 | `skillut/core/gitstore.py`、`skillut/core/store.py` |
| P1 | 平台自测（本地 bare 仓库，往返/rebase 冲突/推送失败降级/token 不泄露/命名清洗） | ✅ 5 项全通过 | `tests/test_gitstore.py` |
| P2 | 终态同步挂钩：`import_skill`/`update_contract`/`upload_cases`/`update_case`/`delete_case`/`delete_skill`/`run_test`(成功与失败终态) | ✅ 完成 | `skillut/core/service.py` |
| P2 | 启动读路径 `git_sync_startup`（pull+materialize）、`_git_publish` 降级包装、`git_sync_now` 手动/重试 | ✅ 完成 | `skillut/core/service.py` |
| P3 | Web 配置分区（仓库/分支/启用/token）+ 同步状态 + 拉取/全量推送按钮 | ✅ 完成 | `skillut/web/app.py`、`skillut/web/templates/config.html` |
| P3 | JSON API：`/api/gitstore/{config,status,sync}` | ✅ 完成 | `skillut/web/api.py` |
| P3 | CLI：`skillut gitstore {status,config,pull,push,bootstrap}` | ✅ 完成 | `skillut/cli.py` |
| — | 端到端验证（A 机配置+全量推送 → B 机全新空 DB 启动重建 skill/用例/执行/报告/日志）+ Web 冒烟 | ✅ 通过 | 临时脚本验证 |

**待用户运行时完成**（代码不含任何真实地址/凭据）：在 Web「WinNexO 环境配置」页的 *Git 化存储* 分区填入产物仓库地址 + token 并启用；或用 `skillut gitstore config --repo <url> --enable` + `env SKILLUT_GIT_TOKEN`。首次接入现有本地数据执行一次「全量导出并推送」（Web 按钮）或 `skillut gitstore bootstrap`。

> 说明：`git_sync_startup` 采用 additive upsert（不删本地多出实体），避免覆盖尚未推送的本地数据；多实例同写同一仓库时的分叉由 rebase + 冲突取本地兜底，建议单写实例。

---

## 12. 决策记录（2026-12-22 已确认）

| # | 事项 | 结论 |
|---|---|---|
| 1 | 产物仓库 | **用户已建好独立仓库**；地址不硬编码，做成运行态可配置（§5.4/§5.5） |
| 2 | 认证方式 | **HTTPS + token**；token 可经 Web 配置页/env/受保护文件配置，绝不入库/日志 |
| 3 | 分支 | 默认 `main`，可配置 |
| 4 | 存储模型 | **认可「git 权威 + 本地 SQLite 缓存 + 终态同步」**（§3） |
| 5 | 数据迁移 | **需要**，提供 `skillut gitstore bootstrap` 一次性迁移现有 `~/.skillut` 数据（§8） |

> 仓库地址与 token 均**运行态可配置**，故实现无需在代码/提交中出现任何真实地址或凭据。首次使用时在 Web 配置页填入即可。

