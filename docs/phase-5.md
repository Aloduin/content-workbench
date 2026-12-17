# Phase 5 FastMCP Server 与跨 Agent 验收

Phase 5 实现了进程启动时硬绑定单一 Vault 的 FastMCP stdio 服务（`cw serve-mcp`）和四个 MCP Tools，与 CLI 共用同一套权限、索引、解析与编译核心，完成 Context Workbench MVP 全部工程闭环。

## 1. 启动与客户端接入

```powershell
# 启动绑定 work Vault 的 MCP Server（stdio）
uv run cw serve-mcp --vault work

# 若需同时接入 personal Vault，须启动独立的 MCP 进程
uv run cw serve-mcp --vault personal
```

在支持 MCP stdio 的客户端（如 Codex、Claude Code、Gemini CLI）中，可按业务区分别配置两个独立 Server：

```json
{
  "mcpServers": {
    "cw-work": {
      "command": "uv",
      "args": ["run", "--directory", "D:/Projects/PythonProjects/Agent/content-workbench", "cw", "serve-mcp", "--vault", "work"],
      "env": { "CW_HOME": "C:/Users/YourName/.context-workbench" }
    },
    "cw-personal": {
      "command": "uv",
      "args": ["run", "--directory", "D:/Projects/PythonProjects/Agent/content-workbench", "cw", "serve-mcp", "--vault", "personal"],
      "env": { "CW_HOME": "C:/Users/YourName/.context-workbench" }
    }
  }
}
```

## 2. 四个 MCP Tools（禁止外部 `vault` 参数）

| Tool | 输入参数 | 行为与安全约束 |
| --- | --- | --- |
| `compile_context` | `task_prompt`, `recipe_id?`, `add_l1_ids?`, `add_l2_doc_ids?` | 固定 `target_mode=mcp_agent`，返回 `rendered_context` 与精简 `debugger`；L2 仅含 Manifest 目录，不含原始全文；无终端确认通道时远程 L3 失败关闭 |
| `read_doc` | `doc_id`, `heading?` / `start_line`..`end_line` / `start_page`..`end_page` / `start_paragraph`..`end_paragraph` | 仅接受已索引 `doc_id`，拒绝任意路径；复核 Scope 与真实路径；返回内容固定标注 `untrusted_source_excerpt` |
| `search_assets` | `query`, `asset_type?`, `limit=5` | SQL 层与磁盘哈希双重校验，仅搜索绑定 Vault 与授权 `shared` verified Skill |
| `propose_history_snapshot` | `project`, `decisions`, `open_tasks`, `summary`, `title?`, `previous_snapshot_id?`, `open_questions?`, `tags?` | 仅在 `vaults/<bound_vault>/histories/drafts/` 独占新建 `status: draft` 快照，绝不覆盖或修改当前 `active` 快照 |

## 3. 真实场景对照验收清单（V1.1 第 9.7 节）

自动化 CI 已覆盖 V1.1 第 9.1–9.5 节全部边界与隔离测试。发布前人工闭环验收按以下步骤执行并保留脱敏记录：

1. 选取一门真实课程执行 `cw distill skill --stage 1` → 人工修订 → `--stage 2` → `cw skill-test`（覆盖 `applicable` / `boundary` / `non_applicable` 三类场景）→ 人工审核后标记 `verified`。
2. 将真实项目资料整理为 `Background` + `History`，原始长文档放入 `sources/<vault>/documents/` 并执行 `cw index --vault <vault> --list-docs`。
3. 编写 `Recipe`，分别交付给：
   - **MCP Agent（Codex / Claude / Gemini）**：通过 `cw serve-mcp --vault <vault>` 调用 `compile_context` 与 `read_doc` 按需读取章节。
   - **网页版 AI**：通过 `cw compose --vault <vault> --recipe ... --target web_chat --copy` 交付带溯源引用的 L3 摘要上下文包。
4. 两端均以「无上下文包普通提问」为 Baseline，从**事实准确性、方法论遵循度、遗漏率、Token 效率、可追溯性**五个维度记录对照结果。
