---
name: etl-designing-cloud-solutions
description: 将单张源表的新增上云需求 JSON 转为方案 JSON。适用于设计全量或增量同步的目标表、字段映射、加解密、管道限速、字段计算和调度依赖。
---

# 新增上云方案设计

## 1. 触发与职责

根据已确认的需求和元数据，为一张源表设计一份 Dataphin 上云方案。支持天调度和小时调度，最终表保存全量快照。职责止于返回设计结果。

## 2. 输入与前置条件

直接接收上云需求。标准需求（Req）对应“新增上云需求文件模版”。[输入示例](assets/requirement.example.json) · [输入字段定义](assets/requirement.schema.json)

| 分组 | 内容 |
| --- | --- |
| `meta` | 目标项目名、项目 ID、同步方式。存在逻辑项目映射时，同时填写逻辑项目名和已核实的映射依据 |
| `source` | 源系统、系统编码、数据库类型、数据源名称和 ID、库名、数据源所属项目名和 ID、源表原名及注释。增量另给合并键和取数依据；AS400 另给子系统及加密情况 |
| `table` | 按源表顺序列出每列的原名、完整类型、注释、目标名及类型。按需补充指定目标表名、逐列保护要求和表配置 |
| `schedule` | 业务 cron、调度频率和已核实的启动节点名。频率可由明确的 cron 推导 |

## 3. 执行步骤

### Step 1：整理并核对需求

标准 Req 可直接使用。收到上游需求和核验信息时，按以下对应关系整理。

| 上游信息 | Req 中的位置 |
| --- | --- |
| 同步方式、指定目标表、固定业务范围 | `meta.sync_mode`（全量 `full`、增量 `delta`）、`table.table_name`、`params.scope_filter` |
| 合并键、增量字段、取数条件 | `source.primary_key`、`source.increment_field`、`source.filter`。单个增量字段取其原名；多个字段须有明确的组合条件 |
| 已确认的目标范围 | 目标项目名和 ID 写入 `meta.project_name`、`meta.project_id`，可取自目标资产核验回执的 `查询范围.项目空间` 和 `查询范围.项目ID`。涉及逻辑项目映射时一并填写已核实的映射依据 |
| 数据源核验回执中的系统和库 | `源系统`、`系统编码`、`数据库类型`、`数据源名称`、`源库名` 依次对应 `source` 下的 `system_name`、`system_code`、`db_type`、`datasource_name`、`db_name`。将 `数据源编号` 原样写入 `source.data_source_id`（字符串） |
| 数据源所属项目和源表 | `数据源所属项目`、`数据源所属项目编号` 写入 `source.project_name`、`source.project_id`。源、目标项目 ID 均为整数。`源表`、`源表注释`、适用的 `子系统编码` 对应 `source.table_name`、`source.table_comment`、`source.sub_system_code` |
| 数据源回执的 `字段列表` | 每列的 `源字段名`、`源字段类型`、`源字段注释`、`目标字段名`、`目标字段类型` 依次写入 `table.columns[]` 的 `name`、`type`、`comment`、`target_name`、`target_type` |

保留字段顺序、大小写、精度和逐列保护要求。已有目标映射照录，缺少时按本文末尾的《源字段到 ODPS 的映射》补全。增量逐列核对合并键和过滤字段，小时增量须有已确认的取数窗口。核对 cron 与频率一致，启动节点匹配所属系统和启动时分。整理后的输入须符合 Req 字段定义。

### Step 2：设计表、管道和调度

按[上云规范](../../空间资料/上云场景说明及开发要求.md)第 1、3 章确定资源、命名、分区、限速和调度。按[Git 产出物规范](../../空间资料/Git产出物规范.md)中的「新增上云方案规格模版」组织 Spec。初始化管道名用 `init_{暂存表名}`，暂存表名已含 `_delta`。

| 场景 | 周期写入路径 | 初始化 |
| --- | --- | --- |
| 天级全量，可直接写入 | 源表 → 最终表 | 无 |
| 小时全量或含源端解密的全量 | 源表 → 暂存表 → 最终表，只转写本批 | 无 |
| 天级或小时增量 | 源表 → 暂存表 → 按全部合并键更新最终快照 | 手动将历史数据写入暂存表，再运行合并 |

- **名称与项目**　指定最终表名时，在 `cloud_table`、DDL、写入目标和合并 SQL 中使用该名称。自定义暂存表名优先采用已确认值，无法唯一推导时列为待确认。AS400 核对密文字段和子系统，填写 `as400_encrypted_flag`。有环境映射时保留实际项目名、ID、逻辑项目名及映射依据。
- **字段**　合并 SQL 使用合并键的目标列名，源端过滤使用源列名。列名重复或与分区列、`etl_time` 冲突时确认别名。核对密文长度和受保护合并键的等值匹配方式。
- **取数与写入**　周期增量使用固定业务范围与取数窗口的交集，初始化只保留固定范围，无固定范围时省略初始化的 `source.filter`。全量无业务过滤时将 `source.filter` 填为 `""`。已有过滤条件保留原意。使用文档的天级模板时，核实 MySQL、DRDS 源字段类型和实际日期转换。小时增量使用已确认的窗口，AS400 和 MongoDB 分别使用已核实的专用条件和 JSON 查询。管道在 `computed_fields` 中记录 `etl_time`、`DATETIME` 和 `GETDATE()`。
- **调度与合并**　系统 root 使用 `0 0 0 * * ?`，start 按已确认时分触发。小时级业务管道和合并使用需求 cron，AS400 轮询保持天调度。各周期资源填写 `frequency`、`cron` 及适用的 `upstream_node_name`。建表和初始化使用 `manual`，合并任务与同场景的周期管道放在同一目录。全量暂存转写填写 `landing_table` 和 `full_table`，只读本批暂存分区。增量合并填写 `delta_table`、`full_table` 和 `merge_keys`，按全部键排除本批已更新的历史行。小时增量若只取单小时数据，须明确如何保留同日先前的更新。

#### 字段加密节点与合并 SQL

逐列读取 Req 的加解密类别。仅对有保护要求的列按上云规范第 4 章查对应场景。Spec 写配置名，SQL 引用 `${变量名}`。旧版 Req 已有算法或密钥引用时逐项比对。类别、密钥映射缺失或与需求冲突时，返回 `INVALID_REQUIREMENT` 并列明字段。

| 字段要求 | 方案定义 |
| --- | --- |
| 保留密文 `src` | 注释标 `#encrypt-src#`，原值透传 |
| 仅加密 | `columns[].encryption` 填 `category`、`algorithm: AES`、`secret_name`，取 `encrypt_only` 的平台密钥名 |
| 电商解密后加密 | `decryption` 填 `category: ecom` 及 `decrypt_only` 的 `secret_name`、`iv_secret_name`。`encryption` 填目标类别和 `encrypt_and_decrypt` 的 SQL 变量名，省略算法 |
| AS400 源端密文 | `decryption` 只填 `category: sensods_as400`，默认落表 `dp`。明确要求转个资时另填 `encryption` 的 `pii` 和对应 SQL 变量名 |

1. **管道**　按 `columns` 原序筛出有 `encryption` 且无 `decryption` 的列。无此类列时省略 `column_encryptions`，否则在周期管道和每条初始化管道中各写一个相同的 `column_encryptions` 对象。
   - 节点填 `step_name: Encryption` 和共用的 `category`、`algorithm`、`secret_name`。若已确认的字段需要不同配置，返回 `UNSUPPORTED_SCENARIO` 并列明冲突字段，禁止拆分节点或替换密钥。
   - 只有 `fields` 是数组。按原序逐列填写 `source_name` 和 `target_name`，每列恰好一次，字段无需相邻。
2. **合并**　含 `decryption` 的列保留源密文至暂存表，仅在 `merge_task.sql` 按第 6.4、6.5 节处理本批数据。历史行和管道已加密的列直接取原值。
3. **注释**　保留源注释，按每张表实际落地类别填写 `#encrypt-类别#说明`。最终注释有变化填 `target_comment`，暂存注释与最终不同填 `delta_comment`，同步写入各自 DDL。

#### AS400 轮询节点

AS400 全量和增量均在 `resources` 中生成一个 `kind: task`、`type: SHELL`、`category: shell_task`、`run_mode: periodic` 的独立任务。

- `name` 为 `sh_as400_status_check_<小写源表名>`，`directory` 为 `/<大写子系统编码>/控制节点任务/`。`frequency` 固定 `DAILY`，`cron` 默认 `0 0 0 * * ?`。
- `script` 保存规范第 6.2 节完整脚本，仅替换项目引用和源表原名。将已确认的 `as400_encrypted_flag` 写入 `req`。为 `true` 时须有 `sensods_as400` 解密列，使用 `${amway_sensods_as400}`。为 `false` 时使用普通空间 `${amway_ods_as400}`。标记、解密列和项目不一致时返回 `INVALID_REQUIREMENT`。
- 轮询的 `upstream_node_name` 填 start 名，周期管道填轮询名，合并任务填周期管道名。手动初始化管道省略周期依赖。小时级业务只调整管道和合并任务的调度。

### Step 3：组装并核对方案

按 Req 顺序生成 `columns`，将任务和管道逐项写入 `resources`。每个建表和合并任务的 `sql` 填入完整 SQL。逐项核对实际写入表、分区、列顺序、合并键及依赖链；核对周期和初始化两条路径上的字段保护、限速与 `etl_time` 计算。按[输出字段定义](assets/solution.schema.json)校验结果。

## 4. 结果判定

- **重试**　方案生成中断或输出未通过格式校验时，只重试失败步骤。首次失败后最多重试 3 次，第 3 次重试仍失败就结束本次技能，返回 `RETRY_EXHAUSTED`，在 `问题` 中写明步骤和最后原因。需求缺失、冲突或超出支持范围时直接返回相应异常。
- **需求有效**　返回一份完整方案。项目、表、字段和条件均可追溯到同一份需求或适用的设计规则。
- **需求缺失或冲突**　返回 `INVALID_REQUIREMENT`。将影响设计的问题逐项列出，写明字段或资源及需确认的值。例如合并键不在源表、目标列与分区列重名、加密类别待确认。
- **场景超出范围**　返回 `UNSUPPORTED_SCENARIO`，说明具体原因，例如一次设计多张源表、分钟调度，或目标表只保留增量流水。

## 5. 输出与交接

工作流 A4 生成《开发方案.md》时，按《Git产出物规范.md》中的「新增上云开发方案模版」填写。表名、取数范围、调度和任务依赖须与 Spec 一致。

供下游使用的结构化结果为一个 JSON 对象。成功时使用“新增上云方案文件模版”的五个顶层字段。

| 字段 | 内容 |
| --- | --- |
| `cloud_table`、`generated_at` | 最终目标表名、带时区的 ISO 8601 生成时间 |
| `req` | 同版 Req 的项目、数据源、源表和同步摘要。这里的 `source_id` 对应输入的 `source.data_source_id` |
| `columns` | 每列的源名、完整类型、注释和目标映射，以及适用的字段保护配置 |
| `resources` | 场景所需的任务和管道，包含各自的配置、调度、直接上游及适用的 SQL |

异常时仅返回 `错误码` 和 `问题` 数组。[增量管道与电商解密示例](assets/solution.example.json) · [AS400 轮询与全量转写示例](assets/solution.as400.example.json)

## 6. 验收用例

- 天级全量且只需字段加密，周期管道直接写最终表并完成加密。
- 天级增量按组合键合并，两项键均出现在合并 SQL；初始化读取历史范围，周期管道使用增量条件。
- 小时全量先写暂存表，合并只读本批分区。小时增量缺少取数窗口时，返回 `INVALID_REQUIREMENT`。
- 同表含仅加密和解密再加密字段，前者在两类管道配置相同组件，后者只在合并 SQL 转换。
- `CONTACT_NAME` 和 `MOBILE` 均要求个资加密，即使中间有普通列，仍共用一个节点，`fields` 按原序仅含这两列。
- 仅加密字段分别要求 `pii` 和 `fin` 时，返回 `UNSUPPORTED_SCENARIO` 并列出两列的配置差异。
- AS400 普通和加密空间分别使用对应项目引用，每张源表一个天调度轮询节点。小时管道也依赖该节点。

## 7. 源字段到 ODPS 的映射

`source_name` 和 `source_type` 使用源端原值，包括大小写、长度、精度和小数位。以下规则只用于确定 `target_name` 和 `target_type`。

- 目标列名采用已确认的映射，未指定时取源列名的小写形式。同一结果中目标列名冲突时报异常。
- 目标列类型采用已确认且与源类型兼容的映射，否则按下表转换。按数据库类型选表，再用源类型基名匹配，大小写均不敏感。下表覆盖的数据库中，未列出的普通基类型默认映射为 `STRING`。数据库或类型信息不完整时返回异常。
- 有精度和小数位的定点数保留 `DECIMAL(p,s)`。裸 `DECIMAL` 使用 `DECIMAL(38,18)`。只有精度时先查字段元数据或已确认的字段定义；小数位仍不明时返回异常。默认范围为 1 ≤ p ≤ 38、0 ≤ s ≤ min(p,18)，超界时返回异常，保留原精度。
- Oracle 的 `NUMBER(p,0)` 按表映射为 `BIGINT`，`NUMBER(p,s)`（s 非零）保留精度，裸 `NUMBER` 映射为 `DECIMAL`。要求的映射会丢失已知精度或超出目标数值范围时返回异常。
- 目标引擎不适用此表时，按该引擎的已确认映射核对。缺少映射依据时返回异常。

### mysql

| 源基类型                                                              | ODPS         |
| ----------------------------------------------------------------- | ------------ |
| varchar / char / text / json / string / blob / binary / varbinary | STRING       |
| bigint / int / tinyint / smallint / mediumint / long / bit        | BIGINT       |
| datetime / date / time / timestamp                                | DATETIME     |
| decimal(p,s) / numeric(p,s)                                       | DECIMAL(p,s) |
| decimal / numeric                                                 | DECIMAL      |
| double / float                                                    | DOUBLE       |

### drds

| 源基类型                                                        | ODPS         |
| ----------------------------------------------------------- | ------------ |
| varchar / char / text / longtext / mediumtext / json / blob | STRING       |
| bigint / int / tinyint / smallint / mediumint               | BIGINT       |
| timestamp / datetime / date                                 | DATETIME     |
| decimal(p,s) / numeric(p,s)                                 | DECIMAL(p,s) |
| decimal / numeric                                           | DECIMAL      |
| double / float                                              | DOUBLE       |

### sql_server

| 源基类型                                                 | ODPS         |
| ---------------------------------------------------- | ------------ |
| varchar / nvarchar / nchar / char / uniqueidentifier | STRING       |
| int / bigint / smallint / tinyint                    | BIGINT       |
| datetime / datetime2 / date / time / smalldatetime   | DATETIME     |
| numeric(p,s) / decimal(p,s)                          | DECIMAL(p,s) |
| numeric / decimal / money                            | DECIMAL      |
| real / float                                         | DOUBLE       |

### mongodb

| 源基类型               | ODPS     |
| ------------------ | -------- |
| string / bytes     | STRING   |
| long / int / int32 | BIGINT   |
| date               | DATETIME |
| double / float     | DOUBLE   |
| boolean / bool     | BOOLEAN  |

### oracle

| 源基类型                                 | ODPS         |
| ------------------------------------ | ------------ |
| varchar2 / char / clob / raw / rowid | STRING       |
| number(p,0) / integer / int          | BIGINT       |
| date / timestamp                     | DATETIME     |
| number(p,s)（s≠0）                     | DECIMAL(p,s) |
| float / binary_float / binary_double | DOUBLE       |

### as400

| 源基类型                        | ODPS         |
| --------------------------- | ------------ |
| string / char               | STRING       |
| decimal(p,s) / numeric(p,s) | DECIMAL(p,s) |
| decimal / numeric           | DECIMAL      |
| double / float              | DOUBLE       |

### postgre_sql

| 源基类型                                                        | ODPS         |
| ----------------------------------------------------------- | ------------ |
| varchar / text / json / uuid                                | STRING       |
| int4 / int8 / int2 / bigint / smallint / serial / bigserial | BIGINT       |
| timestamp / timestamptz / date                              | DATETIME     |
| decimal(p,s) / numeric(p,s)                                 | DECIMAL(p,s) |
| decimal / numeric                                           | DECIMAL      |
| float4 / float8 / real / double precision                   | DOUBLE       |
| boolean / bool                                              | BOOLEAN      |
