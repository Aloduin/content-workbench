# Phase 5 FastMCP Server 与跨 Agent 验收

> [V1.3](spec-v1.3-proposal.md) 已采纳。`--project-dir` 与 `compile_context` 的 `task` 参数已随 M1.3 实现，`include_work_state`（默认 true）已随 M1.4 实现；record_handoff 与 get_work_state 尚未实现。Hook 默认关闭，必须先核验客户端契约和本机项目绑定。当前版本仅支持下列四个工具。

Phase 5 实现了进程启动时硬绑定单一 Vault 的 FastMCP stdio 服务（`cw serve-mcp`）和四个 MCP Tools，与 CLI 共用同一套权限、索引、解析与编译核心，完成 Context Workbench MVP 全部工程闭环。

## 1. 启动与客户端接入

```powershell
# 启动绑定 work Vault 的 MCP Server（stdio）
uv run cw serve-mcp --vault work

# 若需同时接入 personal Vault，须启动独立的 MCP 进程
uv run cw serve-mcp --vault personal
```

如已在仓库根目录执行 `uv tool install .`，并确保客户端能从 PATH 调用 `cw`、继承用户的 `CW_HOME`，可参考以下 JSON 片段配置 work 项目。按客户端实际格式调整，personal 项目单独配置独立进程，避免向同一项目同时暴露两个 Vault。

```json
{
  "mcpServers": {
    "cw-work": {
      "command": "cw",
      "args": ["serve-mcp", "--vault", "work"]
    }
  }
}
```

## 2. 四个 MCP Tools（禁止外部 `vault` 参数）

| Tool | 输入参数 | 行为与安全约束 |
| --- | --- | --- |
| `compile_context` | `task_prompt`, `recipe_id?`, `add_l1_ids?`, `add_l2_doc_ids?`, `task?` | `task` 只选择仓库所声明项目内的逻辑任务，不能指定项目或 Vault，也不替代 `task_prompt`；未传 `recipe_id` 时用声明中的 `default_recipe`；每次请求重新读取声明，声明无效或 Vault 不符时拒绝；固定 `target_mode=mcp_agent`，返回 `rendered_context` 与精简 `debugger`；L2 仅含 Manifest 目录，不含原始全文；无终端确认通道时远程 L3 失败关闭 |
| `read_doc` | `doc_id`, `heading?` / `start_line`..`end_line` / `start_page`..`end_page` / `start_paragraph`..`end_paragraph` | 仅接受已索引 `doc_id`，拒绝任意路径；复核 Scope 与真实路径；返回内容固定标注 `untrusted_source_excerpt` |
| `search_assets` | `query`, `asset_type?`, `limit=5` | SQL 层与磁盘哈希双重校验，仅搜索绑定 Vault 与授权 `shared` verified Skill |
| `propose_history_snapshot` | `project`, `decisions`, `open_tasks`, `summary`, `title?`, `previous_snapshot_id?`, `open_questions?`, `tags?` | 仅在 `vaults/<bound_vault>/histories/drafts/` 独占新建 `status: draft` 快照，绝不覆盖或修改当前 `active` 快照 |

`cw serve-mcp --vault <vault> [--project-dir <dir>]` 中的 `--project-dir` 只决定到哪里查找 `.cw/project.yaml`（缺省为进程工作目录），不改变绑定的 Vault，也不授予任何权限。Python 入口 `create_mcp_server(binding)` 同样在启动时固定当前目录，相对目录也以启动目录为基准。每次编译重新读取声明并解析任务。声明中的 `vault` 与启动绑定不一致时，`compile_context` 被拒绝，`search_assets`、`read_doc` 与 `propose_history_snapshot` 不受影响。在不可信的第三方仓库里启用 MCP 有提示注入风险，建议只在自己的仓库中以项目级配置启用。

## 3. 真实场景对照验收清单（V1.1 第 9.7 节）

自动化 CI 已覆盖 V1.1 第 9.1–9.5 节全部边界与隔离测试。发布前人工闭环验收按以下步骤执行并保留脱敏记录：

1. 选取一门真实课程执行 `cw distill skill --stage 1` → 人工修订 → `--stage 2` → `cw skill-test`（覆盖 `applicable` / `boundary` / `non_applicable` 三类场景）→ 人工审核后标记 `verified`。
2. 将真实项目资料整理为 `Background` + `History`，原始长文档放入 `sources/<vault>/documents/` 并执行 `cw index --vault <vault> --list-docs`。
3. 编写 `Recipe`，分别交付给：
   - **MCP Agent（Codex / Claude / Gemini）**：通过 `cw serve-mcp --vault <vault>` 调用 `compile_context` 与 `read_doc` 按需读取章节。
   - **网页版 AI**：通过 `cw compose --vault <vault> --recipe ... --target web_chat --copy` 交付带溯源引用的 L3 摘要上下文包。
4. 两端均以「无上下文包普通提问」为 Baseline，从**事实准确性、方法论遵循度、遗漏率、Token 效率、可追溯性**五个维度记录对照结果。
