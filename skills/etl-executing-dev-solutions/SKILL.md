---
name: etl-executing-dev-solutions
description: 按已确认的上云 Spec 在 Dataphin DEV 创建、提交并校验资源，生成运维交接清单并返回 JSON。适用于 DEV 开发执行与中断恢复。
---

# DEV 方案执行

## 1. 触发与职责

用户要求执行已确认的方案，或工作流进入开发节点时调用。仅在本批 **Dataphin DEV** 项目开发。以已确认 Spec 的 `resources` 和依赖关系确定执行范围及顺序，禁止自行增减资源。按方案创建待建资源，复用项沿用同批核验绑定。仅运行建表所需的 DDL，其他任务和管道完成提交与配置校验后交接。

## 2. 输入

传入已确认的 `*-spec.yaml` 路径。[周期与初始化管道示例](assets/shipment-line-spec.yaml) · [AS400 轮询与加密示例](assets/as400-customer-spec.yaml)

| 来源 | 使用内容 |
| --- | --- |
| Spec | `cloud_table`、`generated_at`、`req`、`columns`、`resources`。每条管道按需定义一个字段加密节点，轮询任务独立列入资源清单 |
| 同批核验结果 | DEV 项目 ID、目标库、计算源、数据源、可复用节点 ID 和各资源的待建或复用结论 |

`req.project_name` 可为生产项目名。实际调用使用已确认的 DEV 映射，禁止直接套用生产项目 ID 或按名称猜测。

## 3. 执行步骤

直接调用 Dataphin 工具。按[上云场景说明及开发要求](../../空间资料/上云场景说明及开发要求.md)第 3、4 章开发，示例见第 6 章。逐步报告进度，创建前展示待执行内容并确认，已明确授权跳过确认时直接执行。

用 [dataphin_log.py](scripts/dataphin_log.py) 记录 `etl-executing-dev-solutions+<节点名称>.md`。每条命令均在子命令前传 `--output-dir <节点产出目录> --node-name <节点名称>`。先 `init`，每次调用前用 `begin <API名>` 接收完整入参 JSON，调用后用 `end <调用号> <ok|error|unknown>` 接收完整返回或错误 JSON。包括轮询和重试，仅遮盖凭证。恢复时沿用原日志。

### Step 1: 校验规格文件（`validate_spec`）

本地核对字段映射、资源定义和依赖，沿用同版前序核验结论。按 `resources` 中的 `category: merge_task` 识别合并任务，逐项核对从源表到最终表 `cloud_table` 的写入路径。

- **全量直写**　常规天级全量可省略合并任务，周期管道直接写入最终表。
- **全量转写**　全量方案含合并任务时，周期管道写入该任务的 `landing_table`，由任务写入最终表 `full_table`。小时级全量和需在合并时解密再加密的全量必须采用此路径。
- **增量合并**　初始化管道和周期增量管道写入合并任务的 `delta_table`，任务按 `merge_keys` 合并至最终表 `full_table`。
- **AS400**　核对 `req.sub_system_code` 及唯一的 `kind: task`、`type: SHELL`、`category: shell_task`、`run_mode: periodic` 轮询资源。`req.as400_encrypted_flag` 必须与 `sensods_as400` 解密列、项目映射和脚本引用一致。校验 start → 轮询 → 周期管道的依赖。
- **字段保护**　按 `columns` 原序筛出有 `encryption` 且无 `decryption` 的列。`src` 原值透传，含 `decryption` 的列由合并 SQL 处理。
  - 无仅加密列时，各管道须省略 `column_encryptions`。否则，周期管道和每条初始化管道须各有一个相同的 `column_encryptions` 对象，`step_name` 为 `Encryption`。
  - 对象内只有 `fields` 是非空数组。按原序逐项比对源名和目标名，每个仅加密字段恰好出现一次，字段无需相邻。按规范第 4 章核对节点的 `category`、`algorithm`、`secret_name` 与各列配置一致。
  - 遇到旧版节点数组、配置冲突、字段错漏或重复时，在写入前返回 `blocked` 并列明差异。禁止自行拆分节点或替换密钥。

全量方案不配置初始化管道。合并任务的 `upstream_node_name` 必须指向写入对应暂存表的周期管道。若管道只写暂存表却缺少合并任务，或资源、依赖与上述路径不符，在写入前返回 `blocked` 并列明差异。

### Step 2: 准备目标目录（`ensure_directories`）

按 Spec 准备待建资源的 DEV 目录。root、start 均可复用时，沿用节点 ID，跳过 Step 3。

### Step 3: 创建并校验虚拟节点（`create_virtual_node`）

按 root → start 的顺序展示、创建并提交待建节点，读回节点 ID、调度和上游绑定。

### Step 4: 准备并校验 AS400 轮询节点

AS400 在 start 就绪后执行本步，其他数据源进入 Step 5。优先使用同批轮询节点核验结论。若前序未覆盖，仅在指定 DEV 项目按任务名和类型核对该节点。唯一匹配且配置一致时复用，查实缺失时创建并提交，同名冲突或结果不明时返回 `blocked`。

- **命名和调度**　任务名为 `sh_as400_status_check_<小写源表名>`，目录为 `/<大写子系统编码>/控制节点任务/`。固定天调度，默认 cron 为 `0 0 0 * * ?`。小时级周期管道仍依赖此天调度节点。
- **脚本**　使用 `shell_task` 的 `script`，对照规范第 6.2 节核对 `as400_env`、`as400_sync_status_check` 和 `${bizdate}`。`--tables` 保留源表原名。`--project` 使用已确认的项目变量，普通空间为 `${amway_ods_as400}`，加密空间为 `${amway_sensods_as400}`。旧版 Spec 缺少脚本时，仅在同版项目与源表已确认时按固定模板展开。
- **绑定**　提交后读回名称、脚本、目录、调度和 start 节点 ID，记录实际提交版本和节点 ID。复用时核对前序回执中的同一组配置，绑定不明时返回 `blocked`。

### Step 5: 创建表（`create_table`）

按 Spec 的建表任务逐表展示完整 DDL，创建、提交并运行 DEV 手动建表任务，记录实例 ID 并等待成功。覆盖待建的最终表及适用的暂存表。

### Step 6: 校验表（`validate_table`）

读回本次 DDL 实际生成的表，对照 Spec 核对库表、字段、类型、注释、`etl_time`、分区和生命周期。按 `delta_comment` 和 `target_comment` 分别核对暂存表与最终表的加密注释。通过后再创建依赖该表的管道。

### Step 7: 创建管道（`create_pipeline`）

**数据源节点**　周期管道和初始化管道均使用已核验的数据源和源表原名。默认从请求中省略 `schemaName`，不传空串或 `null`。禁止将 `db_name` 映射为 `schemaName`、从其他信息推断 Schema 或拼接 `schema.table`。

仅当连接器明确要求填写 Schema 时，使用针对该数据源和源表已核实且经人工确认的值。缺少确认时，在创建前返回 `blocked`，在 `reason` 中写明数据源、源表和待确认事项。

**字段加密节点**　按输入 → 字段加密（按需）→ 字段计算 → 限速 → 写入的顺序组装。每条管道有 `column_encryptions` 时只创建一个 `transform/fieldencryption` 组件，将全部 `fields` 一次写入该组件。省略该对象时跳过加密。

| `column_encryptions` 内的字段 | Dataphin 配置 |
| --- | --- |
| `step_name` | 组件步骤名 |
| `category`、`algorithm`、`secret_name` | 按类别核对算法和平台密钥名，将后两项分别写入 `encryName`、`secretName` |
| `fields[].source_name` | 按顺序写入 `encryColumns[].name`，保留源字段原名 |
| `fields[].target_name` | 将各加密输出映射到对应目标列 |

密钥不可选或无使用权限时返回 `blocked`，注明管道、字段和所需密钥名，禁止改用其他密钥或跳过加密。

按 Spec 逐条展示、创建并提交待建管道，使用方案定义的写入表、字段处理、写入方式和调度。天级写 `${bizdate}`，小时级写 `${curdate}`。常规周期管道依赖 start，AS400 周期管道绑定 Step 4 确认的轮询节点 ID。手动 DDL 和初始化管道不加入周期调度链。

### Step 8: 校验管道（`validate_pipeline`）

逐条读回已提交版本的源端配置。若出现未经确认的 Schema、额外的表名前缀，或必填的 `schemaName` 与确认值不符，返回 `blocked`，在 `reason` 中写明预期值、实际值和待确认事项，暂停后续操作。

有 `column_encryptions` 时，确认输入与字段计算之间恰有一个字段加密组件。核对步骤名、算法、密钥名，并按 `fields` 逐项比对源字段顺序及输出映射。无该对象时，确认管道没有字段加密组件。周期和初始化管道须一致，漏加、错加或重复加密时停止交接。

核对源表、过滤条件、限速、计算字段、写入表、写入方式、分区及实际上游节点 ID。全部管道校验通过后，按 Spec 中的资源进入下一步。

- 存在 `category: merge_task`，进入 Step 9。
- 无合并任务，直接进入 Step 11。

### Step 9: 创建合并任务（`create_merge_task`）

逐项展示 Spec 定义的任务名、完整 `sql`、调度和上游依赖。

- **全量转写**　从暂存表读取本批数据，按方案完成字段转换、解密及加密处理，写入最终目标表。
- **增量合并**　从增量表读取本批数据，按合并键与历史数据合并，完成字段处理后写入最终目标表。

按已确认的 SQL 创建并提交待建任务，使用 `upstream_node_name` 对应的 DEV 管道节点 ID 配置上游。

### Step 10: 校验合并任务（`validate_merge_task`）

逐项读回任务版本，核对任务名、SQL、读写表及分区、调度和上游节点 ID。全量转写核对本批取数范围，增量合并另核对全部合并键和历史数据处理逻辑。

按第 6.5 节逐列核对本批解密函数和密钥变量。`ecom` 先用指定密钥与 IV 解密，再按目标类别加密。`sensods_as400` 默认由 `as400_decryption` 得到 `dp` 密文，转 `pii` 时按规范解开平台密文再加密。历史行、`src` 和管道已加密列直接取原值。全部通过后进入 Step 11。

### Step 11: 生成并校验交接文件（`generate_handoff`）

汇总本批已提交并校验的资源，生成本地 `ops-handoff.yaml`。核对 DEV 项目、资源名称、提交版本、节点 ID 和发布依赖，确保依赖可解析且无环。`submit_id` 取自资源提交回执。本批提交的轮询和合并任务均记为 `kind: task`。`depends_on` 只列本批须先发布的资源名，例如同批提交的 AS400 周期管道须列出其轮询任务。

### Step 12: 返回执行结果

- **执行成功**　将校验通过的 `ops-handoff.yaml` 原样转换为一个 JSON 对象返回。
- **执行阻断或失败**　返回一个 JSON 对象，包含执行状态（`blocked` 或 `failed`）、停止原因、已提交资源、受阻资源和 DDL 运行记录。

## 4. 结果判定

- **成功**　本批待建表的 DDL 执行成功、表结构核对通过，所需资源配置及交接清单均校验通过。
- **权限阻断**　收到 `DPN.Filter.NoPermission` 时立即返回 `blocked`，在 `reason` 中记录调用工具、实际环境、项目 ID、节点 ID 和原始错误。等待权限核实，禁止自动重试或切换环境。
- **阻断与恢复**　源端 Schema 或表名前缀待确认、前置条件不足或结果不明时返回 `blocked`。保留已成功项，回查资源、DDL 实例和日志，只补做确认未完成的动作。
- **失败**　排除上述阻断情形后，业务返回 `Success=false`、DDL 执行失败或校验不通过时返回 `failed`。瞬时故障确认可重试后，间隔 2、5、10 秒重试，第 3 次重试仍失败立即结束。日志失败只重试日志。

## 5. 输出

**成功**　将已校验的 `ops-handoff.yaml` 原样转为 JSON，包含 `target_table`、`sync_mode`、`project_id`、`resources`。[全量示例](assets/handoff.full.example.json) · [增量示例](assets/handoff.delta.example.json)

**阻断或失败**　返回 `status`、`reason`、`submitted`、`blocked_resources`、`runs`。注明停止步骤和实际原因。`runs` 记录 DDL 执行情况，无记录时返回 `[]`。结果待核时标记 `UNKNOWN`，查到实例后再填 `instance_id`。[阻断示例](assets/blocked.example.json) · [输出定义](assets/execution-result.schema.json)

## 6. 验收用例

- `db_name=cnebsqad`，视图所属 Schema 为 `DATARECON_IO`。连接器允许省略时，请求仅用视图原名，省略 `schemaName`。若平台自动填入 `cnebsqad`，返回 `blocked` 并暂停交接。
- 天级全量直写，周期管道配置通过 Step 8 校验后，直接进入 Step 11 生成交接清单。
- 全量方案含 `merge_task`，周期管道写入暂存表，执行 Step 9、10，校验本批转写 SQL 后交接。
- 管道只写暂存表，方案缺少 `merge_task`，在 Step 1 返回 `blocked`。
- AS400 小时级同步复用 root、start 后仍进入 Step 4。周期管道绑定天调度轮询节点。AS400 方案缺少该节点时在 Step 1 返回 `blocked`。
- 两个不相邻的 `pii` 仅加密字段共用一个 `Encryption` 组件，`encryColumns` 按源列顺序包含两项，密钥为 `secret_key_amway_aes`。
- `column_encryptions` 为数组、密钥填成 SQL 变量名或初始化管道漏列时，在 Step 1 返回 `blocked`。密钥不可用时，在 Step 7 返回 `blocked`。
- 增量同步，初始化管道、周期增量管道和合并任务配置均校验通过后，生成交接清单。
- DDL 已提交但执行结果不明，返回 `blocked`，暂停创建依赖该表的管道。
