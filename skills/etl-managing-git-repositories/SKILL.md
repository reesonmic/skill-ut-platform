---
name: etl-managing-git-repositories
description: 操作 Git 仓库。当前支持 push，可按文件清单提交并推送，也可推送本地已有提交。适用于文件交付、归档和分支推送，返回经远端核验的 JSON 回执。
---

# Git 仓库操作

## 1. 输入

从用户描述、文件清单或上游结果中提取推送信息。请求明确要推送或归档到 Git 时，将 `operation` 识别为 `push`。

| 字段 | 提取规则 |
| --- | --- |
| `repository` | 目标仓库的克隆地址、本地路径，或[登记名](assets/config.json)。省略时使用登记表默认仓库 |
| `branch` | 目标分支。省略时使用远端默认分支，空仓库首次推送须明确分支 |
| `credential` | 推送非登记仓库且需要认证时，提取 `{"username": "...", "token": "..."}` 或令牌字符串（用户名默认 `oauth2`）。登记仓库可省略 |
| `files`、`message` | **推送文件**时，逐项提取本地文件路径 `local_file` 和指定的仓库内相对路径 `path`。省略 `path` 时按原文件名写入仓库根目录。提交说明 `message` 默认为“推送文件” |
| `local_repo`、`source_ref` | **推送已有提交**时，提取本地仓库根目录或裸仓库目录 `local_repo`。本地源分支或完整提交号记为 `source_ref`，默认为 `HEAD` |

例如，“把 `./交付/验收说明.md` 归档到 `git@example.org:team/project.git` 的 `main` 分支，放在 `releases/验收说明.md`”对应一次文件推送。

## 2. 执行步骤

### Step 1：确认推送范围

根据请求选择文件清单或已有提交。目标仓库、推送来源或必要路径仍不明确时，只询问缺失或有歧义的项。文件推送从调用时的工作目录解析本地相对路径，已有提交推送将源引用解析为一个确定的提交。

### Step 2：执行 push

技能按[执行参数定义](assets/git-request.schema.json)组装提取的字段，通过标准输入交给 `python3 scripts/git_operations.py`。使用 Python 3.10+ 和 Git。目标仓库已在[登记表](assets/config.json)登记时，省略 `repository` 和 `credential` 直接推送。[文件推送参数](assets/push-files.example.json) · [已有提交推送参数](assets/push-commit.example.json)

| 来源 | 行为 |
| --- | --- |
| 文件清单 | 在隔离仓库中仅提交清单内新增或更新的文件，一批一次提交。同路径原版本保存在 Git 历史中。新分支从远端默认分支起步 |
| 本地提交 | 将指定提交推送到目标分支，工作区和暂存区的未提交改动保留在本地。已有分支只做快进更新，新分支直接指向源提交 |

### Step 3：读回目标分支

核实远端分支包含本次提交。文件清单推送还要在同一个远端版本上逐件核对路径、内容和 SHA-256。目标分支已包含所需内容或提交时复用现有结果。

同一远端操作首次遇到暂时性连接故障后最多重试 3 次（含首次共 4 次）。第 3 次重试仍失败，立即结束本次技能并返回 `failed`。推送中断先回查原分支，已包含原提交即进入核验；确认分支仍在推送前的位置时，才补推同一提交。状态无法核实、分支冲突或权限被拒时直接返回。脚本已计数，调用方沿用这个上限。

## 3. 输出

返回一个 JSON 对象。成功时包含 `operation`、`status`、`repository`、`branch`、`commit`、`verified_head` 和 `remote_verified: true`。文件推送另返回 `files[]`，逐项列出 `path` 与 `sha256`。[文件推送回执示例](assets/push-result.example.json) · [输出字段定义](assets/git-result.schema.json)

| 状态 | 含义 |
| --- | --- |
| `committed` | 已推送，远端核验通过 |
| `already_present` | 目标分支已满足本次请求，远端核验通过 |
| `failed` | 返回 `error_code`、`error` 和 `remote_verified: false`。分支分叉或并发冲突返回 `CONFLICT`；推送结果待核返回 `NOT_VERIFIED`，先回查目标分支再重试 |

无法识别的操作返回 `UNSUPPORTED_OPERATION`。新增操作时，在入口登记操作名，并补充该操作的输入、回执和测试。

**原归档调用**　迁移后仍可从本技能目录运行 `python3 scripts/archive_files.py --repo <仓库>`，沿用原有 `--branch`、`--message`、`--file` 或通过标准输入传[原文件清单](assets/归档文件清单示例.json)。此入口继续返回[原归档回执](assets/archive-result.schema.json)。
