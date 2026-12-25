# Phase 4 L3 动态摘要、Vault 隔离缓存、Promote 与网页版交付

> [V1.3](spec-v1.3-proposal.md) 已采纳，M1.4 已实现：网页版和 MCP 两种目标都会注入工作状态（见 [Phase 3](phase-3.md) §6）。state promote 已实现（见 [Phase 2](phase-2.md#从交接单提升为-history-草稿)），from-session 已实现（见 [Phase 1](phase-1.md#从会话快照生成交接单)）。交接单提升到 History 与现有 L3 摘要提升到 Background 是两条独立路径。§05 的 from-session 需要原文且遵守模型外发策略。

Phase 4 在 Phase 1–3 基线上实现了任务定向 L3 Map-Reduce 摘要、按 Vault 隔离的 `l3_digest_cache`、`cw promote` 草稿晋升以及网页版 `--copy` 剪贴板交付，并将 PDF/DOCX 解析能力衔接到 Distiller。

## 1. L3 任务定向 Map-Reduce 摘要

当编译路由为 `web_chat + auto/force` 或 `mcp_agent + force` 且存在参考文档时，Compiler 触发 L3 摘要：

1. **缓存优先**：按规范化 JSON 计算 V1.2 第 04 项完整指纹（含 `vault`、按 `doc_id` 排序的 `sources[{doc_id, source_scope, content_hash, parser_version}]`、`task_focus_hash`、`prompt_version`、`prompt_content_hash`、`provider`、`model_id`、含有效 `l3_budget_limit` 的 `generation_params_hash`、`output_schema_version`、`compiler_version`）。
2. **远程策略检查**：缓存未命中且重新生成前，强制执行 Vault 远程 LLM 策略与显式确认。
3. **Map-Reduce 与溯源**：按章节/页码/段落切分授权文档，逐块提取带 `doc_id`、定位区间和 `content_hash` 的证据，Reduce 合并为 `<task_specific_digest trust_level="untrusted_source_digest">`。无法核验的结论标记为 `[待核验]`。超预算时按优先级压缩并保留来源引用，无法满足最小可溯源摘要时抛出 `TokenBudgetError`。

## 2. Vault 隔离缓存与权限复核

- `l3_digest_cache` 使用 `(vault, cache_key)` 联合主键，仅允许 `personal` / `work`。
- 两个 Vault 对同一份 `shared` 文档执行相同任务时，各自独立缓存、互不可见。
- 命中缓存或执行 `cw promote` 前，重新核对所有来源的当前 Scope、真实路径、文件哈希和定位区间；权限被撤销时直接抛 `VaultAccessError`，源文件变更时缓存失效。
- 查询不存在或属于其他 Vault 的键时，统一返回 `缓存不可用`，不暴露其他 Vault 存在性。

## 3. 网页版剪贴板交付与 `cw promote`

```powershell
# 为网页版 AI 编译 L1 + L3 上下文包并复制到剪贴板
uv run cw compose --vault work --recipe recipe-tech-solution --task "评审单卡方案" --target web_chat --copy

# 将可用的 L3 缓存摘要晋升为当前 Vault 的 Background 草稿（强制 status: draft）
uv run cw promote <l3_cache_key> --vault work --as bg-promoted-01 --project medical-ai --scope architecture
```

- `--copy` 失败时仍保留已落盘的 `packages/<vault>/<package_id>.md` 并明确报错，绝不声称复制成功。
- `cw promote` 生成的 Background 草稿通过 `promoted_from_cache_key` 和完整 `source_refs` 保留原始来源定位与哈希；即使缓存被清理，仍可从草稿核对原始文档。
