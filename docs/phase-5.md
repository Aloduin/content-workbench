# Phase 5 FastMCP Server 与跨 Agent 验收

> [V1.3](spec-v1.3-proposal.md) 已采纳。`--project-dir` 与 `compile_context` 的 `task` 参数已随 M1.3 实现，`include_work_state`（默认 true）已随 M1.4 实现；`record_handoff`、`get_work_state` 与 `cw client-config` 已实现，见 §4–5。会话结束 Hook 已推迟出里程碑 1，没有 `--with-hooks`，会话用 `cw import-session` 手动导入。

Phase 5 实现了进程启动时硬绑定单一 Vault 的 FastMCP stdio 服务（`cw serve-mcp`）和 MCP Tools（V1.1 的四个加 V1.3 的两个），与 CLI 共用同一套权限、索引、解析与编译核心，完成 Context Workbench MVP 全部工程闭环。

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

## 2. MCP Tools（禁止外部 `vault` 参数）

| Tool | 输入参数 | 行为与安全约束 |
| --- | --- | --- |
| `compile_context` | `task_prompt`, `recipe_id?`, `add_l1_ids?`, `add_l2_doc_ids?`, `task?`, `include_work_state?` | `task` 只选择仓库所声明项目内的逻辑任务，不能指定项目或 Vault，也不替代 `task_prompt`；未传 `recipe_id` 时用声明中的 `default_recipe`；每次请求重新读取声明，声明无效或 Vault 不符时拒绝；固定 `target_mode=mcp_agent`，返回 `rendered_context` 与精简 `debugger`；L2 仅含 Manifest 目录，不含原始全文；无终端确认通道时远程 L3 失败关闭 |
| `read_doc` | `doc_id`, `heading?` / `start_line`..`end_line` / `start_page`..`end_page` / `start_paragraph`..`end_paragraph` | 仅接受已索引 `doc_id`，拒绝任意路径；复核 Scope 与真实路径；返回内容固定标注 `untrusted_source_excerpt` |
| `search_assets` | `query`, `asset_type?`, `limit=5` | SQL 层与磁盘哈希双重校验，仅搜索绑定 Vault 与授权 `shared` verified Skill |
| `get_work_state` | `task?` | 返回当前任务未过期的交接单（默认 1 份）与 `latest_id`，整体标记 `unreviewed_work_state`。超过单份上限的文件不返回内容；`max_tokens_total` 只限制编译结果。存在更高版本的文件时 `write_blocked` 为 true |
| `record_handoff` | `goal`, `done?`, `in_progress?`, `proposed_decisions?`, `pitfalls?`, `next_steps?`, `files?`, `open_questions?`, `task?`, `previous_handoff_id?` | 脱敏后独占新建交接单。`tool` 取自握手的客户端名称；前序不一致返回 `handoff_conflict`；返回 ID、task_key、expires_at 与脱敏计数 |
| `propose_history_snapshot` | `project`, `decisions`, `open_tasks`, `summary`, `title?`, `previous_snapshot_id?`, `open_questions?`, `tags?` | 仅在 `vaults/<bound_vault>/histories/drafts/` 独占新建 `status: draft` 快照，绝不覆盖或修改当前 `active` 快照 |

`cw serve-mcp --vault <vault> [--project-dir <dir>]` 中的 `--project-dir` 只决定到哪里查找 `.cw/project.yaml`（缺省为进程工作目录），不改变绑定的 Vault，也不授予任何权限。Python 入口 `create_mcp_server(binding)` 同样在启动时固定当前目录，相对目录也以启动目录为基准。每次编译重新读取声明并解析任务。声明中的 `vault` 与启动绑定不一致时，`compile_context`、`get_work_state`、`record_handoff` 被拒绝，`search_assets`、`read_doc` 与 `propose_history_snapshot` 不受影响。在不可信的第三方仓库里启用 MCP 有提示注入风险，建议只在自己的仓库中以项目级配置启用。

## 3. 真实场景对照验收清单（V1.1 第 9.7 节）

自动化 CI 已覆盖 V1.1 第 9.1–9.5 节全部边界与隔离测试。发布前人工闭环验收按以下步骤执行并保留脱敏记录：

1. 选取一门真实课程执行 `cw distill skill --stage 1` → 人工修订 → `--stage 2` → `cw skill-test`（覆盖 `applicable` / `boundary` / `non_applicable` 三类场景）→ 人工审核后标记 `verified`。
2. 将真实项目资料整理为 `Background` + `History`，原始长文档放入 `sources/<vault>/documents/` 并执行 `cw index --vault <vault> --list-docs`。
3. 编写 `Recipe`，分别交付给：
   - **MCP Agent（Codex / Claude / Gemini）**：通过 `cw serve-mcp --vault <vault>` 调用 `compile_context` 与 `read_doc` 按需读取章节。
   - **网页版 AI**：通过 `cw compose --vault <vault> --recipe ... --target web_chat --copy` 交付带溯源引用的 L3 摘要上下文包。
4. 两端均以「无上下文包普通提问」为 Baseline，从**事实准确性、方法论遵循度、遗漏率、Token 效率、可追溯性**五个维度记录对照结果。

## 4. 客户端配置

`cw client-config claude-code|codex --vault <v>` 只向标准输出打印配置片段和建议的 Agent 指引，不写任何文件，不含绝对路径、用户名或密钥。需要 `uv tool install .` 让 `cw` 进入 PATH。

- Claude Code：合并到仓库根目录的 `.mcp.json`。服务在项目目录启动并继承用户环境变量。
- Codex：默认只向 MCP 进程传递白名单环境变量，片段用 `env_vars = ["CW_HOME", "TIKTOKEN_CACHE_DIR"]` 转发工作区位置和离线词表缓存，未设置的变量会跳过。未设置 `cwd` 时使用会话目录。建议放在受信任仓库的 `.codex/config.toml`，避免全局启用。

两个交接工具拒绝未知参数名。离线环境设置 `TIKTOKEN_CACHE_DIR` 时须确认客户端会把它传给 MCP 进程。

仓库还需要 `.cw/project.yaml`（见 [Phase 3](phase-3.md) §5）。

## 5. 客户端契约记录（2026-12-21 核对）

| 客户端 | 版本与来源 | 握手名称 | 记录为 |
| --- | --- | --- | --- |
| Claude Code | 2.1.354，本机实测握手；`.mcp.json` 见 code.claude.com/docs/en/mcp | `claude-code` | `claude-code` |
| Codex | openai/codex `ec64085fae93` 源码（`codex-rs/codex-mcp`、`rmcp-client`）；本机 0.180.0 实测握手与两个交接工具（2026-12-27，`codex exec`） | `codex-mcp-client` | `codex` |

其他名称记为 `other`。握手名称由客户端自报，只用于标注来源，不授予权限。
