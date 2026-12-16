# Context Workbench 工程修订 V1.2（已采纳）

**状态：已采纳（2026-12-16）。** 本文是对 [V1.1](spec-v1.1.txt) 的五处生效增量修订，替换下文明确列出的条款，其余条款继续沿用 V1.1。模块位置见[项目架构](architecture.md)。

| 编号 | 对应 V1.1 条款 | 生效决策 |
| --- | --- | --- |
| 01 | 2.2、4.2、6.2、8.1 | History 支持草稿，审核后按项目切换当前快照 |
| 02 | 2.4、3.1、3.2、4.1 | 资产按所在 Vault 和 ID 联合标识 |
| 03 | 1.3、2.3、4.3 | 共享 Skill 发布独立副本，私有出处留在发布方 |
| 04 | 3.4、7、9.4 | L3 缓存按 Vault 隔离，每次使用重新授权 |
| 05 | 0.4、2.4、4.2 | 总预算包含固定开销，各层上限独立生效 |

## 01　History 草稿与决策演进

V1.1 要求蒸馏器与 MCP 只能写草稿，但 History 的状态枚举拒绝草稿。若用 active 代替，未经确认的决策就会进入正式上下文。

- 将 `HistoryAsset.status` 改为 `Literal["draft", "active", "archived"]`。模型读取既有文件时要求显式状态。生成入口固定写入 draft，不接受调用方指定状态。
- 草稿保存到 `vaults/<vault>/histories/drafts/<id>.md`（由 `cw init` 预先创建目录）。每次分配新 ID，禁止覆盖。新增可选字段 `previous_snapshot_id`（只能引用本 Vault 同项目的上一版，不能自引用）和可选字段 `open_questions: list[str]`（记录未确认事项或待澄清冲突）。`cw index` 扫描该目录用于同 Vault 重复 ID 检测与检索，但编译阶段按「路径位于 `drafts/` 下或 `status != active`」双重拦截，草稿目录中的文件即使被误标 active 也不得参与编译。
- 建议每个项目只保留一个当前 active 快照。人工审核时保留旧文件的决策和正文，将旧版标为 archived，新版移入 histories 并标为 active，同时更新引用旧 ID 的 Recipe。作为同一次 Git 变更审核，完成后重建该 Vault 索引。MVP 可手工操作，无需新增发布服务。
- 编译时若同项目存在多个 active，报告冲突并停止该项目的编译。无 active 时，必需 History 报错，可选项记录排除原因。不得按时间猜测版本或回退到草稿。
- 快照状态与内部决策、任务状态分别过滤。`<history_decisions>` 仅由结构化字段渲染：纳入 `active` 决策、`open`/`in_progress`/`blocked` 任务和 `open_questions`（未确认事项单列，不作为已确认事实）。禁止直接拼接含废弃决策的原始历史正文。

**验收**　从同一 active 快照连续生成两份草稿，旧文件哈希应保持不变。通过 `add_l1_ids` 也不能加载草稿。审核其中一份后，仅新快照中的有效决策进入正文，已替代决策和已完成任务的排除原因可查。

## 02　资产 ID 与引用解析

单列主键会让两个 Vault 的同名资产在重建索引时发生冲突。建议保留短 ID，唯一性限定在所属 Vault 内，包含不同资产类型。同一 Vault 中重复 ID 必须报告两个冲突文件，禁止后写覆盖。

在原表保留其余字段及 `rel_path UNIQUE`，将索引结构版本升为 `2`，并将主键改为下列约束。

```sql
-- assets_meta 表内的字段与约束片段（PRAGMA user_version = 2）
id TEXT NOT NULL,
vault TEXT NOT NULL CHECK (vault IN ('personal', 'work', 'shared')),
PRIMARY KEY (vault, id)
```

裸 ID 只在绑定 Vault 解析（`backgrounds` 和 `histories` 仅接受裸 ID）。共享 Skill 显式写成 `shared:skill-system-design`，冒号保留作限定符。Recipe 的 `skills` 和 `add_l1_ids` 使用相同解析器。拒绝 `personal:`、`work:` 等外部前缀，禁止本地未命中后自动查共享区。既有共享引用需补前缀。资产文件不新增 vault 字段，所属区由合法物理路径推断。

FTS 查询使用以下联表条件。参数由服务端绑定，同时校验 `a.type = f.type` 与允许的 `scopes_json`，额外的类型筛选只能缩小结果集。共享表行须先通过第 03 项的发布校验才可建索引；返回前按磁盘文件当前哈希复核后再截断 `limit`。

```sql
SELECT a.vault, a.id, a.title
FROM assets_fts AS f
JOIN assets_meta AS a ON a.vault = f.vault AND a.id = f.id AND a.type = f.type
WHERE assets_fts MATCH :query
  AND (a.vault = :bound_vault OR
       (:allow_shared_skill = 1 AND a.vault = 'shared'
        AND a.type = 'skill' AND a.status = 'verified'))
  AND NOT EXISTS (
       SELECT 1 FROM json_each(a.scopes_json)
       WHERE value NOT IN (SELECT value FROM json_each(:scopes))
  )
ORDER BY rank, a.vault, a.id;
```

Debugger、包元数据与去重逻辑保留所属区和 ID。文档继续用 Scope 与规范化相对路径生成 doc_id，文档读取权限单独判定。

**验收**　在 personal、work、shared 分别放置相同 ID 和关键词的 Skill。work 搜索最多返回两条合法记录，裸 ID 与共享引用分别命中正确正文。单独重建 work 后 personal 数据保持不变。同库重复 ID 导致本次更新回滚。

## 03　共享 Skill 的发布与溯源

直接复制私有 Skill 会携带原文件路径、课程名与定位信息，也可能诱使读取方越权解析来源。建议将发布方的完整溯源和接收方的公开引用分开保存。

1. 发布者在原 Vault 保留已审核 Skill 及完整 source_refs。人工审查正文、标题、标签、示例、课程名和引用，去除未经允许共享的信息。
2. 为共享副本生成随机、无业务含义的 `publication_id`（UUID）。在发布方私有 Skill 的 Frontmatter 中追加 `publications` 列表记录，每项字段为 `publication_id`、`version`、`shared_content_hash`（`sha256:...`）及可选 `published_at`。原始出处仍由私有 Skill 的 `source_refs` 追踪。先生成共享文件最终字节并计算哈希，再登记映射，避免互相哈希。
3. 用户显式将审核后的单文件副本放入 `vaults/shared/skills/`。仅当路径、类型、四个必需标题、`verified` 状态及发布字段全部有效时，副本可见。`vaults/shared/skills/` 中任何格式错误、非 `verified` 状态、缺失发布字段或夹带非 `shared` 引用的文件一律采用 fail-closed 策略，直接中止并回滚本次 `cw index`。共享副本不随私有原件自动更新。

共享副本支持两种合法 `provenance` 模式（私有区 Skill 不得设置 `provenance` 或顶层 `publication_id`）：

- `provenance: private_retained`（来自私有课程的脱敏副本）：必填 `publication_id`，禁止携带 `source_course` 与 `publications`，`source_refs` 为空或仅指向获准的 `shared` Scope。
- `provenance: shared_source`（直接来自 `sources/shared/courses/` 的共享课程）：必填 `source_course` 及至少一条 `shared` Scope 的 `source_refs`，`publication_id` 可选，禁止携带 `publications`。

脱敏发布副本的新增字段示例如下，省略常规 Skill 字段及正文。

```yaml
publication_id: "e8df9c41-3b90-416c-9bb1-2dffaca2533a"
provenance: private_retained
source_refs: []
```

仅对 `provenance: private_retained` 的已发布副本允许（且要求）省略私有 `source_course` 并以发布凭据替代私有引用。私有来源哈希、路径、原资产 ID 均不进入共享副本。接收方只记录发布 ID、版本、共享副本哈希及可见的共享引用，不得反查私有映射。无权核验原文时明确标注“仅可追溯到已发布副本”。

**验收**　以 personal 课程发布 Skill。work 可以加载副本，不能读取课程。检查搜索、包正文、元数据、Debugger 和错误信息均无私有路径或课程标识。夹带 personal 引用或缺发布字段的副本拒绝索引。撤下副本后，旧索引不得继续提供内容。人工审查仍负责识别正文中的敏感信息。

## 04　L3 缓存与 Promote 权限

内容指纹能识别相同输入，无法证明调用者有权复用结果。两个 Vault 即使处理同一份 shared 文档，也分别缓存。

- `l3_digest_cache` 增加非空 `vault`，仅允许 personal、work。主键改为 `(vault, cache_key)`。新增 `source_scopes_json` 保存生成时的 Scope 集合，便于诊断。授权仍按当前注册表逐份复核。
- 缓存键取下列结构的规范化 JSON 的 UTF-8 字节 SHA-256。对象键排序、固定分隔符，sources 按 doc_id 排序。若处理顺序影响摘要，生成过程也采用同一顺序。

```text
vault, sources[{doc_id, source_scope, content_hash, parser_version}],
task_focus_hash, prompt_version, prompt_content_hash, provider, model_id,
generation_params_hash, output_schema_version, compiler_version
```

- `generation_params_hash` 必须纳入本次 L3 的有效目标预算上限（如 `l3_budget_limit` / `max_tokens`），避免不同预算规模生成的摘要互相复用。
- 查询必须同时绑定 `vault` 和 `cache_key`。命中、导出和 Promote 前重新检查全部来源的当前 Scope、真实路径、文件哈希及引用定位。缓存行中的路径不能作为直接读文件的依据。
- 权限不符直接拒绝，禁止返回部分摘要。源内容变化使旧摘要失效，编译可按当前输入重新生成。Promote 遇到过期或缺失来源则停止并提示重新编译。查不到当前 Vault 的键时统一返回“缓存不可用”，不透露其他 Vault 是否存在同键。
- `cw promote` 只在当前 Vault 新建 draft Background，通过可选字段 `promoted_from_cache_key` 保留缓存键，并保留来源定位与内容哈希。缓存被清理后仍可从草稿核对原始来源。重新生成前执行远程策略检查。

**验收**　两个 Vault 对同一 shared 文档执行相同任务，各自首次未命中、再次命中。work 不能用 personal 的键 Promote。撤销 shared 权限、替换源文件或只改 Prompt 正文时，旧摘要均不得复用。验证版本及生成参数变化也能触发失效。

## 05　Token 预算与最终渲染

V1.1 示例的三层上限相加为 8,000，同时又预留 1,200。这里的歧义在于上限与预留如何叠加。按现有路由，一次只选 L2、L3 或两者都不选，因此无需让三层上限之和等于总预算。

沿用示例数值。明确 `total` 为最终正文的硬上限，`l1_max`、`l2_manifest_max`、`l3_digest_max` 为各层独立上限。CLI 提供的有效 token_budget 替换 total，其他上限不变。所有预算均使用同一个估算器。

1. 先确定路由，以最终转义格式估算安全声明、任务及输出要求、XML 包装。每一项取配置预留与实际估算的较大值，三项相加为固定开销 F。包装只计算一次，新增标签后重新核算。未使用的预留不分配给可选内容。
2. 可用内容预算为 `total - F`。分配顺序固定如下：先核算全部必需 L1（须满足 `required_L1 <= l1_max` 且 `F + required_L1 <= total`）；再为当前路由的必需参考内容（L2 或 L3）在 `min(layer_max, total - F - required_L1)` 额度内计量或生成（L3 按保留来源的最小可用摘要计入，无法满足时明确报错）；最后用剩余额度选择可选项。禁止可选 L1 挤掉必需参考资料。
3. 必需项超过层上限或总预算时抛出 `TokenBudgetError`，列明超限层、所需量、可用量和相关 ID。可选项按 `high` 优先于 `normal`、同级先 L1 后参考层、同层内按声明顺序整项尝试，跳过时记录 `budget_exceeded`。Skill 不拆分，Background 和 History 不临时截断。
4. 对最终完整正文重新估算（检查 `estimate(rendered_context) <= total`），避免分段计数和 XML 转义引起偏差。超限时按选择顺序逆序移除可选项并重算，仍超限就报错。Debugger 分开记录预留、实际估算、各层用量及排除原因。使用率按最终正文估算值除以 total 计算，标记 `estimated: true` 和 tokenizer_id。

| 示例路径 | 固定开销 | 实际 L1 | 参考层可用上限 | 计算依据 |
| --- | ---: | ---: | ---: | --- |
| MCP 自动 | 1,200 | 4,500 | L2 为 1,000 | 剩余 2,300，受 L2 上限约束 |
| Web 自动 | 1,200 | 4,500 | L3 为 2,300 | 剩余小于 L3 上限 2,500 |
| Web 自动，任务占 1,100 | 1,500 | 4,500 | L3 为 2,000 | 任务比预留多 300 |

**验收**　覆盖恰好达到预算、超出 1 Token、任务本身超预算、必需参考资料与可选 Skill 竞争额度、转义后超限。若必需 L3 为 2,500 且固定开销为 1,200，则 L1 最多使用 4,300。若必需 L1 已达 4,500，必须报错。

## 既有数据处理

本仓库尚无运行数据。若将来导入 V1.1 工作区，先检查同库重复 ID、多个 active 快照和共享引用，列出需要人工审核的文件。使用新表结构重建索引，旧 L3 缓存缺少可信 Vault 归属，直接失效。不得据此修改 sources、覆盖历史上下文包或自动发布资产。
