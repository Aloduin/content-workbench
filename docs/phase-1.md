# Phase 1 使用与验证

> [V1.3](spec-v1.3-proposal.md) 已采纳。§05 的手动会话导入已实现（未发布），索引与蒸馏仍不写原文。恢复时需提供 Recipe 依赖的文件。

从 [快速开始](../README.md) 建立数据目录。运行 `uv run cw --help` 查看命令。重复执行 init 会补齐目录和索引表，保留已有配置与资产。默认不绑定 Vault，需要时可在 config/settings.yaml 将 default_vault 改成 work 或 personal。

## 文件与状态

| 目录（相对业务 Vault） | 格式 | 可用状态 |
| --- | --- | --- |
| backgrounds/ | Markdown | draft、active、archived |
| histories/、histories/drafts/ | Markdown | draft、active、archived |
| skills/ | Markdown | draft、verified、deprecated |
| recipes/ | YAML | draft、active、archived |

每项资产一个文件。常规资产直接放在上述目录，History 草稿放在 `histories/drafts/`。Markdown 使用 YAML Frontmatter，Recipe 使用独立 YAML。字段见 [V1.1 第 2 节](spec-v1.1.txt) 与 [V1.2 工程修订](spec-v1.2-proposal.md)。示例中省略的哈希需要换成完整 SHA-256，来源路径使用正斜杠，不能写入 vault 字段。按 V1.2，资产按 `(vault, id)` 联合唯一：不同 Vault 允许同名 ID，同一 Vault 内重复 ID 会报告两个冲突文件并回滚事务。Recipe 中的裸 ID 仅解析当前 Vault，共享 Skill 必须显式写为 `shared:<id>`。

- personal 和 work 分别只能读取自身及获准的 shared 资料。配置中的 allowed_source_scopes 可以缩小范围。禁用共享 Skill 时将 shared_asset_types 改成空列表。
- 共享发布由用户审核内容后，将 verified 的单文件 Skill 副本显式放到 `vaults/shared/skills/`，并声明 `provenance`（`private_retained` 须带 `publication_id` 且省略 `source_course`；`shared_source` 须带 `source_course` 与 `shared` Scope 的 `source_refs`）。`vaults/shared/skills/` 中出现未发布、非 verified、缺发布字段或夹带私有引用的文件会按 fail-closed 策略中止并回滚索引。手工发布时还要核查正文、标签、示例。未实现自动脱敏。
- 当前检索用于管理资产，本库会显示草稿和历史状态（含 `histories/drafts/`）。共享区仅显示通过发布校验的 verified Skill。正式编译时的状态筛选留给 Phase 3。

## 刷新与查询

修改文件后重新执行 `cw index --vault work`。索引在单个事务内更新。assets 是当前范围内的资产数，updated 是本次写入或替换的资产数，documents 是支持的原始文件数。删除或变更文件后，搜索会跳过已失效内容。添加 `--rebuild` 重建获准范围，其他业务 Vault 的私有索引保持不变。删除整个 context.db 后，需对两个 Vault 分别执行索引。

原始资料放入 sources/<scope>/ 下。每次索引重新扫描获准范围的 Markdown、TXT、PDF 和 DOCX，按文件字节计算哈希，不改写原文。加 `--list-docs` 可获取 doc_id、Scope、相对路径及哈希。首次编写 Recipe 时先索引原文，再填入返回的 doc_id。当前会校验 Recipe 所列全部引用是否可见，缺失或越权都会停止索引。来源引用校验范围和路径，历史哈希不要求与原文件当前版本一致。

`cw search "关键词" --vault work --type skill --limit 5 --json` 使用 jieba 和 SQLite FTS5 进行词项检索，多词要求同时命中。可省略类型，limit 允许 1 至 100。仅搜索资产，原始文档全文不进入 FTS。Token 数是 cl100k_base 估算值，保存在索引中，不回写资产文件。

索引文件含资产文本，请按私有数据保护。Vault 边界适用于 cw 命令，不隔离能直接读取整个本地目录的操作系统用户。工作区内拒绝符号链接、越界目录联接及多硬链接文件。

## 实现与验证

- Typer 和 Rich 提供 CLI 与表格，Pydantic v2 校验契约。PyYAML 的安全加载器同时处理配置和 Frontmatter，拒绝重复键并保留 off 字符串，避免为简单头部分隔重复引入解析依赖。
- SQLite 使用 Python 自带模块。jieba 提供中文分词，tiktoken 估算 Token。Hatchling 仅用于构建，pytest 和 Ruff 仅用于开发。当前无模型调用、数据库服务或后台进程。
- 按 [AGENTS.md](../AGENTS.md) 第 5 节执行锁文件、格式、测试和构建检查。CI 覆盖 Windows 和 Ubuntu 的 Python 3.11、3.13。测试使用临时目录和合成资产，符号链接用例需要系统创建链接的权限。

## 格式版本与 cw doctor

**格式版本（V1.3 §01）**　Background、History、Skill、Recipe 可选地在顶层写 `format_version: 1`。缺省视为 `1`（V1.2 格式），既有文件无需改写，蒸馏、Promote 也不会新增该字段。读取时先核对版本，再做 Schema 校验。高于当前 cw 支持范围（目前为 `1`）时报告“需要升级 cw”：`cw index` 中止并回滚本次更新，编译同样拒绝该资产，不按旧格式猜测。非正整数、布尔值或字符串版本直接视为无效。v0.1.0 的旧版 cw 不认识该字段，显式写入会触发其未知字段错误，请在所有设备升级后再使用。

**cw doctor**　`cw doctor --vault work [--json]` 只读检查，不创建、修复或刷新任何内容：

- cw 版本、索引结构版本、各类资产的 `format_version` 分布与不支持的版本；
- 格式错误的资产、同库重复 ID、同项目多个 `active` History；
- Recipe 引用的资产或文档缺失、被 Vault 策略拒绝，或资产类型与所在分组不符。History 的前序必须是本 Vault 同项目的 History，允许引用已归档版本；
- 索引缺失、版本不符、不可只读打开，以及索引与文件不一致（仅警告，需手动 `cw index`）；
- `operations/<vault>/` 中未完成的审批记录；
- 每次直接读取本地 cl100k_base 词表，核验 SHA-256 与词条格式。即使进程已加载词表，磁盘缓存缺失、损坏或被显式禁用仍报错；
- 数据工作区属于 Git 仓库时，`conversations/`、`operations/`、`index/`、`packages/` 是否被忽略或已被跟踪（仅警告，不修改配置）。

退出码：`0` 通过或仅有警告，`1` 存在数据错误或必需检查无法完成，`2` 用法或配置错误（例如 Vault 未注册、未执行 `cw init`）。链接、越界等未授权访问立即中止并以 `1` 退出，不降级为警告。输出只涉及绑定的 Vault 与获准的共享 Skill。

省略版本字段与显式填写 `format_version: null` 含义不同，后者和空值均无效。

Doctor 可以只读检查已完成检查点且无辅助文件的 WAL 索引。若发现 SQLite 的 `-wal`、`-shm`、`-journal` 文件或检查期间索引发生变化，返回 `index_unreadable` 并退出 1。等待数据库正常关闭后重试，切勿手工删除日志文件。

`--project-dir <dir>`（缺省为当前目录）额外检查 `.cw/project.yaml`（M1.3）：声明格式与大小、链接与硬链接、`vault` 是否与 `--vault` 一致（不符报 `project_vault_mismatch`）、`default_recipe` 是否为本 Vault 的 `active` Recipe（`default_recipe_unusable`），项目在本 Vault 没有 `active` Background 或 History 时给出警告，并显示默认任务的解析结果。找不到声明只提示。该检查不写任何文件。

项目诊断的 JSON `exit_code` 与进程退出码一致。若多项检查失败，取最高退出码。

| 条件 | 诊断码 | 退出码 |
| --- | --- | --- |
| 指定目录不存在或指向普通文件 | `project_directory_invalid` | 2 |
| 权限或 I/O 问题导致无法检查项目目录 | `project_directory_unavailable` | 1 |
| 声明版本超出支持范围 | `format_unsupported` | 1 |
| 声明内容非法或发现不允许的链接 | `project_declaration_invalid` | 1 |
| 声明与绑定 Vault 不符 | `project_vault_mismatch` | 1 |

交接单检查已随 M1.4 加入：统计过期数量（仅警告），损坏、时间不可信或版本过高的文件按错误报告，含疑似密钥的文件给出警告。会话快照检查随 M1.5 加入。

## 手动导入会话快照

在声明了 `.cw/project.yaml` 的仓库内运行，或用 `--project-dir` 指定目录。省略 `--task` 时使用有效 Git 分支。必须显式指定业务 Vault、工具及一个位于 CW_HOME 外的 UTF-8 普通文件，最大 50 MiB。拒绝链接、目录联接、多硬链接和设备文件。

```sh
uv run cw import-session session.jsonl --vault work --tool codex --task feat/demo
uv run cw import-session chat.jsonl --vault work --tool claude-code --task feat/demo
uv run cw import-session notes.md --vault work --tool manual --task feat/demo
```

解析器 v1 依据 2026-12-21 本机日志字段核对。Claude Code 2.1.354 使用 `sessionId` 与 user/assistant 消息，Codex 0.177.4 使用 `session_meta.id` 和 `response_item`。仅保留对话、时间、工具名、参数规模与最长 2,000 字符的工具输出，超长输出整体省略。Codex 0.180.0 的日志于 2026-12-27 复核可解析。缺少会话身份或项目目录明确不符时拒绝。遇到解析器不认识的事件类型或内容结构时整份拒绝，客户端升级新增事件类型后需要先更新 cw。每次导入（含日志目录相符时）都须在真实终端输入显示的 Vault/项目/任务，非交互环境一律拒绝。manual 支持 Markdown 和 TXT，整篇脱敏，不推断角色或轮次。私钥起始标记缺少结束行时，从该处到文件末尾全部删除，确认前会提示行号与行数。

仅在 `sources/<vault>/conversations/<tool>/` 独占新建 Markdown。返回 JSON 含 `doc_id`、整份文件的 `content_hash` 和 `redaction_hits`。结构化快照可用 `cw read-doc` 按标题 `Turn 1` 或行号定位。相同任务和来源下，脱敏正文未变时复用原文件。manual 以本机规范化路径的哈希识别来源，移动文件会产生新身份。

命令不调用模型，不下载词表。若提示 `indexing pending`，快照已保留，检查离线词表缓存和索引权限，使用相同输入与任务重试。导入只更新该文档及 L2 清单。doctor 校验快照与交接引用，可选原文缺失时警告，越权或哈希不符时报错。脱敏可能漏掉敏感信息，同步前请人工抽查。没有 MCP 导入入口、目录监控或 Hook。

结构化日志逐条脱敏。Codex 自动注入的 AGENTS.md 指令、环境上下文和 configuration_update 事件不计入对话。日志目录须与声明根目录一致，或可核实为同一仓库、同一项目的子目录。日志自报的目录不能替代确认。项目或任务名命中敏感规则时拒绝导入。

发布使用 Windows 独占重命名、Linux renameat2 或 macOS renamex_np。系统不支持独占重命名时拒绝发布。进程突然退出可能在目标目录留下 `.session-*.tmp`，其中可能含脱敏后的会话内容。该文件不进入索引，也不阻塞审批。

## 从会话快照生成交接单

```sh
uv run cw init   # 已有工作区运行一次，补装 handoff_from_session_v1 模板，不覆盖既有文件
uv run cw handoff from-session <doc_id> --vault work --task feat/demo
```

`doc_id` 取自 `import-session` 的返回值。快照必须属于绑定 Vault，且项目与任务和当前解析结果一致，原文完整性有误时拒绝。以上检查和前序交接单的格式版本检查都在调用模型前完成。

- **模型与外发**：默认使用 `llm.default_provider`，可用 `--provider`、`--model` 指定。远程 Provider 须 Vault 策略允许并经终端确认，确认清单含快照和一并发送的前序交接单。调用失败不回退到其他 Provider。发送前按当前规则再次脱敏。
- **长会话**：整份输入超过 `work_state.from_session_max_input_tokens`（默认 16000，估算值）时按消息取舍。首条用户消息至少保有四分之一额度，并取得最新消息用剩的部分，其余消息从新到旧装入。过长的单条保留消息头与首尾两端；后面还有更早的消息时，单条最多占一半额度，有余量再放宽。`manual` 快照按空行分段。输出给出 `truncated`、`omitted_messages` 与 `shortened_messages`，终端另有提示。被省略或截短的内容可能不会体现在交接单中，请自行核对。请按模型的实际上下文调整上限。
- **继承**：前序的 `in_progress`、`proposed_decisions`、`pitfalls`、`next_steps`、`open_questions` 由 cw 带入新记录，模型只能按编号声明哪些已解决。出现在新 `done` 中的进行项和下一步、出现在新 `in_progress` 中的下一步视为已推进。`goal` 与 `done` 由模型重写。
- **写入**：结果是一份新的未审核交接单，`tool` 取快照来源，`session_ref` 与内容哈希由 cw 填写。生成期间若有新记录写入，返回 `handoff_conflict`，重试即可。
- **超限**：`done` 与 `files` 不继承，模型给出超过 20 项时保留前 20 项并写入 `warnings`。其余列表超过 20 项，或合并后超过单份 Token 上限时拒绝写入，不删减已继承内容。可重试、调高 `max_tokens_per_note` 与 `max_tokens_total`，或改由 Agent 通过 `record_handoff` 写一份精简记录。

命令只在 CLI 提供，没有 MCP 入口。返回 JSON 含 `id`、`task_key`、`expires_at`、`session_ref`、`previous_handoff_id`、`carried_over`、`tool`、`omitted_messages`、`shortened_messages`、`truncated`、`redactions` 和 `warnings`（截短的列表、被忽略的损坏交接单）。远程确认提问写在 stderr，stdout 只含结果。

## 恢复到新机器

索引不复制，一律在新机器重建。备份前先处理未完成的审批（`cw doctor` 会报告）。

| 内容 | 轻量恢复 | 完整恢复 |
| --- | --- | --- |
| 仓库（含 `.cw/project.yaml`）与当前分支 | 需要 | 需要 |
| `config/`、`vaults/<vault>/`、`vaults/shared/`、`state/<vault>/` | 需要 | 需要 |
| `sources/` | 只补齐 Recipe 必需文件等索引硬依赖 | 全部获准的原文，含会话快照 |

`config/` 中不应含密钥。密钥和离线词表缓存在新机器上另行配置，离线词表见 [README](../README.md)。恢复时保持 `allow_remote_llm: false`，需要时再开启。

```sh
uv tool install .
cw init                  # 补齐缺失目录和模板，不覆盖已有文件
cw index --vault work
cw doctor --vault work   # 在仓库目录运行
```

轻量恢复后，未带回原文的交接单标记 `source_unavailable`，交接文本仍可用，`doctor` 仅警告，对应 `doc_id` 无法读取。Recipe 必需文件缺失时索引失败，权限被撤销的来源会被拒绝，两者都不按“原文缺失”处理。交接单超过有效期（默认 14 天）后不再注入上下文，文件仍保留。

数据工作区用 Git 同步时，建议在其根目录忽略以下本机内容（`cw doctor` 会检查）：

```gitignore
/sources/*/conversations/
/operations/
/index/
/packages/
```

因此会话快照默认不随 Git 同步，完整恢复需要另行备份。快照被转换为 CRLF 换行后仍可核验。
