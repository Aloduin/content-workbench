# 变更日志

软件版本采用[仓库版本管理规则](AGENTS.md)。工程规范版本独立维护。发布时再将未发布条目归入对应版本并记录日期。

## 未发布

### Phase 5 · FastMCP Server 与 MVP 闭环

- 新增 `pi_cli` 轻量 CLI Provider 适配（`src/cw/llm.py`），支持以 `--no-tools --no-session` 非交互方式复用本机 Pi Agent 执行蒸馏、Skill Testing 与 L3 摘要；默认按远程策略（`remote=True`）走 Vault 外发与显式确认。
- 新增官方 `mcp` SDK（提供 `FastMCP`）依赖与 `src/cw/mcp_server.py`，实现启动时硬绑定单一业务 Vault 的 FastMCP stdio 服务（`cw serve-mcp --vault <vault>`）。
- 暴露四个无 `vault` 参数的 MCP Tools：`compile_context`（固定 `mcp_agent`）、`read_doc`（仅已索引 `doc_id`、标注不可信数据）、`search_assets`（SQL 与磁盘双重隔离校验）和 `propose_history_snapshot`（独占写入 `histories/drafts/` 草稿，不修改已有 `active` 快照）。
- 补充 MCP 双向 Vault 隔离、Tool Schema 契约检查及端到端 FastMCP 协议测试（`tests/test_mcp_tools.py`）和 [Phase 5 接入与验收指南](docs/phase-5.md)。

### Phase 4 · L3 动态摘要、隔离缓存、Promote 与剪贴板交付

- 新增 `pyperclip>=1.9` 依赖（V1.1 第 0.2 节）及 `l3_digest_cache` 缓存表（`(vault, cache_key)` 联合主键，兼容 `user_version=2`），新增默认模板 `templates/l3_digest_v1.md`。
- 新增 `src/cw/cache.py`，实现 V1.2 第 04 项规范化 JSON 指纹（含有效 `l3_budget_limit`）、任务定向 Map-Reduce 溯源摘要、预算优先级压缩、命中/Promote 前全量权限与定位复核、防存在性探测错误以及 `cw promote` 晋升为 `status: draft` 的 Background。
- `src/cw/compiler.py` 与 `src/cw/cli.py` 接入 `web_chat + auto/force` 与 `mcp_agent + force` L3 路由、`cw compose --copy`（失败不覆盖已保存包）和 `cw promote`；`src/cw/distiller.py` 衔接 PDF/DOCX 文本提取。

### Phase 3 · 文档解析、L2 按需读取与 L1 + L2 编译器

- 新增 `pymupdf`、`python-docx` 依赖（V1.1 第 0.2 节）及统一估算模块（`src/cw/tokenizer.py`），SQLite 新增 `l2_manifest_cache` 缓存表（向后兼容 `user_version=2`）。
- 新增四种文档解析器与按需读取模块（`src/cw/manifest.py`）：支持 Markdown、TXT、PDF（书签 / 启发式 / 仅页码 / 扫描件识别）和 DOCX（Heading 样式 / 段落 / 表格），`read_doc` 仅接受已索引 `doc_id` 且禁止多定位冲突与越界回退全文。
- 新增安全 XML 渲染器（`src/cw/renderer.py`）与 L1 + L2 编译器（`src/cw/compiler.py`），完整实现状态过滤、同项目多 active History 冲突检测、V1.2 Token 预算与整包二次核算、不可变包落盘与 Debugger 诊断。
- CLI 新增 `cw compose`（含安全 `--export` 与 `--force`）和 `cw read-doc` 命令。

### Phase 2 · 蒸馏、隐私策略与 Skill Testing

- 新增 `openai` SDK 依赖及统一 LLM 适配层（`src/cw/llm.py`），支持版本化 Prompt 模板、不可信材料 XML 转义隔离、按 Vault 生效的远程 LLM 隐私策略及交互确认，禁止本地失败静默回退云端。
- 新增 `cw distill` 命令（`src/cw/distiller.py`），支持课程两阶段蒸馏为 Skill 草稿、项目文档蒸馏为 Background 草稿、长对话蒸馏为 History 草稿（写入 `histories/drafts/` 且独占不覆盖）；所有 AI 产出强制 `status: draft`。
- 新增 `cw skill-test` 命令（`src/cw/skill_eval.py`），支持三层测试（静态检查、自动输出检查、可选 LLM Judge），在 `packages/<vault>/skill_evals/` 下保存不可变审计报告并强制保留人工审核环节。

### Phase 1 · 本地资产管理（已对齐 V1.2）

- 新增 `cw init`、`cw index` 和 `cw search`，支持四类资产、中文关键词检索、文档指纹和 Token 估算。
- 采纳 V1.2 工程修订：`assets_meta` 升级为 `(vault, id)` 联合主键（索引结构版本 `2`），Recipe 与引用解析采用裸 ID（仅当前 Vault）和 `shared:<id>` 显式前缀。
- `HistoryAsset` 支持 `draft` 状态、`histories/drafts/` 目录、`previous_snapshot_id` 与 `open_questions`；`BackgroundAsset` 支持 `promoted_from_cache_key`；`SkillAsset` 支持 `publications`、`publication_id` 与 `provenance`，共享区非法文件采用 fail-closed 中止索引。
- personal 和 work 分区检索，支持显式共享的 verified Skill。索引更新失败时回滚。
- 新增 Windows 与 Ubuntu 的 Python 3.11、3.13 验证矩阵。

### 兼容性与恢复

索引结构版本已从 `1` 升至 `2`（`assets_meta` 改为 `(vault, id)` 联合主键）。若存在旧版 `user_version=1` 的索引文件，请先备份工作区，将 `index/context.db` 移出索引目录，再对两个业务 Vault 分别运行 `cw index --vault <vault> --rebuild`。既有 Recipe 引用共享 Skill 时须补充 `shared:` 前缀；`vaults/shared/skills/` 中的共享副本须补齐 `provenance` 及对应发布字段。保留原始资料和资产文件。
