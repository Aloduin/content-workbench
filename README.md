# Context Workbench

Context Workbench 将项目背景、决策历史和经审核的方法论，按任务配方编译成可追溯的上下文包。同一套资料可以交给支持 MCP 的 Agent 按需读取，也可以整理成带引用的摘要供网页版 AI 使用。

**当前发布版本：`v0.1.0`（MVP Phase 1–5 完整基线）**；[V1.3 修订](docs/spec-v1.3-proposal.md)已采纳，正在按 M1.1–M1.8 分阶段实现（M1.1–M1.8 已实现，尚未发布；会话结束 Hook 已推迟）。v0.1.0 覆盖本地资产管理、知识蒸馏与 Skill Testing、四种文档解析与 L2 按需读取、L1 + L2/L3 上下文编译、Vault 隔离缓存与 Promote、网页版剪贴板交付以及 FastMCP stdio 服务（`cw init`、`cw index`、`cw search`、`cw distill`、`cw skill-test`、`cw compose`、`cw read-doc`、`cw promote`、`cw serve-mcp`）。

## 快速开始

准备 Python 3.11+ 和 uv。在仓库根目录用 PowerShell 运行以下命令。数据目录独立于代码仓库，`--home` 优先于 `CW_HOME`，未设置时使用 `~/.context-workbench`。

```powershell
uv sync --locked --group dev
$env:CW_HOME = Join-Path $HOME ".context-workbench"
uv run cw init
```

在 `$CW_HOME/vaults/work/backgrounds/demo.md` 新建以下 UTF-8 文件。若文件已存在，请换用其他文件名和 ID。

```markdown
---
id: bg-demo
type: background
title: 离线检索示例
project: demo
scope: overview
status: active
updated_at: "2026-12-16"
source_refs: []
tags: [示例]
---
项目需要按关键词检索中文技术文档。
```

```powershell
uv run cw index --vault work --list-docs
uv run cw search "技术文档" --vault work --type background --json
uv run cw search "技术文档" --vault personal
uv run cw doctor --vault work
```

首次索引资产时，tiktoken 可能联网下载公共 `cl100k_base` 词表，资料内容在本地处理。离线环境请先在联网环境用相同版本的 tiktoken 准备缓存并设置 `TIKTOKEN_CACHE_DIR`。示例在 work 命中 bg-demo，personal 无法读取它。`cw doctor` 只读检查资产格式版本、索引、重复 ID、同项目多个 active History、未完成审批记录、交接单和离线词表，退出码 0 表示通过或仅有警告，1 表示数据错误，2 表示用法或配置错误。详见 [Phase 1 使用与验证](docs/phase-1.md)。

## 文档导航

| 文档 | 用途 |
| --- | --- |
| [Phase 1 使用与验证](docs/phase-1.md) | 本地资产管理、索引刷新与检索说明 |
| [Phase 2 蒸馏与测试](docs/phase-2.md) | `cw distill`、远程隐私策略、`cw skill-test`、`cw review` 人工审核与中断恢复 |
| [Phase 3 编译与解析](docs/phase-3.md) | 四种文档解析、`cw read-doc`、L1+L2 `cw compose`、预算与安全渲染 |
| [Phase 4 L3 摘要与 Promote](docs/phase-4.md) | L3 Map-Reduce 摘要、Vault 隔离缓存、`cw promote` 与 `--copy` 剪贴板交付 |
| [Phase 5 MCP Server 与验收](docs/phase-5.md) | `cw serve-mcp`、四个硬绑定 Vault 的 MCP Tools 与跨 Agent 对照验收 |
| [多 Agent 开发规范](AGENTS.md) | 任务分工、文件归属、代码规范、Git、版本管理、CI 和交接要求 |
| [变更日志](CHANGELOG.md) | `v0.1.0` 发布说明、兼容性与索引恢复方式 |
| [MVP 项目架构](docs/architecture.md) | 从一次编译理解模块职责、数据流、权限边界和分阶段交付 |
| [V1.2 工程修订（已采纳）](docs/spec-v1.2-proposal.md) | 对 V1.1 的五处生效增量修订，包含字段、约束、算法和验收案例 |
| [V1.3 工程修订（已采纳）](docs/spec-v1.3-proposal.md) | 去锁定路线里程碑 1：格式版本与 doctor、`cw review`、仓库声明、跨工具交接与会话导入，按 M1.1–M1.8 分阶段落地 |
| [V1.1 工程规范原文](docs/spec-v1.1.txt) | 查阅完整资产格式、命令、MCP 接口和验收要求 |

V1.1、已采纳的 V1.2 与 V1.3 增量修订共同构成当前实施基线。增量修订只替换明确列出的条款，其余沿用 V1.1；原文保留不变，便于核对。

## 里程碑 1 进度（V1.3，已采纳）

[V1.3](docs/spec-v1.3-proposal.md) 规划跨工具任务交接，涵盖可恢复的人工审批、完整任务快照、受限的会话导入及两级恢复。轻量恢复保留交接内容，原文核验需要显式备份会话快照。详见[架构中的边界说明](docs/architecture.md)。

| 阶段 | 状态 |
| --- | --- |
| M1.1 格式版本与只读 doctor、M1.2 `cw review`（互斥审批与中断恢复）、M1.3 `.cw/project.yaml` 与逻辑任务、M1.4 工作状态层、MCP 交接工具与基础客户端配置（自 M1.7 提前） | 已实现（未发布） |
| M1.5 手动导入会话快照 | 已实现，未发布 |
| M1.6 `cw state promote` 与 `cw handoff from-session` | 已实现，未发布 |
| M1.7 MCP 交接工具与客户端配置 | 已实现（未发布）。会话结束 Hook 已推迟 |
| M1.8 恢复与验收 | 已实现（未发布），已做真实跨工具切换。恢复步骤见 [Phase 1](docs/phase-1.md#恢复到新机器) |

`uv run cw state promote <交接单 ID> --vault work` 把一份交接单转成 History 草稿，发布仍须 `cw review approve`。见 [Phase 2](docs/phase-2.md#从交接单提升为-history-草稿)。

`uv run cw handoff from-session <doc_id> --vault work --task feat/demo` 用模型把导入的会话整理成交接单。它会调用配置的 Provider，远程须经策略允许和确认。见 [Phase 1](docs/phase-1.md#从会话快照生成交接单)。

可用 `uv run cw import-session session.jsonl --vault work --tool codex --task feat/demo` 导入单个外部文件。仅此 CLI 命令可在绑定业务区的 `sources/<vault>/conversations/` 独占新建脱敏快照。同步前请人工抽查。格式、授权、离线要求与重试见 [Phase 1](docs/phase-1.md#手动导入会话快照)。未实现阶段的命令和配置不属于现行行为。

## 验收目标

选取一个真实项目和一门真实课程，审核蒸馏出的 Skill，再用相同任务分别测试 Codex MCP 和网页版 AI。两端各自比较普通提问与使用上下文包的结果，检查事实准确性、方法论遵循度、遗漏率、Token 效率和引用可追溯性。
