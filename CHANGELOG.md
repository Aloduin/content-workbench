# 变更日志

软件版本采用 SemVer，以 `pyproject.toml` 中的项目版本为准，发布标签格式为 `vX.Y.Z`。工程规范版本（V1.1 / V1.2）独立维护。

## 未发布

### M1.8 恢复与验收

- 新增里程碑 1 端到端与两级恢复自动化验收（`tests/test_milestone1.py`），覆盖跨工具继续任务、提升与审批、分支和 Vault 隔离、必需文件缺失与权限撤销。
- 修复：会话快照在 Git 检出时被转换为 CRLF 后判为无效。正文与引用哈希改按 LF 计算，LF 文件的结果不变。
- [Phase 1](docs/phase-1.md#恢复到新机器) 补充恢复到新机器的步骤。
- 修复：Codex 日志的工具输出（`input_text` 块）在导入时被静默丢弃（M1.5 起存在）。现在按规范保留 2,000 字符以内的输出并脱敏。同一份日志重新导入会生成新快照，旧快照不变。
- 修复：导入时索引记录的内容与校验过的内容来自同一次读取。
- 2026-12-27 在本项目完成真实跨工具切换（Claude Code 2.1.354 与 Codex 0.180.0，非交互模式，Codex 关闭自带记忆、只读沙箱）。记录交接单后，对方只收到“继续完成上次的任务”，无需补充背景，并按记录使用全新的正斜杠 `--basetemp`、未提交改动。反向切换同样读到对方的发现。
- 本仓库跑 pytest 时 `--basetemp` 须放在仓库外，否则测试会向上找到 `.cw/project.yaml` 而失败。

### 规范修订

- 会话结束 Hook 移出里程碑 1（V1.3 增补，2026-12-27 经用户确认）。`import-session --from-hook` 与 `client-config --with-hooks` 不实现，会话只能手动导入。现有命令行为不变。

### 新增功能

- **M1.6 · 从会话快照生成交接单**（V1.3 §05）
  - 新增 CLI `cw handoff from-session <doc_id> --vault <v>`，不经 MCP 暴露。调用配置的 Provider，远程沿用策略与确认。来源引用由 cw 填写，前序未解决项由 cw 继承。
  - 超长会话保留首条用户消息和最新消息，输出报告省略与截短条数。
  - 远程模型确认提问由 stdout 改到 stderr，使结果可直接解析。`distill`、`compose` 等沿用同一确认的既有命令一并受影响。
  - 新增模板 `handoff_from_session_v1`，已有工作区运行一次 `cw init` 安装。
  - 新增设置 `work_state.from_session_max_input_tokens`（默认 16000）。新建工作区的 `settings.yaml` 会写入该键，旧版 `cw` 读取时报配置无效，须一并升级。
- **M1.6 · 交接单提升为 History 草稿**（V1.3 §04）
  - 新增 CLI `cw state promote <handoff-id> --vault <v>`。不调用模型、不经 MCP 暴露，只新建草稿。以项目唯一 `active` 快照为前序，按字段转换交接单，重复提升返回已有结果。过期交接单可提升并标记。草稿前序已不是 `active` 时，重复提升返回 `stale_predecessor`。
  - 交接单内容哈希改按 LF 换行计算，CRLF 检出不再视为内容变化（影响 `get_work_state` 和上下文包记录的哈希，LF 文件不变）。
  - `cw review show` 单列提升草稿的候选决策。`cw review approve` 对这类草稿逐条要求输入 `yes`。其他草稿的审批步骤不变。
  - 索引、交接单和资产格式不变。
- **M1.5 手动会话导入**。新增 CLI `cw import-session`，支持 Claude Code、Codex 的 JSONL 和手动 Markdown/TXT。手动导入一律要求终端确认。按 Vault、工具、项目、任务、来源身份及脱敏正文去重，支持待索引重试。编译、MCP 交接读取与 doctor 核验关联快照。索引结构仍为 2，未增加 MCP 导入工具或 Hook。源码包排除本机项目和客户端配置。

- **M1.7（部分）· MCP 交接工具与客户端配置**（V1.3 §06）
  - 新增 MCP `record_handoff` 与 `get_work_state`。两者没有 vault 或路径参数，按仓库声明和任务定位交接单；声明无效或 Vault 不符时拒绝。`tool` 取自握手名称（`claude-code`、`codex-mcp-client`，其他记为 `other`）。
  - 新增 `cw client-config claude-code|codex --vault <v>`，只打印配置片段与 Agent 指引。Codex 片段用 `env_vars` 转发 `CW_HOME` 与 `TIKTOKEN_CACHE_DIR`。
  - 两个交接工具拒绝未知参数名，参数校验错误不回显输入值。`get_work_state` 返回 `write_blocked`。
  - Server instructions 说明交接单未经审核及读取、合并、提交前序的顺序。Hook 与 `--with-hooks` 尚未实现。
- **M1.4 · 工作状态层（交接单）**（V1.3 §04）
  - 新增 `state/<vault>/<项目 slug>/<任务 slug>/` 交接单：独占新建、不覆盖，不进索引、检索、L1 和 review。写入在任务级跨进程锁内核对 `previous_handoff_id`，不一致返回 `handoff_conflict`，读者看不到半份文件。
  - 新增共用脱敏器，写入前替换私钥、常见密钥与 Token、JWT、URL 凭据、`.env` 样式赋值和用户主目录路径，读取时再次脱敏，只报告命中次数。`settings.yaml` 可用 `redaction.extra_patterns` 追加规则。脱敏是尽力而为。
  - 编译在参考资料与 `<current_task>` 之间加入 `<work_state trust_level="unreviewed_work_state">`。预算次序为必需 L1、必需参考内容、交接单、其他可选项，整份纳入或排除。`settings.yaml` 的 `work_state` 可调 `ttl_days`（14）、`max_notes`（1，最多 3）、`max_tokens_per_note` 与 `max_tokens_total`（均为 1000）。写入时两项都要满足，后者含外层标签。路径形态的 `session_ref` 使编译失败，时间不可信的文件按损坏处理。
  - 新增 `cw compose --work-state on|off`、MCP `compile_context` 的 `include_work_state`。Debugger 与上下文包记录纳入的交接单 ID、tool、时间和内容哈希及排除原因。`cw doctor` 统计过期交接单，报告损坏或版本过高的文件。
  - 写入入口为上述 MCP 工具，没有命令行写入命令。带 `session_ref` 的交接单在 M1.5 前标记 `source_unavailable`，不渲染引用。
- **M1.3 · 项目声明与逻辑任务**（V1.3 §03）
  - 修复项目目录联接、空 `.cw/` 遮挡父级声明、Windows 盘符任务名和 Git 环境变量影响分支选择的问题。读取时校验声明路径与已打开文件的身份。
  - Python 编译入口默认检查当前目录，MCP 在创建时固定查找目录。`doctor` 按结构化错误码区分声明、版本和 Vault 错误。指定目录不存在或为文件时返回 `project_directory_invalid`（退出码 2），无法读取目录时返回 `project_directory_unavailable`（退出码 1）。
  - 新增仓库声明文件 `.cw/project.yaml`（`format_version`、`vault`、`project`、可选 `default_recipe`）。按不可信输入处理：只接受 4 KiB 以内的普通文件，拒绝符号链接、目录联接和多硬链接，严格校验并拒绝重复键与未知字段，`vault` 只用于与启动绑定核对，`default_recipe` 只能是绑定 Vault 内的裸 ID。从 `--project-dir`（缺省为当前目录）向上查找到 Git 仓库根为止，不在仓库中时只检查该目录，每次调用重新读取。
  - 新增逻辑任务：显式 `task` 优先，否则以参数列表（不经 Shell）执行 `git rev-parse --abbrev-ref HEAD` 取分支名。detached HEAD、未提交、非 Git 目录和 Git 不可用时无默认任务。显式空值或非法值（绝对路径、空段、点段、反斜杠、控制与不可见字符、百分号编码）直接报错，不回退。`task_key` 为 `project/task`。目录名用的 slug 加短哈希已提供，供 M1.4 使用。
  - `compile_context`、`cw compose` 与 MCP 共用同一降级矩阵：无声明时照常编译并记录 `no_project`；有声明但无任务记录 `no_task_key`；声明无效或 Vault 不符时拒绝编译；未指定 Recipe 时采用 `default_recipe`，显式参数优先。Debugger 新增 `project` 字段（项目、`task_key`、来源、诊断，不含路径）。M1.3 的 `task` 不改变上下文包内容，交接单随 M1.4 注入。
  - 新增参数：`cw compose --project-dir/--task-name`、`cw serve-mcp --project-dir`、`cw doctor --project-dir`、MCP `compile_context` 的 `task`。`cw doctor` 检查声明有效性、Vault 是否一致、项目在本 Vault 是否有 `active` 资产及 `default_recipe` 是否可用。

- **M1.2 · 人工审核 `cw review`**（V1.3 §02）
  - 新增 `cw review list|show|approve|reject`。approve/reject 只在真实终端运行，输入草稿 ID 确认，无 `--yes`，不经 MCP 暴露。Background、Skill 只改顶层 `status`，History 一次完成「旧快照归档、新快照发布、草稿移除、Recipe 引用替换」，Recipe 只替换匹配的标量并保留注释、引号与换行。
  - Skill 发布需现场通过静态检查，并按 Vault、ID、版本、内容哈希及可用的默认或显式测试集哈希匹配测试报告：`failed` 阻止发布，`stale` 与 `missing` 需再次确认，损坏报告报错。
  - 按 Vault 的互斥锁覆盖跨线程、跨进程审批、索引、搜索与编译快照读取。预检计划中的引用，写入后逐项核对文件和索引。History show 同时显示全文与差异。恢复记录仅允许访问绑定 Vault 的资产。中断时保留操作 ID，普通索引、编译、搜索和新审批被拒绝，手工修复后使用 `cw index --rebuild --recover` 确认重建，`cw doctor` 逐步骤标注 original / planned / unexpected。中断后的恢复为手工流程，见 [Phase 2](docs/phase-2.md)。

- **M1.1 · 文件格式版本与只读体检**（V1.3 §01）
  - Background、History、Skill、Recipe 支持可选的顶层 `format_version`，缺省视为 `1`，既有文件无需改写。读取时先于 Schema 校验核对版本，高于支持范围时 `cw index` 中止并回滚、编译拒绝该资产，并提示升级 cw（新增 `UnsupportedFormatError`）。
  - 新增只读命令 `cw doctor --vault <vault> [--json]`：检查格式版本、格式错误资产、重复 ID、同项目多个 `active` History、Recipe 引用、索引存在性与结构版本、索引是否过期、未完成的审批记录、离线词表及数据工作区的 Git 忽略规则。使用只读 SQLite 连接，不联网、不创建或修复任何文件。退出码 0 通过或仅警告，1 数据错误，2 用法或配置错误。
  - `--project-dir`、`.cw/project.yaml` 检查已随 M1.3 加入，交接单与会话快照检查随 M1.4–M1.5 加入。

### 修复

- `cw compose --export` 现在拒绝写入 `state/`、`operations/` 与 `templates/`，此前 `--force` 可覆盖交接单、审批恢复记录和提示词模板。受保护目录的判断改为同时核对文件系统身份：Windows 上用 `\\?\` 前缀或本机共享（`\\localhost\C$\…`）拼写的路径此前可写入包括 `sources/` 在内的任何受保护目录。
- 外部资料标签的 `scope`、`path`、`hash` 属性转义引号，含引号的文件名不能再向提示词标签注入属性（Windows 文件名本身不允许双引号）。
- `cw review list` 的表格按纯文本显示单元格，草稿字段中的 `[...]` 不再被当作排版标记，此前可使命令崩溃。
- `cw compose` 的无效参数值（如 `--token-budget 0`）按参数错误报告（退出码 2，指出选项名且不回显值），不再输出异常堆栈。

- `settings.yaml` 的 `compiler.default_token_budget` 此前不被读取，现在是未指定 Recipe 时的总预算，`--token-budget` 与 Recipe 仍优先。改过该值的工作区，编译结果随之改变。`compiler` 节现在严格校验，未知键或非正整数使配置无效，错误信息指出字段名而不回显值。空的 `compiler:` 节按默认值处理。`cw init` 不再写入无人读取的 `tokenizer.default_encoding` 与 `compiler.version`，已有配置里的这两项任意取值仍可读取并被忽略。

- git 子进程不再继承标准输入。在部分 Windows 环境上，`serve-mcp` 中解析分支名会因继承协议管道而长时间阻塞（M1.3 起存在）。

- 深层嵌套的 `.cw/project.yaml` 按无效声明拒绝，不再以 `RecursionError` 崩溃（M1.3 遗留）。

- M1.1 体检不再为 WAL 索引创建辅助文件。发现日志或并发变化时拒绝读取。离线词表检查直接核验磁盘缓存，不受进程内已加载词表影响。
- 体检识别 Recipe 引用类型错配及 History 前序缺失、类型或项目不符。四类资产拒绝显式空版本，省略版本字段仍兼容。

### 内部结构

- `src/cw/` 按职责分为 `core`、`llm`、`content`、`work`、`context`、`cli` 六个包，编译过程和命令行拆为多个模块，默认 Prompt 改为 `llm/templates/` 下的文件，内容逐字不变。新增分层检查与编译输出基准测试。规范见 [V1.3 增补](docs/spec-v1.3-proposal.md)。
- CLI 命令与帮助、MCP 工具、资产、索引和上下文包内容不变。Python 导入路径改变（如 `cw.compiler` 改为 `cw.context.compiler`，`cw.models` 改为 `cw.core.models`），不保留转发模块，直接导入内部模块的脚本需要更新。

### 兼容性

- M1.4：`compiler_version` 与 `output_schema_version` 升为 `1.3.0`，旧 L3 缓存随指纹失效；`security_notice` 增加工作状态说明，固定开销略有增加。能确定 `task_key` 且存在交接单时默认注入。`cw init` 补建 `state/`。写有 `work_state`、`redaction` 的配置仍可被旧版读取。
- M1.3：`cw compose` 与 `cw doctor` 缺省以当前目录查找 `.cw/project.yaml`，未放置该文件的仓库行为不变；放置了无效声明或 Vault 不符的声明时，编译被拒绝。V1.3 §03 把 compose 的逻辑任务参数写作 `--task`，与既有的任务描述 `--task` 冲突，实现采用 `--task-name`，`--task` 保持原义。
- 新增 `format_version` 字段后，v0.1.0 的旧版 cw 会拒绝显式写入该字段的文件。现有资产默认不写该字段，不受影响。索引结构版本保持 `2`，无需重建。

### 文档

- **采纳 [V1.3](docs/spec-v1.3-proposal.md)**（2026-12-21，经用户确认），按 M1.1–M1.8 分阶段实现。同步 README、架构文档、Phase 1–5 指引和 AGENTS.md：`sources/` 仍严格只读，唯一例外是 M1.5 的 `cw import-session` 在 `sources/<绑定 Vault>/conversations/` 独占新建，该例外在对应阶段合入前不可使用；新增 `state/<vault>/` 与 `operations/<vault>/` 两个本地写入面。

- 修订 [V1.3 评审稿](docs/spec-v1.3-proposal.md)，补充审批互斥与中断恢复、报告匹配、逻辑任务、交接快照并发与预算、History 提升、会话来源核验与去重、轻量和完整恢复验收。同步开发约束、架构及 Phase 1–5 指引，移除 MCP 示例中的机器路径。仍待采纳，不改变 v0.1.0 的权限、接口、索引或文件格式。

- 新增 [V1.3 工程修订草案](docs/spec-v1.3-proposal.md)（待采纳，不影响当前行为）：格式版本与 `cw doctor`、`cw review` 审核命令、`.cw/project.yaml` 仓库声明、未审核工作状态层（交接单）、`cw import-session` 脱敏会话导入、MCP 交接工具与客户端接入配置。

## [0.1.0] - 2026-12-20

首个完整 **Context Workbench MVP** 发布版本，覆盖工程规范 [V1.1](docs/spec-v1.1.txt) 与已采纳的 [V1.2 增量修订](docs/spec-v1.2-proposal.md) 全部 Phase 1–5 能力。

### 新增功能

- **Phase 1 · 本地资产管理与 V1.2 索引**（`cw init`、`cw index`、`cw search`）
  - 支持 Background、History、Skill、Recipe 四类可复用资产的 Pydantic v2 严格校验与 Markdown/YAML 读写。
  - SQLite FTS5 + `jieba` 中文预分词检索，采用 `(vault, id)` 联合主键（索引结构版本 `2`）和 `shared:<id>` 显式共享引用解析。
  - `personal` / `work` 双业务 Vault 与 Source Scope 硬隔离（拒绝路径穿越、符号链接、目录联接与多硬链接）；`HistoryAsset` 支持 `draft`、`histories/drafts/`、`previous_snapshot_id` 与 `open_questions`；`SkillAsset` 支持 `publications`、`publication_id` 与 `provenance`（共享区 fail-closed 索引校验）。
- **Phase 2 · 知识蒸馏、隐私路由与 Skill Testing**（`cw distill`、`cw skill-test`）
  - 统一 LLM 适配层（`openai_compatible` HTTP 与轻量 `pi_cli` CLI Provider），支持版本化 Prompt 模板、不可信材料 XML 转义隔离、按 Vault 生效的远程外发策略与显式确认，禁止本地失败静默回退云端。
  - 支持课程两阶段蒸馏为 Skill 草稿、文档蒸馏为 Background 草稿、长对话蒸馏为 History 草稿，全部强制写入 `status: draft` 且独占不覆盖。
  - 支持三层 Skill Testing（静态检查、自动输出检查、可选 LLM Judge），在 `packages/<vault>/skill_evals/` 下保存不可变审计报告并保留人工审核环节。
- **Phase 3 · 四种文档解析、L2 按需读取与 L1 + L2 编译器**（`cw compose`、`cw read-doc`）
  - 统一 `cl100k_base` 近似 Token 估算器（`src/cw/tokenizer.py`）与 `l2_manifest_cache` 缓存表。
  - 支持 Markdown、TXT、PDF（PyMuPDF：书签 / 启发式 / 仅页码 / `unsupported_scanned_pdf` 识别）和 DOCX（python-docx：Heading 样式 / 段落 / 表格）；`read_doc` 仅接受已索引 `doc_id` 且禁止多定位冲突与越界回退全文。
  - 安全 XML 渲染器与确定性 L1 + L2 编译器：固定顺序渲染（`<security_notice>` 首位、`<methodology_skills>` 末位）、结构化历史渲染、同项目多 `active` History 冲突拦截、V1.2 Token 预算与整包二次核算、不可变上下文包落盘及安全 `--export` / `--force`。
- **Phase 4 · L3 动态摘要、隔离缓存、Promote 与剪贴板交付**（`cw compose --copy`、`cw promote`）
  - 任务定向 Map-Reduce 可溯源摘要与预算优先级压缩。
  - 按 `(vault, cache_key)` 隔离的 `l3_digest_cache`，规范化 JSON 指纹覆盖 Vault、排序来源、Prompt 哈希、版本及有效 `l3_budget_limit`；命中与 Promote 前复核全部来源权限、真实路径、文件哈希与定位区间，跨库或缺失键统一返回 `缓存不可用`。
  - 支持 `cw promote` 将 L3 摘要晋升为 `status: draft` 的 Background（保留 `promoted_from_cache_key` 与完整 `source_refs`），支持 `cw compose --copy` 网页版剪贴板交付（失败时保留已保存包并如实报错）。
- **Phase 5 · FastMCP Server 与跨 Agent 交付**（`cw serve-mcp`）
  - 基于官方 `mcp` SDK（`mcp.server.fastmcp.FastMCP`）构建启动时硬绑定单一业务 Vault 的 stdio 服务。
  - 暴露四个无 `vault` 参数的 MCP Tools：`compile_context`、`read_doc`、`search_assets`、`propose_history_snapshot`。

### 兼容性与恢复

- 当前 SQLite 索引结构版本为 `2`（包含 `assets_meta`、`assets_fts`、`documents`、`l2_manifest_cache`、`l3_digest_cache`）。
- 若存在早期 `user_version=1` 的开发索引文件，请先备份工作区，移出 `index/context.db`，按需补充 Recipe 的 `shared:` 前缀与共享 Skill 的 `provenance` 字段，再对 `personal` 和 `work` 分别运行 `cw index --vault <vault> --rebuild`。原始资料 `sources/` 和资产文件不会被改写。

### 发布前验证记录

- **自动化 CI 矩阵**：Ubuntu / Windows × Python 3.11 / 3.13 全绿（73 项自动化测试，含 Vault/Scope 双向隔离、四种文档解析、Token 预算、L3 缓存指纹失效、远程隐私策略与 FastMCP 协议测试）。
- **真实语料闭环实测**：在隔离工作区使用 40 篇公开 Anthropic Engineering 技术博客完成索引、`read-doc`、两阶段 Skill 与 Background 蒸馏、三层 `cw skill-test --judge`、L1+L2/L3 编译、缓存命中、`cw promote` 与进程内 MCP 双向隔离验证。
