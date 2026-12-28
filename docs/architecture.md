# Context Workbench MVP 项目架构

本文按 [V1.1 工程规范](spec-v1.1.txt) 和已采纳的 [V1.2 工程修订](spec-v1.2-proposal.md) 描述目标架构。代码结构按 [V1.3 增补](spec-v1.3-proposal.md)分包。

## 里程碑 1 设计边界（V1.3，已采纳）

以下为已采纳的 [V1.3 修订](spec-v1.3-proposal.md) 的增量设计，按 M1.1–M1.8 分阶段落地，M1.1（格式版本与只读 doctor）与 M1.2（`cw review`）已实现。后文第 1–5 节描述 v0.1.0 基线，随各阶段合入逐步更新。除 M1.5 的 `cw import-session` 外，所有入口继续遵守原始资料只读规则。

| 责任边界 | V1.3 新增行为 | 失败时的处理 |
| --- | --- | --- |
| 文件与索引 | doctor 独立只读检查（M1.1 已实现），review 按 Vault 互斥并保存本地恢复记录（M1.2 已实现） | 未完成审批阻断相关编译，维护者核对哈希后恢复 |
| 项目与任务 | CLI、MCP 共用项目校验。任务优先使用显式名称，其次使用当前分支 | 缺任务时编译降级，交接工具拒绝。错误声明不能切换 Vault |
| 工作状态 | state 按 Vault、项目、任务存完整未审核快照，检查前序，单独计入预算 | 并发冲突要求重读合并。过期或超额整份排除 |
| 原始资料 | 仅允许 import-session 在绑定业务区的 conversations 下独占新建脱敏快照。Hook 还须通过本机授权与归属核验 | 来源不明时 Hook 拒绝，禁止借 MCP 导入任意路径 |
| 知识沉淀 | from-session 绑定已核验的快照，state promote 幂等生成 History 草稿，再人工审批 | 未关联时禁止猜测原文，候选决定不直接进入 L1 |

轻量恢复同步 Vault、state、必要配置及索引硬依赖，缺失的可选会话只能标为不可用。完整恢复还要显式备份来源文件。两者都重建索引，不同步本机 Hook 授权、缓存或未完成操作记录。备份前先处理未完成审批。

## 1. 系统边界

采用模块化单体。Python 3.11+ 与 uv 管理同一个 `cw` 包，Typer CLI 和 FastMCP stdio 是两个入口，共用权限、检索和编译逻辑。CLI 按命令运行，每个 MCP 进程启动时固定绑定一个业务 Vault。无需额外数据库服务、Web 界面或后台任务队列。

```mermaid
flowchart TD
    CLI["cw CLI"] --> B["绑定 Vault 与允许的 Source Scope"]
    MCP["FastMCP stdio"] --> B
    B --> I["索引与搜索"]
    B --> D["蒸馏与草稿"]
    B --> C["上下文编译"]
    B --> R["read_doc 按需读取"]
    I --> A["资产校验与读取"]
    C --> A
    A --> V["vaults 下的 Markdown 与 YAML"]
    I --> M["文档解析与定位"]
    R --> M
    D --> M
    C --> M
    M --> S["sources 只读原文"]
    I --> DB[("SQLite FTS5 与缓存")]
    M --> DB
    C --> DB
    D --> L["LLM 策略检查与 Provider"]
    C -->|"仅 L3 未命中"| L
    D --> G["草稿"]
    G -->|"人工审核"| V
    C --> P["安全渲染与预算复核"]
    P --> O["Context Package 与 Debugger"]
```

图中箭头表示调用或产物流向。所有读取、写入和缓存操作都携带同一份绑定信息。图中“资产校验与读取”等框表示逻辑职责，无需为每个框新增服务。

## 2. 代码与数据

代码位于仓库的 `src/cw/`，测试位于 `tests/`。用户通过 `--home` 或 `CW_HOME` 指定独立数据目录。Git 管理可复用资产与模板。SQLite 可从文件重建索引，丢失的 L3 摘要需重新生成。已交付的包独立保存。

| 数据位置 | 责任与写入规则 |
| --- | --- |
| `config/settings.yaml` | 配置 Vault、可见 Scope、模型和默认预算（`compiler.default_token_budget`，仅在未指定 Recipe 时生效）。密钥只从环境变量或系统密钥管理读取 |
| `sources/{personal,work,shared}/` | 用户维护原始课程、文档和会话。系统只读，解析器不回写。M1.5 起 `cw import-session` 是唯一例外，仅能在 `sources/<绑定 Vault>/conversations/` 独占新建 |
| `vaults/{personal,work}/` | backgrounds、histories、skills 使用 Markdown 与 YAML Frontmatter，recipes 使用 YAML |
| `vaults/shared/skills/` | 仅存人工显式发布并通过校验的共享 Skill 副本 |
| `templates/` | 蒸馏与摘要 Prompt，可按工作区修改。默认版本随软件发布在 `src/cw/llm/templates/`，`cw init` 只复制缺少的文件。缓存指纹同时包含版本和实际内容哈希 |
| `index/context.db` | 资产元数据、FTS5、Manifest、L3 缓存。重建一个 Vault 时保留另一 Vault 的私有记录 |
| `packages/<vault>/` | 每次编译的最终正文、依赖指纹和诊断记录。默认新建，不覆盖历史交付 |
| `state/<vault>/` | 未审核的任务交接单，独占新建、不覆盖，随 Vault 同步，不进索引和 L1 |
| `operations/<vault>/`、`operations/<vault>.lock` | review 审批的本地恢复记录和 Vault 互斥锁，不进 Git、索引或上下文，未完成记录阻止编译、搜索、普通索引与新的审批。手工修复后仅允许交互确认的 `cw index --rebuild --recover` 重建索引 |

### 代码分层

`src/cw/` 按职责分包。下表从低到高排列，模块只能引用同层或更低层，模块之间不得循环引用（函数内导入同样计算），由 `tests/test_layering.py` 检查。

| 层 | 内容 |
| --- | --- |
| `core/` | 数据模型、异常、Vault 边界、SQLite、锁与恢复记录、分词估算、脱敏、哈希、转义、格式版本 |
| `llm/` | Provider 配置与调用、外发策略、Prompt 读取与默认模板 |
| `config.py` | 工作区设置与 Vault 绑定。它组合 `llm` 的设置模型，所以排在 `llm` 之上 |
| `content/` | 资产与原始资料：索引、解析、缓存、蒸馏、审批、Skill 测试、引用检查 |
| `work/` | 项目声明与任务、交接单、会话导入与提升 |
| `context/` | 把资产、参考资料和工作状态编译为上下文包 |
| 入口 | `cli/`、`mcp_server.py`、`clients.py`、`doctor.py` |

### 模块职责

| 模块 | 输入与输出 | 约束 |
| --- | --- | --- |
| `cli/`、`mcp_server.py` | 将命令或工具参数转换成请求，返回结果或错误。`cli/__init__.py` 按帮助顺序注册全部命令，实现按命令组分文件 | 入口不自行查询 SQLite 或拼接上下文 |
| `config.py`、`core/vault.py` | 从可信配置建立绑定，验证资产引用、doc_id、真实路径和写入目标 | 外部请求不能扩展权限 |
| `core/models.py`、`core/exceptions.py` | Pydantic v2 定义资产与诊断，集中定义异常 | 区分越权、格式错误、状态不符和预算不足 |
| `core/database.py`、`core/hashing.py` | 索引库结构与版本，内容哈希格式 | 索引版本不符时拒绝打开 |
| `content/indexer.py` | 校验 Frontmatter，写元数据和 FTS5，执行检索 | 中文用 jieba 预分词，原文不改。启动检查 FTS5 |
| `content/manifest.py` | 将文档解析为目录、摘要、定位区间，按选择器读取片段 | 读取前复核路径与当前内容哈希 |
| `content/cache.py` | 存取 Manifest 和 L3 摘要，校验指纹，执行 Promote | 缓存命中仍需授权，Promote 仅新建草稿 |
| `content/distiller.py`、`llm/` | 处理课程、对话、项目文档，统一执行模型调用策略 | 只允许蒸馏、L3 与 from-session 调用模型处理原资料，禁止静默外发 |
| `context/compiler.py` | 解析 Recipe，确定路由和预算，依次调用下列步骤 | CLI 和 MCP 共用同一个编译过程 |
| `context/loading.py`、`context/budget.py`、`context/report.py` | 选择并按状态过滤资产；分配预算，超限时逆序丢弃可选项；汇总 Debugger 并保存上下文包 | 必需项整份纳入或报错，不截断 |
| `context/schema.py`、`context/delivery.py` | 编译请求与结果模型；复制到剪贴板和安全导出 | 导出不得写入 sources、配置、索引、交接单（state）、审批记录（operations）、模板或其他 Vault 与 shared |
| `core/tokenizer.py`、`core/escaping.py`、`context/renderer.py`、`work/rendering.py` | 估算 Token、转义动态文本、按协议渲染正文与交接单 | 默认 cl100k_base，最终整包复核 |
| `content/review.py`、`core/operations.py`、`content/yamledit.py` | 草稿审批、互斥锁与恢复记录、保留原文的 YAML 标量替换 | 审批仅 CLI 提供，要求真实终端，MCP 不导入。确认先于写入，写前复核全部输入 |
| `content/asset_graph.py` | 资产之间的引用检查，审批与体检共用 | 只读 |
| `work/project.py` | 读取 `.cw/project.yaml`、解析逻辑任务与 `task_key`、生成目录 slug | 声明按不可信输入处理，不授予权限，`vault` 与绑定不符时拒绝。只读，仅以参数列表调用 `git rev-parse` |
| `clients.py` | 记录已核实的客户端握手名称，打印配置片段 | 只输出文本，不写文件，不授予权限 |
| `work/handoff.py`、`core/redaction.py` | 交接单写入、读取复核与冲突检测，写前脱敏 | 交接单按不可信数据处理，不进索引和 L1。任务锁文件位于 `operations/<vault>/` 之外 |
| `work/promote.py` | 把一份交接单确定性地转成 History 草稿 | 仅 CLI。持有 Vault 锁，只独占新建草稿，发布仍走 review |
| `work/from_session.py` | 把一份导入快照交给模型，与前序合并后写入交接单 | 仅 CLI。拒绝条件在调用前检查，引用由 cw 填写，前序未解决项由 cw 继承 |
| `work/session_logs.py`、`work/sessions.py` | 解析 Claude Code 和 Codex 日志、逐条脱敏、核验项目与快照引用，导入后刷新 L2 | 仅 CLI 导入。持有 Vault 锁时在目标目录写临时文件，独占重命名发布。索引失败可按完整去重键重试 |
| `core/formats.py`、`doctor.py` | 声明各类文件支持的 `format_version` 区间，执行只读体检 | 高于上限 fail-closed 并提示升级。体检用只读连接，不联网、不建文件、不修复 |

入口依赖业务模块，业务模块依赖模型、权限和存储接口。底层模块不反向调用 CLI，也不读取客户端传入的 Vault。核心调用形式为 `compile_context(binding, request) -> CompileResult`，binding 由进程内部创建，独立于可序列化的 CompileRequest。

## 3. 权限与信任边界

| 运行绑定 | 可访问原始资料的最大范围 | 可读的加工资产 | 可写的业务产物 |
| --- | --- | --- | --- |
| personal | personal、shared | personal 资产与显式发布的共享 Skill | personal 草稿和上下文包 |
| work | work、shared | work 资产与显式发布的共享 Skill | work 草稿和上下文包 |

配置可以进一步缩小范围。shared 不能作为独立业务 Vault 启动。CLI 必须指定 Vault 或具有无歧义默认值。MCP 工具不接受 vault 参数。

1. 对输入路径和引用先检查格式，再解析真实路径并确认位于获准根目录。拒绝路径穿越、越界链接和编码绕过。写入时也要检查目标父目录，禁止通过导出覆盖 sources。
2. SQL 在查询时限定资产所属区、类型及文档 Scope。缓存和索引只用于定位。任何越权引用均以 `VaultAccessError` 终止，不返回部分结果，不在错误中暴露其他区的路径和内容。
3. 原始文档、目录与机器摘要均按不可信数据处理。包级声明和 XML 转义有助于标明来源、保持结构，无法保证消除提示注入。
4. 默认使用本地 Provider。远程发送前校验 Vault 策略。需要确认时展示 Scope、文档清单、Provider 和模型。没有确认渠道时终止请求。本地失败不得自动转云端。

这些限制适用于经由 cw 发起的操作。能直接读取本地工作区的操作系统用户仍能访问文件，部署时应按实际使用者配置文件系统权限。

## 4. 从原始资料到上下文包

### 4.1 建库与蒸馏

`cw init` 建立目录、默认配置和 SQLite 表。`cw index` 只扫描当前允许的范围，校验资产并建立检索索引与文档 Manifest。`cw search` 返回可见资产，搜索结果不能绕过正式编译的状态筛选。

| 输入 | 生成过程 | 人工审核重点 |
| --- | --- | --- |
| 课程或书籍 | 先抽取原则、边界和出处，供用户修订，再生成单文件 Skill 草稿 | 适用场景、SOP、检查清单、反模式及三类测试 |
| 项目文档 | 提取事实、约束、大纲、定位与哈希，生成 Background 草稿 | 事实是否有依据，约束是否仍有效 |
| 长对话 | 形成新的 History 草稿，保留决策替代关系和未决事项 | 区分已确认决策、推测、旧方案与待办 |

审核后的 Background 和 History 使用 active，Skill 使用 verified。Recipe 由用户维护，须为 active。用户可通过 `cw promote` 将可用的 L3 摘要转成 Background 草稿，再走相同审核流程。

### 4.2 编译与路由

接收任务、可选 Recipe、增补资产 ID 和 doc_id。CLI 显式选项优先于 Recipe 默认值，未指定时再使用系统默认值。建议在解析入口保留“未指定”状态，避免模型默认参数意外覆盖 Recipe。MCP 固定为 mcp_agent，所有配置服从权限和隐私策略。

| 目标 | auto | off | force |
| --- | --- | --- | --- |
| mcp_agent | L2 目录，可按需读取 | L2 目录，可按需读取 | L3 定向摘要 |
| web_chat | L3 定向摘要 | 仅 L1，明确警告未提供原始资料 | L3 定向摘要 |

1. 校验全部引用和 Recipe，过滤已归档、未审核和已失效的内容。必需项不可用时报告错误，可选项写明排除原因。越权始终终止。
2. 估算固定开销，预留必需 L1 与当前路由的参考内容，再选择可选资产。完整规则见[修订 05](spec-v1.2-proposal.md)。
3. L2 只给出 doc_id、Scope、相对路径、约 50 字摘要、目录、哈希、版本和 Token 估算。L3 先查授权范围内的缓存，未命中时分块抽取、合并并保留重要结论的文档 ID、定位与哈希。无法核验的内容不得写成确定事实。
4. 统一转义动态内容，依次写入 `security_notice`、`project_brief`、`history_decisions`、按路由选用的 `reference_manifest` 或 `task_specific_digest`、`current_task`、`methodology_skills`。方法论始终紧跟当前任务，位于正文最后。
5. 校验最终预算，保存实际正文、资产和任务哈希、Recipe、来源、版本、模型参数指纹及 Debugger。诊断放在包元数据或独立返回字段，避免改变正文末尾顺序。可还原当次交付内容，重新调用模型的结果可能不同。

### 4.3 交付接口

| MCP 工具 | 行为 |
| --- | --- |
| `compile_context` | 固定 MCP 目标，返回正文与精简诊断 |
| `read_doc` | 只接受已索引 doc_id 和一种定位方式，返回不可信片段、定位及哈希 |
| `search_assets` | 在绑定范围内按关键词、类型和条数检索 |
| `propose_history_snapshot` | 在本 Vault 新建 History 草稿，不能修改当前快照 |

Markdown 支持标题与行号，TXT 支持行号。PDF 用 PyMuPDF，优先书签，否则按页定位，扫描件提示需 OCR。DOCX 用 python-docx，保留标题、段落与表格序号。选择器冲突、范围过大或不存在时返回明确错误，禁止回退为全文。

网页版通过 `cw compose --target web_chat --copy` 或文件导出交付。复制失败时保留已保存的包并报告失败。导出默认拒绝覆盖，显式 `--force` 也必须遵守路径权限并展示原文件信息。

## 5. 分阶段交付与测试

先写 Schema、Vault 和 Source Scope 测试，再接入 LLM。每阶段通过对应测试后进入下一阶段。

| 阶段 | 交付范围 | 通过条件 |
| --- | --- | --- |
| 1 基础设施 | init、index、search、Schema、权限、FTS5 | 两库同名数据可独立检索，路径越界失败，共享副本不暴露私有出处 |
| 2 蒸馏 | distill、skill-test、审核流程 | 三类草稿均不自动生效，真实课程 Skill 完成适用、边界、不适用测试 |
| 3 L1 与 L2 | compose、四种解析器、按需读取、预算与诊断 | 状态过滤正确，章节可定位，必需项不被裁剪，方法论位于正文末尾 |
| 4 L3 | 定向摘要、缓存、promote、剪贴板 | 跨库缓存不可用，来源或 Prompt 变化触发失效，外发策略生效 |
| 5 MCP 与实测 | serve-mcp、四个工具、跨平台对照 | 双向隔离测试通过，真实任务在 Codex 和网页版均完成对照 |

每阶段同时执行对应的[五项修订验收案例](spec-v1.2-proposal.md)。最终执行 V1.1 第 9.1 至 9.7 节。保留测试输入、模型与模板版本、上下文包、对照输出和人工评审记录。Skill 的静态检查、自动输出检查及质量评价分别记录，模型评分不能替代人工审核。
