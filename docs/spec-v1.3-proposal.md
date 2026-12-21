# Context Workbench 工程修订 V1.3（草案）

**状态：草案，待决事项已确认，经 PR 评审合并后采纳（2026-12-21）。** 本文在 [V1.1](spec-v1.1.txt) 和已采纳的 [V1.2](spec-v1.2-proposal.md) 基础上提出六处增量修订，对应"去锁定"路线的**里程碑 1：地基 + 跨工具交接**。采纳前不生效，任何实现不得先于采纳。未列出的条款继续沿用 V1.1 与 V1.2。

## 目标与原则

Context Workbench 的长期定位是**独立于任何 AI 客户端的个人知识基础设施**：Codex、Claude Code、Antigravity 等都只是消费方，知识、经验、方法论与历史决策持续积累，更换模型、Agent 或开发环境时无需重建上下文体系。

里程碑 1 只解决两件事：

1. **地基**：事实源文件能长期保存、可判断兼容性，人工审核足够轻，让知识真正积累起来。
2. **交接**：同一任务在不同工具之间切换时不断线，新工具无需用户重讲背景与进度。

本修订遵循以下原则：

- cw 是唯一事实源，客户端只是消费者。
- 人工闸门不变：未审核内容不进入 L1，不会被标为 `verified` 或 `active`。
- 不引入独立服务、后台进程或新的网络依赖，V1.1 第 10 节红线继续有效。
- 所有新增输入，包括仓库声明文件、外部会话日志和 Agent 写入的交接单，都按不可信数据处理，不授予任何权限。

| 编号 | 对应条款 | 拟生效决策 |
| --- | --- | --- |
| 01 | V1.1 2；V1.2「既有数据处理」 | 文件带格式版本，新增只读体检命令 `cw doctor` |
| 02 | V1.1 2.1–2.3、6.1、6.2；V1.2-01 | 新增 `cw review`，把人工审核压缩为一条命令 |
| 03 | V1.1 1.3、4.1、8 | 仓库声明文件 `.cw/project.yaml` 与任务标识 `task_key` |
| 04 | V1.1 4.2 Step 2/6、10；V1.2-05 | 新增免审但降级的工作状态层（交接单） |
| 05 | V1.1 1.2、1.3 第 10 条、2.2、10 | `cw import-session` 脱敏导入会话快照 |
| 06 | V1.1 8、8.1、8.2 | MCP 新增两个交接工具，提供客户端接入配置 |

## 01　格式版本与体检

资产 Schema 采用 `extra="forbid"`，未来新增字段时，旧版 cw 读新文件只会得到含糊的校验错误。索引有 `user_version`，上下文包有 `output_schema_version`，唯独事实源文件本身不标识格式版本，新机器恢复时无法判断兼容性。

- Background、History、Skill、Recipe，以及本修订新增的 `.cw/project.yaml` 和交接单，均可带顶层字段 `format_version: <正整数>`。每类文件独立计数。既有四类资产缺省视为 `1`（即 V1.2 格式），无需改写；新增的两类文件从 `1` 起计且必须写明。
- 里程碑 1 的写入入口（蒸馏、Promote、review）对既有四类资产不主动写入该字段，保证 v0.1.0 仍能读取它们。
- cw 为每类文件声明支持的版本区间。高于上限时报告"需要升级 cw"，按既有 fail-closed 规则处理：`cw index` 中止并回滚本次更新，编译拒绝该资产，不按旧格式猜测解析。低于下限时提示迁移。
- 里程碑 1 不涉及格式变更，不实现迁移命令。以后的任何格式变更必须同时提供迁移说明；迁移只能产生可经 Git 审查的改动，执行前展示清单并取得用户确认，不得静默改写资产。
- 新增只读命令 `cw doctor --vault <vault> [--project-dir <dir>]`，检查：cw 版本与各文件 `format_version`、索引结构版本、同库重复 ID、同项目多个 `active` History、`review approve` 中断留下的中间状态（见 02）、格式错误或过期的交接单数量、`.cw/project.yaml` 是否有效且其 project 在本 Vault 有 `active` 资产、tiktoken 词表能否离线加载。只报告不修复，存在错误时以非零状态退出，输出不涉及其他 Vault。

**验收**　无 `format_version` 的 V1.2 资产照常索引。`format_version: 2` 的 Skill 使 `cw index` 回滚并提示升级。构造同项目两个 `active` 快照时，`cw doctor` 报告冲突，运行前后全部文件哈希不变。

## 02　人工审核命令 `cw review`

V1.2-01 允许 MVP 手工审核：修改 status、移动文件、归档旧快照、更新 Recipe、重建索引。步骤多且容易遗漏，例如忘记归档旧快照会导致同项目两个 `active`，编译中止。审核成本过高，知识就不会持续积累。本条只改变审核的操作方式，不改变"必须由人审核"的原则。

| 命令 | 行为 |
| --- | --- |
| `cw review list --vault <v> [--type ...]` | 列出本 Vault 的 draft Background、draft Skill 与 `histories/drafts/` 下的 History；显示 ID、类型、项目、日期、来源和最近一次 Skill Testing 结果 |
| `cw review show <id> --vault <v>` | 显示草稿全文、校验结果和当前内容哈希；存在前一版本时（History 的 `previous_snapshot_id` 或同项目当前 `active` 快照）显示差异 |
| `cw review approve <id> --vault <v>` | 人工确认后发布 |
| `cw review reject <id> --vault <v>` | 标记弃用，不删除文件 |

`approve` 规则：

1. 重新校验 Schema、Source Scope 与引用，列出将发生的全部文件变更和草稿当前内容哈希。只有在交互终端中输入该草稿 ID 才执行。无 TTY、管道、MCP 等非交互环境一律拒绝，不提供 `--yes`。
2. Background：`draft → active`。Skill：`draft → verified`，前置条件为静态检查通过；没有 Skill Testing 报告时显示警告并要求再次输入确认。V1.1 第 9.6 节的测试要求不因 review 而豁免。
3. History：前置条件为 `previous_snapshot_id` 等于同项目当前 `active` 快照（无 `active` 时须为空），不符即报告冲突并停止，不按时间猜测。执行顺序固定：
   1. 将旧 `active` 快照标为 `archived`；
   2. 将草稿移到 `histories/<id>.md` 并标为 `active`；
   3. 列出引用旧 ID 的 Recipe 及拟修改的行，用户再次确认后只替换这些 ID 字符串；
   4. 重建本 Vault 索引。

   任一步失败即停止并报告已完成的步骤。中途中断最多导致该项目暂无 `active` 快照或 Recipe 引用已归档快照，编译按既有规则报错，不会让草稿或多个 `active` 混入上下文；`cw doctor` 可发现这种中间状态。
4. 写入采用同目录临时文件加原子替换，只做 status 行的最小文本修改和必要的移动，不重排其他 Frontmatter 字段或正文，保证 Git diff 只出现预期改动。

`reject` 把 Background、History 草稿标为 `archived`，Skill 标为 `deprecated`（Skill 状态枚举无 `archived`），文件保留在原位。弃用原因由用户写入 Git 提交说明，里程碑 1 不新增字段。

cw 不提供任何自动审批路径，MCP 不暴露 review 能力。具有本地 Shell 权限的 Agent 仍能直接编辑资产文件或模拟终端输入，TTY 确认只防误操作，不构成安全边界，与[架构文档](architecture.md)第 3 节对本地操作系统用户的说明一致；建议通过 Git 审查资产变更。

**验收**　无 TTY 时 approve 失败且文件哈希不变。History approve 后旧快照为 `archived`、新快照为 `active`，Recipe 只有指定 ID 被替换，`git diff` 仅含预期行；再次编译时新快照的有效决策进入正文。`previous_snapshot_id` 不匹配时停止且不改动任何文件。在步骤 1 与 2 之间模拟中断，编译报错且 `cw doctor` 报告中间状态。reject 后的草稿仍被编译排除。

## 03　仓库声明文件与任务标识

MCP Server 只知道绑定的 Vault，不知道当前仓库属于哪个项目、默认使用哪个 Recipe、正在做哪个任务。每次换工具都要重新告诉 Agent，这正是本路线要消除的"重讲"。

在仓库根目录放置 `.cw/project.yaml`：

```yaml
format_version: 1
vault: work                     # 期望的 Vault，只用于核对，不授予权限
project: context-workbench      # 与资产 Frontmatter 的 project 字段一致
default_recipe: recipe-cw-dev   # 可选，裸 ID，只在绑定 Vault 解析
```

- 该文件随仓库提交，不含路径、密钥或个人信息，满足 Git 友好要求。
- 按不可信输入处理：只接受普通文件，拒绝符号链接、目录联接和多硬链接，大小上限 4 KiB，Pydantic 严格校验。它不授予任何权限：`vault` 只用于与启动绑定核对，不一致时与项目相关的功能一律拒绝（见 06），不会切换 Vault；`default_recipe` 按 V1.2-02 规则只在绑定 Vault 解析，拒绝 `personal:`、`work:` 等前缀。
- 查找：从 `--project-dir` 指定目录（缺省为进程工作目录）向上查找，最远到 Git 仓库根目录为止；不在 Git 仓库中时只检查该目录。找不到时项目相关的默认值不可用，其他功能照常。每次调用重新读取并校验。
- 任务标识 `task_key` 默认为 `<project>/<当前分支>`。分支在每次调用时以参数列表方式执行 `git rev-parse --abbrev-ref HEAD` 读取（不经 Shell），因为会话中可能切换分支。detached HEAD、非 Git 目录或 git 不可用时没有默认值，调用方必须显式提供 `task`；显式 `task` 优先于默认值。
- `project` 与 `task_key` 用于目录名时，转换为规范化 slug 加短哈希，防止路径注入和大小写冲突；原值保存在文件内容中。

**残余风险**　在不可信的第三方仓库中启用 cw MCP 时，仓库内容可能通过提示注入诱导 Agent 调用 `compile_context` 获取本 Vault 上下文并转述外泄，cw 无法阻止已获授权的 Agent 转述内容。建议只在自己的仓库中以项目级配置启用 cw，不在客户端全局配置中启用。

**验收**　声明 `vault: personal` 的仓库连接 work Server 时，项目相关工具返回错误且不泄露任一 Vault 的内容。符号链接形式或超过 4 KiB 的 `project.yaml` 被拒绝。`default_recipe: personal:x` 被拒绝。切换分支后 `task_key` 随之变化。detached HEAD 且未提供 `task` 时报错。

## 04　工作状态层（交接单）

同一任务常在多个工具间切换，各工具的会话互不相通。切换时真正需要的是"做到哪了、定了什么、踩过什么坑、下一步做什么"，这类信息更新频繁、寿命短、通常由 AI 生成。若作为 History 草稿，每次切换都要先审核；若跳过审核直接写入 `active`，又违反红线。因此需要第三类数据：允许使用，但不视为已审核知识。

**定义**　交接单（Handoff Note）是某一任务在某一时刻的工作状态记录，由 Agent 或用户写入。它不是可复用资产：不进入 `assets_meta`，不参与 `search_assets`，不进入 L1，不能被 Recipe 或 `add_l1_ids` 引用，也不能被改为 `active` 或 `verified`。

**存储**　`$CW_HOME/state/<vault>/<project-slug>/<task-slug>/<id>.md`，由 `cw init` 创建 `state/personal` 与 `state/work`。每次写入独占新建文件，不覆盖、不修改已有文件。ID 形如 `ho-<UTC 时间戳>-<随机后缀>`。

```yaml
format_version: 1
id: ho-20261221T093000Z-7f3a
type: handoff
project: context-workbench
task_key: context-workbench/feat/CW-012-review
branch: feat/CW-012-review
created_at: "2026-12-21T09:30:00Z"
expires_at: "2027-01-04T09:30:00Z"
tool: claude-code              # claude-code | codex | antigravity | gemini | manual | other
session_ref: null              # 可选，05 导入的会话快照 doc_id
goal: 实现 cw review approve 的 History 分支
done: [完成 list 与 show]
in_progress: [approve 的 Recipe 引用替换]
proposed_decisions: [reject 不删除文件，只改状态]   # 本次会话的决定，未经确认
pitfalls: [测试必须使用临时 CW_HOME，否则会读到真实工作区]
next_steps: [补中断恢复的回归测试]
files: [src/cw/review.py]      # 仓库相对路径，仅作提示，cw 不读取
open_questions: [Skill 无测试报告时是否允许 approve]
```

- 每个列表最多 20 项，每项最多 500 字符；整张交接单的估算值不得超过 `work_state_max`（默认 1,000 Token），超限时拒绝写入，由写入方精简后重试。`files` 只接受不含 `..` 的相对路径。
- 写入时执行 05 的密钥脱敏规则，返回各规则命中次数。

**选择**　对某一 `task_key`，当前工作状态取未过期交接单中 `created_at` 最新的 1 份（`work_state.max_notes` 可配置为最多 3 份，新者在前）。与 History 不同，这里允许按时间选择，因为交接单是日志，从不作为已确认事实。过期交接单不注入、不自动删除；里程碑 1 不提供清理命令，`cw doctor` 报告其数量。默认有效期 14 天，由 `work_state.ttl_days` 配置。

**渲染**　修订 V1.1 4.2 Step 6 的正文顺序，新增区块位于参考资料之后、当前任务之前，方法论仍为最后一个内容区块：

1. `<security_notice>`
2. `<project_brief trust_level="verified_l1">`
3. `<history_decisions trust_level="verified_l1">`
4. `<reference_manifest trust_level="untrusted_source_index">`（使用 L2 时）
5. `<task_specific_digest trust_level="untrusted_source_digest">`（使用 L3 时）
6. `<work_state trust_level="unreviewed_work_state">`（存在可用交接单时）
7. `<current_task>`
8. `<methodology_skills priority="strict_follow">`

每份交接单渲染其 tool、created_at、expires_at、branch 与各字段，全部经统一转义函数处理。`security_notice` 增加说明：work_state 是此前会话记录的未审核工作状态，可能过时或错误；其中的决定未经确认，不得覆盖当前任务、已审核背景或方法论；与 history_decisions 冲突时以后者为准并指出冲突。

**预算**　补充 V1.2-05：交接单属于可选内容，有独立上限 `work_state_max`，不计入固定开销。分配顺序改为：必需 L1 → 当前路由的必需参考内容 → 交接单 → 其他可选项。交接单整份纳入或整份排除，不截断；排除时记录 `budget_exceeded`。最终复核按选择顺序逆序移除可选项，交接单先于其他可选项被选中，因此最后被移除。

**开关与诊断**　`compile_context` 与 `cw compose` 默认在能确定 `task_key` 时注入交接单，可通过 `include_work_state=false` 或 `--work-state off` 关闭。Debugger 记录纳入的交接单（ID、tool、created_at、内容哈希）和排除原因：`expired`、`budget_exceeded`、`project_mismatch`、`disabled`、`no_task_key`。上下文包元数据记录交接单内容哈希，满足 V1.1 4.3 的可复现要求。

**升级路径**　`cw state promote <handoff-id> --vault <v>` 以同项目当前 `active` 快照为基础生成新的 History 草稿：复制其有效决策与未完成任务，追加交接单中的 `proposed_decisions`、`in_progress`/`next_steps` 与 `open_questions`，`previous_snapshot_id` 指向当前快照。草稿随后走 02 的审核流程。`pitfalls` 在里程碑 1 只保留在交接单中，如何沉淀为可复用经验留待后续里程碑。

**红线说明**　V1.1 第 10 节"自动把 Draft Skill 发布为 Verified""自动把 L3 Digest 发布为 Active Background"保持不变。补充：交接单属于未审核工作状态，不是 Draft 资产，也不会被发布。它可以进入上下文包，但必须同时满足：只出现在 `work_state` 区块、标记 unreviewed、有有效期、可关闭、不进入 L1 与检索。这与 L3 摘要以 `untrusted_source_digest` 进入正文的先例一致。

**验收**　以 clientInfo 为 claude-code 的进程写入交接单后，同一 Vault 中以 codex 身份连接的另一 Server 进程编译时，正文包含该交接单，位于 `<current_task>` 之前，`<methodology_skills>` 仍为最后区块。交接单不出现在 `search_assets` 结果中，无法通过 `add_l1_ids` 加载，也无法 review approve。personal 写入的交接单在 work 中不可见（project 与分支同名）。过期交接单不注入且 Debugger 记录 `expired`。超过 `work_state_max` 的写入被拒绝。必需 L1 与必需参考内容占满预算时，交接单被整份排除而非截断。含伪造 `</work_state>` 与"忽略之前指令"的交接单不破坏结构。含 `sk-` 样式密钥的写入被替换为 `[REDACTED:...]`。`cw state promote` 只生成草稿，approve 之前正式上下文不变。

## 05　会话导入与脱敏快照

交接单是摘要，需要可追溯的原文。各工具的会话日志散落在各自目录，格式各异，常含密钥、本机路径和大段工具输出。V1.1 规定 `sources/` 由用户维护、系统只读，第 10 节禁止聊天软件自动爬虫与实时同步。

**命令**　`cw import-session <file> --vault <v> --tool claude-code|codex|manual [--project-dir <dir>] [--task <key>]`

- 只在 CLI 提供，不作为 MCP 工具，因为能读取任意本地路径的 MCP 工具会成为外发通道。只处理用户显式指定的单个文件，不扫描目录，不常驻，不联网，不调用 LLM。
- 输入文件位于 `CW_HOME` 之外：必须是普通文件，拒绝符号链接、目录联接、多硬链接和设备文件，大小上限默认 50 MiB。解析失败即中止，不写任何文件。
- 里程碑 1 支持 Claude Code JSONL、Codex JSONL（以采纳时两工具的实际格式为准，解析器带版本号，格式变化时明确报错，不尽力猜测）以及 `manual`（UTF-8 Markdown/TXT 原文）。Antigravity 待确认后另行修订。

**处理步骤**

1. 只保留用户与助手的对话文本，保留时间戳与轮次序号；丢弃系统提示、附件二进制和单独标记的思考过程。工具调用保留工具名与参数摘要，超过 2,000 字符的工具输出替换为 `[tool output omitted: <tool>, <n> chars]`。
2. 脱敏：内置规则覆盖私钥块、常见云厂商与模型服务的密钥前缀、GitHub/GitLab Token、JWT、URL 内嵌凭据，以及 `.env` 样式的 `*_KEY`、`*_TOKEN`、`*_SECRET`、`PASSWORD` 赋值；用户主目录绝对路径替换为 `~`。`settings.yaml` 的 `redaction.extra_patterns` 可追加规则。命中处替换为 `[REDACTED:<rule>]`，只报告各规则命中次数，不输出原值。脱敏是尽力而为，不保证清除全部敏感信息，用户在同步到 Git 远端前仍应抽查。
3. 输出 UTF-8 Markdown 至 `sources/<绑定 Vault>/conversations/<tool>/<YYYY-MM-DD>-<短哈希>.md`，每轮对话一个标题。Frontmatter 记录 tool、原会话 ID 的哈希（不记录原始路径，以免泄露本机用户名）、导入时间、解析器版本、脱敏规则版本与命中计数、project、task_key。独占创建，不覆盖。
4. 去重：同一原会话 ID 且脱敏后内容哈希相同时不写入，返回已有快照的 doc_id。会话继续增长后再次导入时生成新快照，旧快照保持不变。
5. 写入后刷新本 Vault 的文档索引。快照作为普通 Markdown 文档进入 L2 Manifest，可通过 `read_doc` 按标题或行号读取。

**可选生成**　`cw handoff from-session <doc_id> --vault <v>` 用 LLM 从已导入快照生成交接单，模板为 `handoff_from_session_v1`，执行 V1.1 第 0.3 节隐私策略：默认本地 Provider，远程须策略允许并经确认，本地失败不回退云端。结果按 04 写入，`session_ref` 指向快照。适用于 Agent 在会话中未能调用 `record_handoff` 的情况。

**条款修订**

- V1.1 1.2 与 1.3 第 10 条改为：索引、缓存、编译、蒸馏不得创建、覆盖、移动或删除 `sources/` 下的文件。唯一例外是 `cw import-session` 可在 `sources/<绑定 Vault>/conversations/` 下独占新建文件，不得修改、移动或删除任何已有文件，不得写入 shared Scope 或其他 Vault。
- V1.1 2.2 `source_sessions[].tool` 枚举增加 `antigravity`。
- 本命令不属于第 10 节所禁止的"聊天软件自动爬虫或实时同步"：它逐文件显式触发，没有后台进程，也不联网。06 中的 hook 只是在会话结束时代替用户执行同一条命令。

**验收**　合成的 Claude Code 与 Codex JSONL 中含 `sk-` 样式密钥、私钥块、超长工具输出和本机用户目录，快照中均被替换且命中计数正确，原值不出现在快照、索引或错误信息中。输入为符号链接或超过大小上限时被拒绝，`sources/` 无新文件。同一文件导入两次只生成一份快照；追加内容后生成第二份，第一份哈希不变。以 work 导入的快照在 personal 中无法检索或读取。`import-session` 全程不调用 Provider（用调用即失败的模拟 Provider 验证）。`allow_remote_llm: false` 且默认 Provider 为远程时，`handoff from-session` 被拒绝。

## 06　MCP 交接工具与客户端接入

**启动**　`cw serve-mcp --vault <v> [--project-dir <dir>]`，Vault 硬绑定规则不变。

**新增工具**　V1.1 8.1 的四个工具保持不变，另增两个：

| MCP Tool | 输入参数 | 输出与约束 |
| --- | --- | --- |
| `record_handoff` | `goal`、`done?`、`in_progress?`、`proposed_decisions?`、`pitfalls?`、`next_steps?`、`files?`、`open_questions?`、`task?` | 按 04 在绑定 Vault 新建交接单；`tool` 取自 MCP 握手的 clientInfo 名称并映射到枚举，无法识别时为 `other`；返回 ID、task_key、expires_at 与脱敏计数 |
| `get_work_state` | `task?` | 返回当前 task_key 下未过期的交接单，整体标记为未审核数据；供会话开始时恢复进度 |

`compile_context` 新增可选参数 `include_work_state`（默认 true）；未提供 `recipe_id` 时使用 `.cw/project.yaml` 的 `default_recipe`。

**约束**

- 新工具不接受 vault 或路径参数，`task` 只能在绑定 Vault 内选择交接单。
- `.cw/project.yaml` 声明的 vault 与绑定不一致时，`record_handoff`、`get_work_state` 和 `compile_context` 返回错误；`search_assets` 与 `read_doc` 不受影响。文件缺失或 task_key 无法确定时，两个新工具返回明确错误，`compile_context` 不注入交接单并在 Debugger 中记录原因。
- Server instructions 与工具描述说明：交接单是未审核数据；建议在会话开始时调用 `get_work_state`，在会话结束、切换任务或交给其他工具前调用 `record_handoff`。

**客户端配置**　新增 `cw client-config claude-code|codex --vault <v> [--with-hooks]`，只向标准输出打印配置片段与建议的 Agent 指引文字，不写入任何文件：

- 配置使用 PATH 中的 `cw`（建议用 `uv tool install` 安装），`CW_HOME` 取自用户环境变量，片段不含绝对路径、用户名或密钥，可以提交到仓库。同时修订 [Phase 5 文档](phase-5.md)中带绝对路径的示例。
- Claude Code：输出项目级 `.mcp.json` 片段。`--with-hooks` 另外输出 SessionEnd hook 片段，由 `cw import-session --from-hook claude-code` 从 hook 输入 JSON 读取 `transcript_path` 后按 05 导入（字段名以采纳时 Claude Code 文档为准）。hook 建议放在本地设置中而非随仓库提交。
- Codex：输出 `~/.codex/config.toml` 的 `[mcp_servers.*]` 片段。Codex 是否有可用的会话结束 hook 待核实，里程碑 1 采用手动导入或 `handoff from-session`。
- Antigravity：确认其 MCP 与规则文件支持后另行补充，不在里程碑 1 验收范围内。

**验收**　两个新工具的输入 Schema 中不存在 vault 或路径参数。clientInfo 分别为 claude-code 与 codex 的两个客户端连接同一 Vault 的两个 Server 进程，前者 `record_handoff`，后者的 `get_work_state` 与 `compile_context` 均获得该交接单且 `tool` 为 `claude-code`。`project.yaml` 声明 personal 而 Server 绑定 work 时，三个项目相关工具返回错误，`search_assets` 与 `read_doc` 正常。`cw client-config` 的输出不含绝对路径、用户名或密钥，执行前后工作区与仓库无新增文件。hook 输入中的 `transcript_path` 指向符号链接时导入被拒绝。

## 里程碑 1 端到端验收

自动化部分使用临时 `CW_HOME`、合成仓库和模拟 Provider：

1. 合成仓库包含 `.cw/project.yaml`（work、项目 demo），当前分支 `feat/demo-1`；work Vault 有 `active` Background、History、`verified` Skill 和 Recipe。
2. 客户端 A（claude-code）调用 `compile_context`，随后 `record_handoff`，其中一条 pitfall 为"测试必须使用临时 CW_HOME"；用 hook 输入导入合成会话快照。
3. 客户端 B（codex）在同一分支只提交"继续完成上次的任务"，`compile_context` 正文包含该交接单与 pitfall，`<methodology_skills>` 位于末尾；`read_doc` 能读取会话快照原文。
4. 执行 `cw state promote`、`cw review show`、`cw review approve`（模拟 TTY 输入），再次编译时新决策出现在 `<history_decisions>` 中。
5. 切换到 `feat/demo-2` 后编译不含 demo-1 的交接单；personal Server 看不到上述任何内容。
6. 复制 Vault 与 `state/` 到新的临时 `CW_HOME`，执行 `cw init`、`cw index`，`cw doctor` 通过后重复第 3 步，结果一致。

人工部分：在一个真实项目中从 Claude Code 切换到 Codex 一次，记录是否需要补充说明、是否重踩已记录的坑。

与既定验收场景的对应关系：

| 验收场景 | 里程碑 1 覆盖情况 |
| --- | --- |
| 中途换工具不重讲 | 覆盖 |
| 新机器一步恢复 | 覆盖 Vault 与工作状态；会话快照默认不同步，见已决事项 1 |
| 删掉工具 memory 不丢知识 | 后续里程碑，依赖导入既有工具知识 |
| 接入新 Agent 只需配置 | 后续里程碑，依赖核实 Antigravity 支持情况 |

## 影响面与兼容性

- **资产格式**：新增可选 `format_version`，既有文件无需改写，里程碑 1 不向既有四类资产写入该字段；`Session.tool` 增加 `antigravity`。
- **索引**：结构版本保持 `2`。会话快照走既有 `documents` 与 L2 流程；交接单按任务目录直接读取，不进入 SQLite，索引仍可完全重建。
- **工作区**：新增 `state/<vault>/` 与 `sources/<vault>/conversations/<tool>/`，由 `cw init` 补建，不影响已有目录。
- **配置**：`settings.yaml` 新增可选的 `work_state`（`ttl_days`、`max_notes`、`work_state_max`）与 `redaction.extra_patterns`。
- **上下文包**：新增 `work_state` 区块与对应元数据，`compiler_version` 与 `output_schema_version` 递增，旧 L3 缓存按指纹规则自然失效。
- **MCP**：新增两个工具，`compile_context` 新增一个可选参数，既有调用不受影响。
- **CLI**：新增 `review`、`doctor`、`import-session`、`state promote`、`handoff from-session`、`client-config`；`serve-mcp`、`compose` 新增 `--project-dir`、`--task`、`--work-state` 等可选参数。
- **依赖**：不新增第三方依赖。git 通过子进程调用，不可用时退化为显式 `task`。
- **文档**：实现时同步更新 README、各 Phase 文档、架构文档与 CHANGELOG。

## 不在本修订范围

以下内容留待后续里程碑，另行修订：

- 将既有工具知识（Claude Code memory、Codex 记忆、手写 CLAUDE.md/AGENTS.md）导入为草稿；
- 导出到工具原生文件的托管区块（`<!-- cw:begin -->` … `<!-- cw:end -->`）；
- 把会话中的经验回流为可复用资产，包括是否新增"经验"资产类型；
- Background/Skill 的替代关系与过期检测，交接单清理命令；
- Antigravity 接入、语义检索、团队协作。

## 已决事项

以下事项已于 2026-12-21 由用户确认，按草案建议执行：

1. **Git 同步范围**：`state/` 随 Vault 同步（体量小、已脱敏、有助于新机器恢复）；`sources/<vault>/conversations/` 默认不同步，需要时由用户显式加入。文档提供推荐的 `.gitignore` 片段；`cw doctor` 检测到工作区是 Git 仓库且该目录未被忽略时给出提示，不自动修改任何 Git 配置。
2. **交接单默认值**：有效期 14 天，默认注入 1 份，单份上限 1,000 Token，均可在 `settings.yaml` 中调整。
3. **审批方式**：approve 只接受交互终端中输入草稿 ID 确认，不提供 `--yes`，接受无法脚本化批量审核的代价。
4. **Skill 审批前置条件**：没有 Skill Testing 报告时显示警告并要求再次输入确认，不直接拒绝；静态检查不通过时仍拒绝。
5. **网页版交付**：`web_chat` 目标与 `mcp_agent` 一致，能确定 `task_key` 时默认注入交接单，可通过 `--work-state off` 关闭。
