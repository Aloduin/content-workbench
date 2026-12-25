# Phase 2 蒸馏、审核与 Skill Testing

> [V1.3](spec-v1.3-proposal.md) 已采纳。§02 的 `cw review` 已在 M1.2 实现，见第 4 节。§04 的 `cw state promote` 已实现，见第 4 节末尾。

Phase 2 在 Phase 1 资产管理基线上新增了 LLM Provider 隐私路由、三类资产蒸馏（`cw distill`）和三层 Skill Testing（`cw skill-test`）。所有 AI 生成内容默认落盘为草稿，禁止自动发布为 `verified` 或 `active`。

## 1. Provider 与远程隐私策略

- `cw init` 在 `config/settings.yaml` 中生成 `local`（默认 `http://127.0.0.1:8000/v1`）与 `remote`（通过 `CW_REMOTE_BASE_URL`、`CW_REMOTE_API_KEY` 读取）配置，绝不将真实密钥写入 YAML。
- 非回环地址（非 `localhost` / `127.0.0.1` / `::1`）一律视为远程 Provider，即使被命名为 `local` 也须通过远程策略校验。
- 默认 `allow_remote_llm: false`、`require_confirmation_for_remote: true`，支持在 `vaults.<vault>` 下按 Vault 单独配置。
- 本地模型失败时直接报错，绝不静默回退到远程模型。

## 2. 资产蒸馏（`cw distill`）

仅接受授权 `sources/<scope>/` 下的 UTF-8 `.md` / `.txt` 原始资料（PDF / DOCX 解析在 Phase 3 实现），原始文件严格只读；生成的草稿全部采用独占写入，禁止覆盖已有文件。

### 课程 / 书籍 → Skill（两阶段）

```powershell
# Stage 1：提取方法论大纲，写入 vaults/work/skills/stage1/<id>.stage1.md
uv run cw distill skill sources/work/courses/system-design.md --vault work --id skill-system-design --stage 1

# 人工审阅并修改 Stage 1 草稿后执行 Stage 2：生成单文件 Skill Draft（强制 status: draft）
uv run cw distill skill sources/work/courses/system-design.md --vault work --id skill-system-design --stage 2
```

也可传入 `--stage both` 连续执行两阶段，生成产物仍强制为 `status: draft`。

### 项目文档 → Background（一阶段草稿）

```powershell
uv run cw distill background sources/work/documents/proposal.md --vault work --project demo --scope overview
```

写入 `vaults/work/backgrounds/<id>.md`（强制 `status: draft`），自动保留来源 Scope、路径、SHA-256 与 Token 估算。

### 长对话 → History Snapshot（一阶段草稿）

```powershell
uv run cw distill history sources/work/conversations/2026-12-16.md --vault work --project demo --tool codex --previous hist-demo-001
```

写入 `vaults/work/histories/drafts/<id>.md`（强制 `status: draft`），每次分配新 ID、禁止覆盖；`--previous` 必须指向同 Vault 同项目的已有快照；未确认或冲突事项写入 `open_questions`。

## 3. 三层 Skill Testing（`cw skill-test`）

测试集默认读取 `tests/skill_evals/<skill_id>.yaml`（可用 `--suite` 指定），至少应覆盖 `applicable`、`boundary`、`non_applicable` 三类场景。

```powershell
# 仅执行第一层静态检查（无需 LLM）
uv run cw skill-test skill-system-design --vault work --static-only

# 执行静态检查 + 自动输出检查（must_include / must_not_include）
uv run cw skill-test skill-system-design --vault work

# 启用第三层 LLM Judge 评分（仍须人工审核，不可据此自动发布）
uv run cw skill-test skill-system-design --vault work --judge --json
```

每次运行均会在 `packages/<vault>/skill_evals/` 下保存不可变 JSON 审计报告，记录 Skill 哈希、版本、测试集哈希、Prompt 版本与哈希、Provider/Model、参数指纹、各层检查结果与待填的 `human_review` 记录。

## 4. 人工审核：cw review

`cw review approve` 对已审核草稿执行发布。approve 和 reject 只在真实终端中运行，不提供 `--yes`，不经 MCP 暴露。管道、脚本和重定向一律拒绝。终端确认只防误操作，不构成安全边界：能执行本地 Shell 的 Agent 仍可直接改文件，建议用 Git 审查资产变更。

| 命令 | 行为 |
| --- | --- |
| `cw review list --vault <v> [--type background\|history\|skill] [--json]` | 列出本 Vault 的草稿（含 `histories/drafts/`）：ID、类型、项目、日期、来源和最近的 Skill 测试状态 |
| `cw review show <id> --vault <v> [--suite <文件>]` | 显示草稿全文、哈希、静态检查和 Skill 测试状态。History 显示与前序快照的差异。只读，无需终端 |
| `cw review approve <id> --vault <v> [--suite <文件>]` | 展示完整变更清单后，输入草稿 ID 确认并发布 |
| `cw review reject <id> --vault <v>` | 输入草稿 ID 确认后标为弃用，不删除文件：Background、History 变为 `archived`，Skill 变为 `deprecated` |

**发布规则**

- **Background**：`draft` → `active`，只改顶层 `status` 一行，注释、引号和换行风格保持不变。
- **Skill**：`draft` → `verified`。必须现场通过静态检查（四个必需标题且非空、Vault 与来源策略）。测试报告按 Vault、Skill ID、版本和 `skill_content_hash` 精确匹配，优先使用显式 `--suite`，否则查找与 `cw skill-test` 相同的 `tests/skill_evals/<id>.yaml`。有测试集时核对 `suite_hash`，测试集的出现、消失或内容变化会使审批计划失效。取最近的匹配完整报告：全部用例通过为 `passed`；有失败用例或人工否决为 `failed`，**禁止发布**；只有内容、版本或测试集已变化的旧报告为 `stale`；没有报告或只有静态检查为 `missing`。`stale` 与 `missing` 需再次输入草稿 ID。报告损坏会报错，不会当作 `missing`。LLM Judge 分数只作参考。
- **History**：同项目必须恰有一个 `active` 且其 ID 等于草稿的 `previous_snapshot_id`（首次建立快照时两者均为空）。多个 active、前序不符、`histories/<id>.md` 已存在均中止。发布时依次：旧快照标为 `archived`、新快照独占写入 `histories/<id>.md`、删除草稿、把本 Vault 各 Recipe 中 `l1_assets.histories[].id` 的旧 ID 标量替换为新 ID（逐处列出，需另行输入 `replace N` 确认）。只改这些标量，描述文字里出现的同名文本不动。含锚点、别名或块标量等无法无歧义修改的写法会被拒绝，请手工审核。

**互斥与写前复核**

- 整个审批过程持有 `operations/<vault>.lock`（操作系统级锁，进程退出即释放，不会遗留失效锁）。仅持锁线程可以重入。审批、索引、搜索和编译读取快照时遵循同一互斥协议，冲突时立即失败。编译器在获取 Recipe、L1 和文档清单后释放锁，再调用 L3。
- 确认前在内存中校验变更后的资产集合，检查重复 ID、History 前序和 Recipe 的资产类型及来源。所有确认都在第一次业务写入之前完成。确认后会重新读取草稿、前序、测试报告和全部 Recipe 并核对指纹，任何变化都放弃本次审批，不写任何文件。
- 写入前先独占创建恢复记录 `operations/<vault>/<操作 ID>.json`，保存每一步的路径、变更前后哈希和原文、进度。单文件用同目录临时文件加原子替换，刷新索引后逐项比对计划字节、索引路径、ID、状态和哈希，确认删除项在磁盘及索引中均已消失，并检查唯一 active 后才清除记录。
- 记录存在期间，普通索引（含单独 `--rebuild`）、搜索、`compile_context`、`cw compose` 和新的审批都会被拒绝，`cw doctor`、`cw review list/show` 仍可用。单文件替换是原子的，但多个文件不会同时生效。

**中断后的恢复**

创建恢复记录后、业务写入前显示操作 ID。写入期间收到 Ctrl+C 时会提示操作 ID 和 `cw doctor`。断电或进程被强制终止时无法保证打印提示，重新启动后请用 doctor 检查。cw 不会自动回滚或自动完成，因为无法确认期间是否有他人修改。请按以下步骤手工恢复：

1. 暂停所有可能操作该 Vault 的 cw 进程和 Agent。
2. 运行 `cw doctor --vault <v>`。它按步骤列出当前文件相对记录的状态：`original`（仍是原值）、`planned`（已是计划值）、`unexpected`（既非原值也非计划值）。先核对记录所属 Vault 和每个资产路径，禁止按其他 Vault、原始资料、共享区或配置路径操作。记录不可读、被拒绝或出现 `unexpected` 时停止，先弄清是谁改了文件，不要覆盖。
3. 打开 `operations/<vault>/<操作 ID>.json`，其中 `before_text` 是变更前原文，`after_text` 是计划写入的内容。**向前完成**：对每个 `original` 步骤写入 `after_text`（`delete` 步骤删除文件）。**或回退**：对每个 `planned` 步骤写回 `before_text`（`create` 步骤删除新文件）。只能删除本操作创建的文件。
4. 仅在手工修复完成后运行 `cw index --vault <v> --rebuild --recover`，在交互终端输入当前 Vault 名确认。需有未完成记录，不能与 `--list-docs` 同用。命令只重建索引，不修改或清除恢复记录。
5. 用 `cw review list`、`cw doctor` 和 Git 差异核验结果：同项目只有一个 `active` History，Recipe 引用正确。
6. 把已核验的记录文件移出 `operations/<vault>/`，再次运行 `cw doctor`，应以退出码 0 通过。

### 从交接单提升为 History 草稿

```powershell
uv run cw state promote ho-20261221T093000Z-7f3a1b2c --vault work
uv run cw review show hist-ho-20261221T093000Z-7f3a1b2c --vault work
```

交接单 ID 取自 `get_work_state` 返回的 `id`。命令只在绑定 Vault 的 `state/` 中查找，不调用模型，不经 MCP 暴露，输出 JSON：`draft_id`、`path`、`status`、`created`、`previous_snapshot_id`、`source`（`none`、`verified`、`unavailable`）、`expired` 和 `stale_predecessor`。

- **前序**：以该项目唯一的 `active` 快照为前序，带上其中 `active` 的决策、未完成任务、待确认问题和来源，保留原 ID。没有 `active` 时建立首份草稿。`histories/drafts/` 中的文件即使写着 `active` 也不作前序。存在多个 `active`、未完成审批或无法解析的资产时拒绝。
- **转换**：`proposed_decisions` 成为候选决策，`in_progress` 和 `next_steps` 成为任务，`open_questions` 追加。`done` 和 `pitfalls` 不转换，也不关闭任务。
- **去重与冲突**：同类条目按去除首尾空白后的完整文本去重。任务状态不同时保留原状态，重新提出前序链上任一快照中已被取代的决策时不写入决策，两种情况都记入 `open_questions`。不做语义比较，相近或矛盾的决策须审批者自行核对。
- **会话来源**：关联快照核验通过时写入 `source_sessions`；快照未同步时标 `unavailable`，不写来源；哈希或归属不符时拒绝。
- **重复提升**：草稿 ID 固定为 `hist-<交接单 ID>`。同一交接单再次提升只返回已有结果及状态，不覆盖人工修改，不重新激活已拒绝的草稿。交接单内容在提升后发生变化时停止，仅换行符转换不算变化。`source` 按已有草稿实际记录的来源给出。
- **前序过时**：草稿尚在 `drafts/` 且其前序已不是当前 `active` 时（例如先批准了另一份提升草稿），该草稿无法批准，重复提升返回 `stale_predecessor: true`。需要重新生成时，删除该草稿文件（手工修改先另存）后再次提升。仅 `review reject` 不会解除。
- **过期**：超过有效期的交接单仍可提升，输出标记 `expired` 并在终端提示。有效期只限制上下文注入。

**审批**：`review show` 单列候选决策。`approve` 在输入草稿 ID 后，对每条候选决策单独询问，全部输入 `yes` 才发布。任一条不认可时放弃审批，编辑草稿删去该条后重试。候选决策指相对前序新增或改过文字的 `active` 决策。任务和待确认问题在全文与差异中核对。新草稿写入后可运行 `cw index`。

## 5. 手工审核（不使用 review 时）

review 只是把下列手工步骤自动化，手工修改资产文件同样有效，但需自行保证同项目只有一个 `active` History 并更新 Recipe：

1. **Background**：核查后将 `status` 改为 `active`，运行 `cw index --vault <vault>`。
2. **History**：将旧快照改为 `archived`，把草稿移到 `histories/` 并改为 `active`，更新引用旧 ID 的 Recipe，重建索引。
3. **Skill**：先完成 `cw skill-test` 三类场景测试与人工抽查，再把 `status` 改为 `verified`。如需共享发布，按 [V1.2 第 03 项](spec-v1.2-proposal.md) 人工脱敏后放入 `vaults/shared/skills/`。
