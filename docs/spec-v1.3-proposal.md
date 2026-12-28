# Context Workbench 工程修订 V1.3（已采纳）

**状态：已采纳（2026-12-21），经用户确认生效。** 本文在 [V1.1](spec-v1.1.txt) 和已采纳的 [V1.2](spec-v1.2-proposal.md) 基础上增加六处增量修订，对应去锁定路线的里程碑 1。采纳后按文末「建议实施顺序」分阶段实现，每个阶段使用独立分支和 PR。某阶段合入前，其命令、配置和文件格式不属于已发布行为，各阶段文档以实际实现为准。未列出的条款继续沿用 V1.1 与 V1.2。原始资料只读规则的唯一例外见 §05「条款修订」。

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

| 编号 | 对应条款 | 生效决策 |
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
- 蒸馏、Promote、review 在既有四类资产中不新增版本字段，已有字段原样保留。v0.1.0 仅保证读取符合原 Schema 且没有该字段的文件。显式写入 `format_version: 1` 也会触发旧版的未知字段错误。暂不扩展 History 的 `Session.tool`，交接单的 tool 枚举独立。
- cw 为每类文件声明支持的版本区间。高于上限时报告"需要升级 cw"，按既有 fail-closed 规则处理：`cw index` 中止并回滚本次更新，编译拒绝该资产，不按旧格式猜测解析。低于下限时提示迁移。
- 里程碑 1 不涉及格式变更，不实现迁移命令。以后的任何格式变更必须同时提供迁移说明；迁移只能产生可经 Git 审查的改动，执行前展示清单并取得用户确认，不得静默改写资产。
- 新增只读命令 `cw doctor --vault <vault> [--project-dir <dir>]`，检查：cw 版本与各文件 `format_version`、索引结构版本、同库重复 ID、同项目多个 `active` History、`review approve` 中断留下的中间状态（见 02）、格式错误或过期的交接单数量、`.cw/project.yaml` 是否有效且其 project 在本 Vault 有 `active` 资产、tiktoken 词表能否离线加载。只报告不修复，存在错误时以非零状态退出，输出不涉及其他 Vault。

### 只读检查与退出码

- 先扫描授权范围内的文件，再检查已有索引。SQLite 使用独立只读连接，不复用会执行建表和设置版本的初始化入口，不创建数据库、日志、临时文件或锁文件。无法无副作用读取时报告检查未完成，禁止回退到可写模式。
- 检查本地词表缓存的可读性、完整性与离线解析能力。禁止下载、填充缓存、刷新索引、调用模型或执行恢复操作。诊断不得输出密钥、会话内容或其他 Vault 的信息。
- 退出码取最高严重等级。0 表示通过或仅有警告（正常过期、可选快照缺失、未忽略会话目录）。1 表示数据错误或必需检查未完成（缺索引、缺词表、未完成审批、损坏文件、缺少 Recipe 必需来源）。2 表示用法或配置错误。未授权访问立即拒绝，不按缺失警告降级。

**验收**　无版本的 V1.2 资产可索引，版本 2 的 Skill 令索引回滚并提示升级。构造双 active、空索引目录、缺词表及仅含过期交接单四种场景，分别断言退出码 1、1、1、0。禁用网络并比较运行前后目录清单及文件哈希，确保无新增、删除或改写。

## 02　人工审核命令 `cw review`

V1.2-01 允许 MVP 手工审核：修改 status、移动文件、归档旧快照、更新 Recipe、重建索引。步骤多且容易遗漏，例如忘记归档旧快照会导致同项目两个 `active`，编译中止。审核成本过高，知识就不会持续积累。本条只改变审核的操作方式，不改变"必须由人审核"的原则。

| 命令 | 行为 |
| --- | --- |
| `cw review list --vault <v> [--type ...]` | 列出本 Vault 的 draft Background、draft Skill 与 `histories/drafts/` 下的 History；显示 ID、类型、项目、日期、来源和最近一次 Skill Testing 结果 |
| `cw review show <id> --vault <v>` | 显示草稿全文、校验结果和当前内容哈希；存在前一版本时（History 的 `previous_snapshot_id` 或同项目当前 `active` 快照）显示差异 |
| `cw review approve <id> --vault <v>` | 人工确认后发布 |
| `cw review reject <id> --vault <v>` | 标记弃用，不删除文件 |

### 审批前置条件

- 仅允许本 Vault 的 draft。先验证输入和输出均为交互终端，再展示草稿全文或差异、哈希、引用、完整变更清单及受影响的 Recipe 行。输入草稿 ID 确认，涉及 Recipe 时另行确认全部替换。无 TTY、管道、MCP 一律拒绝，不提供 `--yes`。任何确认被拒绝或取消均在首次业务写入前退出。
- Background 从 draft 转为 active。Skill 从 draft 转为 verified，必须现场通过静态检查。按 Vault、Skill ID、版本和 `skill_content_hash` 精确匹配报告，当前测试集可用时同时核对 `suite_hash`。按执行时间取最近匹配的完整报告，单独展示静态报告，禁止用它抵消完整测试失败。
- History 必须在同项目恰有一个 active 且其 ID 等于 `previous_snapshot_id` 时切换。首次建立快照时两者均为空。多个 active、前序不匹配、目标路径已存在均中止。只替换本 Vault 的 Recipe 中 `l1_assets.histories[].id` 对应旧 ID 的标量，保留注释、引号、行尾与其他同名文本。无法无歧义地修改时拒绝并提示手工审核。

| Skill 测试状态 | 判定 | 审批行为 |
| --- | --- | --- |
| passed | 匹配的自动检查通过 | 仍需人工确认 |
| failed | 匹配报告含失败用例或人工否决 | 阻止审批，修正并复测 |
| stale | 仅有内容、版本或测试集已变化的历史报告 | 展示失效原因，按无有效报告处理 |
| missing | 无报告或只有静态检查 | 明确警告，再次输入草稿 ID 确认 |

LLM Judge 分数只作参考。报告损坏或权限异常须报错，不能伪装为 missing。双重确认不豁免 V1.1 §9.6 的正式验收要求。

### 写入与恢复

1. **准备。** 使用跨进程互斥。最小实现按 Vault 串行化审批写入，覆盖同项目并发及不同项目共享的 Recipe。确定变更计划和所有输入文件哈希，完成上述全部确认。写前重新检查真实路径、Scope、草稿、前序、测试报告、受影响的 Recipe 集合与哈希。任一变化均放弃计划并要求重新审核。
2. **执行。** 先在本地 `$CW_HOME/operations/<vault>/` 独占创建恢复记录，保存操作 ID、相对路径、变更前后哈希、恢复所需原文和进度。该目录不进 Git、索引或上下文。单文件采用同目录临时文件与原子替换。History 依次归档旧版、将新快照独占写入 `histories/<id>.md` 并移除对应草稿、更新已确认的 Recipe。其余资产只改顶层 status。全部类型均刷新本 Vault 索引。
3. **收尾。** 重新读取并验证文件、唯一 active、引用和索引。通过后清除恢复记录并释放锁。所有参与的 cw 读写入口遵守相同互斥协议，内部索引刷新复用当前操作。存在未完成记录时阻止受影响的编译和竞争写入，允许只读诊断。单文件替换不保证多文件同时生效。
4. **中断。** 保留记录并输出操作 ID。doctor 逐项区分原值、计划值、意外变化，列出恢复步骤。维护者暂停并发操作，核对记录后手工完成剩余变更或按原文回退，检查仅由本操作创建的文件，重建索引并核验一致性，最后移出已核验记录再运行 doctor。允许恢复期间显式执行经维护者确认的索引重建。发现外部修改时停止，禁止盲目覆盖、自动回滚或仅凭时间选择快照。

reject 仅接受 draft，沿用互斥、写前校验、原子写入与索引刷新。Background、History 标为 archived，Skill 标为 deprecated。文件保留原位，list 只列实际 draft。弃用原因由用户写入 Git 提交说明，里程碑 1 不新增资产字段。

cw 不提供任何自动审批路径，MCP 不暴露 review 能力。具有本地 Shell 权限的 Agent 仍能直接编辑资产文件或模拟终端输入，TTY 确认只防误操作，不构成安全边界，与[架构文档](architecture.md)第 3 节对本地操作系统用户的说明一致；建议通过 Git 审查资产变更。

**验收**　无 TTY、拒绝最后一次确认、确认后修改草稿或 Recipe、前序不匹配时，资产和索引均不变。两个进程审批同一前序只能成功一次。逐个写入点和索引刷新前后注入故障，验证编译拒绝半完成状态、doctor 只读定位、人工恢复后仅一个 active。正常路径核对 Git 差异只包含预期改动，下一次编译使用新决策。覆盖四种 Skill 报告状态、静态失败和 reject 后不可编译。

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
- `task` 是项目内的逻辑任务名，可跨分支复用。所有入口按同一规则处理：显式非空 task 优先，否则每次在选定目录以参数列表执行 `git rev-parse --abbrev-ref HEAD`（不经 Shell）。detached HEAD、未建首个提交、非 Git 目录、Git 不可用时无默认任务。显式空值或非法值直接报错，不回退。
- `task_key` 由服务端把声明中的 project 与任务名用一个斜杠连接。project 不含斜杠，任务名可含分支层级，禁止绝对路径、空段、点段、反斜杠、控制字符及路径编码绕过。调用方不能指定其他项目。读取时同时校验绑定 Vault、项目、原始任务键和文件位置。
- `project` 与 `task_key` 用于目录名时，转换为规范化 slug 加短哈希，防止路径注入和大小写冲突；原值保存在文件内容中。

**残余风险**　在不可信的第三方仓库中启用 cw MCP 时，仓库内容可能通过提示注入诱导 Agent 调用 `compile_context` 获取本 Vault 上下文并转述外泄，cw 无法阻止已获授权的 Agent 转述内容。建议只在自己的仓库中以项目级配置启用 cw，不在客户端全局配置中启用。

| 环境 | compile_context 与 compose | get_work_state 与 record_handoff |
| --- | --- | --- |
| 合法声明且任务可解析 | 按任务加载，显式 task 优先 | 使用同一键 |
| 无声明 | 继续原有编译，不使用项目默认值，记录 no_project | 拒绝 |
| 有声明但无任务 | 仍可用默认 Recipe，记录 no_task_key | 拒绝，提示显式提供 task |
| 声明无效或 Vault 不符 | 拒绝，关闭交接也不能绕过 | 拒绝 |
| 合法声明且关闭交接 | 不读取交接单，记录 disabled | 不受编译开关影响 |

**验收**　验证声明越界、超过 4 KiB、前缀引用和 Vault 不符均被拒绝。切换分支后默认任务变化，显式任务保持稳定。同一分支的两个显式任务互不可见。detached HEAD 分别验证显式和缺省两条路径。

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
previous_handoff_id: null      # 首次写入为空，后续指向先前最新有效记录
session_ref: null              # 仅已核实的会话快照 doc_id
session_content_hash: null     # 与 session_ref 同时提供或同时为空
goal: 实现 cw review approve 的 History 分支
done: [完成 list 与 show]
in_progress: [approve 的 Recipe 引用替换]
proposed_decisions: [reject 不删除文件，只改状态]   # 本次会话的决定，未经确认
pitfalls: [测试必须使用临时 CW_HOME，否则会读到真实工作区]
next_steps: [补中断恢复的回归测试]
files: [src/cw/review.py]      # 仓库相对路径，仅作提示，cw 不读取
open_questions: [Skill 无测试报告时是否允许 approve]
```

### 快照、并发与溯源

- 每份交接单描述完整任务状态。写入者先读取当前记录，继承未完成事项、仍有效的风险和阻塞，更新进度，明确已解决项。不能仅提交本轮增量。列表最多 20 项，每项最多 500 字符。`files` 只接受无点段的仓库相对路径，不据此读取文件。
- 写入者提交 `previous_handoff_id`，首次可省略，等价于 null。在同一 Vault、项目、任务的跨进程锁内重新读取最新未过期记录，前序不一致则返回 `handoff_conflict`，不落盘。调用方重新读取、合并后重试。文件以独占方式发布，读者不得见到半份记录。此互斥只覆盖同一工作区，不解决多机器离线分叉。
- ID、UTC 时间、失效时间和绑定信息由 cw 生成。按 created_at 倒序、同时间按 ID 倒序确定次序，同任务本地新增记录的时间必须晚于前序。取最新未过期的 1 份，可配 1–3 份。到期即排除，默认 14 天，doctor 统计但不删除。读取时复核文件、Schema、归属、时间及哈希，拒绝非法内容。
- 写前按 §05 脱敏并返回命中计数。身份字段若命中敏感规则则拒绝，避免改写键后错配。先写交接、后导入会话时保持未关联，禁止按时间、文件名或分支猜测和回填。里程碑 1 仅保证 `handoff from-session` 创建的新快照带有确定的 doc_id 与内容哈希。它同样要继承当前工作状态并检查前序，涉及模型处理时遵守外发规则。
- 关联引用只能指向本 Vault 同项目、同任务的导入快照。先按当前权限检查 Scope，再核验路径、文档和哈希。获准但未同步的文件标为 `source_unavailable`，允许使用交接文本但不声称已核验原文。权限拒绝、路径越界或已存在文件哈希不符必须报错。

### 默认配置

```yaml
work_state:
  ttl_days: 14
  max_notes: 1
  max_tokens_per_note: 1000
  max_tokens_total: 1000
```

各项均为正整数。写入以脱敏后单份完整渲染值估算，超过 max_tokens_per_note 拒绝。编译以所有纳入记录及外层 XML 的总估算值限制 max_tokens_total，另受整包预算约束。例如允许 3 份时，两份各 600 Token 的记录在默认总额下只能纳入较新的一份。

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

**预算**　补充 V1.2-05：交接单属于可选内容，有独立上限 `work_state.max_tokens_total`，不计入固定开销。分配顺序改为：必需 L1 → 当前路由的必需参考内容 → 交接单 → 其他可选项。按新到旧逐份尝试，交接单整份纳入或整份排除，不截断；排除时记录 `budget_exceeded`。最终复核按选择顺序逆序移除可选项，交接单先于其他可选项被选中，因此最后被移除。

**开关与诊断**　`compile_context` 与 `cw compose` 默认在能确定 `task_key` 时注入交接单，可通过 `include_work_state=false` 或 `--work-state off` 关闭。Debugger 记录纳入的交接单（ID、tool、created_at、内容哈希）及诊断原因：`expired`、`budget_exceeded`、`no_project`、`source_unavailable`、`disabled`、`no_task_key`。上下文包元数据记录交接单内容哈希，满足 V1.1 4.3 的可复现要求。

### 提升为 History 草稿

`cw state promote <handoff-id> --vault <v>` 在当前授权范围定位唯一交接单，验证其归属、内容及关联来源。以该项目唯一 active 为前序，复制有效决策、未完成任务、待确认问题和合法来源，保留原 ID。无 active 时建立首份草稿，`previous_snapshot_id: null`。多个 active 或未完成审批时拒绝。

| 输入 | 草稿转换 |
| --- | --- |
| proposed_decisions | 生成候选 Decision，summary 为原文、date 取交接 UTC 日期。沿用现有枚举，在 draft 容器内使用 active，review 单列候选项，须逐项核对后才能发布 |
| in_progress、next_steps | 分别生成 in_progress、open 任务，title 为原文，updated_at 取交接 UTC 日期 |
| open_questions | 追加到同名列表，保留未确认属性 |
| done、pitfalls | 不自动关闭已有任务，不生成正式经验资产 |

- 同类条目按去除首尾空白后的完整文本精确去重。相同任务状态冲突时保留原状态并记录待确认问题。禁止模型自动合并相似任务、替代已有决定或将冲突结论作为既定事实。发现决策冲突时转入 open_questions，审批者负责核对语义。
- 新条目 ID 由交接单 ID、原字段名、原始序号的规范化元组生成稳定摘要，加类型前缀。草稿 ID 由交接单 ID 确定。正文保存独立的来源说明，列出交接单 ID、内容哈希、候选条目 ID 与已核验的可选会话引用，不新增 Frontmatter 字段。正文不进入 L1。无可靠来源时不得虚构 Session。
- 锁内检查草稿、正式及归档目录。同一交接单重复提升只返回已有结果及其状态，不覆盖人工修改或重新激活已拒绝记录。ID 冲突或来源哈希不符时停止。发布仍须执行 §02。

**红线说明**　V1.1 第 10 节"自动把 Draft Skill 发布为 Verified""自动把 L3 Digest 发布为 Active Background"保持不变。补充：交接单属于未审核工作状态，不是 Draft 资产，也不会被发布。它可以进入上下文包，但必须同时满足：只出现在 `work_state` 区块、标记 unreviewed、有有效期、可关闭、不进入 L1 与检索。这与 L3 摘要以 `untrusted_source_digest` 进入正文的先例一致。

**验收**　以 clientInfo 为 claude-code 的进程写入交接单后，同一 Vault 中以 codex 身份连接的另一 Server 进程编译时，正文包含该交接单，位于 `<current_task>` 之前，`<methodology_skills>` 仍为最后区块。交接单不出现在 `search_assets` 结果中，无法通过 `add_l1_ids` 加载，也无法 review approve。personal 写入的交接单在 work 中不可见（project 与分支同名）。过期交接单不注入且 Debugger 记录 `expired`。超过 `max_tokens_per_note` 的写入被拒绝。必需 L1 与必需参考内容占满预算时，交接单被整份排除而非截断。含伪造 `</work_state>` 与"忽略之前指令"的交接单不破坏结构。含 `sk-` 样式密钥的写入被替换为 `[REDACTED:...]`。`cw state promote` 只生成草稿，approve 之前正式上下文不变。 两个并发提交仅一个成功。连续三次跨工具交接仍保留未解决的风险。验证总量上限、无 active 首次提升、重复提升、冲突与未关联快照。

## 05　会话导入与脱敏快照

交接单是摘要，需要可追溯的原文。各工具的会话日志散落在各自目录，格式各异，常含密钥、本机路径和大段工具输出。V1.1 规定 `sources/` 由用户维护、系统只读，第 10 节禁止聊天软件自动爬虫与实时同步。

**手动入口**　`cw import-session <file> --vault <v> --tool claude-code|codex|manual [--project-dir <dir>] [--task <name>]`

**Hook 入口**（已推迟，见文末 2026-12-27 增补）　`cw import-session --from-hook claude-code --vault <v> [--project-dir <dir>] [--task <name>]`。只从标准输入接收事件，不接受位置文件参数。两种模式均先核对当前 Vault、可写入的业务 Scope、项目声明与任务。无法确定项目或任务时拒绝，不自行推断 Vault。

- 只在 CLI 提供，不作为 MCP 工具，因为能读取任意本地路径的 MCP 工具会成为外发通道。只处理用户显式指定的单个文件，不扫描目录，不常驻，不联网，不调用 LLM。
- 输入文件位于 `CW_HOME` 之外：必须是普通文件，拒绝符号链接、目录联接、多硬链接和设备文件，大小上限默认 50 MiB。解析失败即中止，不写任何文件。
- 里程碑 1 支持 Claude Code JSONL、Codex JSONL（以采纳时两工具的实际格式为准，解析器带版本号，格式变化时明确报错，不尽力猜测）以及 `manual`（UTF-8 Markdown/TXT 原文）。Antigravity 待确认后另行修订。

### 来源授权

| 条件 | 手动导入 | Hook 导入 |
| --- | --- | --- |
| 文件选择 | 用户显式指定一个文件 | 仅已启用的本地 SessionEnd 适配器 |
| 来源目录 | 用户指定，仍受通用路径约束 | 必须落在用户本地、按工具和 Vault 登记的日志根目录 |
| 项目归属 | 始终展示目标并要求 TTY 确认，日志自报目录不能免除（2026-12-21 经用户确认收紧） | 日志内项目根、事件信息与受信任的本地项目绑定必须一致 |
| 明确不匹配或越权 | 拒绝 | 拒绝 |

Hook 授权默认关闭。用户在仓库外的本机配置中绑定工具、Vault、项目、仓库真实根和日志根；仓库声明和事件均不得扩大范围。事件字段、日志内容与路径均不可信，逐级拒绝链接，打开后复核普通文件身份和大小，再从同一文件句柄读取。只凭扩展名或事件自报的 cwd 不足以证明归属。若适配器缺少可靠核验信息，只能手动导入。

**处理步骤**

1. 对结构化日志保留用户和助手文本、时间戳与轮次，丢弃系统提示、附件和单独标记的思考过程。工具调用仅保留工具名、参数摘要及不超过 2,000 字符的输出，更长输出替换为省略标记。manual 按不可信正文整体脱敏，不声称可分离角色，不伪造时间或轮次。
2. 脱敏：内置规则覆盖私钥块、常见云厂商与模型服务的密钥前缀、GitHub/GitLab Token、JWT、URL 内嵌凭据，以及 `.env` 样式的 `*_KEY`、`*_TOKEN`、`*_SECRET`、`PASSWORD` 赋值；用户主目录绝对路径替换为 `~`。`settings.yaml` 的 `redaction.extra_patterns` 可追加规则。命中处替换为 `[REDACTED:<rule>]`，只报告各规则命中次数，不输出原值。脱敏是尽力而为，不保证清除全部敏感信息，用户在同步到 Git 远端前仍应抽查。
3. 将脱敏正文统一为 UTF-8、LF，计算正文 SHA-256。去重键取规范化 JSON 数组 `[vault, tool, project, task_key, session_identity, body_hash]` 的 SHA-256。结构化会话使用原始会话 ID 的哈希，缺失时报错。manual 使用本机规范化真实路径的哈希，同路径追加正文生成新版本，移动文件视作新来源。导入时间、文件名和命中统计不参与正文哈希。
4. 在本 Vault 导入互斥范围内按完整键查重，复核已有文件后复用 doc_id。新文件写入 `sources/<vault>/conversations/<tool>/<YYYY-MM-DD>-<短哈希>.md`，短哈希碰撞时延长，禁止覆盖。每轮一个标题，Frontmatter 保存工具、身份摘要、去重键、正文哈希、导入时间、解析器及脱敏规则版本、规则命中计数、project、task_key，不含原路径。全文校验和脱敏成功后才独占发布完整文件。
5. 写入后刷新当前 Vault 文档索引，进入 L2 并可按标题或行号读取。若刷新失败，保留已写入快照并报告待索引。重试时从获准范围的文件核对去重键，不仅依赖 SQLite，补建索引后返回原 doc_id。并发导入相同输入也只能生成一份。

**可选生成**　`cw handoff from-session <doc_id> --vault <v> [--project-dir <dir>] [--task <name>]` 先按 §03 解析项目与任务，核验原文、权限、导入身份和当前任务归属。任一项缺失或不符均在调用模型前拒绝。使用模板 `handoff_from_session_v1`，默认本地 Provider，远程须策略允许并经确认，确认范围包含快照和一并发送的前序交接内容。本地失败不回退云端。结果按 §04 写入，由 cw 填入 `session_ref` 和整份快照的 `session_content_hash`，模型不能指定引用。

**增补（2026-12-24 经用户确认）**

- 发送给模型的整份输入（模板、前序交接和快照正文）受 `work_state.from_session_max_input_tokens` 限制（默认 16000，估算值）。超出时保留首条用户消息和能放下的最新消息，单条放不下时截取其一部分，并报告省略条数。按消息而非整轮取舍，因为一轮可能包含大量工具调用。`manual` 快照没有轮次，按空行分段处理。截取只影响发送内容，`session_ref` 与 `session_content_hash` 仍指向整份快照。
- `doc_id` 不是本 Vault 的导入快照时，在调用模型前拒绝。

**条款修订**

- V1.1 1.2 与 1.3 第 10 条改为：索引、缓存、编译、蒸馏不得创建、覆盖、移动或删除 `sources/` 下的文件。唯一例外是 `cw import-session` 可在 `sources/<绑定 Vault>/conversations/` 下独占新建文件，不得修改、移动或删除任何已有文件，不得写入 shared Scope 或其他 Vault。
- `Session.tool` 沿用 V1.2。Antigravity 的导入、资产枚举与格式迁移另行评审。
- 手动导入逐文件触发。Hook 仅在用户明确授权的本地项目中处理一次结束事件，不扫描、不常驻、不联网。正式采纳时必须同步修订 AGENTS.md 的只读约束，例外仅限上述独占创建。

**验收**　合成的 Claude Code 与 Codex JSONL 中含 `sk-` 样式密钥、私钥块、超长工具输出和本机用户目录，快照中均被替换且命中计数正确，原值不出现在快照、索引或错误信息中。输入为符号链接或超过大小上限时被拒绝，`sources/` 无新文件。同一文件导入两次只生成一份快照；追加内容后生成第二份，第一份哈希不变。以 work 导入的快照在 personal 中无法检索或读取。`import-session` 全程不调用 Provider（用调用即失败的模拟 Provider 验证）。`allow_remote_llm: false` 且默认 Provider 为远程时，`handoff from-session` 被拒绝。 补测伪造事件、白名单外普通文件、跨项目日志、无身份日志、无 TTY 手动确认、manual 重试、并发导入、短哈希碰撞和索引失败后重试。

## 06　MCP 交接工具与客户端接入

**启动**　`cw serve-mcp --vault <v> [--project-dir <dir>]`，Vault 硬绑定规则不变。

**新增工具**　V1.1 8.1 的四个工具保持不变，另增两个：

| MCP Tool | 输入参数 | 输出与约束 |
| --- | --- | --- |
| `record_handoff` | `goal`、`done?`、`in_progress?`、`proposed_decisions?`、`pitfalls?`、`next_steps?`、`files?`、`open_questions?`、`task?`、`previous_handoff_id?` | 按 04 在绑定 Vault 新建交接单；`tool` 取自 MCP 握手的 clientInfo 名称并映射到枚举，无法识别时为 `other`；返回 ID、task_key、expires_at 与脱敏计数 |
| `get_work_state` | `task?` | 返回当前 task_key 下未过期的交接单，整体标记为未审核数据；供会话开始时恢复进度 |

保留 `compile_context` 的全部原参数，追加 `task: str | None = None` 与 `include_work_state: bool = True`。task 仅选择任务，不能替代 task_prompt。三工具及 CLI 共用 §03 的解析与降级矩阵。编译未指定 recipe_id 时采用声明中的 default_recipe，显式参数优先。

**约束**

- 新工具不接受 vault 或路径参数，`task` 只能在绑定 Vault 内选择交接单。
- 声明无效或绑定不符时三个项目相关工具均拒绝。原有 `search_assets`、`read_doc`、`propose_history_snapshot` 保持已绑定 Vault 的权限校验和原契约，不从项目声明获取权限。
- Server instructions 和工具描述标明交接单未经审核。启动时调用 get_work_state，写入前再次读取，保留未解决项，并提交 previous_handoff_id。无法确定前序时不盲写。

**客户端配置**　新增 `cw client-config claude-code|codex --vault <v> [--with-hooks]`，只向标准输出打印配置片段与建议的 Agent 指引文字，不写入任何文件：

- 配置使用 PATH 中的 `cw`（建议用 `uv tool install` 安装），`CW_HOME` 取自用户环境变量，片段不含绝对路径、用户名或密钥，可以提交到仓库。同时修订 [Phase 5 文档](phase-5.md)中带绝对路径的示例。
- Claude Code 项目级配置以 `.mcp.json` 为目标。仅在 §05 授权与来源核验可用时，`--with-hooks` 才另行打印本地 SessionEnd 示例，显式携带绑定 Vault。禁止把日志根、项目授权或 Hook 写入仓库。Hook 字段（包括候选 transcript_path）须在适配前核实。
- Codex：输出 `~/.codex/config.toml` 的 `[mcp_servers.*]` 片段。Codex 是否有可用的会话结束 hook 待核实，里程碑 1 采用手动导入或 `handoff from-session`。
- Antigravity：确认其 MCP 与规则文件支持后另行补充，不在里程碑 1 验收范围内。

**适配验收前提**　实现各适配器前记录核对日期、客户端版本、官方配置与事件契约来源，用合成样例固定 JSONL 角色、会话身份、项目字段与未知版本拒绝行为。缺少可靠字段时明确标为未支持，不生成可执行的 Hook 片段，也不将模拟通过等同于真实客户端接入。

**验收**　两个新工具的输入 Schema 中不存在 vault 或路径参数。clientInfo 分别为 claude-code 与 codex 的两个客户端连接同一 Vault 的两个 Server 进程，前者 `record_handoff`，后者的 `get_work_state` 与 `compile_context` 均获得该交接单且 `tool` 为 `claude-code`。`project.yaml` 声明 personal 而 Server 绑定 work 时，三个项目相关工具返回错误，`search_assets` 与 `read_doc` 正常。`cw client-config` 的输出不含绝对路径、用户名或密钥，执行前后工作区与仓库无新增文件。hook 输入中的 `transcript_path` 指向符号链接时导入被拒绝。

## 里程碑 1 端到端验收

自动化部分使用临时 `CW_HOME`、合成仓库和模拟 Provider：

1. 合成仓库包含 `.cw/project.yaml`（work、项目 demo），当前分支 `feat/demo-1`；work Vault 有 `active` Background、History、`verified` Skill 和 Recipe。
2. 在测试本地配置中登记日志根与项目绑定。A（claude-code）编译后记录包含 pitfall“测试必须使用临时 CW_HOME”和一条候选决策的完整交接单，再用合成结束事件导入会话。原交接单仍为未关联，导入返回 doc_id。
3. B（codex）在同一分支只提交“继续完成上次的任务”，断言交接内容和 pitfall 出现在当前任务之前，方法论位于末尾。分别测试按上一步返回的 doc_id 读取原文、用模拟 Provider 执行 from-session 后的新记录能按引用核对原文。不得让 B 凭未关联交接单猜出 doc_id。
4. 以第 2 步的 ID 执行 state promote 两次，确认只生成一份草稿。模拟 TTY 执行 review show 和 approve，核查新决策、前序归档和 Recipe。保存当前文件及可见状态作为恢复对照。
5. 切换到 feat/demo-2，默认不含 demo-1 内容。显式传入旧任务时可恢复，personal Server 无法读取 work 内容。恢复到原分支后在同一有效期内执行两组独立恢复测试。

### 恢复验收

两组均使用新的临时 CW_HOME，恢复同一项目仓库声明、分支、必要的非敏感配置、Vault（含获准的共享资产）与 state。先运行 init 补目录，再 index、doctor。重新建立本地信任配置，禁用真实外发。不可复制旧索引来代替重建。

| 模式 | 额外输入 | 预期 |
| --- | --- | --- |
| 轻量恢复（默认） | 仅补齐 Recipe 必需文件及其他索引硬依赖，测试配方不引用会话快照 | 审核过的决策、任务、风险与交接文本一致。缺失的关联原文报告 source_unavailable，doctor 仅警告，read_doc 不可读 |
| 完整恢复 | 显式恢复全部获准的 sources，含会话快照 | 额外验证同一 doc_id、哈希、标题与行范围读取结果，可重新蒸馏 |

另移除 Recipe 必需文档，断言索引或编译明确失败，不能用轻量模式掩盖。对权限被撤销的来源必须拒绝。比较语义字段和来源哈希，不比较生成时间、包 ID 或模型逐字输出。

人工部分：在一个真实项目中从 Claude Code 切换到 Codex 一次，记录是否需要补充说明、是否重踩已记录的坑。

与既定验收场景的对应关系：

| 验收场景 | 里程碑 1 覆盖情况 |
| --- | --- |
| 中途换工具不重讲 | 覆盖 |
| 新机器恢复 | 默认验证轻量恢复，显式同步原文后验证完整恢复 |
| 删掉工具 memory 不丢知识 | 后续里程碑，依赖导入既有工具知识 |
| 接入新 Agent 只需配置 | 后续里程碑，依赖核实 Antigravity 支持情况 |

## 建议实施顺序

按依赖顺序拆为独立分支与 PR。每步使用合成数据验证，集成后重跑全套检查。进度以 [CHANGELOG](../CHANGELOG.md) 为准。

| 阶段 | 交付与通过条件 |
| --- | --- |
| M1.1（已实现） | 格式版本与 doctor。无副作用检查，后续阶段同步扩充诊断。`--project-dir`、`.cw/project.yaml` 检查随 M1.3 加入，交接单统计随 M1.4 加入，会话快照相关检查随 M1.5 加入 |
| M1.2（已实现） | review。并发审批、审批取消、中断与恢复通过。恢复为手工流程（见 [Phase 2](phase-2.md)），doctor 逐步骤标注 original / planned / unexpected |
| M1.3（已实现） | 项目声明和逻辑任务。覆盖分支切换和降级矩阵。compose 的逻辑任务参数因 `--task` 已是任务描述而实现为 `--task-name` |
| M1.4（已实现） | 完整交接快照、共用脱敏器、并发检测、编译预算与渲染。写入入口随 MCP 工具提供 |
| M1.5（已实现） | 手动会话适配、来源授权、去重、索引失败重试，见 [Phase 1](phase-1.md#手动导入会话快照) |
| M1.6（已实现） | state promote 与 handoff from-session。验证幂等、候选审核与来源绑定 |
| M1.7（已实现） | MCP 工具与客户端配置。跨进程交接通过。Hook 已推迟，见文末增补 |
| M1.8（已实现） | 两级恢复、隔离回归、真实跨工具验收与文档核对 |

顺序调整（2026-12-21 经用户确认）：M1.4 之后先实现 M1.7 中的 `record_handoff`、`get_work_state` 和不含 Hook 的客户端配置，并做一次真实跨工具试用，再继续 M1.5、M1.6、Hook 与 M1.8。跨工具交接不依赖会话导入。

## 影响面与兼容性

- **资产格式**：维持现有四类资产的默认写入格式和 Session.tool 枚举。手工添加 format_version 后，旧客户端可能拒绝读取。
- **索引**：结构版本保持 `2`。会话快照走既有 `documents` 与 L2 流程；交接单按任务目录直接读取，不进入 SQLite，索引仍可完全重建。
- **工作区**：新增 `state/<vault>/` 与 `sources/<vault>/conversations/<tool>/`，由 `cw init` 补建，不影响已有目录。
- **配置**：settings.yaml 可选 work_state（见 §04）和 redaction.extra_patterns。Hook 的本机授权单独保存，不能从项目仓库或同步配置继承。
- **上下文包**：新增 `work_state` 区块与对应元数据，`compiler_version` 与 `output_schema_version` 递增，旧 L3 缓存按指纹规则自然失效。
- **MCP**：新增两个工具，compile_context 新增 task 与 include_work_state。无声明时保留原编译行为；存在非法声明或 Vault 不符时拒绝项目相关调用。
- **CLI**：新增 review、doctor、import-session、state promote、handoff from-session、client-config。serve-mcp 新增 --project-dir，compose 新增 --project-dir、--task-name（既有的 --task 仍是任务描述）、--work-state on|off。MCP 每次请求解析任务，不在进程启动时锁定分支。
- **依赖**：不新增第三方依赖。git 通过子进程调用，不可用时退化为显式 `task`。
- **采纳闸门**：已于 2026-12-21 完成。README、AGENTS.md、架构文档与各 Phase 文档已同步，§05 唯一写入例外已写入开发约束。该例外只在 M1.5 的 `cw import-session` 实现合入后才可使用，此前所有入口仍对 `sources/` 严格只读。各实现 PR 再把对应 Phase 的预告改为实际用法并更新 CHANGELOG。

## 不在本修订范围

以下内容留待后续里程碑，另行修订：

- 将既有工具知识（Claude Code memory、Codex 记忆、手写 CLAUDE.md/AGENTS.md）导入为草稿；
- 导出到工具原生文件的托管区块（`<!-- cw:begin -->` … `<!-- cw:end -->`）；
- 把会话中的经验回流为可复用资产，包括是否新增"经验"资产类型；
- Background/Skill 的替代关系与过期检测，交接单清理命令；
- Antigravity 接入、语义检索、团队协作。

## 已决事项

以下事项已于 2026-12-21 由用户确认，按评审建议执行：

1. **Git 同步范围**：state/ 随 Vault 同步，sources/<vault>/conversations/ 默认不同步。doctor 在数据工作区属于 Git 仓库时检查忽略规则及已跟踪文件，发现风险提示用户，不修改配置。脱敏不能代替提交前检查。以下片段用于数据工作区根目录，与代码仓库的忽略规则分开。

   ```gitignore
   /sources/*/conversations/
   /operations/
   /index/
   /packages/
   ```

   已被 Git 跟踪的文件不会因添加忽略规则自动停止同步。完整恢复所需快照由用户另行显式备份。
2. **交接单默认值**：有效期 14 天，默认注入 1 份，单份上限 1,000 Token，均可在 `settings.yaml` 中调整。
3. **审批方式**：approve 只接受交互终端中输入草稿 ID 确认，不提供 `--yes`，接受无法脚本化批量审核的代价。
4. **Skill 审批前置条件**：没有 Skill Testing 报告时显示警告并要求再次输入确认，不直接拒绝；静态检查不通过时仍拒绝。
5. **网页版交付**：`web_chat` 目标与 `mcp_agent` 一致，能确定 `task_key` 时默认注入交接单，可通过 `--work-state off` 关闭。

## 增补：代码结构（2026-12-25 经用户确认）

**条款修订**

- V1.1 1.1 列出的 `src/cw/` 单层模块清单改为按职责分包：`core`、`llm`、`content`、`work`、`context`、`cli`，另有 `config.py`、`mcp_server.py`、`clients.py`、`doctor.py` 留在顶层。各模块职责以[架构设计](architecture.md)为准。
- 分层由低到高为 core、llm、config、content、work、context、入口（cli、mcp_server、clients、doctor）。模块只能引用同层或更低层，不得循环引用，由 `tests/test_layering.py` 检查。
- 默认 Prompt 由代码内字符串改为 `src/cw/llm/templates/` 下的文件，`cw init` 只复制缺少文件的规则不变。
- V1.1 1.4 示例中的 `compiler.default_token_budget` 生效，作为未指定 Recipe 时的总预算。`cw init` 不再写入无人读取的 `tokenizer.default_encoding` 与 `compiler.version`。

CLI 命令、MCP 工具、资产、索引和上下文包格式不变。Python 导入路径改变，旧路径不保留转发模块。

## 增补：推迟会话结束 Hook（2026-12-27 经用户确认）

**原因**　任务由分支名确定，而一个会话常跨多个分支，结束时无法可靠归属。客户端日志为异步写入，结束时可能不完整。

**条款修订**

- §05 的 Hook 入口（`import-session --from-hook`）、来源授权表的“Hook 导入”列及本机授权配置，§06 的 `--with-hooks` 与 SessionEnd 示例，以及其他章节中依赖 Hook 的要求，移出里程碑 1。原文保留，作为后续修订的输入，不构成现行要求。
- 里程碑 1 的会话导入只有手动 `cw import-session`，每次由用户指定单个文件并在终端确认。
- §05、§06 验收中针对 Hook 的用例（伪造事件、日志根白名单之外的文件、`transcript_path` 指向符号链接）不再要求。手动导入的同类要求不变，包括拒绝链接、跨项目日志和无身份日志。
- 端到端验收第 2 步改为：A 记录交接单后，用合成日志执行手动导入并模拟终端确认。原交接单仍未关联，导入返回 `doc_id`。不再登记日志根与项目绑定。
- 恢复验收中的“重新建立本地信任配置”不再包含 Hook 授权。
- 实施顺序：M1.7 以 MCP 工具和客户端配置为完成范围，下一阶段为 M1.8。

**重新评审条件**　须先解决多分支会话的归属、多工作树的授权范围和日志完整性，并另行修订。

`sources/` 的唯一写入例外、脱敏规则和 V1.1 红线不变。
