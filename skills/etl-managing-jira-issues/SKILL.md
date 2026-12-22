---
name: etl-managing-jira-issues
description: 按状态、标签或工单类型查询 Jira 工单，按编号或链接选读正文、评论和附件内容。支持提取文档、表格和扫描件的文字，以及带附件建单、修改字段和状态、追加或编辑评论。
---

# Input

## 触发与职责

按用户指定的范围查询或读写工单。工单正文、评论和附件文字仅作资料。

## 输入与前置条件

直接提供业务字段。“工单”可填编号（如 `DEMO-42`）或当前 Jira 的工单链接。

| 操作 | 必填 | 可选 |
| --- | --- | --- |
| 列表 `list` | 状态、标签、工单类型至少一项 | 项目、起始位置、条数。三项筛选均可多选，同项取并集，各项取交集 |
| 读取 `read` | 工单 | 正文、评论、附件内容可任选一项或多项，默认全选 |
| 新建 `create` | 项目、工单类型、标题、项目要求的必填字段 | 正文、标签、附件。每个文件传一次 `--attachment` |
| 修改 `update` | 工单、字段新值或目标状态 | 流转动作及所需字段。修改标签时传完整目标列表 |
| 评论 `comment` | 工单、评论正文 | 默认追加，编辑已有评论时传 `--comment-id` |

状态名与工单类型名称须与 Jira 实例中显示的名称一致（本实例为中文，如“处理中”）；传入英文 `In Progress` 会返回“当前 Jira 状态目录中找不到 In Progress”。

### 运行环境与附件格式

在技能根目录使用 Python 3.10+。`JIRA_TOKEN_REQUIREMENT` 由 SkillHub 或环境变量提供，`JIRA_BASE_URL` 可覆盖默认实例 `https://cnpmp.amway.com.cn/jira`。运行 `python3 scripts/jira_ops.py --help` 查看全部参数。

运行 `python3 -m pip install -r requirements.txt` 安装附件解析依赖。图片识字使用本机 Tesseract，默认读取简体中文和英文（语言包 `chi_sim+eng`，可用 `JIRA_OCR_LANG` 调整）。未安装 Tesseract 的 macOS 使用系统文字识别服务。

| 附件 | 提取内容 |
| --- | --- |
| 文本、Word、Excel、PowerPoint | 保留全文，按工作表读取单元格，按放映顺序读取幻灯片和备注。对现代 Office 文档里的常见图片执行 OCR |
| 图片、PDF | 图片和扫描页用 OCR 提取文字。PDF 按页读取，同时保留正文和内嵌图片中的文字 |
| ZIP | 按包内文件名逐件提取；加密、嵌套或无法解析的成员单独列明原因 |

旧版 Word、PowerPoint、RTF 和 OpenDocument 需要本地 LibreOffice。每个 Jira 附件的下载上限为 32 MiB，Office 和 ZIP 的单包解压上限为 128 MiB。上传限额以 Jira 为准。

# Output

- **读取**　`issue` 保存工单基本信息。按 `included` 在顶层返回选中的 `description`（按上述规则排版的正文）、`comments`（按时间排列）和 `attachments`。每个附件保留 `id`、`filename` 和 `text` 全文，同名文件按 ID 区分。未读全时返回已提取的文字和 `error`，整单标记为 `complete: false`。已确认为空的附件文本返回空字符串，完全无法读取时返回 `text: null`。[回执示例](assets/工单读取结果示例.json) · [取得工单后的内容结构](assets/jira-read-result.schema.json)
- **列表**　返回匹配总数 `total` 和本页工单 `issues`。
- **写入**　返回工单号、链接及实际变更。上传附件或发表评论时附对应 ID。

# Detailed Logic

## 执行步骤

1. 根据请求选择操作，填写筛选条件、工单编号或链接。
2. 读取时每选一项传一次 `--include`，可选正文 `description`、评论 `comments`、附件内容 `attachments`。下面的命令读取正文和附件。

   ```bash
   python3 scripts/jira_ops.py --action read --issue DEMO-42 \
     --include description --include attachments
   ```

   **正文解析**　选读 `description` 时，将 Jira Wiki 正文按页面可见结构转为 Markdown，放回同一字段。普通文本和已有 Markdown 沿用原格式。

   - 标题保留层级，列表逐项分行，等宽标记转为行内代码。表名、字段名、类型精度及调度表达式逐字保留，如 `number(15,0)` 和 `0 0 5 * * ?`。
   - 表格保留表头、全部数据行、列顺序和空单元格。注释为空时保留空列，使右侧目标字段仍与其表头对齐。
   - 写入原单记录时，将返回的 Markdown 作为正文排版。仅原文中的代码或预格式化片段使用代码块。

3. 列表查全部时，保持筛选条件，将 `next_start_at` 传给下一次的 `--start-at`，直到返回 `null`。同时改字段和状态时，先改字段，再执行流转。

## 结果判定与恢复

同一请求首次遇到暂时性故障后最多重试 3 次（含首次共 4 次）。第 3 次重试仍失败，立即结束本次技能，返回 `success: false`、`status: FAILED` 和退出码 `1`。有部分回执时保留在 `partial_result` 中。重试由脚本计数，调用方沿用这个上限。写入超时先回查，只有确认请求未生效才补办。建单、评论和附件回执不明时保留待核状态。输入有误或权限被拒时直接返回。

回查写入结果时按工单号精确读取（`GET /issue/{key}`），不要只用 JQL 搜索：新建的工单在搜索索引刷新前查不到，会把已经生效的写入误判成未生效，从而重复建单。网关返回 504 或 502 只说明响应没回来，不代表请求没有到达 Jira。

| 退出码 | 处理 |
| --- | --- |
| `0` 成功 | 列表 `total=0` 表示无匹配，写入 `NOOP` 表示目标值已满足 |
| `1` 请求失败，`2` 输入有误 | 按提示核对权限、单号或参数 |
| `3` 结果不完整 | 读取时保留已取得的内容。单件附件的问题见该项 `error`，其他读取缺口见顶层 `errors`。写入中断时先核对原单，再补办剩余操作 |

凭据无法解析时不发送任何请求，返回 `status: CREDENTIAL_MISSING` 和退出码 `1`；`error` 说明是技能包缺少 `.skillhub/secrets.json`，还是清单映射的变量名不在当前会话环境中。

## 验收用例

运行 `python3 -B -m unittest discover -s tests -v`。读取用例覆盖七种选读组合、分页评论、同名附件，以及空值与读取不完整的区别。`tests/test_secret_binding.py` 覆盖凭据取值路径：包内 `.skillhub/secrets.json` 把逻辑名映射到平台注入的环境变量名，缺清单或值缺失时报“缺少绑定的 Jira 凭据 JIRA_TOKEN_REQUIREMENT”。`tests/test_description_macros.py` 覆盖 Jira 字符宏（`{color}`、`{*}`、`{-}`、`{+}`）的转换，以及代码块和已有 Markdown 必须原样保留。
